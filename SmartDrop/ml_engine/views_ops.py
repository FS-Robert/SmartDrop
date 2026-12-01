"""Endpoints del botón 'Realizar predicciones', la predicción de fugas y los avisos al admin.

Mismos endpoints para la web (sesión) y la app móvil (JWT): solo administradores.
"""
from __future__ import annotations

import logging

from django.utils import timezone
from rest_framework import status
from rest_framework.generics import get_object_or_404
from rest_framework.response import Response

from App import queries, supabase_client
from ml_engine import jobs, validacion
from ml_engine.leaks.alerts import ORIGIN, cooldown_hours
from ml_engine.leaks.detect import alert_threshold
from ml_engine.leaks import realtime
from ml_engine.leaks.explain import ACTION, describe_causes, onset_text, plain_summary
from ml_engine.models import Home, LeakPrediction, MonitorState, PredictionJob
from ml_engine.monitor import MONITOR_KEY, interval_seconds
from ml_engine.realdata.sync import data_quality
from ml_engine.views_api import AdminOnlyAPIView

logger = logging.getLogger(__name__)

ALERT_LIMIT = 50
ESTADOS_ATENDIDA = ('resuelta', 'descartada')


class PredictionRunView(AdminOnlyAPIView):
    """POST /v1/ml/predictions/run — lanza la predicción en segundo plano y devuelve el job."""

    def post(self, request):
        job, created = jobs.start_prediction_job(queries.owner_id(request.user))
        payload = jobs.serialize_job(job)
        payload['ya_en_curso'] = not created
        return Response(payload, status=status.HTTP_202_ACCEPTED)


class PredictionJobView(AdminOnlyAPIView):
    """GET /v1/ml/predictions/jobs/{id} — estado y progreso (se consulta por polling)."""

    def get(self, request, job_id: str):
        return Response(jobs.serialize_job(get_object_or_404(PredictionJob, id=job_id)))


class PredictionStatusView(AdminOnlyAPIView):
    """GET /v1/ml/predictions/status — última ejecución manual y estado del monitor automático."""

    def get(self, request):
        last_job = PredictionJob.objects.first()
        monitor = MonitorState.objects.filter(key=MONITOR_KEY).first()
        return Response({
            'ultima_ejecucion': jobs.serialize_job(last_job) if last_job else None,
            'monitor': {
                'activo': monitor is not None,
                'ultimo_ciclo': monitor.last_finished_at if monitor else None,
                'estado': monitor.last_status if monitor else None,
                'resumen': monitor.last_summary if monitor else None,
                'cada_minutos': round(interval_seconds() / 60, 1),
            },
        })


def _leak_row(home, prediction, quality):
    meta = home.meta or {}
    return {
        'home_id': home.id,
        'nic': meta.get('nic', home.etiqueta),
        'direccion': meta.get('direccion', ''),
        'zona': meta.get('zona', ''),
        'titular': meta.get('titular', ''),
        'telefono': meta.get('telefono', ''),
        'calidad_datos': quality['status'],
        'detalle_datos': quality.get('detail', ''),
        'probabilidad': None if prediction is None else round(prediction.probabilidad, 4),
        'porcentaje': None if prediction is None else prediction.porcentaje,
        'nivel_riesgo': 'sin_datos' if prediction is None else prediction.nivel_riesgo,
        'posible_fuga': prediction is not None and prediction.probabilidad >= alert_threshold(),
        'causas': [] if prediction is None else (describe_causes(prediction.features) or prediction.drivers),
        'metricas': {} if prediction is None else prediction.features,
        'resumen': None if prediction is None else plain_summary(prediction.features),
        'inicio': None if prediction is None else onset_text(prediction.features),
        'accion': ACTION,
        'evaluado': None if prediction is None else prediction.generated_at,
        'alerta_id': None if prediction is None else prediction.alerta_id,
    }


