from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from pagos.models import Suscripcion
from pagos.webhooks import sincronizar_suscripcion_mercadopago, sincronizar_suscripcion_paypal


class Command(BaseCommand):
    """
    Recorre las Suscripciones vigentes (o vencidas hace poco) y las sincroniza con el
    estado REAL del proveedor (MercadoPago/PayPal), usando exactamente las mismas
    funciones que llaman los webhooks (sincronizar_suscripcion_mercadopago()/_paypal()
    en pagos/webhooks.py) -- para recuperarse de webhooks perdidos (el escenario que
    motiva este comando: MercadoPago/PayPal reintentan una notificación fallida un
    número limitado de veces, no para siempre).

    Pensado para correr a mano o vía una tarea programada de PythonAnywhere (ej. diaria)
    -- mismo patrón Unix que reporte_eventos_fallidos: sale con código de salida
    distinto de cero si corrigió algo. Nota: las cuentas PythonAnywhere free creadas a
    partir del 15/01/2026 (08/01/2026 en la UE) no tienen NINGUNA tarea programada en el
    plan gratuito -- confirmar la fecha de alta de la cuenta real antes de asumir que
    esto se puede programar ahí: puede hacer falta correrlo a mano.
    """
    help = "Sincroniza Suscripciones vigentes/recién vencidas contra el estado real del proveedor. Sale con código 1 si corrigió algo."

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run', action='store_true',
            help="Consulta al proveedor y muestra qué cambiaría, sin escribir nada en la base.",
        )
        parser.add_argument(
            '--margen-dias', type=int, default=35,
            help=(
                "Incluye también Suscripciones cuyo período ya venció, hace como mucho N "
                "días (default 35) -- cubre una renovación recién perdida sin recorrer "
                "TODO el historial de Suscripciones viejas/abandonadas."
            ),
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        margen = options['margen_dias']
        corte = timezone.now() - timedelta(days=margen)

        # 'cancelada' se excluye a propósito: una Suscripcion cancelada no va a volver a
        # autorizarse/activarse sola del lado del proveedor, no hay nada que
        # reconciliar ahí -- consultar igual sería una llamada de red desperdiciada en
        # cada corrida. 'expirada'/'pago_fallido' SÍ se incluyen (dentro del margen):
        # un pago fallido puede resolverse en un reintento posterior del proveedor que
        # el webhook correspondiente no llegó a aplicar.
        qs = (
            Suscripcion.objects
            .filter(fecha_fin_periodo_actual__gte=corte)
            .exclude(estado='cancelada')
            .select_related('plan', 'usuario')
            .order_by('id')
        )
        total = qs.count()
        corregidas = 0
        con_error = 0

        for sus in qs:
            try:
                if sus.proveedor == 'mercadopago':
                    _, detalle, hubo_cambio = sincronizar_suscripcion_mercadopago(sus.id_externo, guardar=not dry_run)
                elif sus.proveedor == 'paypal':
                    _, detalle, hubo_cambio = sincronizar_suscripcion_paypal(sus.id_externo, guardar=not dry_run)
                else:
                    continue
            except Exception as e:
                con_error += 1
                self.stderr.write(self.style.WARNING(
                    f"Suscripcion id={sus.id} usuario={sus.usuario_id} ({sus.proveedor} {sus.id_externo}): "
                    f"error consultando al proveedor -- {e}"
                ))
                continue

            if hubo_cambio:
                corregidas += 1
                prefijo = "[dry-run] " if dry_run else ""
                # detalle ya trae el "antes -> después" de estado/fecha (ver
                # sincronizar_suscripcion_mercadopago()/_paypal() en pagos/webhooks.py).
                self.stdout.write(
                    f"{prefijo}Suscripcion id={sus.id} usuario={sus.usuario_id} plan={sus.plan.codigo} "
                    f"({sus.proveedor}): {detalle}"
                )

        self.stdout.write(
            f"Revisadas: {total}. {'Cambiarían' if dry_run else 'Corregidas'}: {corregidas}. Con error de consulta: {con_error}."
        )
        if corregidas or con_error:
            raise SystemExit(1)
