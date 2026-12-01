"""Sistema de reportes de usuarios, reportes comunitarios con evidencia
fotográfica/video, historial de alertas y exportación CSV.

Los datos viven en Supabase (tablas reporte, reporte_adjunto,
reporte_mensaje, alerta, prediccion_desabasto). Los archivos adjuntos se
guardan en MEDIA_ROOT y su ruta se registra en reporte_adjunto; no son
públicos: cada página o respuesta de la API entrega un enlace firmado que
vence (ver adjunto_archivo).

Los reportes son privados (solo los ven su autor y los admins) salvo los
que se publican en el muro comunitario (columna es_comunitario).
"""
import csv
import io
import logging
import os
import re
import uuid
from urllib.parse import urlencode
from datetime import datetime, timezone as dt_timezone

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.http import FileResponse, Http404, HttpResponse, JsonResponse, QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from PIL import Image, ImageOps, UnidentifiedImageError

from . import consumo_admin, interrupciones, preferencias, supabase_client
from .ratelimit import rate_limit
from .queries import is_admin, owner_id, run_parallel, users_by_id as _usuarios_por_id
from .seguridad import fila_csv, limitar

logger = logging.getLogger(__name__)

# ── Catálogos ────────────────────────────────────────────────────────────────

TIPOS_PROBLEMA = [
    ('sin_agua', 'No llega agua', 'Interrupción total del suministro en tu vivienda o zona.', 'ti-droplet'),
    ('mala_calidad', 'Agua de mala calidad', 'Color, olor o sabor extraño; sedimentos o turbidez.', 'ti-test-pipe'),
    ('baja_presion', 'Baja presión', 'El agua llega con muy poca fuerza o de forma intermitente.', 'ti-gauge'),
    ('fuga', 'Fuga visible', 'Fugas en la red pública, medidor o tuberías exteriores.', 'ti-alert-triangle'),
    ('tanque', 'Problema con el tanque', 'Nivel incorrecto, sensor sin datos o desbordamiento.', 'ti-building-warehouse'),
    ('facturacion', 'Facturación / pagos', 'Cobros incorrectos o dudas sobre tu estado de pago.', 'ti-file-invoice'),
    ('otro', 'Otro problema', 'Cualquier otro inconveniente relacionado con el servicio.', 'ti-dots'),
]

ESTADOS_REPORTE = ['pendiente', 'en_proceso', 'resuelto']
# Mensajes tal como los pide la historia PB059 (web y app usan los mismos).
REPORTE_RECIBIDO = 'Reporte recibido correctamente'
CAMPOS_OBLIGATORIOS = 'Por favor, complete todos los campos obligatorios'
REPORTE_ATENDIDO = 'Su reporte ha sido atendido satisfactoriamente.'
ESTADO_LABEL = {'pendiente': 'Pendiente', 'en_proceso': 'En proceso', 'resuelto': 'Resuelto'}
PRIORIDADES = ['baja', 'media', 'alta']

MAX_ADJUNTOS = 5
MAX_ADJUNTOS_POR_REPORTE = 15
MAX_TAMANO_ARCHIVO = 50 * 1024 * 1024  # 50 MB
MAX_MENSAJE = 2000
EXT_IMAGEN = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}
EXT_VIDEO = {'.mp4', '.webm', '.mov', '.3gp'}
# Formato real (según Pillow) que se acepta para cada extensión de imagen. MPO es el JPEG de varias cámaras.
_FORMATOS_IMAGEN = {
    '.jpg': {'JPEG', 'MPO'}, '.jpeg': {'JPEG', 'MPO'}, '.png': {'PNG'}, '.gif': {'GIF'}, '.webp': {'WEBP'},
}
# Primeros bytes de los videos: MP4/MOV/3GP empiezan con una "caja" (ftyp, moov…) en el byte 4; WebM con EBML.
_CAJAS_VIDEO = {b'ftyp', b'moov', b'mdat', b'wide', b'free', b'skip', b'pnot'}
_TIPOS_MIME = {
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.gif': 'image/gif', '.webp': 'image/webp',
    '.mp4': 'video/mp4', '.webm': 'video/webm', '.mov': 'video/quicktime', '.3gp': 'video/3gpp',
}
_RUTA_ADJUNTO = re.compile(r'^/media/reportes/(\d+)/([0-9a-f]{32}\.[a-z0-9]{2,5})$')
_NOMBRE_ADJUNTO = re.compile(r'^[0-9a-f]{32}\.[a-z0-9]{2,5}$')
_FIRMA_ADJUNTOS = signing.TimestampSigner(salt='smartdrop.reportes.adjuntos')


def _tipo_meta():
    return {key: {'label': label, 'desc': desc, 'icon': icon} for key, label, desc, icon in TIPOS_PROBLEMA}


def _tipo_label(key):
    return _tipo_meta().get(key, {}).get('label', key or 'Otro')


def _es_admin(user):
    return is_admin(user)


def _alertas_visibles(alertas, es_admin, user=None, prefs=None):
    """Alertas que el usuario puede ver.

    Los avisos de fuga del motor de predicción llevan nombre, teléfono y dirección del titular: solo los
    ve el administrador. Los reportes semanales son personales, y con `user` se ocultan además las
    categorías de notificación que desactivó en su perfil (`prefs` evita releerlas de la base).
    """
    if not es_admin:
        alertas = [a for a in alertas if (a.get('datos_adicionales') or {}).get('origen') != 'ml_engine']
    if user is not None:
        user_id = owner_id(user)
        alertas = preferencias.filtrar_alertas(
            [a for a in alertas if not preferencias.es_reporte_ajeno(a, user_id)],
            prefs or preferencias.preferencias_de(user),
        )
    return alertas


def _filtrar_por_fechas(request, params, columna):
    """Agrega a `params` el filtro ?desde=&hasta= sobre `columna` (PB038).

    Devuelve (desde_txt, hasta_txt, error). Si las fechas vienen al revés, error trae el aviso y no se filtra.
    """
    desde, hasta, error = consumo_admin.leer_rango(request.GET)
    if error:
        # Se dejan las fechas tal como las escribió para que vea cuál corregir.
        return request.GET.get('desde', '')[:10], request.GET.get('hasta', '')[:10], error
    filtro = consumo_admin.filtro_rango(columna, desde, hasta)
    if filtro:
        params['and'] = filtro
    return (desde.isoformat() if desde else '', hasta.isoformat() if hasta else '', error)


def _supabase_id(request):
    return owner_id(request.user)


def _alertas_de(user, columnas, params):
    """Alertas que el usuario puede ver. Los admins ven todas; el resto, solo las que le llegaron como
    notificación (consumo elevado, reporte semanal…), no las de otros usuarios."""
    if is_admin(user):
        return supabase_client.select('alerta', columnas, params)
    notificaciones = supabase_client.select(
        'notificacion', 'id_alerta',
        {'id_usario_destino': f'eq.{owner_id(user)}', 'order': 'fecha_envio.desc', 'limit': '500'},
    )
    ids = sorted({n['id_alerta'] for n in notificaciones if n.get('id_alerta') is not None})
    if not ids:
        return []
    return supabase_client.select('alerta', columnas, {**params, 'id_alerta': f"in.({','.join(map(str, ids))})"})