class LeakOverviewView(AdminOnlyAPIView):
    """GET /v1/ml/leaks — última predicción de fuga por vivienda (posibles fugas primero)."""

    def get(self, request):
        latest = {}
        for prediction in LeakPrediction.objects.select_related('home').order_by('generated_at'):
            latest[prediction.home_id] = prediction
        rows = []
        for home in Home.objects.filter(activo=True, source='real').select_related('zone').order_by('etiqueta'):
            rows.append(_leak_row(home, latest.get(home.id), data_quality(home)))
        rows.sort(key=lambda r: (-(r['probabilidad'] if r['probabilidad'] is not None else -1), r['nic']))
        monitor = MonitorState.objects.filter(key=MONITOR_KEY).first()
        return Response({
            'umbral_alerta': alert_threshold(),
            'enfriamiento_horas': cooldown_hours(),
            'posibles_fugas': sum(1 for r in rows if r['posible_fuga']),
            'monitor': {
                'ultimo_ciclo': monitor.last_finished_at if monitor else None,
                'estado': monitor.last_status if monitor else None,
                'cada_minutos': round(interval_seconds() / 60, 1),
            },
            'viviendas': rows,
        })


def _alert_payload(alerta, notificacion):
    extra = alerta.get('datos_adicionales') or {}
    vivienda = extra.get('vivienda') or {}
    en_vivo = extra.get('metodo') == 'tiempo_real'
    lineas = (alerta.get('mensaje') or '').split('\n')
    return {
        'id_alerta': alerta['id_alerta'],
        # Avisos del detector en vivo (PB026): "Posible Fuga" (flujo nocturno) o "Fuga Crítica por Presión".
        'tipo': extra.get('tipo') or 'prediccion_fuga',
        'titulo': extra.get('titulo') or 'Posible Fuga',
        'tiempo_real': en_vivo,
        'modo_prueba': bool(extra.get('modo_prueba')),
        'id_notificacion': notificacion.get('id_notificacion') if notificacion else None,
        'fecha': alerta.get('fecha_creacion'),
        'prioridad': alerta.get('prioridad'),
        # Una fuga "atendida" sale de la lista de fugas activas del panel (PB034).
        'estado': alerta.get('estado_confirmacion') or 'pendiente',
        'atendida': alerta.get('estado_confirmacion') in ESTADOS_ATENDIDA,
        'mensaje': alerta.get('mensaje'),
        'nic': vivienda.get('nic'),
        'direccion': vivienda.get('direccion'),
        'zona': vivienda.get('zona'),
        'titular': vivienda.get('titular'),
        'telefono': vivienda.get('telefono'),
        'probabilidad': extra.get('probabilidad'),
        'nivel_riesgo': extra.get('nivel_riesgo'),
        'metricas': extra.get('metricas') or {},
        'causas': ([] if en_vivo else describe_causes(extra.get('metricas'))) or extra.get('causas') or [],
        'resumen': lineas[1] if en_vivo and len(lineas) > 1 else plain_summary(extra.get('metricas')),
        'inicio': onset_text(extra.get('metricas')),
        'accion': ACTION,
        'leida': bool(notificacion) and notificacion.get('estado_visualizacion') == 'leida',
    }


class LeakAlertsView(AdminOnlyAPIView):
    """GET /v1/ml/leaks/alerts — avisos de fuga del motor para este admin (con contador de no leídos).

    `?solo_no_leidas=1` limita a los no leídos; `?desde_id=N` devuelve solo alertas con id mayor (para polling);
    Si se pide, las no leídas traen también la frase corta de Gotita.
    """

    def get(self, request):
        user_id = queries.owner_id(request.user)
        params = {
            'tipo_alerta': 'eq.fuga', 'datos_adicionales->>origen': f'eq.{ORIGIN}',
            'order': 'id_alerta.desc', 'limit': str(ALERT_LIMIT),
        }
        if request.query_params.get('desde_id', '').isdigit():
            params['id_alerta'] = f"gt.{request.query_params['desde_id']}"
        try:
            alertas = supabase_client.select('alerta', '*', params)
            notificaciones = {}
            if alertas:
                ids = supabase_client.ids_in(a['id_alerta'] for a in alertas)
                rows = supabase_client.select('notificacion', '*', {
                    'id_usario_destino': f'eq.{user_id}', 'id_alerta': ids, 'limit': '500',
                })
                notificaciones = {row['id_alerta']: row for row in rows}
        except supabase_client.SupabaseError:
            logger.exception('No se pudieron leer las alertas de fuga')
            return Response({'error': 'No se pudieron cargar las alertas.'}, status=status.HTTP_502_BAD_GATEWAY)

        items = [_alert_payload(a, notificaciones.get(a['id_alerta'])) for a in alertas]
        if request.query_params.get('solo_no_leidas') == '1':
            items = [item for item in items if not item['leida']]
        if request.query_params.get('gotita') == '1':
            # Las no leídas más recientes traen la frase corta de Gotita.
            from App.asistente.avisos import agregar_a_alertas_de_fuga
            agregar_a_alertas_de_fuga(items, request.user)
        return Response({
            'no_leidas': sum(1 for item in items if not item['leida']),
            'alertas': items,
        })


