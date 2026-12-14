import json
import logging
from datetime import timedelta

import requests
from django.contrib.auth.models import User
from django.core.mail import mail_admins
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import EventoPago, Suscripcion, CompraIndividual, Plan
from .providers import (
    verificar_firma_mercadopago, verificar_firma_paypal, parsear_referencia,
    obtener_pago_mercadopago, obtener_preapproval_mercadopago,
    obtener_authorized_payment_mercadopago, obtener_suscripcion_paypal,
    consultar_con_reintento, PagosNoConfiguradoError,
)

logger = logging.getLogger(__name__)

# Fallback de ÚLTIMO RECURSO al CREAR una Suscripcion nueva, solo si el proveedor no
# informa ninguna fecha de próximo cobro en esa primera consulta (no debería pasar en la
# práctica -- una Preapproval 'authorized'/una Subscription 'ACTIVE' deberían traer
# next_payment_date/next_billing_time ya poblado -- pero antes que dejar
# fecha_fin_periodo_actual en "ahora mismo", que cortaría el acceso al instante). NUNCA
# se usa para actualizar una Suscripcion ya existente -- ahí la regla de oro es no tocar
# la fecha si el proveedor no informa una (ver sincronizar_suscripcion_mercadopago() /
# _paypal() más abajo). Reemplaza el viejo "sumar 30 días en cada renovación", que sí era
# la lógica principal antes de esta función -- ahora es solo la red de seguridad de un
# caso límite no confirmado en la práctica.
DIAS_PERIODO_SUSCRIPCION = 30

# Mapeo de estado del proveedor -> Suscripcion.estado. None significa "no tocar estado
# en una fila existente" (ej. 'pending' en MercadoPago, un estado transitorio del que no
# hace falta dejar rastro en el campo de solo-diagnóstico). 'paused' en MercadoPago se
# mapea a 'pago_fallido' -- documentado como diagnóstico únicamente (no confirmado
# contra la documentación oficial que un pago rechazado derive en 'paused' -- lo que SÍ
# está documentado es que tras 3 cuotas rechazadas MercadoPago cancela directamente, ver
# CLAUDE.md), se mantiene así ("queda como hoy") a pedido explícito.
_ESTADO_MERCADOPAGO_A_LOCAL = {
    'authorized': 'activa',
    'cancelled': 'cancelada',
    'paused': 'pago_fallido',
}
_ESTADO_PAYPAL_A_LOCAL = {
    'ACTIVE': 'activa',
    'SUSPENDED': 'pago_fallido',
    'CANCELLED': 'cancelada',
    'EXPIRED': 'expirada',
}


def _parsear_fecha_proveedor(valor):
    """
    Convierte next_payment_date (MercadoPago) / next_billing_time (PayPal) -- ISO 8601
    con offset en la práctica -- a un datetime aware de Django. Devuelve None si el
    valor viene vacío/ausente o no se puede parsear -- el caller NUNCA debe inventar una
    fecha en ese caso (ver la regla de oro en sincronizar_suscripcion_mercadopago() /
    _paypal() más abajo: sin fecha informada, no se toca fecha_fin_periodo_actual).
    """
    if not valor:
        return None
    try:
        dt = parse_datetime(valor)
    except (ValueError, TypeError):
        return None
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_default_timezone())
    return dt


