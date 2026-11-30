"""Pruebas de PB029 (aviso "Reporte de Usuario" a los admins), PB061 (botón Atender) y PB060 (umbral de presión).

Supabase se simula en memoria con FakeSupabase (el mismo de las pruebas de ml_engine).
"""
from unittest import mock

from django.core.cache import cache, caches
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from App.api.authentication import MobileUser
from App.models import AjusteComunidad, Rol, Usuario
from ml_engine import tests as ml_tests
from ml_engine.leaks import realtime


def _supabase():
    return ml_tests.FakeSupabase(
        usuario=[
            {'id_usuario': 1, 'id_rol': 2, 'estado_usuario': 'true'},
            {'id_usuario': 2, 'id_rol': 2, 'estado_usuario': 'true'},
            {'id_usuario': 3, 'id_rol': 2, 'estado_usuario': 'false'},  # admin dado de baja: no se le avisa
            {'id_usuario': 40, 'id_rol': 1, 'estado_usuario': 'true'},
        ],
        reporte=[{'id_reporte': 900, 'id_usuario': 40, 'tipo_problema': 'fuga', 'estado': 'pendiente',
                  'descripcion': 'Fuga en la calle principal', 'fecha_reporte': '2026-11-29T10:00:00+00:00'}],
    )


@override_settings(REVALIDAR_SESION_SEGUNDOS=0)
class AvisosSprint4TestCase(TestCase):
    def setUp(self):
        cache.clear()
        caches['limites'].clear()
        realtime.reiniciar()
        self.addCleanup(realtime.reiniciar)
        self.supabase = _supabase()
        self.enterContext(mock.patch.dict(ml_tests.PRIMARY_KEYS, {'reporte': 'id_reporte'}))
        self.enterContext(self.supabase.patch())
        rol_user = Rol.objects.create(id_rol=1, nombre_rol='user')
        rol_admin = Rol.objects.create(id_rol=2, nombre_rol='admin')
        self.user = Usuario.objects.create_user(email='u@example.com', nombre='Ana', apellido='Lopez',
                                                password='password-segura', rol=rol_user, supabase_id=40)
        self.admin = Usuario.objects.create_user(email='a@example.com', nombre='Admin', apellido='Uno',
                                                 password='password-segura', rol=rol_admin, supabase_id=1)

    def tabla(self, nombre):
        return self.supabase.tables.get(nombre, [])


class ReporteNuevoAvisaAdminsTests(AvisosSprint4TestCase):
    datos = {'tipo_problema': 'fuga', 'descripcion': 'Fuga en la calle principal'}

    def aviso(self):
        (alerta,) = [a for a in self.tabla('alerta') if a['tipo_alerta'] == 'reporte_usuario']
        return alerta

    def test_reporte_web_avisa_a_cada_admin_activo(self):
        self.client.force_login(self.user)
        self.client.post(reverse('reportes_panel'), self.datos)
        alerta = self.aviso()
        self.assertEqual(alerta['datos_adicionales']['titulo'], 'Reporte de Usuario')
        destinos = sorted(n['id_usario_destino'] for n in self.tabla('notificacion') if n['id_alerta'] == alerta['id_alerta'])
        self.assertEqual(destinos, [1, 2])
        self.assertTrue(all(n['estado_visualizacion'] == 'no_leida' and n['canal_envio'] == 'dashboard'
                            for n in self.tabla('notificacion')))

    def test_reporte_desde_la_app_tambien_avisa(self):
        client = APIClient()
        client.force_authenticate(MobileUser({'id_usuario': 40, 'id_rol': 1}))
        response = client.post(reverse('mobile_reportes'), self.datos, format='multipart')
        self.assertEqual(response.status_code, 201)
        self.assertIn('Fuga en la calle principal', self.aviso()['mensaje'])

    def test_la_app_del_admin_recibe_el_titulo(self):
        self.client.force_login(self.user)
        self.client.post(reverse('reportes_panel'), self.datos)
        client = APIClient()
        client.force_authenticate(MobileUser({'id_usuario': 1, 'id_rol': 2}))
        with mock.patch('App.api.views_mobile_profile._avisos_de_sensores', return_value=[]), \
                mock.patch('App.preferencias.reporte_semanal'):
            avisos = client.get(reverse('mobile_notificaciones')).json()['avisos']
        self.assertIn('Reporte de Usuario', [a['titulo'] for a in avisos])

    def test_el_panel_web_del_admin_lo_muestra_y_el_usuario_no_puede_verlo(self):
        self.client.force_login(self.user)
        self.client.post(reverse('reportes_panel'), self.datos)
        self.assertEqual(self.client.get(reverse('admin_reportes_nuevos')).status_code, 403)
        self.client.force_login(self.admin)
        (aviso,) = self.client.get(reverse('admin_reportes_nuevos')).json()['reportes']
        self.assertEqual(aviso['titulo'], 'Reporte de Usuario')
        self.assertTrue(aviso['url'].startswith('/reportes/'))