class LeakAlertsReadView(AdminOnlyAPIView):
    """POST /v1/ml/leaks/alerts/read — marca como leídas (body: {"ids": [..]} o {"todas": true})."""

    def post(self, request):
        user_id = queries.owner_id(request.user)
        alert_ids = [int(i) for i in request.data.get('ids', []) if str(i).isascii() and str(i).isdigit()]
        if not alert_ids and not request.data.get('todas'):
            return Response({'error': 'Indica ids o todas=true.'}, status=status.HTTP_400_BAD_REQUEST)
        now = timezone.now().isoformat()
        try:
            if not alert_ids:
                alert_ids = [row['id_alerta'] for row in supabase_client.select('alerta', 'id_alerta', {
                    'tipo_alerta': 'eq.fuga', 'datos_adicionales->>origen': f'eq.{ORIGIN}',
                    'order': 'id_alerta.desc', 'limit': str(ALERT_LIMIT),
                })]
            if not alert_ids:
                return Response({'ok': True})
            mine = {'id_usario_destino': f'eq.{user_id}', 'id_alerta': supabase_client.ids_in(alert_ids)}
            supabase_client.update(
                'notificacion', {'estado_visualizacion': 'leida', 'fecha_leida': now},
                {**mine, 'estado_visualizacion': 'eq.no_leida'},
            )
            # Un admin dado de alta después del aviso no tiene notificación propia: se le crea ya leída.
            existing = {row['id_alerta'] for row in supabase_client.select('notificacion', 'id_alerta', {**mine, 'limit': '500'})}
            supabase_client.insert_many('notificacion', [{
                'id_alerta': alert_id, 'id_usario_destino': user_id, 'canal_envio': 'dashboard',
                'estado_visualizacion': 'leida', 'fecha_envio': now, 'fecha_leida': now,
            } for alert_id in alert_ids if alert_id not in existing])
        except supabase_client.SupabaseError:
            logger.exception('No se pudieron marcar como leídas las alertas de fuga')
            return Response({'error': 'No se pudieron marcar como leídas.'}, status=status.HTTP_502_BAD_GATEWAY)
        return Response({'ok': True})


class PredictionHistoryView(AdminOnlyAPIView):
    """GET /v1/ml/predictions/history/?desde=AAAA-MM-DD&hasta=AAAA-MM-DD — predicciones anteriores (PB058).

    La usa la app; la web muestra lo mismo en Predicción de suministro. Solo lee, no calcula nada nuevo.
    """

    def get(self, request):
        from ml_engine.views_web import historial_predicciones
        datos = historial_predicciones(request.query_params)
        if datos['hist_error']:
            return Response({'error': datos['hist_error']}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'predicciones': [{
            'fecha': p['fecha'], 'tanque': p['tanque'], 'nivel_riesgo': p['riesgo'],
            'riesgo_texto': p['riesgo_texto'], 'horas_hasta_desabasto': p['horas'],
            'probabilidad': p['probabilidad'], 'horizonte_horas': p['horizonte'],
        } for p in datos['historial']]})


