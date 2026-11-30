import calendar
import csv
import hmac
import json
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as dt_timezone
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .forms import LoginForm, UsuarioProfileForm, UsuarioRegisterForm, VincularViviendaForm
from . import consumo_admin, preferencias, supabase_client, valve_service
from .models import Usuario
from .seguridad import fila_csv, limitar
from . import views_reportes
from .mqtt_service import MqttError, publish_command
from .proteccion_agua import ValvulaBloqueada, bloqueos_activos
from .queries import (
    NO_DATA,
    LinkViviendaError,
    consumption_date,
    consumption_on,
    is_admin,
    link_vivienda,
    owned_consumption,
    owned_data,
    owner_id,
    recent_values,
    RECENT_READINGS_WINDOW,
    run_parallel,
    safe_float,
    sensor_series as _sensor_series,
    SENSOR_BUCKETS as _SENSOR_BUCKETS,
    sensors,
    tank_summary as _tank_summary,
    user_viviendas,
    users_by_id,
    with_flow_consumption,
)
from .ratelimit import MENSAJE_LIMITE, client_ip, correo_de_la_peticion, rate_limit
from .search_sections import matching_sections

logger = logging.getLogger(__name__)


def _broadcast_sensor_reading(reading):
    try:
        channel_layer = get_channel_layer()
        if channel_layer is None:
            return

        sensor_id = reading.get('id_sensor')
        if sensor_id is None:
            return

        vivienda_id = reading.get('id_vivienda')
        payload = {
            'event': 'sensor_reading',
            'id_lectura': reading.get('id_lectura'),
            'id_sensor': sensor_id,
            'id_vivienda': vivienda_id,
            'fecha_registro': reading.get('fecha_registro'),
            'valor': reading.get('valor'),
        }
        async_to_sync(channel_layer.group_send)(
            f'sensor-reading-{sensor_id}',
            {'type': 'sensor.reading', 'payload': payload},
        )
        # Los sensores se comparten entre viviendas: el residente escucha el grupo de SU vivienda.
        if vivienda_id is not None:
            async_to_sync(channel_layer.group_send)(
                f'sensor-vivienda-{vivienda_id}',
                {'type': 'sensor.reading', 'payload': payload},
            )
        async_to_sync(channel_layer.group_send)(
            'sensor-readings-admin',
            {'type': 'sensor.reading', 'payload': payload},
        )
    except Exception:
        logger.exception('No se pudo emitir la lectura en tiempo real.')


def _parse_duracion_seg(request):
    return valve_service.parse_duracion(request.POST.get('duracion_seg'))


# La lógica del temporizador vive en valve_service (compartida con la API de la app); estos nombres
# se conservan para no romper a quien los importe desde views.
_VALVE_TIMER_REGISTRY = valve_service._REGISTRY
_timer_info_for_valvula = valve_service.timer_info
_cancel_active_timer = valve_service.cancel_timer
_execute_cierre_automatico = valve_service.cierre_automatico
_start_timer_for_valvula = valve_service.start_timer


# Solo las columnas que se muestran o en las que se busca (nunca `*`: la tabla usuario guarda el hash de la clave).
_SEARCH_COLUMNS = {
    'usuario': 'nombre,apellido,correo',
    'log_valvula': 'accion,razon,fecha_hora,origen_accion',
    'alerta': 'tipo_alerta,mensaje,prioridad,estado_confirmacion',
}


def _search_rows(table, search_term):
    try:
        rows = supabase_client.select(table, _SEARCH_COLUMNS[table], {'limit': '1000'})
    except Exception:
        logger.exception('No se pudo consultar %s para la búsqueda global', table)
        return []

    return [
        row for row in rows
        if search_term in ' '.join(
            str(value) for value in row.values()
            if value is not None and not isinstance(value, (dict, list))
        ).casefold()
    ]


@login_required(login_url='login')
@rate_limit('busqueda', '30/m', key='user', methods=None)
def busqueda_global_view(request):
    query = request.GET.get('q', '').strip()
    resultados = {
        'secciones': [],
        'registros': [],
    }

    search_term = query.casefold()
    es_admin = _admin_only(request)
    resultados['secciones'] = matching_sections(search_term, es_admin, preferencias.preferencias_de(request.user).idioma)
    if es_admin and search_term:
        usuarios, logs, alertas = run_parallel(
            lambda: _search_rows('usuario', search_term),
            lambda: _search_rows('log_valvula', search_term),
            lambda: _search_rows('alerta', search_term),
        )

        resultados['registros'] = [
            {
                'tipo': 'Usuario',
                'titulo': row.get('nombre') or row.get('correo') or 'Usuario',
                'detalle': row.get('correo', ''),
                'icono': 'ti-user',
                'url': reverse('admin_panel'),
            }
            for row in usuarios
        ] + [
            {
                'tipo': 'Log de válvula',
                'titulo': row.get('accion') or row.get('razon') or 'Registro de válvula',
                'detalle': row.get('fecha_hora') or row.get('origen_accion', ''),
                'icono': 'ti-list-details',
                'url': reverse('valvulas'),
            }
            for row in logs
        ] + [
            {
                'tipo': 'Alerta',
                'titulo': row.get('tipo_alerta') or row.get('mensaje') or 'Alerta',
                'detalle': row.get('prioridad') or row.get('estado_confirmacion', ''),
                'icono': 'ti-alert-triangle',
                'url': reverse('admin_panel'),
            }
            for row in alertas
        ]

    return render(request, 'App/busqueda_resultados.html', {
        'query': query,
        'resultados': resultados,
        'total_resultados': sum(len(items) for items in resultados.values()),
        'ultima_actualizacion': 'hace unos segundos',
    })