class AtenderReporteTests(AvisosSprint4TestCase):
    def test_atender_desde_la_lista_pasa_a_en_proceso_y_vuelve_a_la_lista(self):
        self.client.force_login(self.admin)
        volver = reverse('admin_reportes') + '?estado=pendiente'
        response = self.client.post(reverse('admin_reporte_update', args=[900]),
                                    {'estado': 'en_proceso', 'volver': volver})
        self.assertRedirects(response, volver, fetch_redirect_response=False)
        self.assertEqual(self.tabla('reporte')[0]['estado'], 'en_proceso')

    def test_volver_no_acepta_otras_direcciones(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse('admin_reporte_update', args=[900]),
                                    {'estado': 'en_proceso', 'volver': 'https://otro-sitio.example/'})
        self.assertRedirects(response, reverse('reporte_detalle', args=[900]), fetch_redirect_response=False)

    def test_la_lista_muestra_atender_solo_en_pendientes(self):
        self.client.force_login(self.admin)
        with mock.patch('App.views_reportes._adjuntos_por_reporte', return_value={}):
            html = self.client.get(reverse('admin_reportes')).content.decode()
        self.assertIn('btn-atender', html)

    def test_atender_desde_la_app_y_avisa_al_autor(self):
        client = APIClient()
        client.force_authenticate(MobileUser({'id_usuario': 1, 'id_rol': 2}))
        response = client.post(reverse('mobile_reporte_atender', args=[900]))
        self.assertEqual(response.json()['estado'], 'en_proceso')
        self.assertEqual(self.tabla('reporte')[0]['estado'], 'en_proceso')
        self.assertIn(40, [n['id_usario_destino'] for n in self.tabla('notificacion')])

    def test_un_usuario_comun_no_puede_atender(self):
        client = APIClient()
        client.force_authenticate(MobileUser({'id_usuario': 40, 'id_rol': 1}))
        self.assertEqual(client.post(reverse('mobile_reporte_atender', args=[900])).status_code, 403)
        self.assertEqual(self.tabla('reporte')[0]['estado'], 'pendiente')


class UmbralPresionTests(AvisosSprint4TestCase):
    url = reverse('ml_engine:leak_pressure_threshold')

    @override_settings(LEAK_RT_PRESSURE_THRESHOLD_KPA=5.0)
    def test_el_admin_guarda_el_umbral_y_el_detector_lo_usa(self):
        client = APIClient()
        client.force_authenticate(self.admin)
        self.assertEqual(client.get(self.url).json()['umbral_kpa'], 5.0)
        self.assertEqual(client.post(self.url, {'umbral_kpa': 7.5}, format='json').json()['umbral_kpa'], 7.5)
        self.assertEqual(AjusteComunidad.objects.get(clave='umbral_presion_kpa').valor, 7.5)
        self.assertEqual(realtime.umbral_presion(), 7.5)

    def test_rechaza_valores_fuera_de_rango(self):
        client = APIClient()
        client.force_authenticate(self.admin)
        for malo in ('', 'abc', 0, -3, 9999):
            self.assertEqual(client.post(self.url, {'umbral_kpa': malo}, format='json').status_code, 400)
        self.assertFalse(AjusteComunidad.objects.exists())

    def test_un_usuario_comun_no_puede_cambiarlo(self):
        client = APIClient()
        client.force_authenticate(self.user)
        self.assertEqual(client.post(self.url, {'umbral_kpa': 7}, format='json').status_code, 403)