def sincronizar_suscripcion_mercadopago(preapproval_id, guardar=True):
    """
    Función de sincronización ÚNICA para MercadoPago: hace un GET en vivo de la
    Preapproval y escribe estado/fecha_fin_periodo_actual a partir de su estado real
    (status, next_payment_date) -- nunca sumando días a mano. La llaman: el webhook
    subscription_preapproval (cualquier cambio de estado) y subscription_authorized_payment
    cuando payment.status=='approved' (ver _aplicar_evento_mercadopago() más abajo), y el
    comando reconciliar_suscripciones (con guardar=False para --dry-run).

    Regla de oro: NUNCA achica fecha_fin_periodo_actual -- toma siempre el máximo entre
    lo ya guardado y lo que el proveedor informa (next_payment_date). Si el proveedor no
    informa next_payment_date (ej. tras cancelar: ya no hay "próximo cobro"), la fecha
    queda intacta -- una lectura vieja/tardía nunca puede quitar acceso ya pagado.

    guardar=False calcula el resultado sin escribir en la base (usa consultar_con_reintento
    igual, SÍ pega contra la red real) -- nunca crea una Suscripcion nueva en ese modo,
    no tendría sentido simular una fila que no existe.

    Devuelve (usuario_o_None, detalle, hubo_cambio).
    """
    preap = consultar_con_reintento(obtener_preapproval_mercadopago, preapproval_id)
    status = preap.get('status')  # pending/authorized/paused/cancelled
    referencia = preap.get('external_reference', '')
    usuario_id, tipo, identificador, es_id, region_cobro, pais_detectado = parsear_referencia(referencia)
    if usuario_id is None or tipo != 'plan':
        return None, f"preapproval {preapproval_id}: referencia no reconocida ({referencia!r})", False
    try:
        usuario = User.objects.get(pk=usuario_id)
    except User.DoesNotExist:
        return None, f"preapproval {preapproval_id}: usuario {usuario_id} no existe", False
    plan, error = _resolver_plan(identificador, es_id)
    if error:
        return usuario, f"preapproval {preapproval_id}: {error}", False

    estado_local = _ESTADO_MERCADOPAGO_A_LOCAL.get(status)
    next_payment_date = _parsear_fecha_proveedor(preap.get('next_payment_date'))
    ahora = timezone.now()

    sus = Suscripcion.objects.filter(id_externo=preapproval_id).first()
    if sus is None:
        if not guardar:
            return usuario, f"preapproval {preapproval_id}: no existe todavía ninguna Suscripcion", False
        sus = Suscripcion(
            id_externo=preapproval_id, usuario=usuario, plan=plan, proveedor='mercadopago',
            estado=estado_local or 'activa', moneda='ARS',
            precio_pagado=preap.get('auto_recurring', {}).get('transaction_amount') or plan.precio_ars,
            fecha_inicio=ahora,
            fecha_fin_periodo_actual=next_payment_date or (ahora + timedelta(days=DIAS_PERIODO_SUSCRIPCION)),
            pais_detectado=pais_detectado, region_cobro=region_cobro,
        )
        sus.save()
        return usuario, f"preapproval {preapproval_id}: Suscripcion creada (status={status})", True

    nuevo_estado = estado_local if estado_local else sus.estado
    nueva_fecha = max(sus.fecha_fin_periodo_actual, next_payment_date) if next_payment_date else sus.fecha_fin_periodo_actual
    hubo_cambio = (nuevo_estado != sus.estado) or (nueva_fecha != sus.fecha_fin_periodo_actual)

    if not guardar:
        detalle = (
            f"preapproval {preapproval_id}: estado {sus.estado!r}->{nuevo_estado!r}, "
            f"fecha_fin_periodo_actual {sus.fecha_fin_periodo_actual.isoformat()}->{nueva_fecha.isoformat()}"
        ) if hubo_cambio else f"preapproval {preapproval_id}: sin cambios"
        return usuario, detalle, hubo_cambio

    if hubo_cambio:
        sus.estado = nuevo_estado
        sus.fecha_fin_periodo_actual = nueva_fecha
        campos = ['estado', 'fecha_fin_periodo_actual', 'actualizado_en']
        if nuevo_estado == 'cancelada' and sus.cancelada_en is None:
            sus.cancelada_en = ahora
            campos.append('cancelada_en')
        sus.save(update_fields=campos)
    return usuario, f"preapproval {preapproval_id}: sincronizada (status={status}, next_payment_date={preap.get('next_payment_date')!r})", hubo_cambio