class LeakAlertAttendView(AdminOnlyAPIView):
    """POST /v1/ml/leaks/alerts/<id>/atendida — el administrador marca una fuga como atendida (PB034).

    Solo cambia el estado de ese aviso a "resuelta"; no toca sensores, válvulas ni el análisis.
    """

    def post(self, request, alert_id):
        try:
            actualizada = supabase_client.update(
                'alerta', {'estado_confirmacion': 'resuelta'},
                {'id_alerta': f'eq.{int(alert_id)}', 'tipo_alerta': 'eq.fuga'},
                return_representation=True,
            )
        except supabase_client.SupabaseError:
            logger.exception('No se pudo marcar como atendida la alerta de fuga %s', alert_id)
            return Response({'error': 'No se pudo guardar. Inténtalo de nuevo.'}, status=status.HTTP_502_BAD_GATEWAY)
        if not actualizada:
            return Response({'error': 'Ese aviso de fuga ya no existe.'}, status=status.HTTP_404_NOT_FOUND)
        return Response({'ok': True, 'id_alerta': int(alert_id), 'estado': 'resuelta'})


class LeakNightTestModeView(AdminOnlyAPIView):
    """GET/POST /v1/ml/leaks/night-test-mode — "Modo de Prueba Nocturna" del detector en vivo (PB026).

    Encendido, el flujo sostenido cuenta como fuga nocturna a cualquier hora (para probarlo de día).
    POST body: {"activo": true|false}.
    """

    def get(self, request):
        return Response(_estado_modo_prueba())

    def post(self, request):
        activo = request.data.get('activo')
        if not isinstance(activo, bool):
            return Response({'error': 'Indica activo=true o activo=false.'}, status=status.HTTP_400_BAD_REQUEST)
        realtime.cambiar_modo_prueba(activo, queries.owner_id(request.user))
        return Response(_estado_modo_prueba())


class LeakPressureThresholdView(AdminOnlyAPIView):
    """GET/POST /v1/ml/leaks/pressure-threshold — "Umbral de Alerta de Presión" (PB060).

    POST body: {"umbral_kpa": 5.0}. Por debajo de ese valor (con caída brusca y flujo constante) se
    registra "Fuga Crítica por Presión". Se guarda en los ajustes de la comunidad.
    """

    def get(self, request):
        return Response(_estado_umbral())

    def post(self, request):
        try:
            valor = float(str(request.data.get('umbral_kpa', '')).replace(',', '.'))
        except (TypeError, ValueError):
            valor = None
        if valor is None or valor != valor or not (realtime.UMBRAL_PRESION_MIN <= valor <= realtime.UMBRAL_PRESION_MAX):
            return Response({'error': f'Escribe un umbral entre {realtime.UMBRAL_PRESION_MIN:g} y '
                                      f'{realtime.UMBRAL_PRESION_MAX:g} kPa.'}, status=status.HTTP_400_BAD_REQUEST)
        realtime.guardar_umbral_presion(round(valor, 2), queries.owner_id(request.user))
        return Response({**_estado_umbral(), 'mensaje': 'Umbral de presión guardado.'})


def _estado_umbral():
    return {
        'umbral_kpa': realtime.umbral_presion(),
        'minimo_kpa': realtime.UMBRAL_PRESION_MIN,
        'maximo_kpa': realtime.UMBRAL_PRESION_MAX,
    }

def _estado_modo_prueba():
    return {
        'activo': realtime.modo_prueba_activo(),
        'horario': f'{realtime.hora_inicio():02d}:00 a {realtime.hora_fin():02d}:00',
        'flujo_minimo_lpm': realtime.flujo_minimo(),
        'segundos_con_flujo': realtime.segundos_flujo(),
        'umbral_presion_kpa': realtime.umbral_presion(),
        'caida_presion_kpa': realtime.caida_presion(),
    }


class DataQualityView(AdminOnlyAPIView):
    """GET/POST /v1/ml/data-quality — limpieza y validación de datos (PB055).

    GET devuelve el resumen de la última revisión y las últimas lecturas marcadas como inválidas.
    POST corre la revisión ahora (borra duplicados, marca fuera de rango y avisa de datos insuficientes).
    """

    def get(self, request):
        return Response({'resumen': validacion.ultimo_resumen(), 'invalidas': validacion.invalidas_recientes()})

    def post(self, request):
        resumen = validacion.validar()
        return Response({'resumen': resumen, 'invalidas': validacion.invalidas_recientes()})
