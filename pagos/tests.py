import json
import os
import tempfile
import time
from datetime import timedelta
from unittest.mock import patch

import requests
from django.contrib.auth.models import AnonymousUser, User
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from pagos.access import suscripcion_vigente, tema_es_accesible, tiene_acceso
from pagos.geo import GEOIP_DIAS_AVISO_DESACTUALIZADO, _obtener_ip_cliente, _pais_desde_ip, geoip_info, resolver_region
from pagos.models import CompraIndividual, EventoPago, Plan, Suscripcion
from pagos.providers import _referencia, consultar_con_reintento, parsear_referencia
from pagos.webhooks import (
    _aplicar_evento_mercadopago, _aplicar_evento_paypal, _resolver_curso_codigo,
    sincronizar_suscripcion_mercadopago, sincronizar_suscripcion_paypal,
)


class AccesoSuperusuarioTests(TestCase):
    """
    Bypass de superusuario en tiene_acceso() -- ver el comentario grande en
    access.py sobre por qué vive ahí (único lugar que decide acceso) y no en
    cada vista/view por separado. Unit tests directos sobre la función, no a
    través de una vista -- el resto del gating (trainer/tests.py,
    CursosAccesoTests) ya prueba que el bypass realmente llega hasta las
    vistas reales.
    """

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(username='admin_bypass', password='x', is_superuser=True)
        cls.normal = User.objects.create_user(username='usuario_normal', password='x')

    def test_superusuario_tiene_acceso_sin_curso_ni_feature(self):
        self.assertTrue(tiene_acceso(self.admin))

    def test_superusuario_tiene_acceso_a_curso_pago_sin_comprar(self):
        from trainer.models import Curso
        curso = Curso.objects.create(nombre='Curso pago', codigo='curso-pago-bypass', es_gratuito=False)
        self.assertTrue(tiene_acceso(self.admin, curso=curso))
        # Control: el mismo curso, mismo chequeo, un usuario NO superusuario sin
        # compra/suscripción -- confirma que el bypass es lo que marca la diferencia,
        # no que tiene_acceso() se volvió permisivo en general.
        self.assertFalse(tiene_acceso(self.normal, curso=curso))

    def test_superusuario_tiene_acceso_a_feature_sin_suscripcion(self):
        from pagos.models import Feature
        feature = Feature.objects.create(codigo='feature-bypass-test', nombre='Feature de prueba')
        self.assertTrue(tiene_acceso(self.admin, feature=feature))
        self.assertFalse(tiene_acceso(self.normal, feature=feature))

    def test_superusuario_tema_es_accesible_sin_nada(self):
        from trainer.models import Curso, Grado, Tema
        curso = Curso.objects.create(nombre='Curso pago 2', codigo='curso-pago-bypass-2', es_gratuito=False)
        grado = Grado.objects.create(curso=curso, numero=0, titulo='Grado 0')
        tema = Tema.objects.create(grado=grado, titulo='Tema', slug='tema', es_muestra_gratuita=False)
        self.assertTrue(tema_es_accesible(self.admin, tema))
        self.assertFalse(tema_es_accesible(self.normal, tema))

    def test_usuario_anonimo_no_activa_el_bypass(self):
        from django.contrib.auth.models import AnonymousUser
        self.assertFalse(tiene_acceso(AnonymousUser()))


class SuscripcionVigenteTests(TestCase):
    """
    suscripcion_vigente(usuario) -- extraída de adentro de tiene_acceso() (antes
    era una consulta inline que se descartaba después de leer el Plan). Mismo
    criterio de "vigente" en los dos lugares: fecha_fin_periodo_actual >= ahora,
    nunca Suscripcion.estado. tiene_acceso() sigue dando los mismos resultados
    de siempre -- eso ya lo cubren AccesoSuperusuarioTests y
    MidiArmoniaAccesoYEndpointTests/CursosAccesoTests en trainer/tests.py, acá
    solo se prueba la función nueva en sí.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username='suscripcion_vigente_test', password='x')

    def _crear_plan(self, codigo='plan-test-vigente'):
        from pagos.models import Plan
        return Plan.objects.create(codigo=codigo, nombre='Plan de prueba', precio_ars=0, precio_usd=0)

    def test_sin_ninguna_suscripcion_devuelve_none(self):
        self.assertIsNone(suscripcion_vigente(self.user))

    def test_con_suscripcion_vigente_la_devuelve(self):
        from pagos.models import Suscripcion
        from django.utils import timezone
        import datetime
        plan = self._crear_plan()
        sub = Suscripcion.objects.create(
            usuario=self.user, plan=plan, proveedor='mercadopago', id_externo='sub_vigente_1',
            moneda='ARS', precio_pagado=0, fecha_inicio=timezone.now(),
            fecha_fin_periodo_actual=timezone.now() + datetime.timedelta(days=10),
        )
        self.assertEqual(suscripcion_vigente(self.user), sub)

    def test_con_suscripcion_vencida_devuelve_none(self):
        from pagos.models import Suscripcion
        from django.utils import timezone
        import datetime
        plan = self._crear_plan()
        Suscripcion.objects.create(
            usuario=self.user, plan=plan, proveedor='mercadopago', id_externo='sub_vencida_1',
            moneda='ARS', precio_pagado=0, fecha_inicio=timezone.now() - datetime.timedelta(days=60),
            fecha_fin_periodo_actual=timezone.now() - datetime.timedelta(days=1),
        )
        self.assertIsNone(suscripcion_vigente(self.user))

    def test_estado_cancelada_no_importa_si_el_periodo_sigue_vigente(self):
        """Regla central del sitio: cancelar no corta el acceso -- fecha_fin_periodo_actual
        sigue siendo lo único que importa, Suscripcion.estado es solo diagnóstico."""
        from pagos.models import Suscripcion
        from django.utils import timezone
        import datetime
        plan = self._crear_plan()
        sub = Suscripcion.objects.create(
            usuario=self.user, plan=plan, proveedor='mercadopago', id_externo='sub_cancelada_vigente',
            moneda='ARS', precio_pagado=0, fecha_inicio=timezone.now() - datetime.timedelta(days=5),
            fecha_fin_periodo_actual=timezone.now() + datetime.timedelta(days=25),
            estado='cancelada', cancelada_en=timezone.now(),
        )
        self.assertEqual(suscripcion_vigente(self.user), sub)

    def test_con_dos_vigentes_devuelve_la_que_vence_mas_lejos(self):
        from pagos.models import Suscripcion
        from django.utils import timezone
        import datetime
        plan = self._crear_plan()
        Suscripcion.objects.create(
            usuario=self.user, plan=plan, proveedor='mercadopago', id_externo='sub_corta',
            moneda='ARS', precio_pagado=0, fecha_inicio=timezone.now(),
            fecha_fin_periodo_actual=timezone.now() + datetime.timedelta(days=5),
        )
        sub_larga = Suscripcion.objects.create(
            usuario=self.user, plan=plan, proveedor='mercadopago', id_externo='sub_larga',
            moneda='ARS', precio_pagado=0, fecha_inicio=timezone.now(),
            fecha_fin_periodo_actual=timezone.now() + datetime.timedelta(days=50),
        )
        self.assertEqual(suscripcion_vigente(self.user), sub_larga)

    def test_tiene_acceso_sigue_dando_los_mismos_resultados_tras_la_extraccion(self):
        """No es una prueba redundante con AccesoSuperusuarioTests: confirma
        específicamente que tiene_acceso() sigue usando la MISMA función nueva
        (no una copia que se desincronice), comparando contra ambos kwargs."""
        from pagos.models import Suscripcion, Feature
        from trainer.models import Curso
        from django.utils import timezone
        import datetime

        plan = self._crear_plan('plan-test-tiene-acceso')
        feature = Feature.objects.create(codigo='feature-test-vigente', nombre='Feature de prueba')
        plan.features.add(feature)
        curso = Curso.objects.create(nombre='Curso vigente test', codigo='curso-test-vigente', es_gratuito=False)

        self.assertFalse(tiene_acceso(self.user, feature=feature))
        self.assertFalse(tiene_acceso(self.user, curso=curso))

        Suscripcion.objects.create(
            usuario=self.user, plan=plan, proveedor='mercadopago', id_externo='sub_tiene_acceso',
            moneda='ARS', precio_pagado=0, fecha_inicio=timezone.now(),
            fecha_fin_periodo_actual=timezone.now() + datetime.timedelta(days=10),
        )
        self.assertTrue(tiene_acceso(self.user, feature=feature))
        # plan.incluye_todos_los_cursos es False por default -- sin eso, tener
        # la suscripción NO alcanza para un curso individual.
        self.assertFalse(tiene_acceso(self.user, curso=curso))


@override_settings(PAGOS_VENTAS_HABILITADAS=True)
class CheckoutIniciarPlanAntiDobleTests(TestCase):
    """
    checkout_iniciar_plan: mismo chequeo "ya tiene acceso, no inicies otro checkout" que
    checkout_iniciar_curso -- hallazgo real (ver CLAUDE.md): sin esto, un usuario con una
    suscripción vigente que vuelve a clickear "Elegir <plan>" creaba una segunda
    Preapproval/Subscription del lado del proveedor. No hay credenciales de MercadoPago/
    PayPal configuradas en este entorno de test -- eso es justamente lo que permite
    distinguir los dos casos sin mockear el proveedor: si el chequeo nuevo NO corta el
    flujo, la vista sigue de largo e intenta llamar al proveedor, lo que acá siempre
    termina en 'pagos no disponible' (503) por falta de configuración -- un 302 a
    'dashboard' en cambio confirma que se cortó ANTES de intentar nada con el proveedor.

    @override_settings(PAGOS_VENTAS_HABILITADAS=True) a nivel de clase: estos tests
    prueban el chequeo anti-doble, no el interruptor de ventas (ver
    PagosVentasHabilitadasTests más abajo para ese) -- sin esto, el interruptor
    (apagado por default) taparía el caso que de verdad se quiere probar acá.
    """

    @classmethod
    def setUpTestData(cls):
        from pagos.models import Plan
        cls.user = User.objects.create_user(username='checkout_plan_test', password='x')
        cls.plan = Plan.objects.create(codigo='plan-checkout-test', nombre='Plan de prueba', precio_ars=100, precio_usd=10)

    def test_con_suscripcion_vigente_no_inicia_otro_checkout(self):
        from pagos.models import Suscripcion
        from django.utils import timezone
        import datetime
        Suscripcion.objects.create(
            usuario=self.user, plan=self.plan, proveedor='mercadopago', id_externo='sub_anti_doble',
            moneda='ARS', precio_pagado=0, fecha_inicio=timezone.now(),
            fecha_fin_periodo_actual=timezone.now() + datetime.timedelta(days=10),
        )
        self.client.force_login(self.user)
        resp = self.client.get(f'/pagos/checkout/plan/{self.plan.codigo}/')
        self.assertRedirects(resp, reverse('planes'))

    def test_sin_suscripcion_sigue_de_largo_al_proveedor(self):
        self.client.force_login(self.user)
        resp = self.client.get(f'/pagos/checkout/plan/{self.plan.codigo}/')
        # Sin credenciales configuradas en este entorno, llegar hasta el proveedor
        # termina en "pagos no disponible" -- confirma que el chequeo nuevo NO
        # bloqueó a un usuario que de verdad no tiene ninguna suscripción.
        self.assertEqual(resp.status_code, 503)
        self.assertTemplateUsed(resp, 'pagos/checkout_no_disponible.html')

    def test_con_suscripcion_vencida_sigue_de_largo_al_proveedor(self):
        from pagos.models import Suscripcion
        from django.utils import timezone
        import datetime
        Suscripcion.objects.create(
            usuario=self.user, plan=self.plan, proveedor='mercadopago', id_externo='sub_anti_doble_vencida',
            moneda='ARS', precio_pagado=0, fecha_inicio=timezone.now() - datetime.timedelta(days=60),
            fecha_fin_periodo_actual=timezone.now() - datetime.timedelta(days=1),
        )
        self.client.force_login(self.user)
        resp = self.client.get(f'/pagos/checkout/plan/{self.plan.codigo}/')
        self.assertEqual(resp.status_code, 503)


class PagosVentasHabilitadasTests(TestCase):
    """
    PAGOS_VENTAS_HABILITADAS (setting, default False -- ver config/settings.py): mientras
    esté apagado, checkout_iniciar_plan/checkout_iniciar_curso tienen que devolver
    'pagos no disponible' SIEMPRE, incluso para un Plan/Curso perfectamente configurado
    (mercadopago_plan_id/paypal_plan_id cargados, activo=True) -- es justamente la prueba
    de que el interruptor corta ANTES de mirar esa configuración, no un efecto lateral de
    que falte.

    Confirmado con un mock de resolver_region(), no solo comparando el código de estado
    503 en los dos casos (que sería ambiguo -- en este entorno de test, SIN credenciales
    reales de proveedor, hasta con el switch prendido se termina en el mismo 503 por
    PagosNoConfiguradoError): con el switch apagado, resolver_region() nunca se llama
    (la vista cortó antes); con el switch prendido, sí se llama (la vista de verdad
    siguió de largo e intentó resolver proveedor/moneda).
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username='ventas_switch_test', password='x')
        from trainer.models import Curso
        cls.curso = Curso.objects.create(nombre='Curso switch test', codigo='curso-switch-test', es_gratuito=False, precio_ars=100, precio_usd=10)
        from pagos.models import Plan
        cls.plan = Plan.objects.create(
            codigo='plan-switch-configurado', nombre='Plan configurado', precio_ars=100, precio_usd=10,
            mercadopago_plan_id='mp-plan-123', paypal_plan_id='pp-plan-123',
        )

    def setUp(self):
        self.client.force_login(self.user)

    def test_plan_switch_apagado_no_disponible_sin_llegar_a_resolver_proveedor(self):
        with override_settings(PAGOS_VENTAS_HABILITADAS=False):
            with patch('pagos.views.resolver_region') as mock_resolver:
                resp = self.client.get(f'/pagos/checkout/plan/{self.plan.codigo}/')
        self.assertEqual(resp.status_code, 503)
        self.assertTemplateUsed(resp, 'pagos/checkout_no_disponible.html')
        mock_resolver.assert_not_called()

    def test_curso_switch_apagado_no_disponible_sin_llegar_a_resolver_proveedor(self):
        with override_settings(PAGOS_VENTAS_HABILITADAS=False):
            with patch('pagos.views.resolver_region') as mock_resolver:
                resp = self.client.get(f'/pagos/checkout/curso/{self.curso.codigo}/')
        self.assertEqual(resp.status_code, 503)
        self.assertTemplateUsed(resp, 'pagos/checkout_no_disponible.html')
        mock_resolver.assert_not_called()

    def test_plan_switch_encendido_si_llega_a_resolver_proveedor(self):
        with override_settings(PAGOS_VENTAS_HABILITADAS=True):
            with patch('pagos.views.resolver_region', return_value=('AR', 'ARS', 'mercadopago', 'AR')) as mock_resolver:
                self.client.get(f'/pagos/checkout/plan/{self.plan.codigo}/')
        mock_resolver.assert_called_once()

    def test_curso_switch_encendido_si_llega_a_resolver_proveedor(self):
        with override_settings(PAGOS_VENTAS_HABILITADAS=True):
            with patch('pagos.views.resolver_region', return_value=('AR', 'ARS', 'mercadopago', 'AR')) as mock_resolver:
                self.client.get(f'/pagos/checkout/curso/{self.curso.codigo}/')
        mock_resolver.assert_called_once()