def _hace_cuanto(fecha):
    """Cuándo llegó una lectura, en palabras: "hace 3 min", "hace 2 h" o el día y la hora.

    Antes la página decía siempre "hace unos segundos", aunque el sensor llevara días sin mandar nada.
    """
    if not fecha:
        return None
    try:
        momento = datetime.fromisoformat(str(fecha).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    if timezone.is_naive(momento):
        momento = timezone.make_aware(momento, dt_timezone.utc)
    segundos = max((timezone.now() - momento).total_seconds(), 0)
    if segundos < 60:
        return 'hace unos segundos'
    if segundos < 3600:
        return f'hace {int(segundos // 60)} min'
    if segundos < 24 * 3600:
        return f'hace {int(segundos // 3600)} h'
    local = timezone.localtime(momento)
    return f"el {local:%d/%m} a las {local:%H:%M}"


def _lectura_mas_reciente(lecturas):
    """Fecha de la lectura más nueva (la lista viene de la más reciente a la más antigua)."""
    return next((lectura.get('fecha_registro') for lectura in lecturas if lectura.get('fecha_registro')), None)


def _latest_readings_by_type(lecturas):
    latest = {}
    for lectura in lecturas:
        tipo = lectura.get('tipo_sensor', '')
        if tipo and tipo not in latest:
            latest[tipo] = lectura
    return latest


def _averaged_readings_by_type(lecturas, window=RECENT_READINGS_WINDOW):
    """Última lectura de cada tipo con `valor` reemplazado por el promedio de sus
    `window` lecturas más recientes (mismo sensor), para que un 0 aislado no domine.

    `lecturas` viene ordenada de la más reciente a la más antigua. Cada resultado
    incluye `recientes` con los valores usados (más reciente primero).
    """
    averaged = {}
    for tipo, latest in _latest_readings_by_type(lecturas).items():
        values = recent_values(lecturas, latest.get('id_sensor'), window)
        reading = dict(latest)
        if values:
            reading['valor'] = round(sum(values) / len(values), 2)
        reading['recientes'] = values
        averaged[tipo] = reading
    return averaged


def _find_reading(latest, *names):
    for tipo, lectura in latest.items():
        if any(name in tipo for name in names):
            return lectura
    return None


def _quality_status(tds_value):
    if tds_value is None:
        return 'Sin datos', 'Sin lectura', 0
    if tds_value <= 300:
        return 'Buena', 'Óptima', 5
    if tds_value <= 600:
        return 'Media', 'Aceptable', 3
    return 'Mala', 'Revisar', 1


_QUALITY_MESSAGES = {
    'Buena': 'El agua es segura para beber. Excelente calidad.',
    'Media': 'El agua es consumible pero con sales disueltas. Aceptable.',
    'Mala': 'El agua no es recomendable para beber. Requiere tratamiento.',
}


def _friendly_quality_message(tds_value):
    """Retorna un mensaje amigable sobre la calidad del agua basado en TDS."""
    state, _, stars = _quality_status(tds_value)
    return _QUALITY_MESSAGES.get(state, 'Sin datos de calidad disponibles'), stars


_PRESSURE_LABELS = {'normal': 'Estable', 'baja': 'Baja', 'alta': 'Alta', 'muy_alta': 'Muy alta', 'fuera_rango': 'Fuera de rango'}

# Rangos de presión en kPa, los mismos del ESP32 (el agua baja por gravedad, máximo ~17 kPa):
# menos de 1 sin presión, menos de 5 baja, de 5 a 20 normal y más de 20 muy alta.
# 'max' es el final de la escala del medidor; si la presión sigue subiendo, el número real se sigue mostrando.
# 'sensor_max' es lo más que puede medir el MPX5700AP: una lectura negativa o arriba de eso es un error del sensor.
PRESION_RANGOS = {'baja': 5.0, 'normal_max': 20.0, 'max': 30.0, 'sensor_max': 700.0}


def _pressure_pct(pressure_value):
    """Posición de la aguja del medidor (0 a 100) en la escala de 0 a 30 kPa."""
    if pressure_value is None:
        return 0
    return round(min(max(safe_float(pressure_value) / PRESION_RANGOS['max'] * 100, 0), 100))


def _friendly_pressure_message(pressure_value):
    """Retorna un mensaje amigable sobre la presión del agua."""
    if pressure_value is None:
        return 'Sin datos de presión', 'desconocido'
    pressure = safe_float(pressure_value)
    if pressure < 0 or pressure > PRESION_RANGOS['sensor_max']:
        return 'Lectura fuera de rango. Revisa el sensor de presión.', 'fuera_rango'
    if pressure < 1:
        return 'Sin presión. No está llegando agua.', 'baja'
    elif pressure < PRESION_RANGOS['baja']:
        return 'Presión baja. El flujo puede ser lento.', 'baja'
    elif pressure <= PRESION_RANGOS['normal_max']:
        return 'Presión normal. Sistema funcionando correctamente.', 'normal'
    else:
        # Arriba de 20 kPa: por gravedad no debería pasar, conviene revisar.
        return 'Presión muy alta. Riesgo para el sistema.', 'muy_alta'


def _friendly_tank_message(percentage, liters):
    """Retorna un mensaje amigable sobre el nivel del tanque."""
    if percentage is None or percentage < 0:
        return 'Sin datos del nivel', 'desconocido'
    pct = safe_float(percentage)
    if pct < 5:
        return f'Tanque casi vacío. {liters}L disponibles.', 'critico'
    elif pct < 25:
        return f'Tanque bajo. {liters}L disponibles.', 'bajo'
    elif pct < 75:
        return f'Tanque en nivel normal. {liters}L disponibles.', 'normal'
    elif pct < 95:
        return f'Tanque lleno. {liters}L disponibles.', 'lleno'
    else:
        return f'Tanque a máxima capacidad. {liters}L disponibles.', 'maximo'


def _status_badge_class(status):
    if status == 'normal':
        return 'badge-normal'
    if status in {'baja', 'alta', 'bajo', 'lleno', 'maximo'}:
        return 'badge-high'
    return 'badge-closed'


def _ago(count, unit):
    return f'hace {count} {unit}' + ('s' if count != 1 else '')


def _public_valve_status():
    rows = supabase_client.select(
        'valvula',
        'id_valvula,nombre,estado_actual,ultima_apertura',
        {'order': 'id_valvula.asc', 'limit': '1'},
    )
    valve = rows[0] if rows else {}
    state = str(valve.get('estado_actual') or '').lower()
    is_open = state in {'abierta', 'abierto', 'open'}
    updated_at = valve.get('ultima_apertura') if is_open else None
    updated_label = 'Sin actualización registrada'
    updated_time = _parse_valve_timestamp(updated_at)
    if updated_time:
        elapsed = max(0, int((timezone.now() - updated_time).total_seconds()))
        if elapsed < 60:
            updated_label = _ago(elapsed, 'segundo')
        elif elapsed < 3600:
            updated_label = _ago(elapsed // 60, 'minuto')
        else:
            updated_label = _ago(elapsed // 3600, 'hora')
    elif updated_at:
        updated_label = str(updated_at)
    return {
        'disponible': bool(valve),
        'id_valvula': valve.get('id_valvula'),
        'nombre': valve.get('nombre') or 'Válvula principal',
        'estado': 'ABIERTA' if is_open else 'CERRADA',
        'clase': 'open' if is_open else 'closed',
        'ultima_actualizacion': updated_label,
    }


def _valve_status_or_unavailable():
    try:
        return _public_valve_status()
    except Exception:
        return {
            'disponible': False,
            'estado': 'SIN DATOS',
            'clase': 'unknown',
            'ultima_actualizacion': 'No disponible',
        }


def _json_requested(request):
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Accept') == 'application/json'


def _owned_data_or_empty(user, consumption=False):
    try:
        return owned_data(user, consumption)
    except Exception:
        return NO_DATA


def _reporte_semanal_seguro(user, prefs=None):
    try:
        return preferencias.reporte_semanal(user, prefs)
    except Exception:
        logger.warning('No se pudo preparar el reporte semanal', exc_info=True)
        return None


def _alertas_activas_o_vacio(user):
    """Fugas detectadas en el sector del residente que siguen pendientes (PB027)."""
    from ml_engine.leaks.sector import alertas_activas
    try:
        return alertas_activas(owner_id(user))
    except Exception:
        logger.warning('No se pudieron cargar las alertas activas del usuario %s', user.pk, exc_info=True)
        return []


@login_required(login_url='login')
def dashboard(request):
    if _admin_only(request):
        return redirect('admin_panel')

    # El reporte semanal (si está activado y toca) se registra antes de leer las alertas para que aparezca.
    prefs = preferencias.preferencias_de(request.user)
    _reporte_semanal_seguro(request.user, prefs)
    # Válvula, bloque de comunidad y datos de la vivienda son independientes: se piden a la vez.
    valve_status, comunidad, data, alertas_activas = run_parallel(
        _valve_status_or_unavailable,
        lambda: views_reportes.interrupciones_y_predicciones(request.user, prefs),
        lambda: _owned_data_or_empty(request.user, consumption=True),
        lambda: _alertas_activas_o_vacio(request.user),
    )
    viviendas, lecturas, consumption_rows = data.viviendas, data.lecturas, data.consumo
    latest = _averaged_readings_by_type(lecturas)
    pressure = _find_reading(latest, 'presion', 'pressure')
    quality = _find_reading(latest, 'tds', 'calidad', 'ph')
    level = _find_reading(latest, 'nivel', 'level')
    ph = _find_reading(latest, 'ph')
    tds_value = safe_float(quality.get('valor')) if quality else None
    quality_state, quality_badge, _ = _quality_status(tds_value)
    tank_liters, level_percentage, _ = _tank_summary(level, data.sensores, data.tanques)
    today = timezone.localdate()
    consumption = consumption_on(with_flow_consumption(viviendas, consumption_rows, today), today)

    # Obtener mensajes amigables
    pressure_value = safe_float(pressure.get('valor')) if pressure else None
    pressure_msg, pressure_status = _friendly_pressure_message(pressure_value)
    
    quality_msg, quality_icon = _friendly_quality_message(tds_value)
    
    tank_msg, tank_status = _friendly_tank_message(level_percentage, tank_liters)
    pressure_label = _PRESSURE_LABELS.get(pressure_status, 'Sin lectura')
    
    context = {
        'presion': {
            'estado': pressure_label,
            'badge': pressure_label,
            'badge_class': _status_badge_class(pressure_status),
            'valor_exacto': f"{pressure_value} kPa" if pressure_value is not None else 'Sin lectura',
            'mensaje_amigable': pressure_msg,
            'estado_amigable': pressure_status,
            # Posición de la aguja del medidor (escala de 0 a 30 kPa, igual que la página de presión).
            'pct': _pressure_pct(pressure_value),
        },
        'presion_rangos': PRESION_RANGOS,
        'calidad': {
            'estado': quality_state,
            'badge': quality_badge,
            'tds': tds_value or 0,
            'mensaje_amigable': quality_msg,
        },
        'tanque': {
            'porcentaje': level_percentage,
            'litros': tank_liters,
            'mensaje_amigable': tank_msg,
            'estado_amigable': tank_status,
            'badge_class': _status_badge_class(tank_status),
        },
        'consumo':  {'hoy': consumption},
        'alertas_activas': alertas_activas,
        'valvula': valve_status,
        'stats': {
            'uptime':        'Disponible' if lecturas else 'Sin datos',
            'presion_exacta':f"{pressure_value} kPa" if pressure_value is not None else 'Sin lectura',
            # Sin sensor de pH no se inventa un 0: se dice que no hay lectura.
            'ph':            f"{safe_float(ph.get('valor'))} pH" if ph else 'Sin sensor',
        },
        'viviendas': viviendas,
        'realtime_readings': list(latest.values()),
        'recent_window': RECENT_READINGS_WINDOW,
        'comunidad': comunidad,
        'ultima_actualizacion': _hace_cuanto(_lectura_mas_reciente(lecturas)),
    }
    return render(request, 'App/dashboard.html', context)


@login_required(login_url='login')
def estado_sistema(request):
    if _admin_only(request):
        return redirect('admin_panel')
    return render(request, 'App/estado_sistema.html', {
        'valvula': _valve_status_or_unavailable(),
        'ultima_actualizacion': 'hace unos segundos',
    })


@login_required(login_url='login')
@require_http_methods(['GET'])
def api_estado_valvula(request):
    """Devuelve el estado de la válvula para usuarios en modo consulta."""
    if _admin_only(request):
        return JsonResponse({'ok': False, 'error': 'Los administradores usan el panel de control'}, status=403)
    try:
        return JsonResponse({'ok': True, 'valvula': _public_valve_status()})
    except Exception:
        logger.exception('No se pudo consultar el estado público de la válvula')
        return JsonResponse({'ok': False, 'error': 'No se pudo consultar el estado de la válvula'}, status=502)


def _tank_autonomy(vivienda_id):
    try:
        predicciones = supabase_client.select(
            'prediccion_desabasto',
            '*',
            {'id_vivienda': f'eq.{vivienda_id}', 'order': 'fecha.desc', 'limit': '1'},
        )
        prediccion = predicciones[0] if predicciones else {}
        horas_restantes = prediccion.get('horas_restantes')
        if horas_restantes is not None:
            dias, horas = divmod(int(float(horas_restantes)), 24)
            return (
                f'{dias} día{"s" if dias != 1 else ""} y {horas} hrs aprox.'
                if dias else f'{horas} hrs aprox.'
            )
        if prediccion.get('mensaje'):
            return str(prediccion['mensaje'])
    except Exception:
        pass
    return 'Sin estimación'


@login_required(login_url='login')
def tanque(request):
    try:
        viviendas = user_viviendas(request.user)
    except Exception:
        viviendas = []

    vivienda_id = request.session.get('vivienda_id')
    viviendas_ids = {str(vivienda.get('id_vivienda')) for vivienda in viviendas}
    if str(vivienda_id) not in viviendas_ids:
        vivienda_id = viviendas[0].get('id_vivienda') if viviendas else None

    if vivienda_id:
        data, autonomia = run_parallel(
            lambda: _owned_data_or_empty(request.user),
            lambda: _tank_autonomy(vivienda_id),
        )
    else:
        data, autonomia = _owned_data_or_empty(request.user), 'Sin estimación'

    level = _find_reading(_latest_readings_by_type(data.lecturas), 'nivel', 'level')
    litros, porcentaje, capacidad = _tank_summary(level, data.sensores, data.tanques)
    _, tank_status = _friendly_tank_message(porcentaje, litros)
    tank_note = (
        'No hay una lectura de nivel disponible para este tanque.'
        if not level else
        'El nivel del tanque es bajo; revisa el suministro y considera reducir el consumo.'
        if porcentaje < 20 else
        'El nivel del tanque es adecuado para el suministro actual.'
    )
    context = {
        'tanque': {
            'capacidad':     capacidad,
            'porcentaje':    porcentaje,
            'litros':        litros,
            'ultima_lectura': level.get('fecha_registro', 'Sin datos') if level else 'Sin datos',
            'badge_class': _status_badge_class(tank_status),
            'estado_amigable': tank_status,
            'nota': tank_note,
        },
        'autonomia': autonomia,
        'viviendas': viviendas,
        'ultima_actualizacion': 'hace unos segundos',
    }
    return render(request, 'App/tanque.html', context)


@login_required(login_url='login')
def calidad(request):
    data = _owned_data_or_empty(request.user)
    viviendas = data.viviendas
    latest = _latest_readings_by_type(data.lecturas)
    tds = _find_reading(latest, 'tds', 'calidad')
    ph = _find_reading(latest, 'ph')
    chlorine = _find_reading(latest, 'cloro', 'chlorine')
    turbidity = _find_reading(latest, 'turbidez', 'turbidity')
    conductivity = _find_reading(latest, 'conductividad', 'conductivity')
    tds_value = safe_float(tds.get('valor')) if tds else None
    quality_state, quality_badge, quality_stars = _quality_status(tds_value)
    context = {
        'calidad': {
            'titulo':         f'CALIDAD {quality_state.upper()}' if tds or ph else 'SIN DATOS DE CALIDAD',
            'estado':         quality_state,
            'badge':          quality_badge,
            'estrellas':       quality_stars,
            'estrellas_range': range(quality_stars),
            'estrellas_vacias':range(5 - quality_stars),
            'descripcion':    f'TDS: {tds_value} ppm. Buena: hasta 300, media: 301-600, mala: más de 600.' if tds else 'No hay lecturas de calidad para tu vivienda.',
            'anomalias':      f'Clasificación TDS: {quality_state}.' if tds else 'No se han recibido lecturas.',
            'ultimo_analisis':(tds or ph or {}).get('fecha_registro', 'Sin datos'),
            'tds':            tds_value or 0,
            'ph':             safe_float(ph.get('valor')) if ph else 0,
            'cloro':          safe_float(chlorine.get('valor')) if chlorine else 0,
            'turbidez':       safe_float(turbidity.get('valor')) if turbidity else 0,
            'conductividad':  safe_float(conductivity.get('valor')) if conductivity else 0,
        },
        'viviendas': viviendas,
        'ultima_actualizacion': 'hace unos segundos',
    }
    return render(request, 'App/calidad.html', context)


@login_required(login_url='login')
def presion(request):
    data, valvula = run_parallel(lambda: _owned_data_or_empty(request.user), _valve_status_or_unavailable)
    viviendas, lecturas = data.viviendas, data.lecturas
    pressure_rows = [row for row in lecturas if 'presion' in row.get('tipo_sensor', '') or 'pressure' in row.get('tipo_sensor', '')]
    latest_pressure = max(
        pressure_rows,
        key=lambda row: str(row.get('fecha_registro') or ''),
        default=None,
    )
    valor = safe_float(latest_pressure.get('valor')) if latest_pressure else 0
    # La aguja usa la misma escala de 0 a 30 kPa que Inicio (no los 700 kPa que aguanta el sensor).
    pct = _pressure_pct(valor)
    pressure_value = valor if pressure_rows else None
    pressure_message, pressure_status = _friendly_pressure_message(pressure_value)

    context = {
        'presion': {
            'estado':     _PRESSURE_LABELS.get(pressure_status, 'Sin datos'),
            'badge_class': _status_badge_class(pressure_status),
            'valvula':    valvula['estado'],
            'valvula_actualizada': valvula.get('ultima_actualizacion'),
            'valor':       valor,
            'needle_pos':  pct,
            'nota':       'Valor recibido desde el sensor de presión de tu vivienda.' if pressure_rows else 'No hay lecturas de presión para tu vivienda.',
            'mensaje':    pressure_message,
            'actualizado':(f"Última lectura {_hace_cuanto(latest_pressure.get('fecha_registro')) or ''}".strip()
                           if latest_pressure else 'Sin lectura'),
            'min_dia':    min((safe_float(row.get('valor')) for row in pressure_rows), default=0),
            'max_dia':    max((safe_float(row.get('valor')) for row in pressure_rows), default=0),
            'prom_dia':   round(sum(safe_float(row.get('valor')) for row in pressure_rows) / len(pressure_rows), 2) if pressure_rows else 0,
        },
        'presion_rangos': PRESION_RANGOS,
        'viviendas': viviendas,
        'ultima_actualizacion': 'hace unos segundos',
    }
    return render(request, 'App/presion.html', context)


def _consumption_date(raw_date):
    return consumption_date(raw_date)


def _record_alert_once(cache_key, destination_user_id, alert, ttl=3600):
    """Registra una alerta y su notificación una sola vez por `ttl`, en vez de en cada visita."""
    if cache.get(cache_key):
        return
    created = supabase_client.insert('alerta', alert) or {}
    if created.get('id_alerta'):
        supabase_client.insert('notificacion', {
            'id_alerta': created['id_alerta'],
            'id_usario_destino': destination_user_id,
            'canal_envio': 'dashboard',
            'estado_visualizacion': 'no_leida',
            'fecha_envio': timezone.now().isoformat(),
        })
    cache.set(cache_key, True, ttl)


@login_required(login_url='login')
def consumo(request):
    today = timezone.localdate()
    selected_month = today.replace(day=1)
    requested_month = request.GET.get('mes')
    if requested_month:
        try:
            selected_month = datetime.strptime(requested_month, '%Y-%m').date().replace(day=1)
        except ValueError:
            selected_month = today.replace(day=1)
    try:
        month_end = selected_month.replace(day=calendar.monthrange(selected_month.year, selected_month.month)[1])
        viviendas, rows = owned_consumption(request.user, selected_month, month_end)
    except Exception:
        # No mostrar datos de otra vivienda si la consulta no está disponible. Se avisa que fue
        # un problema al cargar (no que el usuario no tenga vivienda ni que se borraran sus datos).
        logger.warning('Consumo: no se pudieron cargar las lecturas del usuario', exc_info=True)
        viviendas, rows = [], []
        error_carga = True
    else:
        error_carga = False
    parsed_rows = []
    for row in rows:
        raw_date = row.get('fecha')
        raw_value = row.get('consumo_total')
        if not raw_date or raw_value is None:
            continue
        try:
            parsed_rows.append((_consumption_date(raw_date), float(raw_value)))
        except (TypeError, ValueError, OverflowError):
            continue

    month_values = {}
    day_values = []
    for row_date, value in parsed_rows:
        if row_date == today:
            day_values.append(value)
        month_key = row_date.replace(day=1)
        month_values[month_key] = month_values.get(month_key, 0) + value

    dias_espanol = ('Lunes', 'Martes', 'Miércoles', 'Jueves', 'Viernes', 'Sábado', 'Domingo')
    meses_espanol = (
        'enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
        'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre',
    )
    days_in_month = calendar.monthrange(selected_month.year, selected_month.month)[1]
    month_days = [selected_month + timedelta(days=offset) for offset in range(days_in_month)]
    daily_values = {day: 0 for day in month_days}
    for row_date, value in parsed_rows:
        if row_date in daily_values:
            daily_values[row_date] += value
    historial_dia_semanas = []
    for week_index in range(0, len(month_days), 7):
        week_days = month_days[week_index:week_index + 7]
        items = [
            {
                'key': day.isoformat(),
                'label': f'{dias_espanol[day.weekday()]} {day.day:02d}/{day.month:02d}',
                'detalle': f'{dias_espanol[day.weekday()]} {day.day:02d}/{day.month:02d}',
                'valor': round(daily_values[day], 2),
            }
            for day in week_days
        ]
        historial_dia_semanas.append({
            'label': f'Semana {len(historial_dia_semanas) + 1}',
            'items': items,
        })
    # La vista "Día" abre en la semana de hoy (no en la del 1 al 7); en otro mes, abre en su primera semana.
    semana_hoy = (today.day - 1) // 7 if selected_month == today.replace(day=1) else 0
    semana_hoy = min(semana_hoy, max(len(historial_dia_semanas) - 1, 0))
    historial_dia = historial_dia_semanas[semana_hoy]['items'] if historial_dia_semanas else []
    month_week_values = [0, 0, 0, 0]
    for row_date, value in parsed_rows:
        if row_date.year == selected_month.year and row_date.month == selected_month.month:
            week_index = min((row_date.day - 1) // 7, 3)
            month_week_values[week_index] += value
    historial_semana = [
        {
            'key': f'semana-{index + 1}',
            'label': f'Semana {index + 1}',
            'detalle': f'Semana {index + 1} de {meses_espanol[selected_month.month - 1]}',
            'valor': round(value, 2),
        }
        for index, value in enumerate(month_week_values)
    ]
    year_months = [selected_month.replace(month=month) for month in range(1, 13)]
    historial_mes = [
        {
            'key': month.strftime('%Y-%m'),
            'label': meses_espanol[month.month - 1].capitalize(),
            'detalle': f'{meses_espanol[month.month - 1].capitalize()} {month.year}',
            'valor': round(month_values.get(month, 0), 2),
        }
        for month in year_months
    ]
    # Meses que el usuario puede elegir en la vista "Mes": este mes y los 11 anteriores.
    mes_hoy = today.replace(day=1)
    meses_disponibles = []
    for atras in range(12):
        anio, mes = divmod(mes_hoy.year * 12 + mes_hoy.month - 1 - atras, 12)
        meses_disponibles.append({
            'key': f'{anio}-{mes + 1:02d}',
            'label': f'{meses_espanol[mes].capitalize()} {anio}',
        })
    labels_semana = [item['label'] for item in historial_semana]
    datos_semana = [item['valor'] for item in historial_semana]
    labels_dia = [item['label'] for item in historial_dia]
    datos_dia = [item['valor'] for item in historial_dia]
    labels_mes = [item['label'][:3] for item in historial_mes]
    datos_mes = [item['valor'] for item in historial_mes]
    valor_dia = round(sum(day_values), 2)
    valor_semana = round(sum(datos_semana), 2)
    valor_mes = round(month_values.get(selected_month, 0), 2)
    average_day = round(valor_mes / max(today.day, 1), 2)
    non_zero_values = [value for _, value in parsed_rows if value > 0]
    highest_day = round(max(non_zero_values), 2) if non_zero_values else 0
    lowest_day = round(min(non_zero_values), 2) if non_zero_values else 0
    estado_label = 'SIN DATOS DE CONSUMO' if not parsed_rows else 'CONSUMO REGISTRADO'
    previous_week_start = today - timedelta(days=13)
    previous_week_end = today - timedelta(days=7)
    previous_week_total = round(sum(
        value for row_date, value in parsed_rows
        if previous_week_start <= row_date <= previous_week_end
    ), 2)
    variation = round(((valor_semana - previous_week_total) / previous_week_total) * 100, 2) if previous_week_total else None

    context = {
        'consumo': {
            'valor_semana': valor_semana,
            'valor_dia': valor_dia,
            'valor_mes': valor_mes,
            'estado_label': estado_label,
            'variacion': variation,
            'variacion_label': 'Sin datos comparables' if variation is None else f'{variation:+.2f}% vs semana anterior',
            'mes': f'{meses_espanol[selected_month.month - 1].capitalize()} {selected_month.year}',
            'mes_key': selected_month.strftime('%Y-%m'),
            'mes_hoy_key': mes_hoy.strftime('%Y-%m'),
            'es_mes_actual': selected_month == mes_hoy,
            'meses_disponibles': meses_disponibles,
            'prom_dia': average_day,
            'dia_alto': highest_day,
            'dia_bajo': lowest_day,
            'datos_semana': datos_semana,
            'labels_semana': labels_semana,
            'datos_dia': datos_dia,
            'labels_dia': labels_dia,
            'datos_mes': datos_mes,
            'labels_mes': labels_mes,
            'historial': historial_semana,
            'historial_dia': historial_dia,
            'historial_dia_semanas': historial_dia_semanas,
            'semana_hoy': semana_hoy,
            'historial_semana': historial_semana,
            'historial_mes': historial_mes,
        },
        'viviendas': viviendas,
        'error_carga': error_carga,
        'ultima_actualizacion': 'hace unos segundos',
    }
    return render(request, 'App/consumo.html', context)


@login_required(login_url='login')
def retroalimentacion(request):
    viviendas = []
    retro = None
    try:
        current_month = timezone.localdate().replace(day=1)
        previous_month = (current_month - timedelta(days=1)).replace(day=1)
        viviendas, consumption_rows = owned_consumption(request.user, previous_month)
        parsed_rows = []
        for row in consumption_rows:
            raw_date = row.get('fecha')
            if not raw_date:
                continue
            try:
                parsed_rows.append((
                    _consumption_date(raw_date),
                    safe_float(row.get('consumo_total') or row.get('consumo_promedio')),
                ))
            except (TypeError, ValueError, OverflowError):
                continue

        current_rows = [value for row_date, value in parsed_rows if row_date.replace(day=1) == current_month]
        previous_rows = [value for row_date, value in parsed_rows if row_date.replace(day=1) == previous_month]
        if parsed_rows:
            current = round(sum(current_rows), 2) if current_rows else parsed_rows[0][1]
            comparison_base = round(sum(previous_rows), 2) if previous_rows else round(
                sum(value for row_date, value in parsed_rows if row_date < current_month)
                / max(len([row_date for row_date, _ in parsed_rows if row_date < current_month]), 1),
                2,
            )
            comparison_period = 'mes anterior' if previous_rows else 'promedio histórico'
            variation = round(((current - comparison_base) / comparison_base) * 100, 2) if comparison_base else 0
            if variation < 0:
                trend = 'baja'
                comparison_message = 'Has reducido tu consumo'
                motivational_message = '¡Buen trabajo ahorrando agua!'
                alert_message = ''
            elif variation > 0:
                trend = 'alta'
                comparison_message = 'Has aumentado tu consumo'
                motivational_message = ''
                alert_message = 'Consumo elevado de agua'
            else:
                trend = 'igual'
                comparison_message = 'Tu consumo se mantiene estable'
                motivational_message = '¡Excelente! Mantienes un consumo de agua estable. Sigue así.'
                alert_message = ''
            recommendations = [
                'Revisa fugas en grifos y tuberías.',
                'Cierra la llave mientras te cepillas los dientes.',
                'Reduce el tiempo de ducha y reutiliza agua cuando sea posible.',
            ]
            if trend == 'alta':
                recommendations.insert(0, 'Reduce el tiempo de ducha y evita dejar llaves abiertas.')
            elif trend == 'baja':
                recommendations.insert(0, 'Mantén tus hábitos actuales de ahorro de agua.')
            retro = {
                'mensaje':       comparison_message,
                'estado_agua':   alert_message or 'Consumo registrado',
                'consumo_actual': current,
                'variacion_mes': f"{variation}%",
                'tendencia':     trend,
                'fill_y':        max(10, 160 - min(current, 150)),
                'fill_h':        min(current, 150),
                'total_mes':     round(sum(current_rows), 2) if current_rows else current,
                'prom_dia':      comparison_base,
                'ahorro':        round(max(comparison_base - current, 0), 2),
                'comparacion':   comparison_message,
                'periodo_comparacion': comparison_period,
                'alerta':        alert_message,
                'motivacion':    motivational_message,
                'recomendaciones': recommendations,
            }
            if alert_message and preferencias.preferencias_de(request.user).consumo_elevado:
                try:
                    _record_alert_once(
                        f'alerta-consumo:{owner_id(request.user)}:{current_month}',
                        owner_id(request.user),
                        {
                            'tipo_alerta': 'consumo_elevado',
                            'prioridad': 'media',
                            'mensaje': alert_message,
                            'estado_confirmacion': 'pendiente',
                            'datos_adicionales': {
                                'consumo_actual': current,
                                'periodo_comparacion': comparison_period,
                                'consumo_comparacion': comparison_base,
                                'variacion_porcentual': variation,
                                'sugerencias': recommendations[:3],
                            },
                        },
                    )
                except Exception:
                    logger.exception('No se pudo registrar la alerta de consumo elevado')
    except Exception:
        retro = None

    if not retro:
        retro = {
            'mensaje':       'No hay datos de consumo para generar retroalimentación.',
            'estado_agua':   'Sin datos',
            'consumo_actual': 0,
            'variacion_mes': '0%',
            'tendencia':     'baja',
            'fill_y':        160,
            'fill_h':        0,
            'total_mes':     0,
            'prom_dia':       0,
            'ahorro':        0,
            'comparacion':   'Sin datos de consumo',
            'periodo_comparacion': 'mes anterior',
            'alerta':        '',
            'motivacion':    '',
            'recomendaciones': [
                'Registra consumos para recibir recomendaciones personalizadas.',
                'Revisa periódicamente si existen fugas de agua.',
            ],
        }

    context = {
        'retro': retro,
        'viviendas': viviendas,
        'ultima_actualizacion': 'hace unos segundos',
    }
    return render(request, 'App/retroalimentacion.html', context)


@login_required(login_url='login')
def recomendaciones(request):
    try:
        viviendas, consumption_rows = owned_consumption(request.user, timezone.localdate().replace(day=1))
    except Exception:
        viviendas, consumption_rows = [], []
    total_consumption = round(sum(safe_float(row.get('consumo_total') or row.get('consumo_promedio')) for row in consumption_rows), 2)
    consumption_note = f'Has registrado {total_consumption}L en tus lecturas recientes.' if consumption_rows else 'Aún no hay consumo registrado para tu vivienda.'
    context = {
        'recomendaciones': [
            {
                'titulo':     'Cerrar la llave mientras lavas los dientes',
                'impacto':    'Ahorro estimado: hasta 10L diarios',
                'completado':  False,
            },
            {
                'titulo':     'Reducir el tiempo de ducha a 5 minutos',
                'impacto':    f'Consumo reciente: {total_consumption}L',
                'completado':  False,
            },
            {
                'titulo':     'Evitar dejar el grifo abierto al lavar platos',
                'impacto':    'Reduce el desperdicio innecesario',
                'completado':  False,
            },
            {
                'titulo':     'Evitar lavar vehículos con manguera',
                'impacto':    'Usa un balde para ahorrar más agua',
                'completado':  False,
            },
            {
                'titulo':     'Reutilizar agua de cocción de verduras',
                'impacto':    'Ahorra hasta 5L por comida',
                'completado':  False,
            },
            {
                'titulo':     'Revisar y reparar fugas en grifos',
                'impacto':    'Una fuga puede desperdiciar 30L al día',
                'completado':  False,
            },
        ],
        'consumo_nota': consumption_note,
        'viviendas': viviendas,
        'ultima_actualizacion': 'hace unos segundos',
    }
    return render(request, 'App/recomendaciones.html', context)


def _admin_only(request):
    return is_admin(request.user)


def _supabase_user_id(user):
    """Return the user's real Supabase identifier, synchronizing it when needed."""
    if getattr(user, 'supabase_id', None):
        return user.supabase_id

    remote_user = supabase_client.get_user_by_email(user.email)
    remote_id = remote_user.get('id_usuario') if remote_user else None
    if not remote_id:
        raise MqttError(
            'No se pudo identificar tu cuenta de Supabase; el movimiento no fue enviado.'
        )

    user.supabase_id = remote_id
    user.save(update_fields=['supabase_id'])
    return remote_id


def _parse_valve_timestamp(value):
    if not value:
        return None
    try:
        timestamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if timezone.is_naive(timestamp):
            timestamp = timezone.make_aware(timestamp, timezone.get_current_timezone())
        return timestamp
    except (TypeError, ValueError):
        return None


def _valve_statistics(movements, now=None):
    now = now or timezone.now()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_movements = [
        movement for movement in movements
        if (timestamp := _parse_valve_timestamp(movement.get('fecha_hora')))
        and month_start <= timestamp <= now
    ]
    openings = [movement for movement in month_movements if movement.get('accion') == 'abrir']
    automatic = [
        movement for movement in month_movements
        if str(movement.get('tipo_activacion', '')).lower() in {'automatico', 'automático', 'auto'}
    ]
    durations = [
        float(movement.get('duracion_real') or movement.get('duracion_programada'))
        for movement in month_movements
        if movement.get('duracion_real') or movement.get('duracion_programada')
    ]
    week_start = now - timedelta(days=6)
    daily_openings = {(now - timedelta(days=offset)).date(): 0 for offset in range(7)}
    for movement in openings:
        timestamp = _parse_valve_timestamp(movement.get('fecha_hora'))
        if timestamp and timestamp >= week_start:
            daily_openings[timestamp.date()] = daily_openings.get(timestamp.date(), 0) + 1
    total = len(openings)
    automatic_count = sum(1 for movement in openings if movement in automatic)
    manual_count = total - automatic_count
    return {
        'total_aperturas_mes': total,
        'tiempo_promedio_abierta': round(sum(durations) / len(durations) / 3600, 2) if durations else 0,
        'porcentaje_manual': round(manual_count / total * 100) if total else 0,
        'porcentaje_automatico': round(automatic_count / total * 100) if total else 0,
        'labels_dias': [day.strftime('%d/%m') for day in sorted(daily_openings)],
        'aperturas_dias': [daily_openings[day] for day in sorted(daily_openings)],
    }


def _unusual_valve_activity(movements, now=None):
    now = now or timezone.now()
    cutoff = now - timedelta(hours=1)
    return [
        movement for movement in movements
        if (timestamp := _parse_valve_timestamp(movement.get('fecha_hora'))) and timestamp >= cutoff
    ]


def _fecha_local_iso(value):
    """'2026-10-22T04:32:28+00:00' -> '2026-10-21' (día en El Salvador), para filtrar por fecha local."""
    timestamp = _parse_valve_timestamp(value)
    return timezone.localtime(timestamp).date().isoformat() if timestamp else ''


def _fecha_hora_local_texto(value):
    timestamp = _parse_valve_timestamp(value)
    return timezone.localtime(timestamp).strftime('%d/%m/%Y %H:%M:%S') if timestamp else (value or '')


def _agregar_tiempos_de_apertura(valvulas_lista, movimientos, now=None):
    """Para la tarjeta: cuánto lleva abierta (si está abierta) o cuánto estuvo abierta la última vez."""
    now = now or timezone.now()
    for valvula in valvulas_lista:
        valvula['segundos_abierta'] = None
        valvula['ultimo_tiempo_abierta'] = None
        valvula['ultimo_cierre'] = None
        abierta_desde = _parse_valve_timestamp(valvula.get('ultima_apertura'))
        if valve_service.esta_abierta(valvula.get('estado_actual')) and abierta_desde:
            valvula['segundos_abierta'] = max(0, int((now - abierta_desde).total_seconds()))
            continue
        cierre = next((
            movement for movement in movimientos
            if str(movement.get('id_valvula')) == str(valvula.get('id_valvula')) and movement.get('accion') == 'cerrar'
        ), None)
        if cierre:
            valvula['ultimo_cierre'] = cierre.get('fecha_hora')
            valvula['ultimo_tiempo_abierta'] = cierre.get('duracion_real')


@login_required(login_url='login')
def valvulas(request):
    if not _admin_only(request):
        return redirect('dashboard')

    with ThreadPoolExecutor(max_workers=2) as executor:
        valves_future = executor.submit(
            supabase_client.select,
            'valvula',
            'id_valvula,nombre,ping_gpio,estado_actual,estado_operativo,topic_mqtt_comando,ultima_conexion_mqtt,ultima_apertura',
            {'order': 'id_valvula.asc', 'limit': '1000'},
        )
        movements_future = executor.submit(
            supabase_client.select,
            'log_valvula',
            'id_log_valvula,id_valvula,accion,estado_anterior,estado_nuevo,'
            'tipo_activacion,id_usuario,fecha_hora,razon,origen_accion,ip_dispositivo,'
            'duracion_programada,duracion_real',
            {'order': 'fecha_hora.desc', 'limit': '50'},
        )

    valvulas_disponibles = []
    error = None
    try:
        valvulas_disponibles = valves_future.result()
    except Exception:
        error = 'No se pudieron cargar las electroválvulas.'

    movimientos = []
    movimientos_filtrados = []
    try:
        movimientos = movements_future.result()
        usuarios = users_by_id(
            (row.get('id_usuario') for row in movimientos), 'id_usuario,nombre,apellido,correo',
        ).values()
        nombres_usuarios = {
            str(usuario['id_usuario']): (
                f"{usuario.get('nombre', '')} {usuario.get('apellido', '')}".strip()
                or usuario.get('correo', '')
            )
            for usuario in usuarios
            if usuario.get('id_usuario')
        }
        nombres_valvulas = {
            str(valvula['id_valvula']): valvula.get('nombre') or f"Válvula #{valvula['id_valvula']}"
            for valvula in valvulas_disponibles
            if valvula.get('id_valvula')
        }
        for movimiento in movimientos:
            tipo = str(movimiento.get('tipo_activacion') or '').strip().lower()
            es_automatico = tipo in {'automatico', 'automática', 'automático', 'auto'}
            es_temporizado = tipo == 'temporizado'

            if es_temporizado:
                duracion = movimiento.get('duracion_programada')
                detalle = f"Temporizado ({duracion}s)" if duracion is not None else 'Temporizado'
                movimiento['tipo_mostrar'] = detalle
                movimiento['estado_mostrar'] = (
                    movimiento.get('razon')
                    or f"{movimiento.get('estado_anterior') or '—'} → {movimiento.get('estado_nuevo') or '—'}"
                )
            else:
                movimiento['tipo_mostrar'] = 'Automático' if es_automatico else 'Manual'
                movimiento['estado_mostrar'] = (
                    f"{movimiento.get('estado_anterior') or '—'} → {movimiento.get('estado_nuevo') or '—'}"
                )

            movimiento['usuario_mostrar'] = (
                nombres_usuarios.get(str(movimiento.get('id_usuario')))
                or ('Sistema automático' if es_automatico else 'Usuario no identificado')
            )
            movimiento['valvula_mostrar'] = (
                nombres_valvulas.get(str(movimiento.get('id_valvula')))
                or f"Válvula #{movimiento.get('id_valvula', 'desconocida')}"
            )
        fecha = request.GET.get('fecha', '').strip()
        usuario = request.GET.get('usuario', '').strip().lower()
        origen = request.GET.get('origen', '').strip().lower()
        movimientos_filtrados = [
            movement for movement in movimientos
            if (not fecha or _fecha_local_iso(movement.get('fecha_hora')) == fecha)
            and (not usuario or usuario in movement.get('usuario_mostrar', '').lower())
            and (not origen or origen in str(movement.get('origen_accion', '')).lower())
        ]
    except Exception:
        movimientos = []
        movimientos_filtrados = []
        if not error:
            error = 'No se pudo cargar el historial de movimientos.'

    if request.GET.get('formato') == 'csv':
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = 'attachment; filename="historial_valvulas.csv"'
        writer = csv.writer(response)
        writer.writerow(['Fecha', 'Válvula', 'Acción', 'Tipo', 'Usuario', 'Origen', 'IP dispositivo'])
        for movement in movimientos_filtrados:
            writer.writerow(fila_csv([
                _fecha_hora_local_texto(movement.get('fecha_hora')), movement.get('valvula_mostrar', ''),
                movement.get('accion', ''), movement.get('tipo_mostrar', ''),
                movement.get('usuario_mostrar', ''), movement.get('origen_accion', ''),
                movement.get('ip_dispositivo', ''),
            ]))
        return response

    statistics = _valve_statistics(movimientos)
    movimientos_filtrados = movimientos_filtrados[:50]
    unusual_movements = _unusual_valve_activity(movimientos)
    alerta_actividad = None
    if len(unusual_movements) > 20:
        alerta_actividad = f'Actividad inusual detectada - {len(unusual_movements)} cambios en última hora'
        try:
            admin_id = _supabase_user_id(request.user)
            _record_alert_once(f'alerta-valvulas:{admin_id}', admin_id, {
                'tipo_alerta': 'actividad_valvula',
                'prioridad': 'alta',
                'mensaje': alerta_actividad,
                'estado_confirmacion': 'pendiente',
                'datos_adicionales': {'sugerencia': 'Revisar sistema - posible mal funcionamiento'},
            })
        except Exception:
            logger.exception('No se pudo generar la alerta de actividad inusual de válvulas')

    _agregar_tiempos_de_apertura(valvulas_disponibles, movimientos)
    for valvula in valvulas_disponibles:
        timer_info = _timer_info_for_valvula(valvula.get('id_valvula'))
        valvula['timer_activo'] = timer_info['timer_activo']
        valvula['timer_remaining'] = timer_info['timer_remaining']
        valvula['timer_end_at'] = timer_info['timer_end_at']
        valvula['duracion_seg'] = timer_info['duracion_seg']

    return render(request, 'App/valvulas.html', {
        'valvulas': valvulas_disponibles,
        'movimientos': movimientos_filtrados,
        'estadisticas': statistics,
        'alerta_actividad': alerta_actividad,
        'filtros': {
            'fecha': request.GET.get('fecha', ''),
            'usuario': request.GET.get('usuario', ''),
            'origen': request.GET.get('origen', ''),
        },
        'error': error,
        'bloqueos': bloqueos_activos(),
        'ultima_actualizacion': 'hace unos segundos',
    })


@login_required(login_url='login')
@require_http_methods(['POST'])
@limitar('valvula', por='usuario')
def valvula_comando(request, valvula_id):
    if not _admin_only(request):
        return redirect('dashboard')

    comando = (request.POST.get('comando') or '').strip().lower()
    if comando not in valve_service.COMANDOS:
        return redirect('valvulas')

    duracion_seg = None
    try:
        duracion_seg = _parse_duracion_seg(request)
    except ValueError as exc:
        if _json_requested(request):
            return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
        return render(request, 'App/valvulas.html', {
            'valvulas': [],
            'error': str(exc),
            'ultima_actualizacion': 'hace unos segundos',
        }, status=400)

    valvula = None
    try:
        admin_supabase_id = _supabase_user_id(request.user)
        resultado = valve_service.ejecutar_comando(
            valvula_id, comando,
            duracion_seg=duracion_seg if comando == 'abrir' else None,
            id_usuario=admin_supabase_id,
            ip=client_ip(request),
            origen='web',
            publish=publish_command,
        )
        valvula = resultado['valvula']

        if _json_requested(request):
            return JsonResponse({
                'ok': True,
                'id_valvula': resultado['id_valvula'],
                'estado_anterior': resultado['estado_anterior'],
                'estado_nuevo': resultado['estado_nuevo'],
                'accion': resultado['accion'],
                'tipo_activacion': resultado['tipo_activacion'],
                'id_usuario': admin_supabase_id,
                'ip_dispositivo': client_ip(request),
                'fecha_hora': resultado['fecha_hora'],
                'origen_accion': 'web',
                'usuario_mostrar': request.user.get_full_name(),
                'valvula_mostrar': valvula.get('nombre') or f"Válvula #{valvula['id_valvula']}",
                'ultima_apertura': resultado['ultima_apertura'],
                'timer_activo': resultado['timer_activo'],
                'timer_end_at': resultado['timer_end_at'],
                'timer_remaining': resultado['timer_remaining'],
                'duracion_programada': resultado['duracion_programada'],
            })
        return redirect('valvulas')
    except ValvulaBloqueada as exc:
        if _json_requested(request):
            return JsonResponse({'ok': False, 'error': str(exc), 'bloqueada': True}, status=409)
        messages.error(request, str(exc))
        return redirect('valvulas')
    except (MqttError, supabase_client.SupabaseError, ValueError, TypeError) as exc:
        if _json_requested(request):
            return JsonResponse({'ok': False, 'error': str(exc)}, status=502)
        return render(request, 'App/valvulas.html', {
            'valvulas': [valvula] if valvula else [],
            'error': str(exc),
            'ultima_actualizacion': 'hace unos segundos',
        }, status=502)


@login_required(login_url='login')
@rate_limit('perfil', '30/h', key='user')
def usuario(request):
    profile_form = UsuarioProfileForm(
        request.POST if request.method == 'POST' else None,
        initial={
            'nombre': request.user.nombre,
            'apellido': request.user.apellido,
            'email': request.user.email,
        },
    )
    if request.method == 'POST':
        if profile_form.is_valid():
            nombre = profile_form.cleaned_data['nombre'].strip()
            apellido = profile_form.cleaned_data['apellido'].strip()
            email = profile_form.cleaned_data['email']
            local_duplicate = Usuario.objects.filter(email=email).exclude(pk=request.user.pk).exists()

            if local_duplicate:
                profile_form.add_error('email', 'Este correo ya está asociado a otra cuenta.')
            else:
                try:
                    remote_user = None
                    if email != request.user.email:
                        remote_user = supabase_client.get_user_by_email(email)
                    if remote_user:
                        profile_form.add_error('email', 'Este correo ya está registrado.')
                    else:
                        supabase_id = request.user.supabase_id
                        if not supabase_id:
                            remote_user = supabase_client.get_user_by_email(request.user.email)
                            supabase_id = remote_user.get('id_usuario') if remote_user else None
                        if not supabase_id:
                            profile_form.add_error(
                                None,
                                'No se pudo identificar la cuenta en el servicio de usuarios. No se guardaron los cambios.',
                            )
                        else:
                            updated_user = supabase_client.update(
                                'usuario',
                                {'nombre': nombre, 'apellido': apellido, 'correo': email},
                                {'id_usuario': f'eq.{supabase_id}'},
                                return_representation=True,
                            )
                            if not updated_user:
                                profile_form.add_error(
                                    None,
                                    'No se recibió confirmación al guardar los cambios. Inténtalo de nuevo.',
                                )
                            else:
                                request.user.nombre = nombre
                                request.user.apellido = apellido
                                request.user.email = email
                                request.user.save(update_fields=['nombre', 'apellido', 'email'])
                                messages.success(request, 'Tu información personal se actualizó correctamente.')
                                return redirect('usuario')
                except supabase_client.SupabaseError as exc:
                    logger.error('No se pudo actualizar el perfil de usuario %s: %s', request.user.pk, exc)
                    profile_form.add_error(
                        None,
                        'No se pudo guardar la información en este momento. Inténtalo de nuevo.',
                    )

    try:
        viviendas = user_viviendas(request.user)
    except supabase_client.SupabaseError as exc:
        logger.error('No se pudo cargar la vivienda del usuario %s: %s', request.user.pk, exc)
        viviendas = []
        messages.error(request, 'No se pudo cargar la dirección de tu vivienda en este momento.')

    full_name = request.user.get_full_name().strip()
    name_parts = full_name.split()
    initials = ''.join(part[0] for part in name_parts[:2] if part).upper()
    if not initials:
        initials = request.user.email[:1].upper()

    prefs = preferencias.preferencias_de(request.user)
    telefono = next((v.get('telefono_titular') for v in viviendas if v.get('telefono_titular')), None)
    context = {
        'usuario': {
            'nombre': full_name or request.user.email,
            'iniciales': initials,
            'direccion': viviendas[0].get('direccion') if viviendas else '',
            'email': request.user.email,
            'telefono': telefono or 'No configurado',
            'miembro_desde': _mes_anio(request.user.fecha_registro, prefs.idioma),
            'notificaciones': [
                {'campo': campo, 'nombre': nombre, 'descripcion': descripcion, 'icono': icono, 'activo': getattr(prefs, campo)}
                for campo, nombre, descripcion, icono in _NOTIFICACIONES_PERFIL
            ],
        },
        'prefs': prefs,
        'reporte_semanal': _reporte_semanal_seguro(request.user, prefs),
        'profile_form': profile_form,
    }
    return render(request, 'App/usuario.html', context)


_NOTIFICACIONES_PERFIL = (
    ('alertas_nivel', 'Alertas de nivel', 'Tanque bajo o fuera de rango', 'bell'),
    ('suministro', 'Suministro', 'Presión y flujo fuera de rango', 'droplet'),
    ('calidad', 'Calidad', 'Calidad del agua (TDS)', 'shield-check'),
    ('consumo_elevado', 'Consumo elevado', 'Consumo mayor que el mes anterior', 'chart-bar'),
)
_MESES = {
    'es': ('enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio', 'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre'),
    'en': ('January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'),
}


def _mes_anio(fecha, idioma='es'):
    meses = _MESES.get(idioma, _MESES['es'])
    return f'{meses[fecha.month - 1]} {fecha.year}'


@login_required(login_url='login')
@require_http_methods(['GET', 'POST'])
def usuario_preferencias(request):
    """GET: preferencias actuales. POST (JSON): cambia uno o varios campos y devuelve todas."""
    if request.method == 'GET':
        prefs = preferencias.preferencias_de(request.user)
    else:
        try:
            data = json.loads(request.body.decode('utf-8') or '{}')
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JsonResponse({'ok': False, 'error': 'JSON inválido'}, status=400)
        if not isinstance(data, dict):
            return JsonResponse({'ok': False, 'error': 'JSON inválido'}, status=400)
        prefs, errores = preferencias.actualizar(request.user, data)
        if errores:
            return JsonResponse({'ok': False, 'errores': errores, 'preferencias': preferencias.como_dict(prefs)}, status=400)
    response = JsonResponse({
        'ok': True,
        'preferencias': preferencias.como_dict(prefs),
        'reporte_semanal': _reporte_semanal_seguro(request.user, prefs),
    })
    # El idioma también se recuerda en el navegador para las páginas sin sesión (login, registro).
    response.set_cookie('sd_idioma', prefs.idioma, max_age=365 * 24 * 3600, samesite='Lax')
    return response


@limitar('registro')
def register(request):
    if request.user.is_authenticated:
        return redirect('dashboard')
    

    form = UsuarioRegisterForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            form.save()
        except supabase_client.SupabaseError as exc:
            form.add_error(None, str(exc))
        else:
            return redirect('login')

    return render(request, 'App/register.html', {'form': form})


def _es_json(request):
    return (request.content_type or '').lower() == 'application/json'


def _user_payload(user):
    return {
        'id': user.id_usuario,
        'email': user.email,
        'nombre': user.nombre,
        'apellido': user.apellido,
        'nombre_completo': user.get_full_name(),
        'rol': user.rol.nombre_rol if user.rol_id else 'user',
    }


# Sin protección CSRF a propósito: es un endpoint JSON sin sesión (no crea cookie ni usa la del navegador),
# y exige Content-Type application/json, que un formulario de otro sitio no puede enviar sin CORS.
@csrf_exempt  # NOSONAR: ver comentario anterior
@require_http_methods(['POST'])
@limitar('registro')
def api_register(request):
    """Registro JSON para app móvil. Guarda el usuario en Supabase."""
    if not _es_json(request):
        return JsonResponse({'ok': False, 'error': 'Se espera Content-Type: application/json'}, status=415)
    try:
        data = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'JSON inválido'}, status=400)

    form = UsuarioRegisterForm(data)
    if not form.is_valid():
        return JsonResponse({'ok': False, 'errors': form.errors}, status=400)

    try:
        user = form.save()
    except supabase_client.SupabaseError as exc:
        status = exc.status_code or 500
        return JsonResponse({'ok': False, 'error': str(exc)}, status=status)

    return JsonResponse({'ok': True, 'user': _user_payload(user)}, status=201)


# Igual que api_register: valida credenciales y responde JSON, sin iniciar sesión ni usar cookies.
@csrf_exempt  # NOSONAR: endpoint JSON sin sesión, ver comentario de api_register
@require_http_methods(['POST'])
@limitar('acceso')
def api_login(request):
    """Login JSON para app móvil. Valida credenciales contra Supabase."""
    if not _es_json(request):
        return JsonResponse({'ok': False, 'error': 'Se espera Content-Type: application/json'}, status=415)
    try:
        data = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'JSON inválido'}, status=400)

    form = LoginForm(data)
    if not form.is_valid():
        return JsonResponse({'ok': False, 'errors': form.errors}, status=401)

    user = form.cleaned_data['user']
    return JsonResponse({'ok': True, 'user': _user_payload(user)})