def url_adjunto(url):
    """Enlace firmado (vence en ADJUNTOS_URL_VIGENCIA_SEGUNDOS) para una ruta guardada en reporte_adjunto.

    Solo lo recibe quien puede ver el reporte (su autor, los admins o, si es comunitario, cualquier usuario).
    """
    coincidencia = _RUTA_ADJUNTO.match(url or '')
    if not coincidencia:
        return url
    reporte_id, nombre = coincidencia.groups()
    firma = _FIRMA_ADJUNTOS.sign(f'{reporte_id}/{nombre}').split(':', 1)[1]
    return f"{reverse('reporte_adjunto_archivo', args=[int(reporte_id), nombre])}?firma={firma}"


def _firmar(adjuntos):
    for adjunto in adjuntos:
        adjunto['url'] = url_adjunto(adjunto.get('url'))
    return adjuntos


@require_http_methods(['GET', 'HEAD'])
def adjunto_archivo(request, reporte_id, nombre):
    """Entrega una evidencia si el enlace trae una firma válida y vigente.

    En producción Nginx envía el archivo (X-Accel-Redirect a una ruta `internal`); /media/ ya no es público.
    """
    if not _NOMBRE_ADJUNTO.match(nombre):
        raise Http404
    try:
        _FIRMA_ADJUNTOS.unsign(
            f"{reporte_id}/{nombre}:{request.GET.get('firma', '')}",
            max_age=settings.ADJUNTOS_URL_VIGENCIA_SEGUNDOS,
        )
    except signing.BadSignature:  # incluye SignatureExpired
        raise Http404
    ruta = os.path.join(settings.MEDIA_ROOT, 'reportes', str(reporte_id), nombre)
    if not os.path.isfile(ruta):
        raise Http404
    tipo = _TIPOS_MIME.get(os.path.splitext(nombre)[1], 'application/octet-stream')
    if settings.ADJUNTOS_X_ACCEL:
        respuesta = HttpResponse(content_type=tipo)
        respuesta['X-Accel-Redirect'] = f'/protegido/reportes/{reporte_id}/{nombre}'
    else:
        respuesta = FileResponse(open(ruta, 'rb'), content_type=tipo)
    respuesta['Content-Disposition'] = 'inline'
    respuesta['X-Content-Type-Options'] = 'nosniff'
    respuesta['Cache-Control'] = 'private, max-age=3600'
    return respuesta


def _adjuntos_por_reporte(reporte_ids):
    """Devuelve {id_reporte: [adjuntos]} con una sola consulta IN (con sus enlaces ya firmados)."""
    if not reporte_ids:
        return {}
    ids = supabase_client.ids_in(reporte_ids)
    try:
        rows = supabase_client.select(
            'reporte_adjunto', '*',
            {'id_reporte': ids, 'order': 'id_adjunto.asc', 'limit': '500'},
        )
    except supabase_client.SupabaseError:
        rows = []
    agrupados = {}
    for row in _firmar(rows):
        agrupados.setdefault(row.get('id_reporte'), []).append(row)
    return agrupados


def _contadores_chat(reporte_ids, es_admin, user_id):
    """Mensajes sin leer dirigidos al usuario actual, agrupados por reporte."""
    if not reporte_ids:
        return {}
    ids = supabase_client.ids_in(reporte_ids)
    try:
        rows = supabase_client.select(
            'reporte_mensaje', 'id_reporte,id_usuario,leido',
            {'id_reporte': ids, 'leido': 'eq.false', 'limit': '2000'},
        )
    except supabase_client.SupabaseError:
        return {}
    contadores = {}
    for row in rows:
        # Cuentan los mensajes aún no leídos que no envió el lector actual.
        if row.get('id_usuario') != user_id:
            contadores[row['id_reporte']] = contadores.get(row['id_reporte'], 0) + 1
    return contadores


def _imagen_sin_metadatos(archivo, ext):
    """Bytes de la imagen vuelta a guardar sin EXIF: la ubicación GPS de una foto revelaría la casa de quien
    reporta. Lanza ValueError si el contenido no es una imagen del formato que dice su extensión."""
    try:
        with Image.open(archivo) as imagen:
            if imagen.format not in _FORMATOS_IMAGEN[ext]:
                raise ValueError(f'el contenido es {imagen.format}, no {ext}')
            imagen.load()
            if imagen.format == 'GIF':
                # Los GIF no llevan EXIF: se guardan tal cual para no perder la animación.
                archivo.seek(0)
                return archivo.read()
            animada = imagen.format == 'WEBP' and getattr(imagen, 'n_frames', 1) > 1
            # MPO (JPEG con varias imágenes, típico de cámaras de celular): se guarda solo la principal.
            formato = 'JPEG' if imagen.format == 'MPO' else imagen.format
            if not animada:
                imagen = ImageOps.exif_transpose(imagen)  # aplica la rotación antes de quitar los metadatos
            if formato == 'JPEG' and imagen.mode not in ('RGB', 'L'):
                imagen = imagen.convert('RGB')
            opciones = {'quality': 90} if formato in ('JPEG', 'WEBP') else {}
            if animada:
                opciones['save_all'] = True
            salida = io.BytesIO()
            imagen.save(salida, format=formato, **opciones)
            return salida.getvalue()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError) as exc:
        raise ValueError(str(exc)) from exc


def _video_valido(archivo, ext):
    archivo.seek(0)
    cabecera = archivo.read(12)
    archivo.seek(0)
    if ext == '.webm':
        return cabecera[:4] == b'\x1a\x45\xdf\xa3'
    return cabecera[4:8] in _CAJAS_VIDEO