@override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=True)
class PlanesPaginaTests(TestCase):
    """
    pagos/views.py:planes() -- comparación de planes, moneda resuelta, y estado real del
    usuario. Cubre exactamente lo pedido: interruptor de ventas apagado/encendido;
    usuario sin plan, con plan vigente y con plan vencido; ARS y USD; plan con y sin
    plan_id del proveedor.

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=True) a nivel de clase: estos
    tests usan ?region= para controlar deterministicamente qué moneda/proveedor resuelve
    la página (sin esto, un usuario común no superusuario ya no puede pisar la detección
    por IP -- ver ResolverRegionOverrideTests más abajo para ESE comportamiento en sí).
    Acá se prueba la lógica de la propia vista `planes`, no el gate del override.
    """

    @classmethod
    def setUpTestData(cls):
        from pagos.models import Plan
        cls.user = User.objects.create_user(username='planes_pagina_test', password='x')
        cls.staff = User.objects.create_user(username='planes_pagina_staff', password='x', is_staff=True)
        cls.plan_basico = Plan.objects.create(
            codigo='basico-planes-test', nombre='Básico', precio_ars=1000, precio_usd=5,
            incluye_todos_los_cursos=False,
            mercadopago_plan_id='mp-basico', paypal_plan_id='pp-basico',
        )
        cls.plan_pro = Plan.objects.create(
            codigo='pro-planes-test', nombre='Pro', precio_ars=2000, precio_usd=10,
            incluye_todos_los_cursos=True,
            mercadopago_plan_id='',  # sin configurar del lado de MercadoPago a propósito
            paypal_plan_id='pp-pro',
        )

    def setUp(self):
        self.client.force_login(self.user)

    def _get(self, region=None):
        url = reverse('planes')
        if region:
            url += f'?region={region}'
        return self.client.get(url)

    # --- Interruptor de ventas ---

    def test_switch_apagado_todos_los_planes_no_disponibles_aunque_tengan_plan_id(self):
        with override_settings(PAGOS_VENTAS_HABILITADAS=False):
            resp = self._get(region='AR')
        datos = {d['plan'].codigo: d for d in resp.context['planes_data']}
        # plan_basico SÍ tiene mercadopago_plan_id -- igual tiene que dar 'disponible': False.
        self.assertFalse(datos[self.plan_basico.codigo]['disponible'])
        self.assertFalse(datos[self.plan_pro.codigo]['disponible'])
        self.assertNotContains(resp, 'Elegir')

    def test_switch_encendido_plan_con_plan_id_disponible_el_otro_no(self):
        with override_settings(PAGOS_VENTAS_HABILITADAS=True):
            resp = self._get(region='AR')
        datos = {d['plan'].codigo: d for d in resp.context['planes_data']}
        self.assertTrue(datos[self.plan_basico.codigo]['disponible'])  # tiene mercadopago_plan_id
        self.assertFalse(datos[self.plan_pro.codigo]['disponible'])  # mercadopago_plan_id vacío
        self.assertContains(resp, 'Elegir')

    # --- Estado del usuario ---

    @override_settings(PAGOS_VENTAS_HABILITADAS=True)
    def test_usuario_sin_plan_ve_elegir_o_proximamente_nunca_tu_plan_actual(self):
        resp = self._get(region='AR')
        self.assertIsNone(resp.context['suscripcion'])
        self.assertNotContains(resp, 'Tu plan actual')
        for d in resp.context['planes_data']:
            self.assertFalse(d['es_actual'])

    @override_settings(PAGOS_VENTAS_HABILITADAS=True)
    def test_usuario_con_plan_vigente_ve_tu_plan_actual_y_vence_el(self):
        from pagos.models import Suscripcion
        from django.utils import timezone
        import datetime
        Suscripcion.objects.create(
            usuario=self.user, plan=self.plan_pro, proveedor='mercadopago', id_externo='sub_planes_vigente',
            moneda='ARS', precio_pagado=0, fecha_inicio=timezone.now(),
            fecha_fin_periodo_actual=timezone.now() + datetime.timedelta(days=10),
        )
        resp = self._get(region='AR')
        self.assertIsNotNone(resp.context['suscripcion'])
        self.assertContains(resp, 'Tu plan actual')
        self.assertContains(resp, 'Vence el')
        # El OTRO plan (Básico) no debe ofrecer "Elegir" -- muestra el mailto/texto de
        # cambio de plan en su lugar (upgrade/downgrade fuera de la v1).
        datos = {d['plan'].codigo: d for d in resp.context['planes_data']}
        self.assertTrue(datos[self.plan_pro.codigo]['es_actual'])
        self.assertFalse(datos[self.plan_basico.codigo]['es_actual'])
        self.assertContains(resp, 'Para cambiar de plan')

    @override_settings(PAGOS_VENTAS_HABILITADAS=True)
    def test_usuario_con_plan_vencido_se_trata_como_sin_plan(self):
        from pagos.models import Suscripcion
        from django.utils import timezone
        import datetime
        Suscripcion.objects.create(
            usuario=self.user, plan=self.plan_pro, proveedor='mercadopago', id_externo='sub_planes_vencida',
            moneda='ARS', precio_pagado=0, fecha_inicio=timezone.now() - datetime.timedelta(days=60),
            fecha_fin_periodo_actual=timezone.now() - datetime.timedelta(days=1),
        )
        resp = self._get(region='AR')
        self.assertIsNone(resp.context['suscripcion'])
        self.assertNotContains(resp, 'Tu plan actual')
        self.assertNotContains(resp, 'Para cambiar de plan')

    # --- Moneda ---

    @override_settings(PAGOS_VENTAS_HABILITADAS=True)
    def test_region_ar_muestra_precio_en_ars(self):
        resp = self._get(region='AR')
        self.assertEqual(resp.context['moneda'], 'ARS')
        self.assertContains(resp, 'AR$ 1000')
        self.assertContains(resp, 'AR$ 2000')
        self.assertNotContains(resp, 'US$ 5')

    @override_settings(PAGOS_VENTAS_HABILITADAS=True)
    def test_region_other_muestra_precio_en_usd(self):
        resp = self._get(region='OTHER')
        self.assertEqual(resp.context['moneda'], 'USD')
        self.assertContains(resp, 'US$ 5')
        self.assertContains(resp, 'US$ 10')

    @override_settings(PAGOS_VENTAS_HABILITADAS=True)
    def test_disponibilidad_depende_del_proveedor_resuelto_no_solo_de_ventas_ok(self):
        """plan_pro tiene paypal_plan_id pero NO mercadopago_plan_id -- en región AR
        (mercadopago) no está disponible, en región OTHER (paypal) sí."""
        resp_ar = self._get(region='AR')
        datos_ar = {d['plan'].codigo: d for d in resp_ar.context['planes_data']}
        self.assertFalse(datos_ar[self.plan_pro.codigo]['disponible'])

        resp_other = self._get(region='OTHER')
        datos_other = {d['plan'].codigo: d for d in resp_other.context['planes_data']}
        self.assertTrue(datos_other[self.plan_pro.codigo]['disponible'])

    # --- mailto de PAGOS_EMAIL_CONTACTO ---

    @override_settings(PAGOS_VENTAS_HABILITADAS=True, PAGOS_EMAIL_CONTACTO='contacto@example.com')
    def test_con_email_contacto_configurado_muestra_mailto(self):
        from pagos.models import Suscripcion
        from django.utils import timezone
        import datetime
        Suscripcion.objects.create(
            usuario=self.user, plan=self.plan_pro, proveedor='mercadopago', id_externo='sub_planes_mailto',
            moneda='ARS', precio_pagado=0, fecha_inicio=timezone.now(),
            fecha_fin_periodo_actual=timezone.now() + datetime.timedelta(days=10),
        )
        resp = self._get(region='AR')
        self.assertContains(resp, 'mailto:contacto@example.com')

    @override_settings(PAGOS_VENTAS_HABILITADAS=True, PAGOS_EMAIL_CONTACTO='')
    def test_sin_email_contacto_no_rompe_y_no_muestra_mailto(self):
        from pagos.models import Suscripcion
        from django.utils import timezone
        import datetime
        Suscripcion.objects.create(
            usuario=self.user, plan=self.plan_pro, proveedor='mercadopago', id_externo='sub_planes_sin_mailto',
            moneda='ARS', precio_pagado=0, fecha_inicio=timezone.now(),
            fecha_fin_periodo_actual=timezone.now() + datetime.timedelta(days=10),
        )
        resp = self._get(region='AR')
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, 'mailto:')
        self.assertContains(resp, 'Para cambiar de plan, escribinos.')

    def test_anonimo_redirige_a_login(self):
        self.client.logout()
        resp = self._get()
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/login/', resp.url)

    @override_settings(PAGOS_VENTAS_HABILITADAS=True)
    def test_sin_ningun_plan_activo_muestra_mensaje_vacio(self):
        from pagos.models import Plan
        Plan.objects.all().delete()
        resp = self._get(region='AR')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(list(resp.context['planes_data']), [])
        self.assertContains(resp, 'Todavía no hay planes disponibles.')

    # --- Aviso staff de detección GeoIP no funcionando (point 4 del pedido de GeoIP,
    # más el ajuste posterior que distingue "nunca configurado" de "configurado pero el
    # paquete no se instaló bien") ---

    _GEOIP_ACTIVO = {'activo': True, 'ruta': '/x.mmdb', 'archivo_existe': True, 'paquete_disponible': True, 'edad_dias': 1, 'desactualizado': False}
    _GEOIP_NUNCA_CONFIGURADO = {'activo': False, 'ruta': None, 'archivo_existe': False, 'paquete_disponible': True, 'edad_dias': None, 'desactualizado': False}
    _GEOIP_ARCHIVO_SIN_PAQUETE = {'activo': False, 'ruta': '/x.mmdb', 'archivo_existe': True, 'paquete_disponible': False, 'edad_dias': 1, 'desactualizado': False}

    @override_settings(PAGOS_VENTAS_HABILITADAS=True)
    def test_staff_ve_aviso_generico_si_geoip_nunca_se_configuro(self):
        """GEOIP_DB_PATH no está configurada en este entorno de test -- geoip_info()
        ya devuelve 'activo': False sin necesidad de mockear nada."""
        self.client.force_login(self.staff)
        resp = self._get(region='AR')
        self.assertIsNotNone(resp.context['aviso_geoip_staff'])
        self.assertContains(resp, 'Aviso solo para staff')
        self.assertContains(resp, 'está inactiva')
        self.assertNotContains(resp, 'falta instalar')

    @override_settings(PAGOS_VENTAS_HABILITADAS=True)
    def test_staff_ve_aviso_especifico_si_archivo_existe_pero_falta_el_paquete(self):
        """Caso distinto, agregado a pedido: el archivo .mmdb está configurado y
        presente, pero el paquete geoip2 no se puede importar -- antes esto se
        confundía con 'inactivo' sin más; ahora el staff ve explícitamente cuál de
        las dos causas es."""
        self.client.force_login(self.staff)
        with patch('pagos.views.geoip_info', return_value=self._GEOIP_ARCHIVO_SIN_PAQUETE):
            resp = self._get(region='AR')
        self.assertIsNotNone(resp.context['aviso_geoip_staff'])
        self.assertContains(resp, 'Aviso solo para staff')
        self.assertContains(resp, 'falta instalar')

    @override_settings(PAGOS_VENTAS_HABILITADAS=True)
    def test_usuario_comun_nunca_ve_el_aviso_en_ningun_caso(self):
        """El aviso es exclusivamente para staff -- un usuario común jamás lo ve, sin
        importar la causa real de la falla (o si no hay falla)."""
        for mock_info in (self._GEOIP_NUNCA_CONFIGURADO, self._GEOIP_ARCHIVO_SIN_PAQUETE, self._GEOIP_ACTIVO):
            with patch('pagos.views.geoip_info', return_value=mock_info):
                resp = self._get(region='AR')
            self.assertIsNone(resp.context['aviso_geoip_staff'])
            self.assertNotContains(resp, 'Aviso solo para staff')

    @override_settings(PAGOS_VENTAS_HABILITADAS=True)
    def test_staff_no_ve_ningun_aviso_si_geoip_esta_activo(self):
        self.client.force_login(self.staff)
        with patch('pagos.views.geoip_info', return_value=self._GEOIP_ACTIVO):
            resp = self._get(region='AR')
        self.assertIsNone(resp.context['aviso_geoip_staff'])
        self.assertNotContains(resp, 'Aviso solo para staff')