def _clave_dispositivo_valida(request):
    """El ESP32 se identifica con la cabecera X-Api-Key (settings.LECTURAS_API_KEY).

    Sin clave configurada solo se aceptan lecturas en desarrollo (DEBUG=True); en producción se rechazan todas.
    """
    esperada = settings.LECTURAS_API_KEY
    if not esperada:
        if not settings.DEBUG:
            logger.error('Lectura rechazada: falta LECTURAS_API_KEY en el .env del servidor.')
        return settings.DEBUG
    recibida = request.headers.get('X-Api-Key', '')
    return hmac.compare_digest(recibida.encode('utf-8'), esperada.encode('utf-8'))


def _revisar_fuga_al_instante(sensor_id, vivienda_id, value):
    """Las lecturas de flujo y presión pasan por el detector de fugas en vivo (PB026)."""
    try:
        sensor = next((s for s in sensors() if s.get('id_sensor') == sensor_id), None)
        tipo = str((sensor or {}).get('tipo_sensor') or '').lower()
        tipo = 'flujo' if ('flujo' in tipo or 'flow' in tipo) else 'presion' if ('presion' in tipo or 'pressure' in tipo) else None
        if tipo:
            from ml_engine.leaks.realtime import revisar_lectura
            revisar_lectura(vivienda_id, tipo, value, id_sensor=sensor_id)
    except Exception:
        logger.exception('No se pudo revisar la lectura %s en busca de fugas', sensor_id)