def _guardar_adjuntos(reporte_id, archivos, existentes=0):
    """Guarda archivos en MEDIA_ROOT/reportes/<id>/ y registra cada ruta en Supabase.

    Se revisa el contenido (no solo la extensión) y a las fotos se les quitan los metadatos.
    """
    guardados, errores = 0, []
    cupo = max(0, min(MAX_ADJUNTOS, MAX_ADJUNTOS_POR_REPORTE - existentes))
    if len(archivos) > cupo:
        errores.append(f'Cada reporte admite hasta {MAX_ADJUNTOS_POR_REPORTE} evidencias.')
    for archivo in archivos[:cupo]:
        nombre = (archivo.name or 'adjunto')[:255]
        ext = os.path.splitext(nombre)[1].lower()
        if ext not in EXT_IMAGEN | EXT_VIDEO:
            errores.append(f'{nombre}: formato no permitido.')
            continue
        if archivo.size > MAX_TAMANO_ARCHIVO:
            errores.append(f'{nombre}: supera los 50 MB.')
            continue

        tipo = 'imagen' if ext in EXT_IMAGEN else 'video'
        try:
            contenido = _imagen_sin_metadatos(archivo, ext) if tipo == 'imagen' else None
        except ValueError as exc:
            logger.warning('Adjunto rechazado (%s) en el reporte %s: %s', nombre, reporte_id, exc)
            errores.append(f'{nombre}: el archivo no es una imagen válida.')
            continue
        if tipo == 'video' and not _video_valido(archivo, ext):
            errores.append(f'{nombre}: el archivo no es un video válido.')
            continue

        destino_rel = os.path.join('reportes', str(reporte_id), f'{uuid.uuid4().hex}{ext}')
        destino_abs = os.path.join(settings.MEDIA_ROOT, destino_rel)
        os.makedirs(os.path.dirname(destino_abs), exist_ok=True)
        with open(destino_abs, 'wb') as out:
            if contenido is not None:
                out.write(contenido)
            else:
                for chunk in archivo.chunks():
                    out.write(chunk)

        url = f'{settings.MEDIA_URL}{destino_rel.replace(os.sep, "/")}'
        try:
            supabase_client.insert('reporte_adjunto', {
                'id_reporte': reporte_id,
                'url': url,
                'tipo': tipo,
                'nombre': nombre,
            })
            guardados += 1
        except supabase_client.SupabaseError:
            logger.exception('No se pudo registrar adjunto %s del reporte %s', nombre, reporte_id)
            errores.append(f'{nombre}: no se pudo registrar.')
            os.remove(destino_abs)  # sin fila en Supabase el archivo quedaría huérfano
    return guardados, errores


def contar_adjuntos(reporte_id):
    rows = supabase_client.select(
        'reporte_adjunto', 'id_adjunto', {'id_reporte': f'eq.{reporte_id}', 'limit': str(MAX_ADJUNTOS_POR_REPORTE + 1)},
    )
    return len(rows)


def _crear_reporte(request, es_comunitario):
    """Crea un reporte desde el formulario web. Devuelve (ok, mensaje)."""
    tipo = (request.POST.get('tipo_problema') or '').strip()
    descripcion = (request.POST.get('descripcion') or '').strip()
    ubicacion = (request.POST.get('ubicacion') or '').strip()
    zona = (request.POST.get('zona') or '').strip()

    if not tipo or not descripcion:
        return False, CAMPOS_OBLIGATORIOS
    if tipo not in _tipo_meta():
        return False, 'Selecciona un tipo de problema válido.'
    if len(descripcion) < 10:
        return False, 'Describe el problema con al menos 10 caracteres.'

    payload = {
        'id_usuario': _supabase_id(request),
        'tipo_problema': tipo,
        'descripcion': descripcion,
        'ubicacion': ubicacion or None,
        'estado': 'pendiente',
        'prioridad': 'media',
    }
    if es_comunitario:
        payload['es_comunitario'] = True
        if zona:
            payload['ubicacion'] = f'[zona: {zona}] {ubicacion}'.strip()

    try:
        row = supabase_client.insert('reporte', payload)
    except supabase_client.SupabaseError:
        logger.exception('Error creando reporte')
        return False, 'No se pudo enviar el reporte. Inténtalo de nuevo en unos minutos.'

    reporte_id = (row or {}).get('id_reporte')
    avisar_admins_reporte_nuevo(reporte_id, tipo, descripcion, payload['id_usuario'])
    archivos = request.FILES.getlist('adjuntos')
    if reporte_id and archivos:
        guardados, errores = _guardar_adjuntos(reporte_id, archivos)
        if errores:
            messages.warning(request, 'Algunos adjuntos no se subieron: ' + ' '.join(errores))
        if guardados:
            # compatibilidad con la columna legado `foto`
            supabase_client.update(
                'reporte',
                {'foto': f'{guardados} adjunto(s)'},
                {'id_reporte': f'eq.{reporte_id}'},
            )
    return True, REPORTE_RECIBIDO


# ── Vistas de usuario ─────────────────────────────────────────────────────────

@login_required(login_url='login')
@limitar('reportes', por='usuario')
def reportes_panel(request):
    """Panel del usuario: problemas comunes, formulario de reporte e historial."""
    if _es_admin(request.user):
        return redirect('admin_reportes')

    if request.method == 'POST':
        ok, mensaje = _crear_reporte(request, es_comunitario=False)
        (messages.success if ok else messages.error)(request, mensaje)
        if ok:
            return redirect('reportes_panel')

    user_id = _supabase_id(request)
    try:
        mis_reportes = supabase_client.select(
            'reporte', '*',
            {'id_usuario': f'eq.{user_id}', 'order': 'fecha_reporte.desc', 'limit': '100'},
        )
    except supabase_client.SupabaseError:
        mis_reportes = []
        messages.error(request, 'No se pudo cargar tu historial de reportes.')

    for reporte in mis_reportes:
        reporte['tipo_label'] = _tipo_label(reporte.get('tipo_problema'))
        reporte['estado_label'] = ESTADO_LABEL.get(reporte.get('estado'), reporte.get('estado'))

    adjuntos = _adjuntos_por_reporte([r.get('id_reporte') for r in mis_reportes])
    for reporte in mis_reportes:
        reporte['n_adjuntos'] = len(adjuntos.get(reporte.get('id_reporte'), []))

    return render(request, 'App/reportes.html', {
        'tipos_problema': _tipo_meta(),
        'mis_reportes': mis_reportes,
        'max_adjuntos': MAX_ADJUNTOS,
    })


def _cargar_reporte_o_404(request, reporte_id, solo_propietario=True):
    params = {'id_reporte': f'eq.{reporte_id}', 'limit': '1'}
    if solo_propietario:
        params['id_usuario'] = f'eq.{_supabase_id(request)}'
    rows = supabase_client.select('reporte', '*', params)
    return rows[0] if rows else None


def _hay_sin_leer(mensajes, lector_id):
    return any(m.get('id_usuario') != lector_id and not m.get('leido') for m in mensajes)


def _marcar_leidos(reporte_id, lector_id):
    """Marca como leídos los mensajes del reporte que NO envió el lector (una sola actualización)."""
    try:
        supabase_client.update(
            'reporte_mensaje', {'leido': True},
            {
                'id_reporte': f'eq.{reporte_id}', 'leido': 'eq.false',
                'or': f'(id_usuario.neq.{lector_id},id_usuario.is.null)',
            },
        )
    except supabase_client.SupabaseError:
        logger.warning('No se pudieron marcar como leídos los mensajes del reporte %s', reporte_id)


