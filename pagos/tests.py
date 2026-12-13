from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from pagos.access import suscripcion_vigente, tema_es_accesible, tiene_acceso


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
        self.assertRedirects(resp, reverse('dashboard'))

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