@csrf_exempt
@require_http_methods(['POST'])
@limitar('lecturas')
def api_lectura(request):
    """Valida y envía una lectura del ESP32 a Supabase."""
    if not _clave_dispositivo_valida(request):
        logger.warning('Lectura rechazada por clave de dispositivo inválida desde %s', request.META.get('REMOTE_ADDR'))
        return JsonResponse({'ok': False, 'error': 'Clave de dispositivo inválida'}, status=401)
    try:
        data = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'JSON inválido'}, status=400)

    required_fields = {'id_sensor', 'fecha_registro', 'valor'}
    # id_vivienda es opcional en el JSON, pero la tabla `lectura` lo exige: sin él Supabase rechaza la fila.
    optional_fields = {'id_vivienda'}
    if not isinstance(data, dict) or not required_fields <= set(data) <= required_fields | optional_fields:
        logger.warning(
            'Intento de lectura IoT con formato no permitido desde %s. Campos recibidos: %s',
            request.META.get('REMOTE_ADDR', 'desconocida'),
            sorted(data.keys()) if isinstance(data, dict) else 'JSON no objeto',
        )
        return JsonResponse(
            {
                'ok': False,
                'error': 'El JSON debe contener id_sensor, fecha_registro y valor (e id_vivienda opcional)',
            },
            status=400,
        )

    sensor_id = data['id_sensor']
    value = data['valor']
    timestamp = data['fecha_registro']
    vivienda_id = data.get('id_vivienda')
    if (
        not isinstance(sensor_id, int)
        or isinstance(sensor_id, bool)
        or sensor_id <= 0
        or not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or not isinstance(timestamp, str)
        or (vivienda_id is not None and (not isinstance(vivienda_id, int) or isinstance(vivienda_id, bool) or vivienda_id <= 0))
    ):
        return JsonResponse({'ok': False, 'error': 'Tipos de datos inválidos'}, status=400)

    try:
        datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
    except ValueError:
        return JsonResponse(
            {'ok': False, 'error': 'fecha_registro debe estar en formato ISO 8601'},
            status=400,
        )

    # Una lectura imposible para ese sensor (ruido o cable flojo) no se guarda.
    from .ingesta_mqtt import lectura_imposible
    try:
        tipo_sensor = next(
            (s.get('tipo_sensor') for s in sensors() if str(s.get('id_sensor')) == str(sensor_id)), None,
        )
    except Exception:
        tipo_sensor = None
    if lectura_imposible(tipo_sensor, value):
        logger.warning('Lectura IoT imposible descartada: sensor %s (%s) = %s', sensor_id, tipo_sensor, value)
        return JsonResponse({'ok': False, 'error': 'Valor fuera de lo que el sensor puede medir'}, status=422)

    payload = {
        'id_sensor': sensor_id,
        'fecha_registro': timestamp,
        'valor': value,
    }
    if vivienda_id is not None:
        payload['id_vivienda'] = vivienda_id
    try:
        row = supabase_client.insert('lectura', payload)
        _broadcast_sensor_reading(row or payload)
    except Exception:
        logger.exception('Error al guardar lectura IoT en Supabase')
        return JsonResponse(
            {'ok': False, 'error': 'No se pudo guardar la lectura'},
            status=502,
        )
    _revisar_fuga_al_instante(sensor_id, vivienda_id, value)

    return JsonResponse({'ok': True, 'lectura': row}, status=201)