@login_required(login_url='login')
@limitar('mensajes', por='usuario')
def reporte_detalle(request, reporte_id):
    """Detalle del reporte: evidencias y chat usuario↔admin."""
    es_admin = _es_admin(request.user)
    try:
        reporte = _cargar_reporte_o_404(request, reporte_id, solo_propietario=not es_admin)
    except supabase_client.SupabaseError:
        reporte = None
    if not reporte:
        messages.error(request, 'Reporte no encontrado.')
        return redirect('admin_reportes' if es_admin else 'reportes_panel')

    if request.method == 'POST':
        mensaje = (request.POST.get('mensaje') or '').strip()
        es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'application/json' in request.headers.get('Accept', '')
        if len(mensaje) > MAX_MENSAJE:
            if es_ajax:
                return JsonResponse({'ok': False, 'error': 'mensaje_largo'}, status=400)
            messages.error(request, f'El mensaje es muy largo (máximo {MAX_MENSAJE} caracteres).')
        elif mensaje:
            try:
                row = supabase_client.insert('reporte_mensaje', {
                    'id_reporte': reporte_id,
                    'id_usuario': _supabase_id(request),
                    'mensaje': mensaje,
                })
                if es_ajax:
                    autor_nombre = request.user.get_full_name() or getattr(request.user, 'nombre', 'Usuario')
                    return JsonResponse({
                        'ok': True,
                        'mensaje': {
                            'id_mensaje': row.get('id_mensaje') if row else None,
                            'mensaje': mensaje,
                            'fecha_envio': (row or {}).get('fecha_envio'),
                            'propio': True,
                            'es_admin_emisor': es_admin,
                            'autor_nombre': autor_nombre,
                        },
                    })
            except supabase_client.SupabaseError as exc:
                if es_ajax:
                    return JsonResponse({'ok': False, 'error': str(exc)}, status=500)
                messages.error(request, 'No se pudo enviar el mensaje. Inténtalo de nuevo.')
        elif es_ajax:
            return JsonResponse({'ok': False, 'error': 'mensaje_vacio'}, status=400)
        return redirect('reporte_detalle', reporte_id=reporte_id)

    adjuntos, mensajes_rows = [], []
    try:
        adjuntos, mensajes_rows = run_parallel(
            lambda: supabase_client.select(
                'reporte_adjunto', '*',
                {'id_reporte': f'eq.{reporte_id}', 'order': 'id_adjunto.asc', 'limit': '100'},
            ),
            lambda: supabase_client.select(
                'reporte_mensaje', '*',
                {'id_reporte': f'eq.{reporte_id}', 'order': 'id_mensaje.asc', 'limit': '500'},
            ),
        )
    except supabase_client.SupabaseError:
        messages.error(request, 'No se pudo cargar la conversación.')
    _firmar(adjuntos)

    # Nombres de los participantes (autor del reporte + admins que escriben)
    participantes = {reporte.get('id_usuario'), _supabase_id(request)}
    participantes.update(m.get('id_usuario') for m in mensajes_rows)
    nombres = _usuarios_por_id(participantes, 'id_usuario,nombre,apellido,id_rol')

    lector_id = _supabase_id(request)
    mensajes_chat = []
    for mensaje in mensajes_rows:
        emisor = nombres.get(mensaje.get('id_usuario'), {})
        mensajes_chat.append({
            **mensaje,
            'propio': mensaje.get('id_usuario') == lector_id,
            'es_admin_emisor': emisor.get('id_rol') == 2,
            'autor_nombre': f"{emisor.get('nombre', '')} {emisor.get('apellido', '')}".strip() or 'Usuario',
        })
    if _hay_sin_leer(mensajes_rows, lector_id):
        _marcar_leidos(reporte_id, lector_id)

    autor = nombres.get(reporte.get('id_usuario'), {})
    reporte['tipo_label'] = _tipo_label(reporte.get('tipo_problema'))
    reporte['estado_label'] = ESTADO_LABEL.get(reporte.get('estado'), reporte.get('estado'))
    reporte['autor_nombre'] = f"{autor.get('nombre', '')} {autor.get('apellido', '')}".strip() or 'Usuario'
    if reporte.get('tipo_problema') == interrupciones.TIPO_CORTE:
        interrupciones.completar([reporte])

    return render(request, 'App/reporte_detalle.html', {
        'reporte': reporte,
        'adjuntos': adjuntos,
        'mensajes_chat': mensajes_chat,
        'es_admin': es_admin,
    })


@login_required(login_url='login')
@rate_limit('reportes_escritura', '30/h', key='user')
@require_http_methods(['POST'])
@limitar('adjuntos', por='usuario')
def reporte_adjuntar(request, reporte_id):
    """El usuario agrega más evidencias a un reporte propio."""
    if _es_admin(request.user):
        return redirect('admin_reportes')
    try:
        reporte = _cargar_reporte_o_404(request, reporte_id, solo_propietario=True)
    except supabase_client.SupabaseError:
        reporte = None
    if not reporte:
        messages.error(request, 'Reporte no encontrado.')
        return redirect('reportes_panel')

    archivos = request.FILES.getlist('adjuntos')
    if not archivos:
        messages.warning(request, 'Selecciona al menos un archivo.')
    else:
        try:
            existentes = contar_adjuntos(reporte_id)
        except supabase_client.SupabaseError:
            existentes = MAX_ADJUNTOS_POR_REPORTE  # sin poder contar, no se agregan más
        guardados, errores = _guardar_adjuntos(reporte_id, archivos, existentes)
        if guardados:
            messages.success(request, f'{guardados} evidencia(s) agregada(s).')
        for error in errores:
            messages.warning(request, error)
    return redirect('reporte_detalle', reporte_id=reporte_id)


# ── Reportes comunitarios ─────────────────────────────────────────────────────

@login_required(login_url='login')
@limitar('reportes', por='usuario')
def reportes_comunidad(request):
    """Muro comunitario: reportes de zona con evidencia fotográfica/video.

    Solo muestra los reportes publicados aquí (es_comunitario); los de "Reportar un problema" son privados.
    """
    if request.method == 'POST':
        ok, mensaje = _crear_reporte(request, es_comunitario=True)
        (messages.success if ok else messages.error)(request, mensaje)
        if ok:
            return redirect('reportes_comunidad')

    try:
        reportes = supabase_client.select(
            'reporte', '*', {'es_comunitario': 'is.true', 'order': 'fecha_reporte.desc', 'limit': '100'},
        )
    except supabase_client.SupabaseError:
        reportes = []
        messages.error(request, 'No se pudieron cargar los reportes de la comunidad.')

    # Adjuntos y autores no dependen entre sí: se piden a la vez.
    adjuntos_map, usuarios = run_parallel(
        lambda: _adjuntos_por_reporte([r.get('id_reporte') for r in reportes]),
        lambda: _usuarios_por_id((r.get('id_usuario') for r in reportes), 'id_usuario,nombre,apellido'),
    )
    autores = {
        user_id: f"{row.get('nombre', '')} {(row.get('apellido') or '')[:1]}.".strip()
        for user_id, row in usuarios.items()
    }

    feed = []
    for reporte in reportes:
        adjuntos = adjuntos_map.get(reporte.get('id_reporte'), [])
        if not adjuntos and not reporte.get('foto'):
            # El muro comunitario destaca reportes con evidencia; sin evidencia
            # igual se muestran, pero marcados.
            pass
        feed.append({
            **reporte,
            'tipo_label': _tipo_label(reporte.get('tipo_problema')),
            'estado_label': ESTADO_LABEL.get(reporte.get('estado'), reporte.get('estado')),
            'adjuntos': adjuntos,
            'tiene_evidencia': bool(adjuntos or reporte.get('foto')),
            'autor_nombre': autores.get(reporte.get('id_usuario'), 'Vecino'),
            'propio': reporte.get('id_usuario') == (request.user.supabase_id or request.user.id_usuario),
        })

    return render(request, 'App/reportes_comunidad.html', {
        'feed': feed,
        'tipos_problema': _tipo_meta(),
        'max_adjuntos': MAX_ADJUNTOS,
    })