def sincronizar_suscripcion_paypal(subscription_id, guardar=True):
    """Igual que sincronizar_suscripcion_mercadopago() pero para PayPal -- GET
    /v1/billing/subscriptions/{id}, status + billing_info.next_billing_time, misma
    regla de oro de nunca achicar fecha_fin_periodo_actual. Devuelve (usuario_o_None,
    detalle, hubo_cambio)."""
    sub = consultar_con_reintento(obtener_suscripcion_paypal, subscription_id)
    status = sub.get('status')
    referencia = sub.get('custom_id', '')
    usuario_id, tipo, identificador, es_id, region_cobro, pais_detectado = parsear_referencia(referencia)
    if usuario_id is None or tipo != 'plan':
        return None, f"subscription {subscription_id}: referencia no reconocida ({referencia!r})", False
    try:
        usuario = User.objects.get(pk=usuario_id)
    except User.DoesNotExist:
        return None, f"subscription {subscription_id}: usuario {usuario_id} no existe", False
    plan, error = _resolver_plan(identificador, es_id)
    if error:
        return usuario, f"subscription {subscription_id}: {error}", False

    estado_local = _ESTADO_PAYPAL_A_LOCAL.get(status)
    next_billing_time = _parsear_fecha_proveedor((sub.get('billing_info') or {}).get('next_billing_time'))
    ahora = timezone.now()

    sus = Suscripcion.objects.filter(id_externo=subscription_id).first()
    if sus is None:
        if not guardar:
            return usuario, f"subscription {subscription_id}: no existe todavía ninguna Suscripcion", False
        sus = Suscripcion(
            id_externo=subscription_id, usuario=usuario, plan=plan, proveedor='paypal',
            estado=estado_local or 'activa', moneda='USD', precio_pagado=plan.precio_usd,
            fecha_inicio=ahora,
            fecha_fin_periodo_actual=next_billing_time or (ahora + timedelta(days=DIAS_PERIODO_SUSCRIPCION)),
            pais_detectado=pais_detectado, region_cobro=region_cobro,
        )
        sus.save()
        return usuario, f"subscription {subscription_id}: Suscripcion creada (status={status})", True

    nuevo_estado = estado_local if estado_local else sus.estado
    nueva_fecha = max(sus.fecha_fin_periodo_actual, next_billing_time) if next_billing_time else sus.fecha_fin_periodo_actual
    hubo_cambio = (nuevo_estado != sus.estado) or (nueva_fecha != sus.fecha_fin_periodo_actual)

    if not guardar:
        detalle = (
            f"subscription {subscription_id}: estado {sus.estado!r}->{nuevo_estado!r}, "
            f"fecha_fin_periodo_actual {sus.fecha_fin_periodo_actual.isoformat()}->{nueva_fecha.isoformat()}"
        ) if hubo_cambio else f"subscription {subscription_id}: sin cambios"
        return usuario, detalle, hubo_cambio

    if hubo_cambio:
        sus.estado = nuevo_estado
        sus.fecha_fin_periodo_actual = nueva_fecha
        campos = ['estado', 'fecha_fin_periodo_actual', 'actualizado_en']
        if nuevo_estado == 'cancelada' and sus.cancelada_en is None:
            sus.cancelada_en = ahora
            campos.append('cancelada_en')
        sus.save(update_fields=campos)
    next_billing_raw = (sub.get('billing_info') or {}).get('next_billing_time')
    return usuario, f"subscription {subscription_id}: sincronizada (status={status}, next_billing_time={next_billing_raw!r})", hubo_cambio


def _alertar_fallo_webhook(proveedor, motivo, detalle):
    """
    mail_admins() envuelto en try/except -- un email roto (SMTP no configurado, ADMINS
    vacío, lo que sea) NUNCA debe poder romper la respuesta 200 del webhook. Ver
    "Visibilidad sobre webhooks fallidos" en el plan de esta sesión para la
    justificación completa: sin esto, un pago legítimo perdido por un bug propio de
    verificación de firma quedaría en silencio hasta que un usuario reclame.

    Sin rate-limiting deliberadamente por ahora -- revisión obligatoria a los 30 días de
    que este feature esté en producción (ver esa misma sección del plan y la nota
    pendiente en CLAUDE.md).
    """
    try:
        mail_admins(
            subject=f"[pagos] {proveedor}: {motivo}",
            message=detalle,
            fail_silently=False,
        )
    except Exception as e:
        logger.warning(f"pagos.webhooks: no se pudo enviar la alerta de mail_admins() -- {e}")