def _home_for(user):
    if getattr(user, 'rol_id', None) == 2:
        return redirect('admin_panel')
    try:
        has_vivienda = bool(user_viviendas(user))
    except Exception:
        logger.warning('No se pudo verificar la vivienda del usuario %s', user.pk, exc_info=True)
        has_vivienda = False
    return redirect('dashboard' if has_vivienda else 'vincular_vivienda')


@login_required(login_url='login')
@limitar('vincular', por='usuario')
def vincular_vivienda(request):
    if _admin_only(request):
        return redirect('admin_panel')

    form = VincularViviendaForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            link_vivienda(
                request.user,
                form.cleaned_data['numero_cuenta'],
                form.cleaned_data['nombre_completo_titular'],
            )
        except LinkViviendaError as exc:
            form.add_error(None, exc.message)
        except supabase_client.SupabaseError as exc:
            logger.error('No se pudo vincular la vivienda del usuario %s: %s', request.user.pk, exc)
            form.add_error(None, 'No se pudo vincular la vivienda en este momento. Inténtalo de nuevo.')
        else:
            messages.success(request, 'Vivienda vinculada exitosamente.')
            return redirect('dashboard')

    return render(request, 'App/vincular_vivienda.html', {'form': form})


@limitar('acceso')
def login_view(request):
    if request.user.is_authenticated:
        return _home_for(request.user)
    form = LoginForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        user = form.cleaned_data['user']
        login(request, user)
        return _home_for(user)

    return render(request, 'App/login.html', {'form': form})