# ── Panel de administración ──────────────────────────────────────────────────

@login_required(login_url='login')
def admin_reportes(request):
    """Panel admin: lista de problemas reportados con filtros y actualización."""
    if not _es_admin(request.user):
        return redirect('reportes_panel')

    filtro_estado = request.GET.get('estado', '')
    filtro_tipo = request.GET.get('tipo', '')
    params = {'order': 'fecha_reporte.desc', 'limit': '500'}
    if filtro_estado in ESTADOS_REPORTE:
        params['estado'] = f'eq.{filtro_estado}'
    if filtro_tipo in _tipo_meta():
        params['tipo_problema'] = f'eq.{filtro_tipo}'
    desde_txt, hasta_txt, rango_error = _filtrar_por_fechas(request, params, 'fecha_reporte')

    reportes = []
    if rango_error:
        # Fechas al revés: no se muestra la lista hasta que el rango sea válido.
        messages.error(request, rango_error)
    else:
        try:
            reportes = supabase_client.select('reporte', '*', params)
        except supabase_client.SupabaseError:
            messages.error(request, 'No se pudieron cargar los reportes.')

    reporte_ids = [r.get('id_reporte') for r in reportes]
    admin_id = _supabase_id(request)
    # Autores, adjuntos y mensajes sin leer son consultas independientes: se piden a la vez.
    autores, adjuntos_map, sin_leer = run_parallel(
        lambda: _usuarios_por_id((r.get('id_usuario') for r in reportes), 'id_usuario,nombre,apellido,correo'),
        lambda: _adjuntos_por_reporte(reporte_ids),
        lambda: _contadores_chat(reporte_ids, True, admin_id),
    )

    lista = []
    for reporte in reportes:
        autor = autores.get(reporte.get('id_usuario'), {})
        lista.append({
            **reporte,
            'tipo_label': _tipo_label(reporte.get('tipo_problema')),
            'estado_label': ESTADO_LABEL.get(reporte.get('estado'), reporte.get('estado')),
            'autor_nombre': f"{autor.get('nombre', '')} {autor.get('apellido', '')}".strip() or 'Usuario',
            'autor_correo': autor.get('correo', ''),
            'n_adjuntos': len(adjuntos_map.get(reporte.get('id_reporte'), [])),
            'sin_leer': sin_leer.get(reporte.get('id_reporte'), 0),
        })

    # PB042: zona y duración de los cortes de agua; el filtro de zona se aplica aquí.
    interrupciones.completar(lista)
    zonas_disponibles = sorted({r['zona'] for r in lista})
    filtro_zona = (request.GET.get('zona') or '').strip()[:60]
    if filtro_zona:
        lista = [r for r in lista if r['zona'] == filtro_zona]
    resumen_cortes = interrupciones.resumen(lista)

    conteos = {estado: 0 for estado in ESTADOS_REPORTE}
    for reporte in lista:
        if reporte.get('estado') in conteos:
            conteos[reporte['estado']] += 1

    return render(request, 'App/admin_reportes.html', {
        'reportes': lista,
        'conteos': conteos,
        'filtro_estado': filtro_estado,
        'filtro_tipo': filtro_tipo,
        'filtro_zona': filtro_zona,
        'zonas': zonas_disponibles,
        'resumen_cortes': resumen_cortes,
        'desde_txt': desde_txt,
        'hasta_txt': hasta_txt,
        'rango_error': rango_error,
        'tipos_problema': _tipo_meta(),
        'estados': ESTADOS_REPORTE,
        'prioridades': PRIORIDADES,
    })


@login_required(login_url='login')
@require_http_methods(['POST'])
def admin_reporte_update(request, reporte_id):
    """Actualiza estado, prioridad, asignación y respuesta del admin, y avisa al autor del reporte."""
    if not _es_admin(request.user):
        return redirect('reportes_panel')

    estado = request.POST.get('estado', '')
    prioridad = request.POST.get('prioridad', '')
    respuesta = (request.POST.get('respuesta_admin') or '').strip()

    cambios = {}
    if estado in ESTADOS_REPORTE:
        cambios['estado'] = estado
    if prioridad in PRIORIDADES:
        cambios['prioridad'] = prioridad
    if respuesta:
        cambios['respuesta_admin'] = respuesta
        cambios['id_usuario_atiende'] = _supabase_id(request)
        cambios['fecha_atencion'] = timezone.now().isoformat()

    # PB042: hora en que volvió el agua (solo para reportes de "No llega agua").
    hora_texto = request.POST.get('restablecido')
    if hora_texto is not None or cambios.get('estado') == 'resuelto':
        try:
            reporte_actual = _cargar_reporte_o_404(request, reporte_id, solo_propietario=False) or {}
        except supabase_client.SupabaseError:
            reporte_actual = {}
        if reporte_actual.get('tipo_problema') == interrupciones.TIPO_CORTE:
            hora, error = interrupciones.leer_hora(hora_texto, reporte_actual)
            if error:
                messages.error(request, error)
                return redirect('reporte_detalle', reporte_id=reporte_id)
            if hora is None and cambios.get('estado') == 'resuelto'                     and not interrupciones.restablecidos([int(reporte_id)]):
                # Se marcó resuelto sin anotar la hora: se toma la de ahora.
                hora = timezone.now()
            if hora is not None:
                interrupciones.guardar(reporte_id, hora, _supabase_id(request))
                if not cambios:
                    messages.success(request, 'Hora en que volvió el agua guardada.')

    if cambios:
        try:
            anterior = _cargar_reporte_o_404(request, reporte_id, solo_propietario=False) or {}
            supabase_client.update('reporte', cambios, {'id_reporte': f'eq.{reporte_id}'})
            messages.success(request, 'Reporte actualizado.')
            estado_cambio = 'estado' in cambios and cambios['estado'] != anterior.get('estado')
            # La respuesta (o el cambio de estado) también aparece como mensaje del chat
            if respuesta:
                supabase_client.insert('reporte_mensaje', {
                    'id_reporte': reporte_id,
                    'id_usuario': _supabase_id(request),
                    'mensaje': f'Respuesta del equipo: {respuesta}',
                })
            elif estado_cambio:
                supabase_client.insert('reporte_mensaje', {
                    'id_reporte': reporte_id,
                    'id_usuario': _supabase_id(request),
                    'mensaje': f'El equipo cambió el estado del reporte a: {ESTADO_LABEL.get(cambios["estado"], cambios["estado"])}.',
                })
            if estado_cambio or respuesta:
                _avisar_autor_del_reporte(reporte_id, anterior, cambios.get('estado'), respuesta)
        except supabase_client.SupabaseError:
            messages.error(request, 'No se pudo actualizar el reporte. Inténtalo de nuevo.')

    volver = request.POST.get('volver') or ''
    if volver.startswith(reverse('admin_reportes')):
        return redirect(volver)  # "Atender" desde la lista: se queda en la lista con sus filtros.
    return redirect('reporte_detalle', reporte_id=reporte_id)