def _registrar_evento(usuario, proveedor, tipo_evento, id_evento_externo, payload, procesado_ok, requiere_atencion, detalle):
    EventoPago.objects.create(
        usuario=usuario, proveedor=proveedor, tipo_evento=tipo_evento,
        id_evento_externo=id_evento_externo, payload_raw=payload,
        procesado_ok=procesado_ok, requiere_atencion=requiere_atencion, detalle=detalle,
    )
    if requiere_atencion:
        _alertar_fallo_webhook(proveedor, detalle, json.dumps(payload, indent=2, ensure_ascii=False)[:2000])


def _ya_procesado(proveedor, tipo_evento, id_evento_externo):
    if not id_evento_externo:
        return False
    return EventoPago.objects.filter(
        proveedor=proveedor, tipo_evento=tipo_evento,
        id_evento_externo=id_evento_externo, procesado_ok=True,
    ).exists()


# Ver el comentario junto a webhook_mercadopago() que usa esto -- subscription_authorized_payment
# reutiliza el mismo id de evento a través de varias entregas reales con payment.status
# distinto (pendiente -> aprobado/rechazado), así que el dedupe normal por
# id_evento_externo tiene que saltearse para este tipo específico.
_EVENTOS_MERCADOPAGO_SIN_DEDUPE = {'subscription_authorized_payment'}


# ==============================================================================
# Resolución de identificador -> objeto real (compartida entre MercadoPago y PayPal)
# ==============================================================================

def _resolver_curso_codigo(identificador, es_id):
    """
    A partir de lo que parsear_referencia() devolvió para tipo='curso': si es_id, es el
    ID numérico de UNA fila puntual de Curso (la que se estaba viendo al iniciar el
    checkout, ver pagos/views.py:checkout_iniciar_curso) -- se resuelve a su codigo acá.
    Sin ambigüedad real aunque Curso tenga una fila por idioma compartiendo codigo
    (trainer/models.py): cualquier fila que comparta ese codigo devuelve el MISMO codigo
    al leerla, la elección de CUÁL fila usar ya quedó fija en el momento del checkout
    (la que `codigo=curso_codigo` resolvió con el idioma activo de esa request), no acá.
    Si no es_id (formato viejo), identificador YA es el codigo -- nada que resolver.
    Devuelve (codigo, error) -- error es None si se resolvió bien.
    """
    if not es_id:
        return identificador, None
    from trainer.models import Curso
    try:
        return Curso.objects.get(id=int(identificador)).codigo, None
    except (Curso.DoesNotExist, ValueError, TypeError):
        return None, f"curso id={identificador!r} no existe"


def _resolver_plan(identificador, es_id):
    """Mismo rol que _resolver_curso_codigo() pero para 'plan' -- Plan.codigo es unique,
    así que acá no hay ni siquiera la ambigüedad de idioma de Curso. Devuelve
    (Plan, error)."""
    try:
        if es_id:
            return Plan.objects.get(id=int(identificador)), None
        return Plan.objects.get(codigo=identificador), None
    except (Plan.DoesNotExist, ValueError, TypeError):
        return None, f"plan {identificador!r} no existe"


# ==============================================================================
# MercadoPago
# ==============================================================================

