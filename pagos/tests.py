from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser, User
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from pagos.access import suscripcion_vigente, tema_es_accesible, tiene_acceso
from pagos.geo import _obtener_ip_cliente, resolver_region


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
            with patch('pagos.views.resolver_region', return_value=('AR', 'ARS', 'mercadopago')) as mock_resolver:
                self.client.get(f'/pagos/checkout/plan/{self.plan.codigo}/')
        mock_resolver.assert_called_once()

    def test_curso_switch_encendido_si_llega_a_resolver_proveedor(self):
        with override_settings(PAGOS_VENTAS_HABILITADAS=True):
            with patch('pagos.views.resolver_region', return_value=('AR', 'ARS', 'mercadopago')) as mock_resolver:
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
        self.assertEqual(resolver_region(request), ('OTHER', 'USD', 'paypal'))

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=True)
    def test_usuario_comun_con_setting_prendida_el_override_funciona(self):
        request = self._request(self.usuario_comun, 'AR')
        self.assertEqual(resolver_region(request), ('AR', 'ARS', 'mercadopago'))

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=False)
    def test_superusuario_el_override_funciona_aunque_la_setting_este_apagada(self):
        request = self._request(self.superusuario, 'AR')
        self.assertEqual(resolver_region(request), ('AR', 'ARS', 'mercadopago'))

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=False)
    def test_usuario_anonimo_con_setting_apagada_el_override_se_ignora(self):
        request = RequestFactory().get('/pagos/planes/?region=AR')
        request.user = AnonymousUser()
        self.assertEqual(resolver_region(request), ('OTHER', 'USD', 'paypal'))

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=False)
    def test_region_falsificada_por_header_x_forwarded_for_no_cambia_el_resultado_de_un_usuario_comun(self):
        """Combinación de los dos puntos: un usuario común, sin el setting de desarrollo,
        no puede torcer la región ni por ?region= ni mandando un X-Forwarded-For
        falsificado -- ambos caminos tienen que dar lo mismo que sin ningún intento."""
        request = RequestFactory().get(
            '/pagos/planes/?region=AR', HTTP_X_FORWARDED_FOR='1.2.3.4, 200.1.2.3',
        )
        request.user = self.usuario_comun
        self.assertEqual(resolver_region(request), ('OTHER', 'USD', 'paypal'))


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
            self.assertEqual(resolver_region(self._request()), ('AR', 'ARS', 'mercadopago'))

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=False)
    def test_otro_pais_resuelve_a_paypal(self):
        with patch('pagos.geo._pais_desde_ip', return_value='FR'):
            self.assertEqual(resolver_region(self._request()), ('OTHER', 'USD', 'paypal'))

    @override_settings(PAGOS_REGION_OVERRIDE_PERMITIDO=False)
    def test_pais_no_determinable_resuelve_a_paypal(self):
        with patch('pagos.geo._pais_desde_ip', return_value=None):
            self.assertEqual(resolver_region(self._request()), ('OTHER', 'USD', 'paypal'))