def _avisar_autor_del_reporte(reporte_id, reporte, estado_nuevo, respuesta):
    """Alerta + notificación para el autor: le llega a la web (alertas) y a la app (api/notificaciones/)."""
    autor = reporte.get('id_usuario')
    if not autor:
        return
    tipo = _tipo_label(reporte.get('tipo_problema'))
    if estado_nuevo == 'resuelto':
        titulo = f'{REPORTE_ATENDIDO} (Reporte #{reporte_id}, {tipo})'
    elif estado_nuevo and estado_nuevo != reporte.get('estado'):
        titulo = f'Tu reporte #{reporte_id} ({tipo}) ahora está: {ESTADO_LABEL.get(estado_nuevo, estado_nuevo)}.'
    else:
        titulo = f'El equipo respondió tu reporte #{reporte_id} ({tipo}).'
    mensaje = titulo + (f'\nRespuesta del equipo: {respuesta}' if respuesta else '')
    from django.utils import timezone
    ahora = timezone.now().isoformat()
    try:
        alerta = supabase_client.insert('alerta', {
            'tipo_alerta': 'reporte_actualizado',
            'prioridad': 'media',
            'mensaje': mensaje,
            'estado_confirmacion': 'confirmada',
            'fecha_creacion': ahora,
            'datos_adicionales': {
                'origen': preferencias.REPORTE_USUARIO_ORIGIN,
                'id_usuario': autor,
                'id_reporte': reporte_id,
                'estado': estado_nuevo or reporte.get('estado'),
            },
        }) or {}
        if alerta.get('id_alerta'):
            supabase_client.insert('notificacion', {
                'id_alerta': alerta['id_alerta'],
                'id_usario_destino': autor,
                'canal_envio': 'dashboard',
                'estado_visualizacion': 'no_leida',
                'fecha_envio': ahora,
            })
    except supabase_client.SupabaseError:
        # El reporte ya se actualizó; si el aviso falla, el usuario igual lo ve en el chat del reporte.
        logger.exception('No se pudo avisar al autor del reporte %s', reporte_id)


TITULO_REPORTE_NUEVO = 'Reporte de Usuario'


def avisar_admins_reporte_nuevo(reporte_id, tipo_problema, descripcion, autor_id=None):
    """PB029: cuando entra un reporte nuevo, cada administrador recibe el aviso "Reporte de Usuario".

    Le llega a la web (aviso emergente en el panel) y a la app (api/notificaciones/ toma el título de aquí).
    Si el aviso falla, el reporte igual quedó guardado: solo se anota el problema.
    """
    if not reporte_id:
        return
    texto = (descripcion or '').strip().replace('\n', ' ')
    if len(texto) > 120:
        texto = texto[:117].rstrip() + '…'
    mensaje = f'Nuevo reporte #{reporte_id}: {_tipo_label(tipo_problema)}.' + (f'\n{texto}' if texto else '')
    ahora = timezone.now().isoformat()
    try:
        alerta = supabase_client.insert('alerta', {
            'tipo_alerta': 'reporte_usuario',
            'prioridad': 'media',
            'mensaje': mensaje,
            'estado_confirmacion': 'no_confirmada',
            'fecha_creacion': ahora,
            'datos_adicionales': {
                'origen': 'reporte_nuevo',
                'titulo': TITULO_REPORTE_NUEVO,
                'id_reporte': reporte_id,
                'tipo_problema': tipo_problema,
            },
        }) or {}
        if not alerta.get('id_alerta'):
            return
        admins = supabase_client.select('usuario', 'id_usuario', {'estado_usuario': 'eq.true', 'id_rol': 'eq.2'})
        for fila in admins:
            if fila.get('id_usuario') == autor_id:
                continue  # Si un admin hace el reporte, no se avisa a sí mismo.
            supabase_client.insert('notificacion', {
                'id_alerta': alerta['id_alerta'],
                'id_usario_destino': fila['id_usuario'],
                'canal_envio': 'dashboard',
                'estado_visualizacion': 'no_leida',
                'fecha_envio': ahora,
            }, return_representation=False)
    except supabase_client.SupabaseError:
        logger.exception('No se pudo avisar a los administradores del reporte %s', reporte_id)


def _fecha_csv(valor):
    """Fecha para el CSV en hora de El Salvador y fácil de leer (por ejemplo 26/10/2026 01:39).

    Supabase guarda las fechas en hora UTC; sin esto el CSV salía con 6 horas de diferencia
    frente a lo que se ve en la pantalla. Si la fecha no se entiende, se deja tal como vino.
    """
    if not valor:
        return ''
    fecha = valor
    if isinstance(valor, str):
        try:
            fecha = datetime.fromisoformat(valor.strip().replace('Z', '+00:00'))
        except ValueError:
            return valor
    if not isinstance(fecha, datetime):
        return str(valor)
    if timezone.is_naive(fecha):
        fecha = fecha.replace(tzinfo=dt_timezone.utc)
    return timezone.localtime(fecha).strftime('%d/%m/%Y %H:%M')


@login_required(login_url='login')
@limitar('exportar', por='usuario', metodos=('GET',))
def admin_reportes_export(request):
    """Exporta los reportes (con filtros aplicados) como CSV."""
    if not _es_admin(request.user):
        return redirect('reportes_panel')

    params = {'order': 'fecha_reporte.desc', 'limit': '5000'}
    if request.GET.get('estado') in ESTADOS_REPORTE:
        params['estado'] = f"eq.{request.GET['estado']}"
    if request.GET.get('tipo') in _tipo_meta():
        params['tipo_problema'] = f"eq.{request.GET['tipo']}"
    _, _, rango_error = _filtrar_por_fechas(request, params, 'fecha_reporte')
    if rango_error:
        messages.error(request, rango_error)
        return redirect(f"{reverse('admin_reportes')}?{request.GET.urlencode()}")

    try:
        reportes = supabase_client.select('reporte', '*', params)
    except supabase_client.SupabaseError:
        reportes = []

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="reportes_smartdrop.csv"'
    response.write('﻿')  # BOM para Excel
    writer = csv.writer(response)
    writer.writerow([
        'ID', 'Fecha', 'Tipo', 'Descripción', 'Ubicación',
        'Estado', 'Prioridad', 'ID usuario', 'Respuesta admin', 'Fecha atención',
        'Zona', 'Agua restablecida', 'Duración del corte (min)',
    ])
    interrupciones.completar(reportes)
    filtro_zona = (request.GET.get('zona') or '').strip()[:60]
    if filtro_zona:
        reportes = [r for r in reportes if r['zona'] == filtro_zona]
    for reporte in reportes:
        minutos = ''
        if reporte.get('duracion_seg') is not None:
            minutos = round(reporte['duracion_seg'] / 60)
            if reporte.get('duracion_aprox'):
                minutos = f'{minutos} (aprox.)'

        writer.writerow(fila_csv([
            reporte.get('id_reporte'),
            _fecha_csv(reporte.get('fecha_reporte')),
            _tipo_label(reporte.get('tipo_problema')),
            (reporte.get('descripcion') or '').replace('\n', ' '),
            reporte.get('ubicacion') or '',
            ESTADO_LABEL.get(reporte.get('estado'), reporte.get('estado')),
            reporte.get('prioridad') or '',
            reporte.get('id_usuario') or '',
            (reporte.get('respuesta_admin') or '').replace('\n', ' '),
            _fecha_csv(reporte.get('fecha_atencion')),
            reporte.get('zona') or '',
            _fecha_csv(reporte.get('restablecido')),
            minutos,
        ]))
    return response