def _aplicar_evento_mercadopago(tipo_evento, id_evento_externo):
    """
    Devuelve (usuario, detalle). El webhook de MercadoPago en sí solo trae {type,
    data.id} -- hace falta consultar la API para status/external_reference/monto reales.

    Tipos manejados:
      - 'payment': compra de curso (pago único).
      - 'subscription_preapproval': cualquier cambio de estado de una Preapproval
        (alta/pausa/baja) -- delegado por completo a sincronizar_suscripcion_mercadopago(),
        que resuelve estado Y fecha_fin_periodo_actual juntos a partir del estado real
        de la Preapproval (status + next_payment_date), nunca sumando días a mano.
      - 'subscription_authorized_payment': cada intento de cobro recurrente de una
        suscripción ya activa. El mismo id de authorized_payment puede repetirse en
        varias entregas reales a medida que ese cobro cambia de estado (pendiente ->
        aprobado/rechazado, o reintentos) -- ver el dedupe especial para este tipo en
        webhook_mercadopago() más abajo. payment.status=='approved' sincroniza (extiende
        el período); 'rejected'/'cancelled' corta a pago_fallido sin tocar la fecha (el
        acceso ya pagado no se recorta, solo deja de extenderse); cualquier otro status
        (ej. 'pending', mientras el cobro todavía se está procesando) no hace nada.
    """
    if tipo_evento == 'payment':
        pago = consultar_con_reintento(obtener_pago_mercadopago, id_evento_externo)
        status = pago.get('status')
        referencia = pago.get('external_reference', '')
        usuario_id, tipo, identificador, es_id, region_cobro, pais_detectado = parsear_referencia(referencia)
        if usuario_id is None:
            return None, f"payment {id_evento_externo}: referencia no reconocida ({referencia!r})"
        try:
            usuario = User.objects.get(pk=usuario_id)
        except User.DoesNotExist:
            return None, f"payment {id_evento_externo}: usuario {usuario_id} no existe"

        if tipo == 'curso' and status == 'approved':
            codigo, error = _resolver_curso_codigo(identificador, es_id)
            if error:
                return usuario, f"payment {id_evento_externo}: {error}"
            CompraIndividual.objects.get_or_create(
                usuario=usuario, curso_codigo=codigo,
                defaults={
                    'proveedor': 'mercadopago', 'id_externo': id_evento_externo,
                    'moneda': 'ARS', 'precio_pagado': pago.get('transaction_amount', 0),
                    'pais_detectado': pais_detectado, 'region_cobro': region_cobro,
                },
            )
            return usuario, f"CompraIndividual creada/existente: {codigo}"
        return usuario, f"payment {id_evento_externo}: status={status}, sin efecto (no aprobado o no es compra de curso)"

    if tipo_evento == 'subscription_preapproval':
        usuario, detalle, _ = sincronizar_suscripcion_mercadopago(id_evento_externo)
        return usuario, detalle

    if tipo_evento == 'subscription_authorized_payment':
        pago = consultar_con_reintento(obtener_authorized_payment_mercadopago, id_evento_externo)
        preapproval_id = pago.get('preapproval_id', '')
        estado_pago = (pago.get('payment') or {}).get('status')
        if not preapproval_id:
            return None, f"authorized_payment {id_evento_externo}: sin preapproval_id en la respuesta"

        if estado_pago == 'approved':
            usuario, detalle, _ = sincronizar_suscripcion_mercadopago(preapproval_id)
            return usuario, f"authorized_payment {id_evento_externo} aprobado -- {detalle}"

        sus = Suscripcion.objects.filter(id_externo=preapproval_id).first()
        if estado_pago in ('rejected', 'cancelled'):
            if sus is not None:
                sus.estado = 'pago_fallido'
                sus.save(update_fields=['estado', 'actualizado_en'])
            return (
                (sus.usuario if sus else None),
                f"authorized_payment {id_evento_externo}: pago {estado_pago}, estado=pago_fallido (fecha_fin_periodo_actual sin tocar)",
            )
        return (
            (sus.usuario if sus else None),
            f"authorized_payment {id_evento_externo}: payment.status={estado_pago!r}, sin acción definida",
        )

    return None, f"tipo_evento no manejado: {tipo_evento}"