@login_required(login_url='login')
def admin_panel(request):
    """Panel administrativo: accesible sólo a usuarios con rol 'admin'.

    Muestra lecturas recientes, viviendas y sensores para supervisión global.
    """
    if not _admin_only(request):
        return redirect('dashboard')

    try:
        lecturas, viviendas, sensores, reportes_pendientes = run_parallel(
            lambda: supabase_client.select('lectura', '*', {'order': 'fecha_registro.desc', 'limit': '200'}),
            lambda: supabase_client.select('vivienda', '*', {'limit': '1000'}),
            sensors,
            lambda: supabase_client.select('reporte', 'id_reporte', {'estado': 'eq.pendiente', 'limit': '500'}),
        )
    except Exception:
        # En caso de fallo con Supabase, devolver listas vacías y permitir que la plantilla lo muestre
        lecturas, viviendas, sensores, reportes_pendientes = [], [], [], []

    # Un sensor con una fuga detectada en vivo muestra ese estado (PB026, "Fuga crítica" / "Posible fuga").
    from ml_engine.leaks.realtime import estados_sensores
    en_vivo = estados_sensores()
    sensores = [{**s, 'estado': en_vivo[s.get('id_sensor')]['estado']} if s.get('id_sensor') in en_vivo else s
                for s in sensores]

    # Lookup de sensores por id para mostrar tipo/unidad/icono en la UI
    sensor_lookup = {}
    for sensor in sensores:
        sensor.setdefault('unidad', sensor.get('unidad_medida') or '')
        sensor.setdefault('tipo_sensor', sensor.get('tipo') or 'desconocido')
        sensor_lookup[str(sensor.get('id_sensor'))] = sensor

    icon_map = {
        'nivel': 'ti ti-droplet',
        'calidad': 'ti ti-test-pipe',
        'flujo': 'ti ti-wave-sine',
        'presion': 'ti ti-gauge',
    }

    enriched = []
    for row in lecturas:
        sensor = sensor_lookup.get(str(row.get('id_sensor')), {})
        tipo = sensor.get('tipo_sensor') or sensor.get('tipo') or 'desconocido'
        enriched.append({
            **row,
            'sensor_tipo': tipo,
            'sensor_unidad': sensor.get('unidad_medida') or sensor.get('unidad') or '',
            'sensor_icon': icon_map.get(tipo, 'ti ti-devices'),
        })

    # Consumo de cada usuario en lo que va del mes (PB032); si falla, el panel se muestra igual.
    try:
        desde, hasta, etiqueta = consumo_admin.periodo_desde_parametros({})
        consumo_mes = {**consumo_admin.reporte(desde, hasta), 'etiqueta': etiqueta}
    except Exception:
        logger.warning('No se pudo calcular el consumo por usuario del panel', exc_info=True)
        consumo_mes = None

    context = {
        'lecturas': enriched,
        'viviendas': viviendas,
        'sensores': sensores,
        'n_reportes_pendientes': len(reportes_pendientes),
        'ultima_actualizacion': 'hace unos segundos',
        'consumo_mes': consumo_mes,
    }
    return render(request, 'App/admin_panel.html', context)