class ObtenerIpClienteTests(TestCase):
    """
    pagos/geo.py:_obtener_ip_cliente() -- confirmado contra la documentación real de
    PythonAnywhere (https://help.pythonanywhere.com/pages/WebAppClientIPAddresses/):
    X-Real-IP lo pone el propio load balancer; de la lista de X-Forwarded-For (cliente
    primero, PythonAnywhere al final) solo el ÚLTIMO valor está garantizado. El bug real
    que esto reemplaza tomaba el PRIMER valor de X-Forwarded-For -- exactamente el que un
    cliente puede falsificar mandando su propio header.
    """

    def _request(self, headers=None, remote_addr=None):
        factory = RequestFactory()
        extra = {}
        if headers:
            extra.update(headers)
        if remote_addr:
            extra['REMOTE_ADDR'] = remote_addr
        return factory.get('/pagos/planes/', **extra)

    def test_usa_x_real_ip_cuando_esta_presente(self):
        request = self._request({'HTTP_X_REAL_IP': '200.1.2.3', 'HTTP_X_FORWARDED_FOR': '9.9.9.9'})
        self.assertEqual(_obtener_ip_cliente(request), '200.1.2.3')

    def test_sin_x_real_ip_usa_el_ultimo_valor_de_x_forwarded_for(self):
        request = self._request({'HTTP_X_FORWARDED_FOR': '9.9.9.9, 200.1.2.3'})
        self.assertEqual(_obtener_ip_cliente(request), '200.1.2.3')

    def test_x_forwarded_for_de_un_solo_valor(self):
        request = self._request({'HTTP_X_FORWARDED_FOR': '200.1.2.3'})
        self.assertEqual(_obtener_ip_cliente(request), '200.1.2.3')

    def test_sin_ningun_header_usa_remote_addr(self):
        request = self._request(remote_addr='200.1.2.3')
        self.assertEqual(_obtener_ip_cliente(request), '200.1.2.3')

    def test_cliente_no_puede_falsificar_su_ip_con_x_forwarded_for(self):
        """
        Ataque real: un cliente manda su PROPIO header X-Forwarded-For con una IP falsa
        (pretendiendo estar en Argentina, por ejemplo) ANTES de que llegue al load
        balancer de PythonAnywhere -- que a su vez agrega la IP real de conexión al
        final de la lista (comportamiento nginx estándar, $proxy_add_x_forwarded_for,
        y consistente con la garantía escrita de PythonAnywhere sobre "el último valor").
        El resultado tiene que ser la IP real (la última), nunca la que el cliente
        intentó colar primero.
        """
        ip_falsa_del_cliente = '1.1.1.1'
        ip_real_de_conexion = '200.1.2.3'
        request = self._request({'HTTP_X_FORWARDED_FOR': f'{ip_falsa_del_cliente}, {ip_real_de_conexion}'})
        ip_resuelta = _obtener_ip_cliente(request)
        self.assertEqual(ip_resuelta, ip_real_de_conexion)
        self.assertNotEqual(ip_resuelta, ip_falsa_del_cliente)


class ResolverRegionOverrideTests(TestCase):
    """
    El override manual ?region=AR/?region=OTHER solo debe respetarse para un
    superusuario, o para cualquiera si PAGOS_REGION_OVERRIDE_PERMITIDO (default False)
    está prendido -- un usuario común no puede elegir moneda/proveedor a mano. En este
    entorno de test no hay GEOIP_DB_PATH configurado, así que _pais_desde_ip() siempre
    devuelve None y la detección por IP siempre cae al default ('OTHER', 'USD',
    'paypal') -- eso es justo lo que permite distinguir los casos: si el override NO se
    respeta, el resultado es siempre ('OTHER', 'USD', 'paypal') sin importar qué diga
    ?region=; si SÍ se respeta, ?region=AR cambia el resultado a ('AR', 'ARS',
    'mercadopago').
    """

    @classmethod
    def setUpTestData(cls):
        cls.usuario_comun = User.objects.create_user(username='region_override_comun', password='x')
        cls.superusuario = User.objects.create_user(username='region_override_super', password='x', is_superuser=True)

    def _request(self, usuario, region):
        request = RequestFactory().get(f'/pagos/planes/?region={region}')
        request.user = usuario
        return request

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=False)
    def test_usuario_comun_con_setting_apagada_el_override_se_ignora(self):
        request = self._request(self.usuario_comun, 'AR')
        # pais_detectado (4to valor) queda en None -- sin GEOIP_DB_PATH configurado en
        # este entorno de test, _pais_desde_ip() siempre devuelve None, independiente
        # del override.
        self.assertEqual(resolver_region(request), ('OTHER', 'USD', 'paypal', None))

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=True)
    def test_usuario_comun_con_setting_prendida_el_override_funciona(self):
        request = self._request(self.usuario_comun, 'AR')
        self.assertEqual(resolver_region(request), ('AR', 'ARS', 'mercadopago', None))

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=False)
    def test_superusuario_el_override_funciona_aunque_la_setting_este_apagada(self):
        request = self._request(self.superusuario, 'AR')
        self.assertEqual(resolver_region(request), ('AR', 'ARS', 'mercadopago', None))

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=False)
    def test_usuario_anonimo_con_setting_apagada_el_override_se_ignora(self):
        request = RequestFactory().get('/pagos/planes/?region=AR')
        request.user = AnonymousUser()
        self.assertEqual(resolver_region(request), ('OTHER', 'USD', 'paypal', None))

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=False)
    def test_region_falsificada_por_header_x_forwarded_for_no_cambia_el_resultado_de_un_usuario_comun(self):
        """Combinación de los dos puntos: un usuario común, sin el setting de desarrollo,
        no puede torcer la región ni por ?region= ni mandando un X-Forwarded-For
        falsificado -- ambos caminos tienen que dar lo mismo que sin ningún intento."""
        request = RequestFactory().get(
            '/pagos/planes/?region=AR', HTTP_X_FORWARDED_FOR='1.2.3.4, 200.1.2.3',
        )
        request.user = self.usuario_comun
        self.assertEqual(resolver_region(request), ('OTHER', 'USD', 'paypal', None))