# @csrf_exempt deliberado, NO un descuido -- pero con una justificación DISTINTA a los
# dos @csrf_exempt existentes en trainer/views.py (log_study_session/
# api_update_project_state, justificados por navigator.sendBeacon() no poder mandar
# headers custom). Acá no hay sesión de Django en absoluto -- este endpoint lo llama el
# servidor de MercadoPago, no un navegador con cookies de sesión, así que no hay token
# CSRF que adjuntar ni forma de que lo haya. El control compensatorio es la verificación
# de firma HMAC (ver verificar_firma_mercadopago() en pagos/providers.py) antes de tocar
# cualquier fila de Suscripcion/CompraIndividual -- una request sin firma válida se
# loguea en EventoPago (procesado_ok=False, requiere_atencion=True) y no aplica ningún
# efecto. Blast radius de una request forjada que pasara la firma sería idéntico al de
# una request legítima del proveedor (por diseño, no hay forma de distinguirlas) -- por
# eso la firma, no el CSRF token, es lo que realmente protege este endpoint.
@csrf_exempt
@require_POST
def webhook_mercadopago(request):
    try:
        payload = json.loads(request.body or b'{}')
    except ValueError:
        payload = {}

    tipo_evento = payload.get('type', 'desconocido')
    id_evento_externo = str(payload.get('data', {}).get('id', ''))

    if not verificar_firma_mercadopago(request):
        _registrar_evento(None, 'mercadopago', tipo_evento, id_evento_externo, payload, False, True, "firma inválida")
        # Siempre 200 -- ver "Decisiones abiertas" en el plan de esta sesión: un 4xx/5xx
        # dispara reintentos infinitos del proveedor sobre algo que nunca va a pasar a
        # válido. Trade-off reconocido: si esto rechaza un payload LEGÍTIMO por un bug
        # propio, ese evento se pierde salvo por este EventoPago -- mitigado por la
        # alerta de mail_admins() que _registrar_evento() ya disparó arriba.
        return HttpResponse(status=200)

    # subscription_authorized_payment reutiliza el MISMO id a través de varias entregas
    # reales a medida que el cobro cambia de estado (pendiente -> aprobado/rechazado, o
    # reintentos) -- documentado por MercadoPago ("se envía cuando se crea el cobro,
    # cuando se paga, y en cada intento de pago pendiente o rechazado"). El dedupe normal
    # -- pensado para descartar un reintento EXACTO del proveedor sobre un evento ya
    # aplicado -- rompería esto: la notificación de "se aprobó" para un id que ya se vio
    # (todavía pendiente) se saltearía como "duplicado" y el cobro real nunca se
    # aplicaría. Para este tipo de evento se procesa SIEMPRE, confiando en que
    # sincronizar_suscripcion_mercadopago() es idempotente (aplicarla una o diez veces
    # para el mismo estado real del proveedor da el mismo resultado).
    if tipo_evento not in _EVENTOS_MERCADOPAGO_SIN_DEDUPE and _ya_procesado('mercadopago', tipo_evento, id_evento_externo):
        _registrar_evento(None, 'mercadopago', tipo_evento, id_evento_externo, payload, False, False, "duplicado, ya procesado")
        return HttpResponse(status=200)

    try:
        usuario, detalle = _aplicar_evento_mercadopago(tipo_evento, id_evento_externo)
        _registrar_evento(usuario, 'mercadopago', tipo_evento, id_evento_externo, payload, True, False, detalle)
    except PagosNoConfiguradoError as e:
        _registrar_evento(None, 'mercadopago', tipo_evento, id_evento_externo, payload, False, True, f"proveedor no configurado: {e}")
    except requests.exceptions.RequestException as e:
        # Fallo de red/transporte consultando la API de MercadoPago (timeout, conexión
        # rechazada, o un 5xx/429 -- incluido un posible 503 del proxy de PythonAnywhere,
        # ver CLAUDE.md), ya reintentado una vez por consultar_con_reintento() sin éxito.
        # A diferencia de firma inválida/proveedor no configurado (siempre 200, nunca se
        # van a resolver solos con un reintento del proveedor), ESTO sí puede resolverse
        # si MercadoPago reintenta la notificación más tarde -- por eso acá se responde
        # un código de error real, nunca 200, pidiéndole al proveedor que reintente.
        logger.warning(f"pagos.webhooks: fallo de red consultando MercadoPago para {tipo_evento}/{id_evento_externo} -- {e}")
        _registrar_evento(None, 'mercadopago', tipo_evento, id_evento_externo, payload, False, True, f"fallo de red consultando el proveedor (reintentado): {e}")
        return HttpResponse(status=503)
    except Exception as e:
        logger.exception("pagos.webhooks: error inesperado aplicando evento de MercadoPago")
        _registrar_evento(None, 'mercadopago', tipo_evento, id_evento_externo, payload, False, True, f"error inesperado: {e}")

    return HttpResponse(status=200)


