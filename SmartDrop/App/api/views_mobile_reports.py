"""API móvil del sistema de reportes: crear reportes con evidencia
fotográfica/video (multipart), listar reportes propios y de la comunidad,
ver el detalle con adjuntos y chatear con los administradores.

Un reporte es privado salvo que la app lo publique en el muro (campo `comunitario`).
"""
import logging

from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import supabase_client
from ..queries import is_admin as _es_admin, owner_id as _user_id, run_parallel
from ..views_reportes import (
    CAMPOS_OBLIGATORIOS,
    ESTADO_LABEL,
    MAX_ADJUNTOS,
    MAX_ADJUNTOS_POR_REPORTE,
    MAX_MENSAJE,
    REPORTE_RECIBIDO,
    contar_adjuntos,
    _adjuntos_por_reporte as _adjuntos_map,
    _guardar_adjuntos,
    _hay_sin_leer,
    _marcar_leidos,
    _tipo_meta,
    _usuarios_por_id,
    avisar_admins_reporte_nuevo,
    _avisar_autor_del_reporte,
)
from .permissions import IsAuthenticatedUser
from ..seguridad import LimiteAPI
from .throttling import ReportesEscrituraThrottle, ReportesMensajesThrottle, UserApiThrottle

logger = logging.getLogger(__name__)


def _serialize_reporte(row, adjuntos_map=None, autores=None):
    adjuntos = (adjuntos_map or {}).get(row.get('id_reporte'), [])
    return {
        'id_reporte': row.get('id_reporte'),
        'tipo_problema': row.get('tipo_problema'),
        'tipo_label': _tipo_meta().get(row.get('tipo_problema'), {}).get('label', row.get('tipo_problema')),
        'descripcion': row.get('descripcion'),
        'ubicacion': row.get('ubicacion'),
        'estado': row.get('estado'),
        'estado_label': ESTADO_LABEL.get(row.get('estado'), row.get('estado')),
        'prioridad': row.get('prioridad'),
        'fecha_reporte': row.get('fecha_reporte'),
        'respuesta_admin': row.get('respuesta_admin'),
        'autor_nombre': (autores or {}).get(row.get('id_usuario'), ''),
        'adjuntos': [
            {'id_adjunto': a.get('id_adjunto'), 'url': a.get('url'), 'tipo': a.get('tipo'), 'nombre': a.get('nombre')}
            for a in adjuntos
        ],
        'n_adjuntos': len(adjuntos),
    }


def _nombres_usuarios(ids, abreviar=False):
    """{id: {'nombre', 'es_admin'}}. Con `abreviar` (muro comunitario) solo nombre e inicial del apellido."""
    def nombre(row):
        apellido = row.get('apellido') or ''
        if abreviar:
            apellido = f'{apellido[:1]}.' if apellido else ''
        return f"{row.get('nombre', '')} {apellido}".strip()

    return {
        user_id: {'nombre': nombre(row), 'es_admin': row.get('id_rol') == 2}
        for user_id, row in _usuarios_por_id(ids, 'id_usuario,nombre,apellido,id_rol').items()
    }


def _feed(rows, abreviar=False):
    """Reportes serializados con sus adjuntos y autores (ambas consultas a la vez)."""
    adjuntos, autores = run_parallel(
        lambda: _adjuntos_map([r.get('id_reporte') for r in rows]),
        lambda: _nombres_usuarios({r.get('id_usuario') for r in rows}, abreviar),
    )
    nombres = {uid: info['nombre'] for uid, info in autores.items()}
    return [_serialize_reporte(r, adjuntos, nombres) for r in rows]


def _es_verdadero(valor):
    return str(valor).strip().lower() in ('1', 'true', 'si', 'sí', 'on')