# ── Historial de alertas ──────────────────────────────────────────────────────

_TIPOS_ALERTA = {
    'fuga': 'ti-alert-triangle',
    'calidad': 'ti-test-pipe',
    'desabasto': 'ti-droplet',
    'nivel': 'ti-building-warehouse',
    'presion': 'ti-gauge',
    'valvula': 'ti-toggle-left',
    'sensor': 'ti-devices',
}


def _alerta_icon(tipo):
    tipo = (tipo or '').lower()
    for clave, icon in _TIPOS_ALERTA.items():
        if clave in tipo:
            return icon
    return 'ti-bell'



@login_required(login_url='login')
def admin_reportes_nuevos(request):
    """PB029: avisos "Reporte de Usuario" sin leer del admin, para el aviso emergente del panel web."""
    if not _es_admin(request.user):
        return JsonResponse({'ok': False}, status=403)
    try:
        notificaciones = supabase_client.select('notificacion', 'id_alerta', {
            'id_usario_destino': f'eq.{_supabase_id(request)}', 'estado_visualizacion': 'eq.no_leida',
            'order': 'fecha_envio.desc', 'limit': '50',
        })
        ids = sorted({n['id_alerta'] for n in notificaciones if str(n.get('id_alerta') or '').isdigit()})
        alertas = supabase_client.select('alerta', 'id_alerta,mensaje,fecha_creacion,datos_adicionales', {
            'id_alerta': f"in.({','.join(map(str, ids))})", 'tipo_alerta': 'eq.reporte_usuario',
            'order': 'id_alerta.desc', 'limit': '20',
        }) if ids else []
    except supabase_client.SupabaseError:
        return JsonResponse({'ok': False, 'reportes': []}, status=502)
    reportes = []
    for alerta in alertas:
        extra = alerta.get('datos_adicionales') or {}
        lineas = [linea for linea in (alerta.get('mensaje') or '').splitlines() if linea.strip()]
        id_reporte = extra.get('id_reporte')
        reportes.append({
            'id_alerta': alerta['id_alerta'],
            'titulo': extra.get('titulo') or TITULO_REPORTE_NUEVO,
            'resumen': lineas[0] if lineas else '',
            'detalle': lineas[1] if len(lineas) > 1 else '',
            'url': reverse('reporte_detalle', args=[id_reporte]) if str(id_reporte or '').isdigit() else reverse('admin_reportes'),
        })
    return JsonResponse({'ok': True, 'reportes': reportes})

_TITULOS_ALERTA = {
    'fuga': 'Posible fuga', 'consumo_elevado': 'Consumo elevado', 'presion_baja': 'Presión baja',
    'nivel_tanque_bajo': 'Nivel de tanque bajo', 'calidad_agua': 'Calidad del agua',
    'desabasto': 'Riesgo de desabasto', 'reporte_actualizado': 'Tu reporte fue actualizado',
    'reporte_usuario': 'Reporte de Usuario',
}
_ESTADOS_ALERTA = {
    'pendiente': 'Pendiente', 'no_confirmada': 'Pendiente', 'confirmada': 'Confirmada',
    'descartada': 'Descartada', 'resuelta': 'Resuelta',
}


def _alerta_legible(alerta):
    """Título, resumen corto y detalle opcional para mostrar la alerta sin un bloque largo de texto."""
    tipo = (alerta.get('tipo_alerta') or '').lower()
    alerta['titulo'] = _TITULOS_ALERTA.get(tipo) or tipo.replace('_', ' ').capitalize() or 'Alerta'
    alerta['estado_texto'] = _ESTADOS_ALERTA.get(alerta.get('estado_confirmacion'), (alerta.get('estado_confirmacion') or '').title())
    lineas = [linea.strip() for linea in (alerta.get('mensaje') or '').splitlines() if linea.strip()]
    alerta['resumen'] = lineas[0] if lineas else ''
    alerta['detalle'] = lineas[1:]
    fecha = alerta.get('fecha_creacion') or ''
    try:
        alerta['fecha_texto'] = timezone.localtime(datetime.fromisoformat(fecha.replace('Z', '+00:00'))).strftime('%d/%m/%Y %H:%M')
    except ValueError:
        alerta['fecha_texto'] = fecha[:16].replace('T', ' ')
    return alerta


@login_required(login_url='login')
def alertas_historial(request):
    """Historial de alertas del sistema con filtros y exportación CSV."""
    es_admin = _es_admin(request.user)
    filtro_estado = request.GET.get('estado', '')
    params = {'order': 'fecha_creacion.desc', 'limit': '500'}
    if filtro_estado in _ESTADOS_ALERTA:  # lista blanca: nunca se arma un filtro con texto libre
        params['estado_confirmacion'] = f'eq.{filtro_estado}'
    desde_txt, hasta_txt, rango_error = _filtrar_por_fechas(request, params, 'fecha_creacion')

    alertas = []
    if rango_error:
        # Fechas al revés: no se muestra el historial hasta que el rango sea válido.
        messages.error(request, rango_error)
    else:
        try:
            alertas = _alertas_de(request.user, '*', params)
        except supabase_client.SupabaseError:
            messages.error(request, 'No se pudo cargar el historial de alertas.')

    alertas = _alertas_visibles(alertas, es_admin, request.user)
    for alerta in alertas:
        alerta['icon'] = _alerta_icon(alerta.get('tipo_alerta'))
        _alerta_legible(alerta)

    return render(request, 'App/alertas.html', {
        'alertas': alertas,
        'filtro_estado': filtro_estado,
        'desde_txt': desde_txt,
        'hasta_txt': hasta_txt,
        'rango_error': rango_error,
        'es_admin': es_admin,
    })


# Estados que el administrador puede poner a mano en una alerta (PB041).
ESTADOS_ALERTA_ADMIN = ('pendiente', 'confirmada', 'descartada', 'resuelta')