# ==============================================================================
# PayPal
# ==============================================================================

def _aplicar_evento_paypal(event_type, resource):
    """
    Devuelve (usuario, detalle). A diferencia de MercadoPago, PayPal manda el recurso
    completo dentro del propio webhook (resource) para la mayoría de los eventos -- no
    hace falta una consulta aparte a su API para esos casos.

    Tipos manejados:
      - PAYMENT.CAPTURE.COMPLETED: confirma la compra de un curso (ver
        capturar_orden_paypal() en pagos/providers.py y checkout_retorno() en
        pagos/views.py -- el disparo de la captura es síncrono en el retorno del
        usuario, pero el ACCESO se otorga acá, en la confirmación server-to-server).
      - PAYMENT.SALE.COMPLETED: cada cobro recurrente exitoso de una suscripción. El
        recurso acá es el Sale (el cobro), NO la Subscription -- no trae un custom_id
        utilizable para resolver usuario/plan directamente (confirmado solo por reportes
        de la comunidad de PayPal, no por documentación oficial: el campo
        billing_agreement_id del Sale es el id de la Subscription -- ver CLAUDE.md para
        el detalle de qué quedó sin verificar acá). Por eso este evento sincroniza la
        Subscription completa (sincronizar_suscripcion_paypal()), que sí resuelve
        usuario/plan desde su propio custom_id en una consulta en vivo.
      - BILLING.SUBSCRIPTION.ACTIVATED: alta inicial -- también sincroniza (en vez de
        sumar 30 días a mano como antes), para arrancar con la fecha real de próximo
        cobro (billing_info.next_billing_time) desde el primer momento.
      - BILLING.SUBSCRIPTION.CANCELLED / .PAYMENT.FAILED / .SUSPENDED / .EXPIRED: solo
        cambian estado (diagnóstico), nunca fecha_fin_periodo_actual -- el recurso ya
        trae todo lo necesario inline, sin consulta aparte.
    """
    if event_type == 'PAYMENT.SALE.COMPLETED':
        subscription_id = resource.get('billing_agreement_id', '')
        if not subscription_id:
            return None, f"{event_type}: sin billing_agreement_id en el recurso (¿evento simulado? ver CLAUDE.md)"
        usuario, detalle, _ = sincronizar_suscripcion_paypal(subscription_id)
        return usuario, f"{event_type}: {detalle}"

    referencia = resource.get('custom_id', '')
    usuario_id, tipo, identificador, es_id, region_cobro, pais_detectado = parsear_referencia(referencia)
    if usuario_id is None:
        return None, f"{event_type}: referencia no reconocida ({referencia!r})"
    try:
        usuario = User.objects.get(pk=usuario_id)
    except User.DoesNotExist:
        return None, f"{event_type}: usuario {usuario_id} no existe"

    if event_type == 'PAYMENT.CAPTURE.COMPLETED' and tipo == 'curso':
        codigo, error = _resolver_curso_codigo(identificador, es_id)
        if error:
            return usuario, f"{event_type}: {error}"
        monto = resource.get('amount', {}).get('value', 0)
        CompraIndividual.objects.get_or_create(
            usuario=usuario, curso_codigo=codigo,
            defaults={
                'proveedor': 'paypal', 'id_externo': resource.get('id', ''),
                'moneda': 'USD', 'precio_pagado': monto,
                'pais_detectado': pais_detectado, 'region_cobro': region_cobro,
            },
        )
        return usuario, f"CompraIndividual creada/existente: {codigo}"

    if tipo == 'plan':
        plan, error = _resolver_plan(identificador, es_id)
        if error:
            return usuario, f"{event_type}: {error}"

        id_externo_suscripcion = resource.get('id', '')
        if event_type == 'BILLING.SUBSCRIPTION.ACTIVATED':
            usuario_sync, detalle, _ = sincronizar_suscripcion_paypal(id_externo_suscripcion)
            return usuario_sync, f"{event_type}: {detalle}"
        if event_type == 'BILLING.SUBSCRIPTION.CANCELLED':
            Suscripcion.objects.filter(id_externo=id_externo_suscripcion).update(estado='cancelada', cancelada_en=timezone.now())
            return usuario, f"Suscripcion cancelada: {plan.codigo}"
        if event_type == 'BILLING.SUBSCRIPTION.PAYMENT.FAILED':
            Suscripcion.objects.filter(id_externo=id_externo_suscripcion).update(estado='pago_fallido')
            return usuario, f"Suscripcion con pago fallido: {plan.codigo}"
        if event_type == 'BILLING.SUBSCRIPTION.SUSPENDED':
            Suscripcion.objects.filter(id_externo=id_externo_suscripcion).update(estado='pago_fallido')
            return usuario, f"Suscripcion suspendida (pago fallido): {plan.codigo}"
        if event_type == 'BILLING.SUBSCRIPTION.EXPIRED':
            Suscripcion.objects.filter(id_externo=id_externo_suscripcion).update(estado='expirada')
            return usuario, f"Suscripcion expirada: {plan.codigo}"

    return usuario, f"tipo_evento no manejado: {event_type}"


