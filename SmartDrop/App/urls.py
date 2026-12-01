from django.urls import path
from . import views
from . import i18n, views_consumo_admin, views_manual, views_registro_manual, views_reportes
from .asistente import vistas as asistente

urlpatterns = [
    path('i18n/<str:idioma>.js', i18n.catalogo_js, name='i18n_js'),
    path('api/i18n/<str:idioma>/', i18n.catalogo_json, name='i18n_json'),
    path('admin-panel/',        views.admin_panel,        name='admin_panel'),
    path('sensor/<str:sensor_id>/', views.sensor_detail,    name='sensor_detail'),
    path('sensor/<str:sensor_id>/data/', views.sensor_data, name='sensor_data'),
    path('',                    views.dashboard,          name='dashboard'),
    path('estado-sistema/',     views.estado_sistema,      name='estado_sistema'),
    path('login/',              views.login_view,         name='login'),
    path('register/',           views.register,           name='register'),
    path('logout/',             views.logout_view,        name='logout'),
    path('buscar/',             views.busqueda_global_view, name='busqueda_global'),
    path('api/register/',       views.api_register,       name='api_register'),
    path('api/login/',          views.api_login,          name='api_login'),
    path('api/lecturas/',       views.api_lectura,        name='api_lectura'),
    path('api/valvula/estado/', views.api_estado_valvula, name='api_estado_valvula'),
    path('tanque/',             views.tanque,             name='tanque'),
    path('calidad/',            views.calidad,            name='calidad'),
    path('presion/',            views.presion,            name='presion'),
    path('consumo/',            views.consumo,            name='consumo'),
    path('retroalimentacion/',  views.retroalimentacion,  name='retroalimentacion'),
    path('recomendaciones/',    views.recomendaciones,    name='recomendaciones'),
    path('valvulas/',           views.valvulas,           name='valvulas'),
    path('valvula/<int:valvula_id>/comando/', views.valvula_comando, name='valvula_comando'),
    path('usuario/',            views.usuario,            name='usuario'),
    path('usuario/preferencias/', views.usuario_preferencias, name='usuario_preferencias'),
    path('vincular-vivienda/',  views.vincular_vivienda,  name='vincular_vivienda'),
    path('manual/',             views_manual.manual_usuario, name='manual_usuario'),
    path('manual-admin/',       views_manual.manual_admin,   name='manual_admin'),
    path('manual-tecnico/',     views_manual.manual_tecnico, name='manual_tecnico'),
    path('manual-tecnico/postman/', views_manual.manual_tecnico_postman, name='manual_tecnico_postman'),

    # ── Sistema de reportes de usuarios ──
    path('reportar/',           views_reportes.reportes_panel,      name='reportes_panel'),
    path('reportes/<int:reporte_id>/', views_reportes.reporte_detalle, name='reporte_detalle'),
    path('reportes/<int:reporte_id>/adjuntar/', views_reportes.reporte_adjuntar, name='reporte_adjuntar'),
    path('reportes/<int:reporte_id>/mensajes/', views_reportes.reporte_mensajes_json, name='reporte_mensajes_json'),
    path('adjuntos/<int:reporte_id>/<str:nombre>', views_reportes.adjunto_archivo, name='reporte_adjunto_archivo'),
    path('comunidad/',          views_reportes.reportes_comunidad,  name='reportes_comunidad'),
    path('alertas/',            views_reportes.alertas_historial,   name='alertas_historial'),
    path('registro-manual/',    views_registro_manual.registro_manual, name='registro_manual'),
    path('alertas/export/',     views_reportes.alertas_export,      name='alertas_export'),
    path('alertas/<int:alerta_id>/estado/', views_reportes.alerta_cambiar_estado, name='alerta_cambiar_estado'),
    path('admin-reportes/',     views_reportes.admin_reportes,      name='admin_reportes'),
    path('admin-reportes/nuevos/', views_reportes.admin_reportes_nuevos, name='admin_reportes_nuevos'),
    path('admin-reportes/export/', views_reportes.admin_reportes_export, name='admin_reportes_export'),
    path('admin-reportes/<int:reporte_id>/actualizar/', views_reportes.admin_reporte_update, name='admin_reporte_update'),

    # ── Consumo por usuario y por zona para el admin (PB032) ──
    path('admin-consumo/',      views_consumo_admin.admin_consumo,          name='admin_consumo'),
    path('admin-consumo/exportar/', views_consumo_admin.admin_consumo_exportar, name='admin_consumo_exportar'),
    path('admin-consumo/vivienda/<int:id_vivienda>/', views_consumo_admin.admin_consumo_usuario,
         name='admin_consumo_usuario'),

    # ── Gotita, la asistente ──
    path('asistente/turno/',    asistente.turno_web,              name='asistente_turno'),
    path('asistente/avisos/',   asistente.avisos_web,             name='asistente_avisos'),
    path('asistente/voz/',      asistente.voz_web,                name='asistente_voz'),
    path('asistente/dictado/',  asistente.dictado_web,            name='asistente_dictado'),
    path('asistente/conversaciones/', asistente.conversaciones_web, name='asistente_conversaciones'),
    path('asistente/conversaciones/<int:conversacion_id>/', asistente.conversacion_web,
         name='asistente_conversacion'),
]