class ResolverRegionPaisTests(TestCase):
    """
    resolver_region() por país detectado (point 5 del pedido) -- mockeando
    _pais_desde_ip() directamente, porque este entorno de test no tiene un .mmdb real
    (GEOIP_DB_PATH sin configurar). AR -> ARS/mercadopago; cualquier otro país real ->
    USD/paypal; país no determinable (None, el caso real de "sin GEOIP_DB_PATH" o "IP no
    encontrada en la base") -> USD/paypal también -- ya era así, cubierto acá con un test
    explícito en vez de dar por sentado que seguía siéndolo.
    """

    def _request(self):
        request = RequestFactory().get('/pagos/planes/')
        request.user = AnonymousUser()
        return request

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=False)
    def test_pais_ar_resuelve_a_mercadopago(self):
        with patch('pagos.geo._pais_desde_ip', return_value='AR'):
            self.assertEqual(resolver_region(self._request()), ('AR', 'ARS', 'mercadopago', 'AR'))

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=False)
    def test_otro_pais_resuelve_a_paypal(self):
        with patch('pagos.geo._pais_desde_ip', return_value='FR'):
            self.assertEqual(resolver_region(self._request()), ('OTHER', 'USD', 'paypal', 'FR'))

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=False)
    def test_pais_no_determinable_resuelve_a_paypal(self):
        with patch('pagos.geo._pais_desde_ip', return_value=None):
            self.assertEqual(resolver_region(self._request()), ('OTHER', 'USD', 'paypal', None))