def _valid_sensor_ids(sensor_ids):
    return [sid for sid in sensor_ids if sid and sid.isascii() and sid.isdigit()]


@login_required(login_url='login')
def sensor_detail(request, sensor_id):
    if not _admin_only(request):
        return redirect('dashboard')

    try:
        sensores = sensors()
    except Exception:
        sensores = []

    sensor = next((s for s in sensores if str(s.get('id_sensor')) == str(sensor_id)), None)
    # La gráfica se carga por rango desde `sensor_data` (promedio de todas las viviendas).
    context = {
        'sensor': sensor or {'id_sensor': sensor_id, 'tipo_sensor': 'Sensor', 'modelo': '', 'unidad': ''},
        'sensores_comparacion': [s for s in sensores if str(s.get('id_sensor')) != str(sensor_id)],
        'labels': json.dumps([]),
        'data': json.dumps([]),
        'ultima_actualizacion': 'hace unos segundos',
    }
    return render(request, 'App/sensor_detail.html', context)


@login_required(login_url='login')
def sensor_data(request, sensor_id):
    """Serie del sensor para el rango pedido ('1h','1d','1w','1m'; por defecto '1d').

    Los sensores se comparten entre todas las viviendas, así que cada punto es el promedio de
    todas las lecturas registradas en ese intervalo.
    """
    if not _admin_only(request):
        return JsonResponse({'ok': False, 'error': 'unauthorized'}, status=403)

    range_key = request.GET.get('range', '1d')
    if range_key not in _SENSOR_BUCKETS:
        range_key = '1d'
    compare_id = request.GET.get('compare_id', '').strip()
    valid = _valid_sensor_ids([str(sensor_id), compare_id])
    main_valid = str(sensor_id) in valid
    compare_valid = bool(compare_id) and compare_id in valid and compare_id != str(sensor_id)
    try:
        tasks = [sensors]
        if main_valid:
            tasks.append(lambda: _sensor_series(str(sensor_id), range_key))
        if compare_valid:
            tasks.append(lambda: _sensor_series(compare_id, range_key))
        sensores, *series = run_parallel(*tasks)
    except Exception:
        return JsonResponse({'ok': False, 'error': 'db_error'}, status=500)

    main_series = series[0] if main_valid else {}
    compare_series = series[-1] if compare_valid else {}
    sensor = next((s for s in sensores if str(s.get('id_sensor')) == str(sensor_id)), {})
    comparison = next((s for s in sensores if str(s.get('id_sensor')) == compare_id), {}) if compare_valid else {}

    keys = sorted(main_series)
    labels = [datetime.fromtimestamp(key, dt_timezone.utc).isoformat() for key in keys]
    data = [main_series[key] for key in keys]
    return JsonResponse({
        'ok': True,
        'labels': labels,
        'data': data,
        'unit': sensor.get('unidad_medida') or sensor.get('unidad') or '',
        'sensor_label': sensor.get('tipo_sensor') or 'Sensor',
        'compare': {
            # Alineada con los intervalos del sensor principal (null donde no hay lecturas).
            'labels': labels,
            'data': [compare_series.get(key) for key in keys],
            'unit': comparison.get('unidad_medida') or comparison.get('unidad') or '',
            'sensor_label': comparison.get('tipo_sensor') or 'Comparación',
        } if comparison else None,
    })


@require_http_methods(['GET', 'POST'])
def logout_view(request):
    """Cierra la sesión solo por POST (con CSRF): un enlace o una imagen de otra página ya no puede sacarte.

    Los enlaces "Cerrar sesión" envían ese POST (_cerrar_sesion_form.html); por GET se pide confirmar.
    """
    if request.method == 'POST':
        logout(request)
        return redirect('login')
    if not request.user.is_authenticated:
        return redirect('login')
    return render(request, 'App/cerrar_sesion.html')