# Ver el comentario largo sobre @csrf_exempt arriba de webhook_mercadopago -- misma
# justificación (firma como control compensatorio, no sendBeacon), acá verificada
# server-to-server contra la propia API de PayPal en vez de un HMAC local (ver
# verificar_firma_paypal() en pagos/providers.py).
@csrf_exempt
@require_POST
def webhook_paypal(request):
    try:
        payload = json.loads(request.body or b'{}')
    except ValueError:
        payload = {}

    tipo_evento = payload.get('event_type', 'desconocido')
    id_evento_externo = str(payload.get('id', ''))
    resource = payload.get('resource', {})

    if not verificar_firma_paypal(request, payload):
        _registrar_evento(None, 'paypal', tipo_evento, id_evento_externo, payload, False, True, "firma inválida")
        return HttpResponse(status=200)

    if _ya_procesado('paypal', tipo_evento, id_evento_externo):
        _registrar_evento(None, 'paypal', tipo_evento, id_evento_externo, payload, False, False, "duplicado, ya procesado")
        return HttpResponse(status=200)

    try:
        usuario, detalle = _aplicar_evento_paypal(tipo_evento, resource)
        _registrar_evento(usuario, 'paypal', tipo_evento, id_evento_externo, payload, True, False, detalle)
    except PagosNoConfiguradoError as e:
        _registrar_evento(None, 'paypal', tipo_evento, id_evento_externo, payload, False, True, f"proveedor no configurado: {e}")
    except requests.exceptions.RequestException as e:
        # Mismo criterio que en webhook_mercadopago() -- un fallo de red/transporte
        # consultando la API de PayPal (PAYMENT.SALE.COMPLETED/ACTIVATED, que sí
        # necesitan una consulta en vivo vía sincronizar_suscripcion_paypal()), ya
        # reintentado sin éxito, responde un código de error real para que PayPal
        # reintente la notificación más tarde -- nunca 200 sin haber procesado.
        logger.warning(f"pagos.webhooks: fallo de red consultando PayPal para {tipo_evento}/{id_evento_externo} -- {e}")
        _registrar_evento(None, 'paypal', tipo_evento, id_evento_externo, payload, False, True, f"fallo de red consultando el proveedor (reintentado): {e}")
        return HttpResponse(status=503)
    except Exception as e:
        logger.exception("pagos.webhooks: error inesperado aplicando evento de PayPal")
        _registrar_evento(None, 'paypal', tipo_evento, id_evento_externo, payload, False, True, f"error inesperado: {e}")

    return HttpResponse(status=200)
