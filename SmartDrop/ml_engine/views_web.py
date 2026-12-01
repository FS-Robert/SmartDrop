"""Vistas web del panel de predicción (admin): suministro (tanques) y fugas."""
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.csrf import ensure_csrf_cookie

from App.consumo_admin import filtro_rango, leer_rango
from ml_engine.models import ShortagePrediction, Zone
from ml_engine.realdata.sync import nombre_tanque


def _require_admin(request):
    return getattr(request.user, 'rol_id', None) == 2


@login_required(login_url='login')
@ensure_csrf_cookie
def ml_dashboard(request):
    """Predicción de suministro: lista de tanques/viviendas con su riesgo y el botón 'Realizar predicciones'."""
    if not _require_admin(request):
        return redirect('dashboard')
    return render(request, 'ml_engine/dashboard.html', historial_predicciones(request.GET))


HISTORIAL_LIMITE = 200
_RIESGO_TEXTO = {'bajo': 'Bajo', 'medio': 'Medio', 'alto': 'Alto', 'critico': 'Crítico'}


def historial_predicciones(params):
    """Predicciones anteriores de desabasto entre ?desde= y ?hasta= (PB058, escenario 2).

    Solo lee las predicciones ya guardadas; no calcula ninguna nueva.
    """
    desde, hasta, error = leer_rango(params)
    contexto = {
        'hist_desde': params.get('desde', '')[:10], 'hist_hasta': params.get('hasta', '')[:10],
        'hist_error': error, 'historial': [], 'hist_filtrado': bool(desde or hasta),
    }
    if error:
        return contexto
    filas = ShortagePrediction.objects.select_related('zone').order_by('-generated_at')
    if desde:
        filas = filas.filter(generated_at__gte=_inicio_del_dia(desde))
    if hasta:
        filas = filas.filter(generated_at__lt=_inicio_del_dia(hasta, dias_extra=1))
    contexto['historial'] = [{
        'fecha': p.generated_at,
        'tanque': nombre_tanque(None, p.zone.name),
        'riesgo': p.nivel_riesgo,
        'riesgo_texto': _RIESGO_TEXTO.get(p.nivel_riesgo, (p.nivel_riesgo or '').capitalize()),
        'horas': p.median_hours_to_shortage,
        'probabilidad': round((p.probabilidad_desabasto_horizonte or 0) * 100),
        'horizonte': p.horizonte_horas,
    } for p in filas[:HISTORIAL_LIMITE]]
    return contexto


def _inicio_del_dia(dia, dias_extra=0):
    from datetime import datetime, time, timedelta
    from django.utils import timezone
    return timezone.make_aware(datetime.combine(dia + timedelta(days=dias_extra), time.min))


@login_required(login_url='login')
def ml_zone_detail(request, zone_id: int):
    if not _require_admin(request):
        return redirect('dashboard')

    zone = get_object_or_404(Zone, id=zone_id)
    homes = zone.homes.filter(activo=True).order_by('etiqueta')
    primera = homes.first()
    nombre = nombre_tanque(((primera.meta if primera else {}) or {}).get('zona'), zone.name)
    return render(request, 'ml_engine/zone_detail.html', {'zone': zone, 'homes': homes, 'nombre_tanque': nombre})


@login_required(login_url='login')
@ensure_csrf_cookie
def ml_leaks(request):
    """Predicción de fugas por vivienda, con el estado del monitor automático."""
    if not _require_admin(request):
        return redirect('dashboard')
    return render(request, 'ml_engine/leaks.html')