@login_required(login_url='login')
@require_http_methods(['POST'])
def alerta_cambiar_estado(request, alerta_id):
    """El administrador cambia el estado de una alerta (por ejemplo de Pendiente a Resuelta).

    Solo guarda el estado en la tabla alerta; no toca sensores, válvulas ni lecturas.
    """
    # Se regresa a la misma lista con los mismos filtros (solo estado y fechas, nada más).
    filtros = QueryDict(request.POST.get('volver') or '')
    regreso = urlencode({k: filtros[k][:20] for k in ('estado', 'desde', 'hasta') if filtros.get(k)})
    destino = f"{reverse('alertas_historial')}?{regreso}" if regreso else reverse('alertas_historial')
    if not _es_admin(request.user):
        return redirect('alertas_historial')

    estado = request.POST.get('estado', '')
    if estado not in ESTADOS_ALERTA_ADMIN:  # lista blanca
        messages.error(request, 'Elige un estado válido para la alerta.')
        return redirect(destino)
    try:
        actualizada = supabase_client.update(
            'alerta', {'estado_confirmacion': estado}, {'id_alerta': f'eq.{int(alerta_id)}'},
            return_representation=True,
        )
    except supabase_client.SupabaseError:
        logger.exception('No se pudo cambiar el estado de la alerta %s', alerta_id)
        messages.error(request, 'No se pudo guardar el cambio. Inténtalo de nuevo en un momento.')
        return redirect(destino)
    if not actualizada:
        messages.error(request, 'Esa alerta ya no existe.')
    else:
        messages.success(request, f'Listo: la alerta #{alerta_id} ahora está como {_ESTADOS_ALERTA[estado]}.')
    return redirect(destino)


@login_required(login_url='login')
@limitar('exportar', por='usuario', metodos=('GET',))
def alertas_export(request):
    """Exporta el historial de alertas como CSV (solo administradores)."""
    if not _es_admin(request.user):
        return redirect('alertas_historial')

    params = {'order': 'fecha_creacion.desc', 'limit': '5000'}
    if request.GET.get('estado') in _ESTADOS_ALERTA:
        params['estado_confirmacion'] = f"eq.{request.GET['estado']}"
    _, _, rango_error = _filtrar_por_fechas(request, params, 'fecha_creacion')
    if rango_error:
        messages.error(request, rango_error)
        return redirect(f"{reverse('alertas_historial')}?{request.GET.urlencode()}")
    try:
        alertas = supabase_client.select('alerta', '*', params)
    except supabase_client.SupabaseError:
        alertas = []

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="alertas_smartdrop.csv"'
    response.write('﻿')
    writer = csv.writer(response)
    writer.writerow(['ID', 'Fecha', 'Tipo', 'Prioridad', 'Mensaje', 'Estado'])
    for alerta in alertas:
        writer.writerow(fila_csv([
            alerta.get('id_alerta'),
            _fecha_csv(alerta.get('fecha_creacion')),
            alerta.get('tipo_alerta'),
            alerta.get('prioridad'),
            (alerta.get('mensaje') or '').replace('\n', ' '),
            alerta.get('estado_confirmacion'),
        ]))
    return response


# ── Dashboard: interrupciones y predicciones ──────────────────────────────────

def interrupciones_y_predicciones(user, prefs=None):
    """Datos para el bloque del dashboard: reportes abiertos de suministro,
    alertas recientes y predicciones de desabasto. Nunca lanza excepción."""
    resultado = {'reportes_abiertos': [], 'alertas': [], 'predicciones': []}
    user_id = owner_id(user)
    es_admin = is_admin(user)

    try:
        if es_admin:
            params_reportes = {'estado': 'neq.resuelto', 'order': 'fecha_reporte.desc', 'limit': '5'}
        else:
            params_reportes = {
                'id_usuario': f'eq.{user_id}', 'estado': 'neq.resuelto',
                'order': 'fecha_reporte.desc', 'limit': '5',
            }
        reportes, alertas, predicciones = [], [], []
        try:
            reportes, alertas, predicciones = run_parallel(
                lambda: supabase_client.select('reporte', '*', params_reportes),
                lambda: _alertas_de(
                    user, 'id_alerta,tipo_alerta,prioridad,mensaje,estado_confirmacion,fecha_creacion,datos_adicionales',
                    {'order': 'fecha_creacion.desc', 'limit': '40'},
                ),
                lambda: supabase_client.select(
                    'prediccion_desabasto',
                    'id_prediccion,id_tanque,fecha_prediccion,nivel_riesgo,horas_autonomia_estimadas,porcentaje_llenado,estado',
                    {'order': 'fecha_prediccion.desc', 'limit': '3'},
                ),
            )
        except supabase_client.SupabaseError:
            pass

        for reporte in reportes:
            reporte['tipo_label'] = _tipo_label(reporte.get('tipo_problema'))
            reporte['estado_label'] = ESTADO_LABEL.get(reporte.get('estado'), reporte.get('estado'))
        alertas = _alertas_visibles(alertas, es_admin, user, prefs)[:5]
        for alerta in alertas:
            alerta['icon'] = _alerta_icon(alerta.get('tipo_alerta'))

        resultado['reportes_abiertos'] = reportes
        resultado['alertas'] = alertas
        resultado['predicciones'] = predicciones
    except Exception:
        logger.exception('No se pudo cargar el bloque de interrupciones/predicciones')
    return resultado


@login_required(login_url='login')
@require_http_methods(['GET'])
def reporte_mensajes_json(request, reporte_id):
    """Polling ligero del chat: mensajes del reporte en JSON."""
    es_admin = _es_admin(request.user)
    try:
        reporte = _cargar_reporte_o_404(request, reporte_id, solo_propietario=not es_admin)
        if not reporte:
            return JsonResponse({'ok': False, 'error': 'no_encontrado'}, status=404)
        after = request.GET.get('after', '0')
        params = {'id_reporte': f'eq.{reporte_id}', 'order': 'id_mensaje.asc', 'limit': '200'}
        if after.isascii() and after.isdigit() and int(after) > 0:
            params['id_mensaje'] = f'gt.{after}'
        filas = supabase_client.select('reporte_mensaje', '*', params)
    except supabase_client.SupabaseError:
        return JsonResponse({'ok': False, 'error': 'db_error'}, status=502)

    lector_id = _supabase_id(request)
    nombres = _usuarios_por_id((m.get('id_usuario') for m in filas), 'id_usuario,nombre,apellido,id_rol')

    mensajes_chat = []
    for m in filas:
        emisor = nombres.get(m.get('id_usuario'), {})
        mensajes_chat.append({
            'id_mensaje': m.get('id_mensaje'),
            'mensaje': m.get('mensaje'),
            'fecha_envio': m.get('fecha_envio'),
            'propio': m.get('id_usuario') == lector_id,
            'es_admin_emisor': emisor.get('id_rol') == 2,
            'autor_nombre': f"{emisor.get('nombre', '')} {emisor.get('apellido', '')}".strip() or 'Usuario',
        })
    if _hay_sin_leer(filas, lector_id):
        _marcar_leidos(reporte_id, lector_id)
    return JsonResponse({'ok': True, 'mensajes': mensajes_chat})