class AtribucionGeoipFooterTests(TestCase):
    """
    templates/base.html -- el link de atribución a DB-IP en el footer global (exigido
    por la licencia CC BY 4.0 de "IP to Country Lite", ver CLAUDE.md) solo debe aparecer
    cuando la base está realmente en uso (geoip_activo, pagos/context_processors.py) --
    nunca "porque el código ya lo sabe hacer" mientras no haya ningún dato de DB-IP
    siendo usado de verdad.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username='atribucion_geoip_test', password='x')

    def setUp(self):
        self.client.force_login(self.user)

    def test_sin_geoip_db_path_no_muestra_atribucion(self):
        resp = self.client.get(reverse('dashboard'))
        self.assertNotContains(resp, 'db-ip.com')

    def test_con_geoip_activo_muestra_atribucion(self):
        with patch('pagos.context_processors.geoip_info', return_value={'activo': True, 'ruta': '/x.mmdb', 'edad_dias': 1, 'desactualizado': False}):
            resp = self.client.get(reverse('dashboard'))
        self.assertContains(resp, 'db-ip.com')


class GeoipInfoTests(TestCase):
    """
    pagos/geo.py:geoip_info() -- el único lugar que decide si la base GeoIP está
    "activa" (archivo presente Y paquete geoip2 importable), consumido por el comando
    probar_geoip, el footer de atribución a DB-IP y el aviso staff de la página de
    planes. Comportamiento seguro (point 3 del pedido original): base ausente -> 'activo'
    False siempre, nunca una excepción, sea cual sea la causa (variable sin definir,
    variable apuntando a un archivo que no existe, o -- caso agregado a pedido -- archivo
    presente pero paquete no instalado correctamente).
    """

    def test_sin_geoip_db_path_definida(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('GEOIP_DB_PATH', None)
            info = geoip_info()
        # paquete_disponible es True en este entorno de test (geoip2 sí está instalado
        # acá) -- lo que importa es que 'activo' sea False igual, porque no hay archivo.
        self.assertEqual(info, {
            'activo': False, 'ruta': None, 'archivo_existe': False,
            'paquete_disponible': True, 'edad_dias': None, 'desactualizado': False,
        })

    def test_geoip_db_path_apunta_a_archivo_inexistente(self):
        ruta_falsa = os.path.join(tempfile.gettempdir(), 'dbip-country-lite-que-no-existe.mmdb')
        self.assertFalse(os.path.isfile(ruta_falsa))
        with patch.dict(os.environ, {'GEOIP_DB_PATH': ruta_falsa}):
            info = geoip_info()
        self.assertFalse(info['activo'])
        self.assertFalse(info['archivo_existe'])
        self.assertEqual(info['ruta'], ruta_falsa)

    def test_archivo_existente_y_reciente_no_esta_desactualizado(self):
        with tempfile.NamedTemporaryFile(suffix='.mmdb', delete=False) as f:
            ruta = f.name
        try:
            with patch.dict(os.environ, {'GEOIP_DB_PATH': ruta}):
                info = geoip_info()
            self.assertTrue(info['activo'])
            self.assertTrue(info['archivo_existe'])
            self.assertTrue(info['paquete_disponible'])
            self.assertEqual(info['ruta'], ruta)
            self.assertEqual(info['edad_dias'], 0)
            self.assertFalse(info['desactualizado'])
        finally:
            os.remove(ruta)

    def test_archivo_viejo_queda_marcado_desactualizado(self):
        with tempfile.NamedTemporaryFile(suffix='.mmdb', delete=False) as f:
            ruta = f.name
        try:
            hace_70_dias = time.time() - 70 * 86400
            os.utime(ruta, (hace_70_dias, hace_70_dias))
            with patch.dict(os.environ, {'GEOIP_DB_PATH': ruta}):
                info = geoip_info()
            self.assertTrue(info['activo'])
            self.assertGreater(info['edad_dias'], GEOIP_DIAS_AVISO_DESACTUALIZADO)
            self.assertTrue(info['desactualizado'])
        finally:
            os.remove(ruta)

    def test_archivo_existe_pero_paquete_no_se_puede_importar(self):
        """Caso agregado a pedido: GEOIP_DB_PATH apunta a un archivo real, pero geoip2
        no se puede importar (ej. una instalación rota con --no-deps en producción) --
        'activo' tiene que quedar en False igual, distinguible de 'archivo_existe'
        (True) para que el aviso staff pueda explicar la causa real."""
        with tempfile.NamedTemporaryFile(suffix='.mmdb', delete=False) as f:
            ruta = f.name
        try:
            with patch.dict(os.environ, {'GEOIP_DB_PATH': ruta}):
                with patch('pagos.geo._geoip2_disponible', return_value=False):
                    info = geoip_info()
            self.assertFalse(info['activo'])
            self.assertTrue(info['archivo_existe'])
            self.assertFalse(info['paquete_disponible'])
            self.assertIsNotNone(info['edad_dias'])
        finally:
            os.remove(ruta)


class PaisDesdeIpTests(TestCase):
    """
    pagos/geo.py:_pais_desde_ip() -- comportamiento seguro de punta a punta (point 3 del
    pedido original): tanto "base ausente" como "IP no resuelta dentro de una base
    activa" devuelven None, nunca una excepción -- son dos causas distintas del mismo
    resultado, probadas por separado para no asumir que una cubre a la otra. La base real
    (DB-IP Lite) no existe en este entorno de test, así que el caso "activa" se prueba
    mockeando geoip2.database.Reader directamente, no con un .mmdb real.
    """

    def test_sin_base_configurada_devuelve_none(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('GEOIP_DB_PATH', None)
            self.assertIsNone(_pais_desde_ip('200.1.2.3'))

    def test_archivo_existe_pero_falta_el_paquete_devuelve_none(self):
        with tempfile.NamedTemporaryFile(suffix='.mmdb', delete=False) as f:
            ruta = f.name
        try:
            with patch.dict(os.environ, {'GEOIP_DB_PATH': ruta}):
                with patch('pagos.geo._geoip2_disponible', return_value=False):
                    self.assertIsNone(_pais_desde_ip('200.1.2.3'))
        finally:
            os.remove(ruta)

    def test_base_activa_pero_ip_no_encontrada_devuelve_none(self):
        import geoip2.errors

        with tempfile.NamedTemporaryFile(suffix='.mmdb', delete=False) as f:
            ruta = f.name
        try:
            with patch.dict(os.environ, {'GEOIP_DB_PATH': ruta}):
                with patch('geoip2.database.Reader') as mock_reader_cls:
                    mock_reader = mock_reader_cls.return_value.__enter__.return_value
                    mock_reader.country.side_effect = geoip2.errors.AddressNotFoundError("no encontrada")
                    self.assertIsNone(_pais_desde_ip('127.0.0.1'))
        finally:
            os.remove(ruta)

    def test_base_activa_y_pais_encontrado(self):
        with tempfile.NamedTemporaryFile(suffix='.mmdb', delete=False) as f:
            ruta = f.name
        try:
            with patch.dict(os.environ, {'GEOIP_DB_PATH': ruta}):
                with patch('geoip2.database.Reader') as mock_reader_cls:
                    mock_reader = mock_reader_cls.return_value.__enter__.return_value
                    mock_reader.country.return_value.country.iso_code = 'AR'
                    self.assertEqual(_pais_desde_ip('200.1.2.3'), 'AR')
        finally:
            os.remove(ruta)


class ProbarGeoipCommandTests(TestCase):
    """
    python manage.py probar_geoip <ip> -- diagnóstico de consola para la base GeoIP
    (point 2 del pedido de GeoIP). Sale con código de salida distinto de cero cuando la
    base está inactiva o vieja, cero en el caso sano.
    """

    def _run(self, ip='200.1.2.3'):
        from io import StringIO
        from django.core.management import call_command
        salida = StringIO()
        try:
            call_command('probar_geoip', ip, stdout=salida, stderr=salida)
            codigo = 0
        except SystemExit as e:
            codigo = e.code
        return codigo, salida.getvalue()

    def test_base_inactiva_sale_con_error(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('GEOIP_DB_PATH', None)
            codigo, salida = self._run()
        self.assertNotEqual(codigo, 0)
        self.assertIn('INACTIVO', salida)
        self.assertNotIn('paquete geoip2', salida)

    def test_archivo_existe_pero_falta_paquete_lo_dice_explicitamente(self):
        """Caso agregado a pedido -- antes esto se reportaba como 'INACTIVO' sin más,
        igual que 'nunca configurado'; ahora el mensaje distingue la causa real."""
        with patch('pagos.management.commands.probar_geoip.geoip_info', return_value={
            'activo': False, 'ruta': '/x.mmdb', 'archivo_existe': True,
            'paquete_disponible': False, 'edad_dias': 1, 'desactualizado': False,
        }):
            codigo, salida = self._run()
        self.assertNotEqual(codigo, 0)
        self.assertIn('INACTIVO', salida)
        self.assertIn('paquete geoip2', salida)

    def test_base_activa_y_reciente_sale_sin_error(self):
        with patch('pagos.management.commands.probar_geoip.geoip_info', return_value={
            'activo': True, 'ruta': '/x.mmdb', 'edad_dias': 1, 'desactualizado': False,
        }):
            with patch('pagos.management.commands.probar_geoip._pais_desde_ip', return_value='AR'):
                codigo, salida = self._run()
        self.assertEqual(codigo, 0)
        self.assertIn('AR', salida)

    def test_base_vieja_avisa_y_sale_con_error(self):
        with patch('pagos.management.commands.probar_geoip.geoip_info', return_value={
            'activo': True, 'ruta': '/x.mmdb', 'edad_dias': 90, 'desactualizado': True,
        }):
            with patch('pagos.management.commands.probar_geoip._pais_desde_ip', return_value='AR'):
                codigo, salida = self._run()
        self.assertNotEqual(codigo, 0)
        self.assertIn('AVISO', salida)

    def test_ip_no_resuelta_se_informa_sin_romper(self):
        with patch('pagos.management.commands.probar_geoip.geoip_info', return_value={
            'activo': True, 'ruta': '/x.mmdb', 'edad_dias': 1, 'desactualizado': False,
        }):
            with patch('pagos.management.commands.probar_geoip._pais_desde_ip', return_value=None):
                codigo, salida = self._run()
        self.assertEqual(codigo, 0)
        self.assertIn('no se pudo resolver', salida)


class ProvidersReferenciaTests(TestCase):
    """
    pagos/providers.py:_referencia()/parsear_referencia() -- formato nuevo (con región/
    país, identificador SIEMPRE un ID numérico, nunca un codigo/slug -- ver el comentario
    grande sobre _RE_REFERENCIA_NUEVA) y tolerancia del formato viejo.
    """

    def test_round_trip_con_region_y_pais(self):
        referencia = _referencia(1, 'curso', 5, region_cobro='AR', pais_detectado='AR')
        self.assertEqual(parsear_referencia(referencia), (1, 'curso', '5', True, 'AR', 'AR'))

    def test_round_trip_sin_region_ni_pais(self):
        referencia = _referencia(1, 'plan', 2)
        self.assertEqual(parsear_referencia(referencia), (1, 'plan', '2', True, '', ''))

    def test_round_trip_region_other_pais_no_determinado(self):
        referencia = _referencia(42, 'plan', 7, region_cobro='OTHER', pais_detectado=None)
        self.assertEqual(parsear_referencia(referencia), (42, 'plan', '7', True, 'OTHER', ''))

    def test_formato_viejo_sigue_tolerado(self):
        """Nada real usó nunca este formato (cero transacciones existentes), pero se
        sigue tolerando -- identificador ya es el codigo, no un id, y es_id es False."""
        referencia = 'user:9|curso:teoria-musical-basica'
        self.assertEqual(parsear_referencia(referencia), (9, 'curso', 'teoria-musical-basica', False, '', ''))

    def test_formato_viejo_tipo_plan(self):
        referencia = 'user:3|plan:pro'
        self.assertEqual(parsear_referencia(referencia), (3, 'plan', 'pro', False, '', ''))

    def test_referencia_malformada_se_rechaza_sin_crear_nada(self):
        for referencia_mala in ('', 'basura', None, 'user:abc|curso:x', 'user:1|otracosa:x', 123):
            usuario_id, tipo, identificador, es_id, region, pais = parsear_referencia(referencia_mala)
            self.assertIsNone(usuario_id, referencia_mala)
            self.assertIsNone(tipo, referencia_mala)
            self.assertIsNone(identificador, referencia_mala)
            self.assertFalse(es_id, referencia_mala)
            self.assertEqual(region, '', referencia_mala)
            self.assertEqual(pais, '', referencia_mala)

    def test_sentinel_xx_nunca_se_confunde_con_un_pais_real(self):
        """'XX' es el sentinel de 'no determinado' -- un pais_detectado real jamás puede
        ser 'XX' (reservado en ISO 3166-1, nunca asignado a un país), así que no hay
        ambigüedad al decodificar de vuelta a ''."""
        referencia = _referencia(1, 'curso', 5, region_cobro='AR', pais_detectado=None)
        _, _, _, _, _, pais = parsear_referencia(referencia)
        self.assertEqual(pais, '')


class ProvidersReferenciaLongitudTests(TestCase):
    """
    Límites reales de cada proveedor (investigados en su documentación oficial, no
    asumidos) -- el test tiene que PASAR usando el PEOR CASO que el esquema permite, no
    un valor "razonable" elegido a mano:
      - MercadoPago external_reference: máximo 64 caracteres, solo [A-Za-z0-9_-]
        (confirmado leyendo la documentación real de Preferences -- "This field must be
        a maximum of 64 characters and may only contain numbers, letters, hyphens (-),
        and underscores (_)").
      - PayPal custom_id: Orders (curso) 255 caracteres/cualquier char; Subscriptions
        (plan) 127 caracteres/ASCII imprimible -- ambos más permisivos que MercadoPago en
        los dos ejes.
    El peor caso real de ESTE proyecto: usuario_id/objeto_id son BigAutoField (ver
    config/settings.py:DEFAULT_AUTO_FIELD) -- máximo 9223372036854775807, 19 dígitos.
    tipo más largo: 'curso' (5). region más larga: 'OTHER' (5). pais: siempre 2
    caracteres (ISO 3166-1 alpha-2, o el sentinel 'XX', también 2).
    """

    MAX_DIGITOS_BIGAUTOFIELD = len(str(2**63 - 1))  # 19

    def test_peor_caso_cabe_en_el_limite_de_mercadopago(self):
        usuario_id = int('9' * self.MAX_DIGITOS_BIGAUTOFIELD)
        objeto_id = int('9' * self.MAX_DIGITOS_BIGAUTOFIELD)
        referencia = _referencia(usuario_id, 'curso', objeto_id, region_cobro='OTHER', pais_detectado='AR')
        self.assertLessEqual(
            len(referencia), 64,
            f"la referencia en el peor caso real mide {len(referencia)} caracteres -- "
            "supera el límite de 64 de MercadoPago external_reference.",
        )
        # Charset: solo [A-Za-z0-9_-] -- MercadoPago rechaza cualquier otro carácter
        # (':'/'|' incluidos, que el formato viejo SÍ usaba).
        self.assertRegex(referencia, r'^[A-Za-z0-9_-]+$')

    def test_peor_caso_cabe_en_el_limite_de_paypal_subscriptions(self):
        usuario_id = int('9' * self.MAX_DIGITOS_BIGAUTOFIELD)
        objeto_id = int('9' * self.MAX_DIGITOS_BIGAUTOFIELD)
        referencia = _referencia(usuario_id, 'plan', objeto_id, region_cobro='OTHER', pais_detectado='AR')
        self.assertLessEqual(len(referencia), 127)

    def test_peor_caso_cabe_en_el_limite_de_paypal_orders(self):
        usuario_id = int('9' * self.MAX_DIGITOS_BIGAUTOFIELD)
        objeto_id = int('9' * self.MAX_DIGITOS_BIGAUTOFIELD)
        referencia = _referencia(usuario_id, 'curso', objeto_id, region_cobro='OTHER', pais_detectado='AR')
        self.assertLessEqual(len(referencia), 255)


class WebhookAuditoriaTests(TestCase):
    """
    Los webhooks reales (_aplicar_evento_mercadopago/_aplicar_evento_paypal) guardan
    pais_detectado/region_cobro en la Suscripcion/CompraIndividual que crean -- probado
    directo contra esas funciones (no contra la vista HTTP completa, que necesitaría
    mockear verificación de firma además de esto) con un `resource`/respuesta de API
    armado a mano, igual que haría el proveedor real.
    """

    @classmethod
    def setUpTestData(cls):
        from trainer.models import Curso
        from pagos.models import Plan
        cls.usuario = User.objects.create_user(username='webhook_auditoria_test', password='x')
        cls.plan = Plan.objects.create(codigo='plan-webhook-test', nombre='Plan', precio_ars=100, precio_usd=10)
        cls.curso_es = Curso.objects.create(nombre='Curso ES', codigo='curso-webhook-test', idioma='es', es_gratuito=False)
        cls.curso_en = Curso.objects.create(nombre='Curso EN', codigo='curso-webhook-test', idioma='en', es_gratuito=False)

    def test_mercadopago_payment_guarda_pais_y_region_en_compraindividual(self):
        referencia = _referencia(self.usuario.id, 'curso', self.curso_es.id, region_cobro='AR', pais_detectado='AR')
        with patch('pagos.webhooks.obtener_pago_mercadopago', return_value={
            'status': 'approved', 'external_reference': referencia, 'transaction_amount': 100,
        }):
            usuario, detalle = _aplicar_evento_mercadopago('payment', 'pago_test_1')
        self.assertEqual(usuario, self.usuario)
        compra = CompraIndividual.objects.get(usuario=self.usuario, curso_codigo='curso-webhook-test')
        self.assertEqual(compra.pais_detectado, 'AR')
        self.assertEqual(compra.region_cobro, 'AR')

    def test_mercadopago_preapproval_guarda_pais_y_region_en_suscripcion(self):
        referencia = _referencia(self.usuario.id, 'plan', self.plan.id, region_cobro='AR', pais_detectado='AR')
        with patch('pagos.webhooks.obtener_preapproval_mercadopago', return_value={
            'status': 'authorized', 'external_reference': referencia, 'auto_recurring': {'transaction_amount': 100},
        }):
            usuario, detalle = _aplicar_evento_mercadopago('subscription_preapproval', 'preap_test_1')
        self.assertEqual(usuario, self.usuario)
        sub = Suscripcion.objects.get(id_externo='preap_test_1')
        self.assertEqual(sub.pais_detectado, 'AR')
        self.assertEqual(sub.region_cobro, 'AR')

    def test_paypal_capture_guarda_pais_y_region_en_compraindividual(self):
        referencia = _referencia(self.usuario.id, 'curso', self.curso_es.id, region_cobro='OTHER', pais_detectado='FR')
        resource = {'custom_id': referencia, 'id': 'order_test_1', 'amount': {'value': '10.00'}}
        usuario, detalle = _aplicar_evento_paypal('PAYMENT.CAPTURE.COMPLETED', resource)
        self.assertEqual(usuario, self.usuario)
        compra = CompraIndividual.objects.get(usuario=self.usuario, curso_codigo='curso-webhook-test')
        self.assertEqual(compra.pais_detectado, 'FR')
        self.assertEqual(compra.region_cobro, 'OTHER')

    def test_paypal_subscription_activated_guarda_pais_y_region_en_suscripcion(self):
        # BILLING.SUBSCRIPTION.ACTIVATED ahora delega a sincronizar_suscripcion_paypal()
        # (ver el plan de renovaciones recurrentes), que hace su PROPIA consulta en vivo
        # en vez de leer el 'resource' inline del webhook -- de ahí el mock acá, antes
        # innecesario.
        referencia = _referencia(self.usuario.id, 'plan', self.plan.id, region_cobro='OTHER', pais_detectado='FR')
        resource = {'custom_id': referencia, 'id': 'sub_test_1'}
        with patch('pagos.webhooks.obtener_suscripcion_paypal', return_value={
            'status': 'ACTIVE', 'custom_id': referencia,
            'billing_info': {'next_billing_time': '2030-01-01T00:00:00Z'},
        }):
            usuario, detalle = _aplicar_evento_paypal('BILLING.SUBSCRIPTION.ACTIVATED', resource)
        self.assertEqual(usuario, self.usuario)
        sub = Suscripcion.objects.get(id_externo='sub_test_1')
        self.assertEqual(sub.pais_detectado, 'FR')
        self.assertEqual(sub.region_cobro, 'OTHER')

    def test_curso_id_de_cualquier_fila_de_idioma_resuelve_al_mismo_codigo(self):
        """Condición 1 del pedido: el id numérico que viaja en la referencia tiene que
        resolver al mismo Curso.codigo sin ambigüedad, sea cual sea la fila de idioma
        (es/en, mismo codigo) cuyo id se haya usado al armar la referencia. Prueba
        _resolver_curso_codigo() directo (no la cadena completa del webhook): comprar el
        mismo curso_codigo dos veces con el mismo usuario es, correctamente, un no-op por
        el unique_together('usuario', 'curso_codigo') -- eso probaría otra cosa, no esta
        resolución en sí."""
        self.assertNotEqual(self.curso_es.id, self.curso_en.id)  # confirma que son filas DISTINTAS
        for curso in (self.curso_es, self.curso_en):
            codigo, error = _resolver_curso_codigo(str(curso.id), es_id=True)
            self.assertIsNone(error)
            self.assertEqual(codigo, 'curso-webhook-test')

    def test_referencia_malformada_no_crea_compraindividual_ni_suscripcion(self):
        with patch('pagos.webhooks.obtener_pago_mercadopago', return_value={
            'status': 'approved', 'external_reference': 'esto no es una referencia valida', 'transaction_amount': 100,
        }):
            usuario, detalle = _aplicar_evento_mercadopago('payment', 'pago_test_malformado')
        self.assertIsNone(usuario)
        self.assertFalse(CompraIndividual.objects.filter(id_externo='pago_test_malformado').exists())

    def test_curso_id_inexistente_no_crea_compraindividual(self):
        """El Curso pudo haberse borrado entre el checkout y la llegada del webhook --
        nunca debe crashear, y nunca debe crear nada con un codigo inventado."""
        id_inexistente = 999999
        referencia = _referencia(self.usuario.id, 'curso', id_inexistente, region_cobro='AR', pais_detectado='AR')
        with patch('pagos.webhooks.obtener_pago_mercadopago', return_value={
            'status': 'approved', 'external_reference': referencia, 'transaction_amount': 100,
        }):
            usuario, detalle = _aplicar_evento_mercadopago('payment', 'pago_test_curso_inexistente')
        self.assertFalse(CompraIndividual.objects.filter(id_externo='pago_test_curso_inexistente').exists())
        self.assertIn('no existe', detalle)


class ComentariosTemplateNoFiltradosTests(TestCase):
    """
    Regresión: un comentario Django `{# ... #}` partido en varias líneas NO se parsea
    como comentario (el tag de una sola línea exige que abra y cierre en la misma
    línea -- ver la Internationalization section de CLAUDE.md) y su texto se renderiza
    tal cual, visible, en la página real. Esto pasó de verdad dos veces en esta etapa
    (templates/base.html -- el footer con la atribución a DB-IP -- y
    templates/pagos/checkout_retorno.html, ambos ya corregidos a `{% comment %}`), no
    es un riesgo hipotético.

    Renderiza las páginas principales (incluidas las tocadas en esta etapa) y falla si
    aparece `{#` o `#}` literal en el HTML devuelto -- cubre cualquier template nuevo
    con el mismo error, no solo los dos ya encontrados.
    """

    @classmethod
    def setUpTestData(cls):
        cls.usuario = User.objects.create_user(username='comentarios_test', password='x')

    def setUp(self):
        self.client.force_login(self.usuario)

    def _assert_sin_comentarios_filtrados(self, url_name, *args):
        resp = self.client.get(reverse(url_name, args=args) if args else reverse(url_name))
        contenido = resp.content.decode('utf-8', errors='replace')
        self.assertNotIn('{#', contenido, f"'{{#' visible en {url_name} -- un comentario Django no se está parseando como tal.")
        self.assertNotIn('#}', contenido, f"'#}}' visible en {url_name} -- un comentario Django no se está parseando como tal.")

    def test_dashboard_sin_comentarios_filtrados(self):
        self._assert_sin_comentarios_filtrados('dashboard')

    def test_planes_sin_comentarios_filtrados(self):
        self._assert_sin_comentarios_filtrados('planes')

    def test_cursos_list_sin_comentarios_filtrados(self):
        self._assert_sin_comentarios_filtrados('cursos_list')

    def test_biblioteca_list_sin_comentarios_filtrados(self):
        self._assert_sin_comentarios_filtrados('biblioteca_list')

    def test_midi_trainer_hub_sin_comentarios_filtrados(self):
        self._assert_sin_comentarios_filtrados('midi_trainer_hub')

    def test_checkout_retorno_sin_comentarios_filtrados(self):
        """El segundo caso real encontrado en esta etapa -- cubierto explícitamente,
        no solo por la cobertura genérica de arriba."""
        self._assert_sin_comentarios_filtrados('checkout_retorno')


class MenuUsuarioMiPlanTests(TestCase):
    """
    templates/base.html -- entrada "Mi plan" en el menú de usuario (junto a "Mi perfil"
    y "Salir"), agregada a pedido explícito. Enlaza a la página de planes existente, que
    ya muestra "Tu plan actual: X, vence el DD/MM" cuando hay suscripción vigente -- no
    agrega ninguna vista ni lógica nueva, solo el link. No toca la navbar principal (los
    5 links de `.navbar-gab__links`), solo el dropdown del avatar.
    """

    @classmethod
    def setUpTestData(cls):
        cls.usuario = User.objects.create_user(username='menu_mi_plan_test', password='x')

    def test_usuario_logueado_ve_el_link_mi_plan_a_la_pagina_de_planes(self):
        self.client.force_login(self.usuario)
        resp = self.client.get(reverse('dashboard'))
        self.assertContains(resp, 'Mi plan')
        self.assertContains(resp, reverse('planes'))

    def test_usuario_anonimo_no_ve_el_menu_de_usuario_en_absoluto(self):
        """El dropdown entero (incluido 'Mi plan') solo existe para un usuario
        logueado -- mismo gating que 'Mi perfil'/'Salir', nada nuevo que agregar acá."""
        resp = self.client.get(reverse('login'))
        self.assertNotContains(resp, 'Mi plan')


# ==============================================================================
# Renovaciones recurrentes: sincronizar_suscripcion_mercadopago()/_paypal(),
# subscription_authorized_payment / PAYMENT.SALE.COMPLETED / SUSPENDED / EXPIRED,
# idempotencia especial de MercadoPago, fallo de red con reintento, y el comando
# reconciliar_suscripciones. Ver "DISEÑO" en el plan de esta sesión para el porqué de
# cada regla probada acá.
# ==============================================================================

def _suscripcion_base(usuario, plan, proveedor, id_externo, estado='activa', dias_desde_inicio=5, dias_hasta_fin=25):
    ahora = timezone.now()
    return Suscripcion.objects.create(
        usuario=usuario, plan=plan, proveedor=proveedor, id_externo=id_externo, estado=estado,
        moneda='ARS' if proveedor == 'mercadopago' else 'USD',
        precio_pagado=plan.precio_ars if proveedor == 'mercadopago' else plan.precio_usd,
        fecha_inicio=ahora - timedelta(days=dias_desde_inicio),
        fecha_fin_periodo_actual=ahora + timedelta(days=dias_hasta_fin),
    )


class SincronizarSuscripcionMercadoPagoTests(TestCase):
    """sincronizar_suscripcion_mercadopago() es la única función que escribe
    estado/fecha_fin_periodo_actual a partir del estado real de una Preapproval -- la
    usan tanto el webhook subscription_preapproval/subscription_authorized_payment como
    el comando reconciliar_suscripciones."""

    @classmethod
    def setUpTestData(cls):
        cls.usuario = User.objects.create_user(username='sync_mp_test', password='x')
        cls.plan = Plan.objects.create(codigo='plan-sync-mp', nombre='Plan', precio_ars=100, precio_usd=10)

    def _referencia(self):
        return _referencia(self.usuario.id, 'plan', self.plan.id, region_cobro='AR', pais_detectado='AR')

    def test_crea_suscripcion_nueva_con_la_fecha_real_del_proveedor(self):
        with patch('pagos.webhooks.obtener_preapproval_mercadopago', return_value={
            'status': 'authorized', 'external_reference': self._referencia(),
            'next_payment_date': '2030-06-15T10:00:00.000-03:00',
            'auto_recurring': {'transaction_amount': 100},
        }):
            usuario, detalle, hubo_cambio = sincronizar_suscripcion_mercadopago('preap_nueva')
        self.assertEqual(usuario, self.usuario)
        self.assertTrue(hubo_cambio)
        sub = Suscripcion.objects.get(id_externo='preap_nueva')
        self.assertEqual(sub.estado, 'activa')
        self.assertEqual(sub.fecha_fin_periodo_actual.year, 2030)

    def test_extiende_cuando_next_payment_date_es_mas_lejano(self):
        sub = _suscripcion_base(self.usuario, self.plan, 'mercadopago', 'preap_extiende', dias_hasta_fin=5)
        fecha_mas_lejana = (timezone.now() + timedelta(days=35)).isoformat()
        with patch('pagos.webhooks.obtener_preapproval_mercadopago', return_value={
            'status': 'authorized', 'external_reference': self._referencia(),
            'next_payment_date': fecha_mas_lejana,
        }):
            usuario, detalle, hubo_cambio = sincronizar_suscripcion_mercadopago('preap_extiende')
        self.assertTrue(hubo_cambio)
        sub.refresh_from_db()
        self.assertGreater(sub.fecha_fin_periodo_actual, timezone.now() + timedelta(days=30))

    def test_nunca_achica_la_fecha_aunque_el_proveedor_informe_una_mas_vieja(self):
        """Regla de oro del diseño: una lectura vieja/fuera de orden (ej. un webhook
        reentregado tarde, cuya respuesta ya no refleja el estado más reciente) NUNCA
        puede recortar fecha_fin_periodo_actual por debajo de lo que ya estaba guardado."""
        sub = _suscripcion_base(self.usuario, self.plan, 'mercadopago', 'preap_no_achica', dias_hasta_fin=40)
        fecha_mas_vieja = (timezone.now() + timedelta(days=3)).isoformat()
        fecha_guardada_antes = sub.fecha_fin_periodo_actual
        with patch('pagos.webhooks.obtener_preapproval_mercadopago', return_value={
            'status': 'authorized', 'external_reference': self._referencia(),
            'next_payment_date': fecha_mas_vieja,
        }):
            usuario, detalle, hubo_cambio = sincronizar_suscripcion_mercadopago('preap_no_achica')
        self.assertFalse(hubo_cambio)
        sub.refresh_from_db()
        self.assertEqual(sub.fecha_fin_periodo_actual, fecha_guardada_antes)

    def test_sin_next_payment_date_no_toca_la_fecha(self):
        """Ej. tras cancelar: ya no hay 'próximo cobro' que informar -- la ausencia de
        fecha nunca se interpreta como 'cortar ahora'."""
        sub = _suscripcion_base(self.usuario, self.plan, 'mercadopago', 'preap_cancelada', estado='activa', dias_hasta_fin=20)
        fecha_antes = sub.fecha_fin_periodo_actual
        with patch('pagos.webhooks.obtener_preapproval_mercadopago', return_value={
            'status': 'cancelled', 'external_reference': self._referencia(), 'next_payment_date': None,
        }):
            usuario, detalle, hubo_cambio = sincronizar_suscripcion_mercadopago('preap_cancelada')
        self.assertTrue(hubo_cambio)  # el ESTADO sí cambia (activa -> cancelada)
        sub.refresh_from_db()
        self.assertEqual(sub.estado, 'cancelada')
        self.assertIsNotNone(sub.cancelada_en)
        self.assertEqual(sub.fecha_fin_periodo_actual, fecha_antes)

    def test_guardar_false_no_escribe_en_la_base(self):
        sub = _suscripcion_base(self.usuario, self.plan, 'mercadopago', 'preap_dry_run', dias_hasta_fin=5)
        estado_antes, fecha_antes = sub.estado, sub.fecha_fin_periodo_actual
        fecha_mas_lejana = (timezone.now() + timedelta(days=40)).isoformat()
        with patch('pagos.webhooks.obtener_preapproval_mercadopago', return_value={
            'status': 'authorized', 'external_reference': self._referencia(),
            'next_payment_date': fecha_mas_lejana,
        }):
            usuario, detalle, hubo_cambio = sincronizar_suscripcion_mercadopago('preap_dry_run', guardar=False)
        self.assertTrue(hubo_cambio)
        self.assertIn('->', detalle)
        sub.refresh_from_db()
        self.assertEqual(sub.estado, estado_antes)
        self.assertEqual(sub.fecha_fin_periodo_actual, fecha_antes)

    def test_fuera_de_orden_una_respuesta_vieja_tras_una_nueva_no_recorta(self):
        """Simula dos entregas de webhook fuera de orden: la más nueva (fecha lejana)
        llega primero, la más vieja (fecha cercana) llega después -- el resultado final
        tiene que reflejar siempre la fecha MÁS lejana vista hasta el momento."""
        _suscripcion_base(self.usuario, self.plan, 'mercadopago', 'preap_fuera_de_orden', dias_hasta_fin=1)
        fecha_lejana = (timezone.now() + timedelta(days=60)).isoformat()
        fecha_cercana = (timezone.now() + timedelta(days=10)).isoformat()

        with patch('pagos.webhooks.obtener_preapproval_mercadopago', return_value={
            'status': 'authorized', 'external_reference': self._referencia(), 'next_payment_date': fecha_lejana,
        }):
            sincronizar_suscripcion_mercadopago('preap_fuera_de_orden')
        with patch('pagos.webhooks.obtener_preapproval_mercadopago', return_value={
            'status': 'authorized', 'external_reference': self._referencia(), 'next_payment_date': fecha_cercana,
        }):
            sincronizar_suscripcion_mercadopago('preap_fuera_de_orden')

        sub = Suscripcion.objects.get(id_externo='preap_fuera_de_orden')
        self.assertGreater(sub.fecha_fin_periodo_actual, timezone.now() + timedelta(days=50))


class SincronizarSuscripcionPaypalTests(TestCase):
    """Mismas reglas que SincronizarSuscripcionMercadoPagoTests, para
    sincronizar_suscripcion_paypal()."""

    @classmethod
    def setUpTestData(cls):
        cls.usuario = User.objects.create_user(username='sync_pp_test', password='x')
        cls.plan = Plan.objects.create(codigo='plan-sync-pp', nombre='Plan', precio_ars=100, precio_usd=10)

    def _referencia(self):
        return _referencia(self.usuario.id, 'plan', self.plan.id, region_cobro='OTHER', pais_detectado='US')

    def test_crea_suscripcion_nueva_con_la_fecha_real_del_proveedor(self):
        with patch('pagos.webhooks.obtener_suscripcion_paypal', return_value={
            'status': 'ACTIVE', 'custom_id': self._referencia(),
            'billing_info': {'next_billing_time': '2030-06-15T10:00:00Z'},
        }):
            usuario, detalle, hubo_cambio = sincronizar_suscripcion_paypal('sub_nueva')
        self.assertEqual(usuario, self.usuario)
        self.assertTrue(hubo_cambio)
        sub = Suscripcion.objects.get(id_externo='sub_nueva')
        self.assertEqual(sub.estado, 'activa')
        self.assertEqual(sub.fecha_fin_periodo_actual.year, 2030)

    def test_nunca_achica_la_fecha(self):
        sub = _suscripcion_base(self.usuario, self.plan, 'paypal', 'sub_no_achica', dias_hasta_fin=40)
        fecha_antes = sub.fecha_fin_periodo_actual
        with patch('pagos.webhooks.obtener_suscripcion_paypal', return_value={
            'status': 'ACTIVE', 'custom_id': self._referencia(),
            'billing_info': {'next_billing_time': (timezone.now() + timedelta(days=3)).isoformat()},
        }):
            usuario, detalle, hubo_cambio = sincronizar_suscripcion_paypal('sub_no_achica')
        self.assertFalse(hubo_cambio)
        sub.refresh_from_db()
        self.assertEqual(sub.fecha_fin_periodo_actual, fecha_antes)

    def test_sin_next_billing_time_no_toca_la_fecha_pero_actualiza_estado(self):
        sub = _suscripcion_base(self.usuario, self.plan, 'paypal', 'sub_expirada', estado='activa', dias_hasta_fin=20)
        fecha_antes = sub.fecha_fin_periodo_actual
        with patch('pagos.webhooks.obtener_suscripcion_paypal', return_value={
            'status': 'EXPIRED', 'custom_id': self._referencia(), 'billing_info': {},
        }):
            usuario, detalle, hubo_cambio = sincronizar_suscripcion_paypal('sub_expirada')
        self.assertTrue(hubo_cambio)
        sub.refresh_from_db()
        self.assertEqual(sub.estado, 'expirada')
        self.assertEqual(sub.fecha_fin_periodo_actual, fecha_antes)


class EventosRenovacionMercadoPagoTests(TestCase):
    """subscription_authorized_payment (cada intento de cobro recurrente) y la
    idempotencia especial que necesita -- ver el comentario en
    pagos/webhooks.py:webhook_mercadopago()."""

    @classmethod
    def setUpTestData(cls):
        cls.usuario = User.objects.create_user(username='evento_renov_mp_test', password='x')
        cls.plan = Plan.objects.create(codigo='plan-evento-mp', nombre='Plan', precio_ars=100, precio_usd=10)

    def test_authorized_payment_approved_extiende_via_sincronizacion(self):
        sub = _suscripcion_base(self.usuario, self.plan, 'mercadopago', 'preap_cobro_1', dias_hasta_fin=2)
        referencia = _referencia(self.usuario.id, 'plan', self.plan.id)
        fecha_lejana = (timezone.now() + timedelta(days=33)).isoformat()
        with patch('pagos.webhooks.obtener_authorized_payment_mercadopago', return_value={
            'preapproval_id': 'preap_cobro_1', 'payment': {'status': 'approved'},
        }), patch('pagos.webhooks.obtener_preapproval_mercadopago', return_value={
            'status': 'authorized', 'external_reference': referencia, 'next_payment_date': fecha_lejana,
        }):
            usuario, detalle = _aplicar_evento_mercadopago('subscription_authorized_payment', 'authpay_1')
        self.assertEqual(usuario, self.usuario)
        sub.refresh_from_db()
        self.assertGreater(sub.fecha_fin_periodo_actual, timezone.now() + timedelta(days=30))

    def test_authorized_payment_rejected_corta_a_pago_fallido_sin_tocar_fecha(self):
        sub = _suscripcion_base(self.usuario, self.plan, 'mercadopago', 'preap_cobro_2', estado='activa', dias_hasta_fin=15)
        fecha_antes = sub.fecha_fin_periodo_actual
        with patch('pagos.webhooks.obtener_authorized_payment_mercadopago', return_value={
            'preapproval_id': 'preap_cobro_2', 'payment': {'status': 'rejected'},
        }):
            usuario, detalle = _aplicar_evento_mercadopago('subscription_authorized_payment', 'authpay_2')
        self.assertEqual(usuario, self.usuario)
        sub.refresh_from_db()
        self.assertEqual(sub.estado, 'pago_fallido')
        self.assertEqual(sub.fecha_fin_periodo_actual, fecha_antes)

    def test_authorized_payment_pending_no_hace_nada(self):
        sub = _suscripcion_base(self.usuario, self.plan, 'mercadopago', 'preap_cobro_3', estado='activa', dias_hasta_fin=15)
        estado_antes, fecha_antes = sub.estado, sub.fecha_fin_periodo_actual
        with patch('pagos.webhooks.obtener_authorized_payment_mercadopago', return_value={
            'preapproval_id': 'preap_cobro_3', 'payment': {'status': 'pending'},
        }):
            _aplicar_evento_mercadopago('subscription_authorized_payment', 'authpay_3')
        sub.refresh_from_db()
        self.assertEqual(sub.estado, estado_antes)
        self.assertEqual(sub.fecha_fin_periodo_actual, fecha_antes)

    def test_dedupe_normal_salta_un_subscription_preapproval_repetido(self):
        """Control -- el comportamiento de ANTES de este cambio sigue intacto para el
        resto de los tipos de evento: un id ya procesado SÍ se saltea."""
        referencia = _referencia(self.usuario.id, 'plan', self.plan.id)
        with patch('pagos.webhooks.verificar_firma_mercadopago', return_value=True), \
             patch('pagos.webhooks.obtener_preapproval_mercadopago', return_value={
                 'status': 'authorized', 'external_reference': referencia,
                 'next_payment_date': (timezone.now() + timedelta(days=30)).isoformat(),
             }):
            payload = {'type': 'subscription_preapproval', 'data': {'id': 'preap_dedupe_1'}}
            body = json.dumps(payload)
            resp1 = self.client.post(reverse('webhook_mercadopago'), data=body, content_type='application/json')
            resp2 = self.client.post(reverse('webhook_mercadopago'), data=body, content_type='application/json')
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(resp2.status_code, 200)
        eventos = EventoPago.objects.filter(proveedor='mercadopago', id_evento_externo='preap_dedupe_1').order_by('creado_en')
        self.assertEqual(eventos.count(), 2)
        self.assertTrue(eventos[0].procesado_ok)
        self.assertFalse(eventos[1].procesado_ok)
        self.assertIn('duplicado', eventos[1].detalle)

    def test_authorized_payment_mismo_id_distinto_payment_status_no_se_saltea(self):
        """El hallazgo central del punto 4 del diseño: subscription_authorized_payment
        reutiliza el MISMO id de evento (data.id) mientras ese cobro pasa de pendiente a
        aprobado -- el dedupe normal NO debe saltear la segunda entrega, o el cobro real
        nunca se aplicaría."""
        sub = _suscripcion_base(self.usuario, self.plan, 'mercadopago', 'preap_mismo_id', dias_hasta_fin=2)
        referencia = _referencia(self.usuario.id, 'plan', self.plan.id)
        fecha_lejana = (timezone.now() + timedelta(days=33)).isoformat()
        payload = {'type': 'subscription_authorized_payment', 'data': {'id': 'authpay_mismo_id'}}
        body = json.dumps(payload)

        with patch('pagos.webhooks.verificar_firma_mercadopago', return_value=True):
            with patch('pagos.webhooks.obtener_authorized_payment_mercadopago', return_value={
                'preapproval_id': 'preap_mismo_id', 'payment': {'status': 'pending'},
            }):
                resp1 = self.client.post(reverse('webhook_mercadopago'), data=body, content_type='application/json')
            self.assertEqual(resp1.status_code, 200)
            sub.refresh_from_db()
            self.assertEqual(sub.estado, 'activa')  # 'pending' no hace nada todavía

            with patch('pagos.webhooks.obtener_authorized_payment_mercadopago', return_value={
                'preapproval_id': 'preap_mismo_id', 'payment': {'status': 'approved'},
            }), patch('pagos.webhooks.obtener_preapproval_mercadopago', return_value={
                'status': 'authorized', 'external_reference': referencia, 'next_payment_date': fecha_lejana,
            }):
                resp2 = self.client.post(reverse('webhook_mercadopago'), data=body, content_type='application/json')

        self.assertEqual(resp2.status_code, 200)
        sub.refresh_from_db()
        self.assertGreater(sub.fecha_fin_periodo_actual, timezone.now() + timedelta(days=30))
        eventos = EventoPago.objects.filter(proveedor='mercadopago', id_evento_externo='authpay_mismo_id')
        self.assertEqual(eventos.count(), 2)
        self.assertTrue(all(e.procesado_ok for e in eventos))  # ninguna se saltea como duplicado

    def test_fallo_de_red_persistente_responde_error_y_no_200(self):
        """Punto 5 del diseño: si la consulta al proveedor sigue fallando después del
        reintento corto, el webhook responde un código de error real (nunca 200 sin
        procesar) para que MercadoPago reintente la notificación más tarde, y queda un
        EventoPago(requiere_atencion=True) para diagnóstico."""
        payload = {'type': 'subscription_preapproval', 'data': {'id': 'preap_fallo_red'}}
        body = json.dumps(payload)
        with patch('pagos.webhooks.verificar_firma_mercadopago', return_value=True), \
             patch('pagos.providers.time.sleep', return_value=None), \
             patch('pagos.webhooks.obtener_preapproval_mercadopago', side_effect=requests.exceptions.ConnectionError("sin conexión")):
            resp = self.client.post(reverse('webhook_mercadopago'), data=body, content_type='application/json')
        self.assertEqual(resp.status_code, 503)
        evento = EventoPago.objects.get(proveedor='mercadopago', id_evento_externo='preap_fallo_red')
        self.assertFalse(evento.procesado_ok)
        self.assertTrue(evento.requiere_atencion)
        self.assertFalse(Suscripcion.objects.filter(id_externo='preap_fallo_red').exists())

    def test_consultar_con_reintento_se_recupera_en_el_segundo_intento(self):
        llamadas = {'n': 0}

        def funcion_inestable():
            llamadas['n'] += 1
            if llamadas['n'] == 1:
                raise requests.exceptions.ConnectionError("falla transitoria")
            return 'ok'

        with patch('pagos.providers.time.sleep', return_value=None):
            resultado = consultar_con_reintento(funcion_inestable)
        self.assertEqual(resultado, 'ok')
        self.assertEqual(llamadas['n'], 2)


class EventosRenovacionPaypalTests(TestCase):
    """PAYMENT.SALE.COMPLETED (cobro recurrente exitoso), SUSPENDED y EXPIRED."""

    @classmethod
    def setUpTestData(cls):
        cls.usuario = User.objects.create_user(username='evento_renov_pp_test', password='x')
        cls.plan = Plan.objects.create(codigo='plan-evento-pp', nombre='Plan', precio_ars=100, precio_usd=10)

    def test_payment_sale_completed_extiende_via_sincronizacion(self):
        sub = _suscripcion_base(self.usuario, self.plan, 'paypal', 'sub_sale_1', dias_hasta_fin=2)
        referencia = _referencia(self.usuario.id, 'plan', self.plan.id)
        fecha_lejana = (timezone.now() + timedelta(days=31)).isoformat()
        resource = {'billing_agreement_id': 'sub_sale_1'}
        with patch('pagos.webhooks.obtener_suscripcion_paypal', return_value={
            'status': 'ACTIVE', 'custom_id': referencia, 'billing_info': {'next_billing_time': fecha_lejana},
        }):
            usuario, detalle = _aplicar_evento_paypal('PAYMENT.SALE.COMPLETED', resource)
        self.assertEqual(usuario, self.usuario)
        sub.refresh_from_db()
        self.assertGreater(sub.fecha_fin_periodo_actual, timezone.now() + timedelta(days=30))

    def test_payment_sale_completed_sin_billing_agreement_id_no_crashea(self):
        """Ej. un evento simulado desde el Webhooks Simulator de PayPal, que no lo
        completa -- ver CLAUDE.md."""
        usuario, detalle = _aplicar_evento_paypal('PAYMENT.SALE.COMPLETED', {})
        self.assertIsNone(usuario)
        self.assertIn('billing_agreement_id', detalle)

    def test_suspended_corta_a_pago_fallido_sin_tocar_fecha(self):
        sub = _suscripcion_base(self.usuario, self.plan, 'paypal', 'sub_suspendida', estado='activa', dias_hasta_fin=15)
        fecha_antes = sub.fecha_fin_periodo_actual
        referencia = _referencia(self.usuario.id, 'plan', self.plan.id)
        resource = {'custom_id': referencia, 'id': 'sub_suspendida'}
        usuario, detalle = _aplicar_evento_paypal('BILLING.SUBSCRIPTION.SUSPENDED', resource)
        self.assertEqual(usuario, self.usuario)
        sub.refresh_from_db()
        self.assertEqual(sub.estado, 'pago_fallido')
        self.assertEqual(sub.fecha_fin_periodo_actual, fecha_antes)

    def test_expired_marca_expirada_sin_tocar_fecha(self):
        sub = _suscripcion_base(self.usuario, self.plan, 'paypal', 'sub_expirada_evento', estado='activa', dias_hasta_fin=1)
        fecha_antes = sub.fecha_fin_periodo_actual
        referencia = _referencia(self.usuario.id, 'plan', self.plan.id)
        resource = {'custom_id': referencia, 'id': 'sub_expirada_evento'}
        usuario, detalle = _aplicar_evento_paypal('BILLING.SUBSCRIPTION.EXPIRED', resource)
        self.assertEqual(usuario, self.usuario)
        sub.refresh_from_db()
        self.assertEqual(sub.estado, 'expirada')
        self.assertEqual(sub.fecha_fin_periodo_actual, fecha_antes)

    def test_fallo_de_red_persistente_responde_error_y_no_200(self):
        referencia = _referencia(self.usuario.id, 'plan', self.plan.id)
        resource = {'billing_agreement_id': 'sub_fallo_red'}
        payload = {'event_type': 'PAYMENT.SALE.COMPLETED', 'id': 'evt_fallo_red', 'resource': resource}
        body = json.dumps(payload)
        with patch('pagos.webhooks.verificar_firma_paypal', return_value=True), \
             patch('pagos.providers.time.sleep', return_value=None), \
             patch('pagos.webhooks.obtener_suscripcion_paypal', side_effect=requests.exceptions.ConnectionError("sin conexión")):
            resp = self.client.post(reverse('webhook_paypal'), data=body, content_type='application/json')
        self.assertEqual(resp.status_code, 503)
        evento = EventoPago.objects.get(proveedor='paypal', id_evento_externo='evt_fallo_red')
        self.assertFalse(evento.procesado_ok)
        self.assertTrue(evento.requiere_atencion)


class ReconciliarSuscripcionesCommandTests(TestCase):
    """El comando reconciliar_suscripciones usa las mismas funciones de sincronización
    que los webhooks -- ver pagos/management/commands/reconciliar_suscripciones.py."""

    @classmethod
    def setUpTestData(cls):
        cls.usuario = User.objects.create_user(username='reconciliar_test', password='x')
        cls.plan = Plan.objects.create(codigo='plan-reconciliar', nombre='Plan', precio_ars=100, precio_usd=10)

    def test_dry_run_no_escribe_pero_reporta_el_cambio_y_sale_con_codigo_1(self):
        from io import StringIO
        from django.core.management import call_command

        sub = _suscripcion_base(self.usuario, self.plan, 'mercadopago', 'preap_comando_dry', dias_hasta_fin=2)
        fecha_antes = sub.fecha_fin_periodo_actual
        referencia = _referencia(self.usuario.id, 'plan', self.plan.id)
        fecha_lejana = (timezone.now() + timedelta(days=40)).isoformat()

        salida = StringIO()
        with patch('pagos.webhooks.obtener_preapproval_mercadopago', return_value={
            'status': 'authorized', 'external_reference': referencia, 'next_payment_date': fecha_lejana,
        }):
            with self.assertRaises(SystemExit) as ctx:
                call_command('reconciliar_suscripciones', '--dry-run', stdout=salida)
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn('dry-run', salida.getvalue())
        sub.refresh_from_db()
        self.assertEqual(sub.fecha_fin_periodo_actual, fecha_antes)  # NO escribió nada

    def test_corre_de_verdad_escribe_el_cambio_y_sale_con_codigo_1(self):
        from io import StringIO
        from django.core.management import call_command

        _suscripcion_base(self.usuario, self.plan, 'paypal', 'sub_comando_real', dias_hasta_fin=2)
        referencia = _referencia(self.usuario.id, 'plan', self.plan.id)
        fecha_lejana = (timezone.now() + timedelta(days=40)).isoformat()

        salida = StringIO()
        with patch('pagos.webhooks.obtener_suscripcion_paypal', return_value={
            'status': 'ACTIVE', 'custom_id': referencia, 'billing_info': {'next_billing_time': fecha_lejana},
        }):
            with self.assertRaises(SystemExit) as ctx:
                call_command('reconciliar_suscripciones', stdout=salida)
        self.assertEqual(ctx.exception.code, 1)
        sub = Suscripcion.objects.get(id_externo='sub_comando_real')
        self.assertGreater(sub.fecha_fin_periodo_actual, timezone.now() + timedelta(days=35))

    def test_sin_cambios_sale_con_codigo_0(self):
        from io import StringIO
        from django.core.management import call_command

        sub = _suscripcion_base(self.usuario, self.plan, 'mercadopago', 'preap_sin_cambios', dias_hasta_fin=40)
        referencia = _referencia(self.usuario.id, 'plan', self.plan.id)
        # El proveedor informa una fecha MÁS VIEJA que la ya guardada -- nunca-achicar
        # implica que esto no cuenta como "cambio" (ver SincronizarSuscripcionMercadoPagoTests).
        with patch('pagos.webhooks.obtener_preapproval_mercadopago', return_value={
            'status': 'authorized', 'external_reference': referencia,
            'next_payment_date': (timezone.now() + timedelta(days=3)).isoformat(),
        }):
            try:
                call_command('reconciliar_suscripciones', stdout=StringIO())
            except SystemExit:
                self.fail("no debería salir con código distinto de cero si no hubo cambios")
        sub.refresh_from_db()
        self.assertGreater(sub.fecha_fin_periodo_actual, timezone.now() + timedelta(days=35))

    def test_suscripcion_cancelada_se_excluye_no_consulta_al_proveedor(self):
        from io import StringIO
        from django.core.management import call_command

        _suscripcion_base(self.usuario, self.plan, 'mercadopago', 'preap_cancelada_excluida', estado='cancelada', dias_hasta_fin=10)
        with patch('pagos.webhooks.obtener_preapproval_mercadopago') as mock_get:
            call_command('reconciliar_suscripciones', stdout=StringIO())
        mock_get.assert_not_called()
