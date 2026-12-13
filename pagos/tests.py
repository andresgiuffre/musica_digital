from django.contrib.auth.models import User
from django.test import TestCase

from pagos.access import tema_es_accesible, tiene_acceso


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