class MobileReportesView(APIView):
    """GET: mis reportes (o todos los reportes si es admin). POST: crear reporte (multipart con adjuntos)."""
    permission_classes = [IsAuthenticatedUser]
    # Declarar throttle_classes reemplaza los de settings: LimiteAPI se repite para que siga contando limite_alcance.
    throttle_classes = [LimiteAPI, UserApiThrottle, ReportesEscrituraThrottle]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    limite_alcance = 'reportes'
    limite_por = 'usuario'

    def get(self, request):
        try:
            params = {'order': 'fecha_reporte.desc', 'limit': '100'}
            if not _es_admin(request.user):
                params['id_usuario'] = f'eq.{_user_id(request.user)}'
            rows = supabase_client.select('reporte', '*', params)
        except supabase_client.SupabaseError as exc:
            return Response({'ok': False, 'error': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
        return Response({'ok': True, 'reportes': _feed(rows)})

    def post(self, request):
        data = request.data
        tipo = (data.get('tipo_problema') or '').strip()
        descripcion = (data.get('descripcion') or '').strip()
        ubicacion = (data.get('ubicacion') or '').strip()
        zona = (data.get('zona') or '').strip()

        if not tipo or not descripcion:
            return Response({'ok': False, 'error': CAMPOS_OBLIGATORIOS}, status=status.HTTP_400_BAD_REQUEST)
        if tipo not in _tipo_meta():
            return Response({'ok': False, 'error': 'tipo_problema no válido'}, status=status.HTTP_400_BAD_REQUEST)
        if len(descripcion) < 10:
            return Response(
                {'ok': False, 'error': 'La descripción debe tener al menos 10 caracteres'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        payload = {
            'id_usuario': _user_id(request.user),
            'tipo_problema': tipo,
            'descripcion': descripcion,
            'ubicacion': f'[zona: {zona}] {ubicacion}'.strip() if zona else (ubicacion or None),
            'estado': 'pendiente',
            'prioridad': 'media',
        }
        if _es_verdadero(data.get('comunitario', '')):
            payload['es_comunitario'] = True
        try:
            row = supabase_client.insert('reporte', payload)
        except supabase_client.SupabaseError as exc:
            return Response({'ok': False, 'error': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)

        reporte_id = (row or {}).get('id_reporte')
        avisar_admins_reporte_nuevo(reporte_id, payload.get('tipo_problema'), payload.get('descripcion'), payload.get('id_usuario'))
        adjuntos = request.FILES.getlist('adjuntos')[:MAX_ADJUNTOS]
        guardados, errores = _guardar_adjuntos(reporte_id, adjuntos) if adjuntos else (0, [])
        if guardados:
            supabase_client.update(
                'reporte', {'foto': f'{guardados} adjunto(s)'}, {'id_reporte': f'eq.{reporte_id}'}
            )

        return Response({
            'ok': True,
            'mensaje': REPORTE_RECIBIDO,
            'reporte': _serialize_reporte(row or payload, _adjuntos_map([reporte_id])),
            'adjuntos_guardados': guardados,
            'adjuntos_errores': errores,
        }, status=status.HTTP_201_CREATED)


class MobileReporteDetalleView(APIView):
    """GET: detalle con adjuntos y mensajes. POST: enviar mensaje de chat."""
    permission_classes = [IsAuthenticatedUser]
    throttle_classes = [LimiteAPI, UserApiThrottle, ReportesMensajesThrottle]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    limite_alcance = 'mensajes'
    limite_por = 'usuario'

    def _get_reporte(self, request, reporte_id):
        params = {'id_reporte': f'eq.{reporte_id}', 'limit': '1'}
        if not _es_admin(request.user):
            params['id_usuario'] = f'eq.{_user_id(request.user)}'
        rows = supabase_client.select('reporte', '*', params)
        return rows[0] if rows else None

    def get(self, request, reporte_id):
        try:
            reporte = self._get_reporte(request, reporte_id)
            if not reporte:
                return Response({'ok': False, 'error': 'no_encontrado'}, status=status.HTTP_404_NOT_FOUND)
            mensajes, adjuntos = run_parallel(
                lambda: supabase_client.select(
                    'reporte_mensaje', '*',
                    {'id_reporte': f'eq.{reporte_id}', 'order': 'id_mensaje.asc', 'limit': '500'},
                ),
                lambda: _adjuntos_map([reporte_id]),
            )
        except supabase_client.SupabaseError as exc:
            return Response({'ok': False, 'error': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)

        autores = _nombres_usuarios({reporte.get('id_usuario')} | {m.get('id_usuario') for m in mensajes})
        lector = _user_id(request.user)
        chat = [
            {
                'id_mensaje': m.get('id_mensaje'),
                'mensaje': m.get('mensaje'),
                'fecha_envio': m.get('fecha_envio'),
                'propio': m.get('id_usuario') == lector,
                'es_admin_emisor': (autores.get(m.get('id_usuario')) or {}).get('es_admin', False),
                'autor_nombre': (autores.get(m.get('id_usuario')) or {}).get('nombre', 'Usuario'),
            }
            for m in mensajes
        ]
        if _hay_sin_leer(mensajes, lector):
            _marcar_leidos(reporte_id, lector)
        return Response({
            'ok': True,
            'reporte': _serialize_reporte(
                reporte, adjuntos,
                {uid: info['nombre'] for uid, info in autores.items()},
            ),
            'mensajes': chat,
        })

    def post(self, request, reporte_id):
        mensaje = (request.data.get('mensaje') or '').strip()
        if not mensaje:
            return Response({'ok': False, 'error': 'mensaje vacío'}, status=status.HTTP_400_BAD_REQUEST)
        if len(mensaje) > MAX_MENSAJE:
            return Response(
                {'ok': False, 'error': f'El mensaje es muy largo (máximo {MAX_MENSAJE} caracteres).'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            reporte = self._get_reporte(request, reporte_id)
            if not reporte:
                return Response({'ok': False, 'error': 'no_encontrado'}, status=status.HTTP_404_NOT_FOUND)
            row = supabase_client.insert('reporte_mensaje', {
                'id_reporte': reporte_id,
                'id_usuario': _user_id(request.user),
                'mensaje': mensaje,
            })
        except supabase_client.SupabaseError as exc:
            return Response({'ok': False, 'error': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
        return Response({'ok': True, 'mensaje': row}, status=status.HTTP_201_CREATED)



class MobileReporteAtenderView(APIView):
    """PB061: POST del admin para "Atender" un reporte: pasa de Pendiente a En proceso y avisa al autor."""
    permission_classes = [IsAuthenticatedUser]
    throttle_classes = [LimiteAPI, UserApiThrottle]
    limite_alcance = 'mensajes'  # mismo límite que el chat: atender no gasta el cupo de reportes nuevos
    limite_por = 'usuario'

    def post(self, request, reporte_id):
        if not _es_admin(request.user):
            return Response({'ok': False, 'error': 'Solo un administrador puede atender reportes.'},
                            status=status.HTTP_403_FORBIDDEN)
        try:
            rows = supabase_client.select('reporte', '*', {'id_reporte': f'eq.{reporte_id}', 'limit': '1'})
            if not rows:
                return Response({'ok': False, 'error': 'no_encontrado'}, status=status.HTTP_404_NOT_FOUND)
            reporte = rows[0]
            if reporte.get('estado') != 'pendiente':
                return Response({'ok': True, 'estado': reporte.get('estado'),
                                 'mensaje': 'Este reporte ya estaba siendo atendido.'})
            supabase_client.update('reporte', {'estado': 'en_proceso'}, {'id_reporte': f'eq.{reporte_id}'})
            supabase_client.insert('reporte_mensaje', {
                'id_reporte': reporte_id,
                'id_usuario': _user_id(request.user),
                'mensaje': f'El equipo cambió el estado del reporte a: {ESTADO_LABEL["en_proceso"]}.',
            })
        except supabase_client.SupabaseError as exc:
            return Response({'ok': False, 'error': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
        _avisar_autor_del_reporte(reporte_id, reporte, 'en_proceso', '')
        return Response({'ok': True, 'estado': 'en_proceso', 'mensaje': 'Reporte en proceso.'})

class MobileReporteAdjuntarView(APIView):
    """POST multipart: agregar evidencias a un reporte propio."""
    permission_classes = [IsAuthenticatedUser]
    throttle_classes = [LimiteAPI, UserApiThrottle, ReportesEscrituraThrottle]
    parser_classes = [MultiPartParser, FormParser]
    limite_alcance = 'adjuntos'
    limite_por = 'usuario'

    def post(self, request, reporte_id):
        try:
            params = {'id_reporte': f'eq.{reporte_id}', 'id_usuario': f'eq.{_user_id(request.user)}', 'limit': '1'}
            rows = supabase_client.select('reporte', 'id_reporte', params)
            existentes = contar_adjuntos(reporte_id) if rows else 0
        except supabase_client.SupabaseError as exc:
            return Response({'ok': False, 'error': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
        if not rows:
            return Response({'ok': False, 'error': 'no_encontrado'}, status=status.HTTP_404_NOT_FOUND)

        archivos = request.FILES.getlist('adjuntos')
        if not archivos:
            return Response({'ok': False, 'error': 'sin archivos'}, status=status.HTTP_400_BAD_REQUEST)
        if existentes >= MAX_ADJUNTOS_POR_REPORTE:
            return Response(
                {'ok': False, 'error': f'Cada reporte admite hasta {MAX_ADJUNTOS_POR_REPORTE} evidencias.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        guardados, errores = _guardar_adjuntos(reporte_id, archivos, existentes)
        if not guardados:
            # Antes respondía ok aunque no se guardara nada, y la app mostraba "Evidencia agregada".
            return Response(
                {'ok': False, 'error': errores[0] if errores else 'No se pudo guardar la evidencia.',
                 'adjuntos_guardados': 0, 'adjuntos_errores': errores},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response({'ok': True, 'adjuntos_guardados': guardados, 'adjuntos_errores': errores})


class MobileReportesComunidadView(APIView):
    """GET: feed comunitario con evidencias.

    La app también usa esta pantalla como "Problemas reportados" del admin: el admin recibe todos los reportes.
    """
    permission_classes = [IsAuthenticatedUser]

    def get(self, request):
        admin = _es_admin(request.user)
        params = {'order': 'fecha_reporte.desc', 'limit': '100'}
        if not admin:
            params['es_comunitario'] = 'is.true'
        try:
            rows = supabase_client.select('reporte', '*', params)
        except supabase_client.SupabaseError as exc:
            return Response({'ok': False, 'error': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
        return Response({'ok': True, 'reportes': _feed(rows, abreviar=not admin)})


class MobileReportesCatalogoView(APIView):
    """GET: tipos de problema disponibles para armar el formulario."""
    permission_classes = [IsAuthenticatedUser]

    def get(self, request):
        return Response({
            'ok': True,
            'tipos': [
                {'key': key, 'label': meta['label'], 'descripcion': meta['desc']}
                for key, meta in _tipo_meta().items()
            ],
            'max_adjuntos': MAX_ADJUNTOS,
        })
