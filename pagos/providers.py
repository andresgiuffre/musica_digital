import os
import re
import hmac
import hashlib
import logging
import time

import requests

logger = logging.getLogger(__name__)

# Reintento corto para consultas EN VIVO al proveedor (GET preapproval/authorized_payment/
# subscription) desde un webhook o el comando reconciliar_suscripciones -- cubre un fallo
# transitorio de red/transporte (timeout, conexión rechazada, o un 5xx/429 que puede venir
# del proveedor o de un proxy intermedio, ej. el proxy de PythonAnywhere en cuentas free,
# ver CLAUDE.md). Un solo reintento, espera corta -- esto NO es para esperar a que el
# proveedor "se recupere" de verdad, es para absorber un error de un segundo; si sigue
# fallando después del reintento, el caller (pagos/webhooks.py) responde un código de
# error real al webhook para que el proveedor reintente la notificación más tarde, nunca
# 200 sin haber podido procesar.
MAX_INTENTOS_CONSULTA_PROVEEDOR = 2
ESPERA_REINTENTO_SEG = 2


def consultar_con_reintento(funcion, *args, **kwargs):
    """
    Ejecuta funcion(*args, **kwargs) con un reintento corto si falla por
    requests.exceptions.RequestException (incluye timeouts, errores de conexión, y los
    status >= 400 que obtener_pago_mercadopago()/obtener_preapproval_mercadopago()/
    obtener_authorized_payment_mercadopago() convierten explícitamente en esa excepción
    -- el SDK de MercadoPago NUNCA levanta excepción por sí solo en un status de error,
    confirmado leyendo mercadopago/http/http_client.py, así que sin esa conversión un
    5xx pasaría desapercibido como si fuera una respuesta válida).

    PagosNoConfiguradoError (credencial faltante) NUNCA pasa por acá -- no es un fallo
    transitorio, reintentar no lo arregla, así que ninguna función que la levante debería
    envolverse con este helper esperando que lo haga; de todos modos, si ocurriera, no es
    un RequestException y se propaga de inmediato en el primer intento.

    Si el último intento también falla, deja propagar la excepción de requests tal cual
    -- es lo que pagos/webhooks.py usa para responder un código de error real al
    proveedor (en vez de 200) y loguear un EventoPago con requiere_atencion=True.
    """
    ultimo_error = None
    for intento in range(MAX_INTENTOS_CONSULTA_PROVEEDOR):
        try:
            return funcion(*args, **kwargs)
        except requests.exceptions.RequestException as e:
            ultimo_error = e
            if intento < MAX_INTENTOS_CONSULTA_PROVEEDOR - 1:
                time.sleep(ESPERA_REINTENTO_SEG)
    raise ultimo_error


class PagosNoConfiguradoError(Exception):
    """
    Falta una credencial de proveedor de pago (MercadoPago/PayPal) para el modo actual
    (sandbox/prod, ver PAGOS_MODO). A diferencia de DJANGO_SECRET_KEY/
    SCORE_FILE_ENCRYPTION_KEY (que crashean al importar config/settings.py), estas
    credenciales se chequean recién acá, al momento de uso -- nadie debería necesitar
    credenciales de pago (ni sandbox) para correr runserver/test/editar un Curso en el
    admin. Mismo patrón que ANT_TEST_API_KEY_2 en trainer/views.py. Los callers
    (pagos/views.py, pagos/webhooks.py) atrapan esto y degradan sin crashear: checkout
    muestra "pagos no disponible", el webhook loguea un EventoPago y responde 200 igual.
    """
    pass


def _modo_actual():
    return os.environ.get('PAGOS_MODO', 'sandbox').upper()


def _get_env(nombre_base):
    modo = _modo_actual()
    valor = os.environ.get(f'{nombre_base}_{modo}')
    if not valor:
        raise PagosNoConfiguradoError(f"Falta la variable de entorno {nombre_base}_{modo}.")
    return valor


# ==============================================================================
# MercadoPago
# ==============================================================================

def _mercadopago_sdk():
    import mercadopago
    access_token = _get_env('MERCADOPAGO_ACCESS_TOKEN')
    return mercadopago.SDK(access_token)


# Formato compartido de external_reference (MercadoPago) / custom_id (PayPal). Charset y
# longitud pensados para el más restrictivo de los dos -- confirmado contra la
# documentación oficial de cada proveedor, no asumido:
#   - MercadoPago external_reference: máximo 64 caracteres, SOLO [A-Za-z0-9_-] (la
#     propia documentación lo dice explícitamente -- "Special characters such as
#     ([ ], (), '', @) are not allowed"). La versión anterior de este formato
#     ("user:<id>|<tipo>:<codigo>") ya violaba esto en los dos ejes: usaba ':'/'|'
#     (prohibidos) y, con un Curso.codigo real cercano a su máximo de esquema
#     (SlugField max_length=140), superaba los 64 caracteres por sí solo -- un hallazgo
#     real, preexistente, descubierto al verificar esto, no causado por agregar
#     región/país acá.
#   - PayPal custom_id: Orders (compra de curso) permite 255 caracteres, cualquier
#     carácter; Subscriptions (plan) permite 127, solo ASCII imprimible -- ambos más
#     permisivos que MercadoPago en los dos ejes, así que cumplir con MercadoPago ya
#     cumple con PayPal, sin necesidad de dos formatos distintos.
#
# La corrección real (no solo "agregar región/país con cuidado"): el campo variable ya
# NO es el codigo/slug del Curso/Plan (hasta 140 caracteres) sino su ID numérico (como
# mucho 10 dígitos) -- el caller del lado del webhook lo resuelve a codigo/objeto recién
# al procesar el evento (ver pagos/webhooks.py), nunca antes. Eso es lo que deja el peor
# caso real muy por debajo de 64 caracteres incluso con región y país agregados (ver
# ProvidersReferenciaLongitudTests en pagos/tests.py, que mide esto contra los
# max_length reales de los modelos, no un valor "razonable" elegido a mano).
_REGION_O_PAIS = r'[A-Za-z]{2,5}'
_RE_REFERENCIA_NUEVA = re.compile(
    rf'^(?P<usuario_id>\d+)_(?P<tipo>curso|plan)_(?P<region>{_REGION_O_PAIS})_(?P<pais>{_REGION_O_PAIS})_(?P<objeto_id>\d+)$'
)
# Sentinel para "no determinado/no aplica" en región/país -- 'XX' es un código ISO
# 3166-1 alpha-2 reservado ("unknown/unspecified country"), nunca un país real, así que
# no puede confundirse con un pais_detectado genuino al parsear de vuelta.
_SENTINEL_VACIO = 'XX'


def _referencia(usuario_id, tipo, objeto_id, region_cobro=None, pais_detectado=None):
    """
    objeto_id es el ID NUMÉRICO del Curso/Plan (nunca su codigo/slug) -- ver el
    comentario grande arriba de _RE_REFERENCIA_NUEVA para el porqué. region_cobro/
    pais_detectado quedan como 'XX' (nunca vacío/None acá -- ver _SENTINEL_VACIO) cuando
    no se pasan, para que el formato sea siempre el mismo número de campos.
    """
    return '_'.join([
        str(usuario_id), tipo,
        region_cobro or _SENTINEL_VACIO,
        pais_detectado or _SENTINEL_VACIO,
        str(objeto_id),
    ])


def parsear_referencia(referencia):
    """
    Inverso de _referencia(). Devuelve (usuario_id, tipo, identificador, es_id,
    region_cobro, pais_detectado):
      - tipo: 'curso' o 'plan'.
      - identificador + es_id: si es_id es True, identificador es el ID numérico
        (string de dígitos) a resolver con una consulta -- Curso.objects.get(id=...)
        para 'curso', Plan.objects.get(id=...) para 'plan' (ver pagos/webhooks.py, que es
        quien hace esa resolución, nunca esta función). Si es_id es False (formato
        viejo, antes de que este campo existiera), identificador YA es directamente el
        codigo/slug -- tal como se usaba siempre, sin nada que resolver.
      - region_cobro/pais_detectado: '' si no vinieron (formato viejo) o si el sentinel
        'XX' indicaba "no determinado".
    Devuelve (None, None, None, False, '', '') si la referencia no matchea NINGÚN
    formato conocido (vacía, corrupta, de otro origen) -- el caller nunca debe crear
    nada en ese caso, solo loguear un EventoPago con el detalle (ver webhooks.py).
    """
    if not isinstance(referencia, str):
        return None, None, None, False, '', ''

    m = _RE_REFERENCIA_NUEVA.match(referencia)
    if m:
        region = m.group('region')
        pais = m.group('pais')
        return (
            int(m.group('usuario_id')), m.group('tipo'), m.group('objeto_id'), True,
            '' if region == _SENTINEL_VACIO else region,
            '' if pais == _SENTINEL_VACIO else pais,
        )

    # Formato viejo: "user:<id>|<tipo>:<codigo>", sin región/país -- identificador ya es
    # el codigo, no un id a resolver. Nada real usó nunca este formato (cero
    # transacciones existentes, ver CLAUDE.md), pero se tolera igual por las dudas.
    try:
        parte_user, parte_resto = referencia.split('|', 1)
        _, usuario_id = parte_user.split(':', 1)
        tipo, codigo = parte_resto.split(':', 1)
        if tipo not in ('curso', 'plan') or not usuario_id.isdigit():
            return None, None, None, False, '', ''
        return int(usuario_id), tipo, codigo, False, '', ''
    except (ValueError, AttributeError):
        return None, None, None, False, '', ''


def crear_checkout_mercadopago_curso(usuario_id, curso_id, titulo, precio_ars, back_url, region_cobro=None, pais_detectado=None):
    """
    Crea una Preference (checkout de pago único) para la compra de un curso. Devuelve la
    URL a la que redirigir al usuario (init_point). external_reference lleva
    usuario_id+curso_id (el ID numérico de la fila de Curso, NUNCA su codigo/slug -- ver
    el comentario grande sobre _RE_REFERENCIA_NUEVA) -- así el webhook, al recibir la
    confirmación de pago, sabe a qué usuario/curso corresponde sin necesitar una tabla
    aparte de checkouts pendientes, y además arrastra región/país para la auditoría (ver
    Suscripcion.pais_detectado/region_cobro).
    """
    sdk = _mercadopago_sdk()
    resultado = sdk.preference().create({
        "items": [{
            "title": titulo,
            "quantity": 1,
            "currency_id": "ARS",
            "unit_price": float(precio_ars),
        }],
        "external_reference": _referencia(usuario_id, 'curso', curso_id, region_cobro, pais_detectado),
        "back_urls": {"success": back_url, "pending": back_url, "failure": back_url},
        "auto_return": "approved",
    })
    return resultado["response"]["init_point"]


def crear_checkout_mercadopago_plan(usuario_id, plan_id, plan_id_preaprobacion, payer_email, back_url, region_cobro=None, pais_detectado=None):
    """
    Crea una Preapproval (suscripción recurrente) a partir de un plan ya configurado del
    lado de MercadoPago (plan_id_preaprobacion -- se crea una vez en el dashboard/API de
    MercadoPago por cada Plan de este sitio, no en cada checkout; NO confundir con
    plan_id, que es el ID numérico de la fila local de Plan). Devuelve init_point.
    external_reference lleva usuario_id+plan_id (local) + región/país, mismo motivo que
    en el checkout de curso.
    """
    sdk = _mercadopago_sdk()
    resultado = sdk.preapproval().create({
        "preapproval_plan_id": plan_id_preaprobacion,
        "external_reference": _referencia(usuario_id, 'plan', plan_id, region_cobro, pais_detectado),
        "payer_email": payer_email,
        "back_url": back_url,
    })
    return resultado["response"]["init_point"]


def _verificar_respuesta_mercadopago(resultado, contexto):
    """
    El SDK de mercadopago (confirmado leyendo mercadopago/http/http_client.py) NUNCA
    levanta excepción por un status de error -- siempre devuelve {"status": codigo,
    "response": cuerpo}, incluso en un 404/500/503. Sin este chequeo, un fallo real del
    proveedor (o de un proxy intermedio, ver CLAUDE.md) se trataría como una respuesta
    válida con datos vacíos/raros, nunca como el fallo de red/transporte que en realidad
    es -- rompiendo el reintento de consultar_con_reintento() y la respuesta de error al
    webhook que depende de que esto sea un requests.exceptions.RequestException real.
    """
    if resultado['status'] >= 400:
        raise requests.exceptions.HTTPError(
            f"MercadoPago {contexto} devolvió status={resultado['status']}: {resultado.get('response')!r}"
        )
    return resultado['response']


def obtener_pago_mercadopago(payment_id):
    """El webhook de pagos de MercadoPago solo trae {type, data.id} -- hace falta esta
    consulta aparte para saber status/external_reference/monto reales del pago."""
    sdk = _mercadopago_sdk()
    return _verificar_respuesta_mercadopago(sdk.payment().get(payment_id), f"/v1/payments/{payment_id}")


def obtener_preapproval_mercadopago(preapproval_id):
    """Igual que obtener_pago_mercadopago() pero para eventos de tipo
    subscription_preapproval (altas/bajas/cambios de una Preapproval). La respuesta trae
    next_payment_date (fecha real del próximo cobro, ver
    pagos/webhooks.py:sincronizar_suscripcion_mercadopago())."""
    sdk = _mercadopago_sdk()
    return _verificar_respuesta_mercadopago(sdk.preapproval().get(preapproval_id), f"/preapproval/{preapproval_id}")


def obtener_authorized_payment_mercadopago(authorized_payment_id):
    """
    El webhook subscription_authorized_payment (cada intento de cobro recurrente de una
    suscripción) también solo trae {type, data.id} -- esta consulta trae preapproval_id
    (a qué Suscripcion pertenece) y payment.status real (approved/rejected/cancelled/
    pending/...). La documentación pública de MercadoPago llama a este recurso
    "authorized payment" (endpoint /authorized_payments/{id}); el SDK lo expone con el
    nombre interno "invoice" (sdk.invoice()) -- mismo recurso, dos nombres distintos.
    """
    sdk = _mercadopago_sdk()
    return _verificar_respuesta_mercadopago(
        sdk.invoice().get(authorized_payment_id), f"/authorized_payments/{authorized_payment_id}"
    )


def verificar_firma_mercadopago(request):
    """
    Verifica el header x-signature de un webhook de MercadoPago (Webhooks v2).
    Formato: "ts=<unix_ts>,v1=<hmac_hex>". Manifest a firmar:
    "id:<data.id>;request-id:<x-request-id>;ts:<ts>;" -- HMAC-SHA256 contra el webhook
    secret configurado en el dashboard de MercadoPago (MERCADOPAGO_WEBHOOK_SECRET_*, NO
    el access token). Comparación con hmac.compare_digest (constant-time), nunca ==.

    Nunca levanta excepción -- cualquier header ausente/malformado, o secret no
    configurado, resuelve a False (el caller decide qué hacer con eso, ver
    pagos/webhooks.py).
    """
    try:
        secret = _get_env('MERCADOPAGO_WEBHOOK_SECRET')
    except PagosNoConfiguradoError:
        return False

    x_signature = request.headers.get('x-signature', '')
    x_request_id = request.headers.get('x-request-id', '')
    if not x_signature or not x_request_id:
        return False

    partes = {}
    for parte in x_signature.split(','):
        if '=' in parte:
            clave, _, valor = parte.partition('=')
            partes[clave.strip()] = valor.strip()
    ts = partes.get('ts')
    v1 = partes.get('v1')
    if not ts or not v1:
        return False

    data_id = request.GET.get('data.id', '')
    if not data_id:
        try:
            import json
            data_id = json.loads(request.body or b'{}').get('data', {}).get('id', '')
        except (ValueError, AttributeError):
            data_id = ''

    manifest = f"id:{data_id};request-id:{x_request_id};ts:{ts};"
    firma_calculada = hmac.new(secret.encode('utf-8'), manifest.encode('utf-8'), hashlib.sha256).hexdigest()
    return hmac.compare_digest(firma_calculada, v1)


# ==============================================================================
# PayPal
# ==============================================================================

def _paypal_base_url():
    return 'https://api-m.sandbox.paypal.com' if _modo_actual() == 'SANDBOX' else 'https://api-m.paypal.com'


def _paypal_access_token():
    client_id = _get_env('PAYPAL_CLIENT_ID')
    client_secret = _get_env('PAYPAL_CLIENT_SECRET')
    resp = requests.post(
        f'{_paypal_base_url()}/v1/oauth2/token',
        auth=(client_id, client_secret),
        data={'grant_type': 'client_credentials'},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()['access_token']


def crear_checkout_paypal_curso(usuario_id, curso_id, titulo, precio_usd, back_url, region_cobro=None, pais_detectado=None):
    """
    Crea una Order (pago único, intent=CAPTURE) vía la Orders API v2 de PayPal. Devuelve
    la URL de aprobación (link rel="approve") a la que redirigir al usuario.
    custom_id lleva usuario_id+curso_id (el ID numérico de la fila de Curso -- ver
    _referencia en la sección MercadoPago de este archivo, mismo formato en los dos
    proveedores aunque PayPal seria más permisivo) -- el webhook lo lee directo del
    payload al confirmar el pago (a diferencia de MercadoPago, PayPal sí manda el
    recurso completo en el webhook, no hace falta una consulta aparte).
    """
    token = _paypal_access_token()
    resp = requests.post(
        f'{_paypal_base_url()}/v2/checkout/orders',
        headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'},
        json={
            "intent": "CAPTURE",
            "purchase_units": [{
                "custom_id": _referencia(usuario_id, 'curso', curso_id, region_cobro, pais_detectado),
                "description": titulo,
                "amount": {"currency_code": "USD", "value": f"{precio_usd:.2f}"},
            }],
            "application_context": {"return_url": back_url, "cancel_url": back_url},
        },
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    for link in data.get('links', []):
        if link.get('rel') == 'approve':
            return link['href']
    raise PagosNoConfiguradoError("PayPal no devolvió un link de aprobación para la Order creada.")


def crear_checkout_paypal_plan(usuario_id, plan_id, paypal_plan_id, back_url, region_cobro=None, pais_detectado=None):
    """
    Crea una Subscription vía la Subscriptions API v1 de PayPal, a partir de un plan ya
    configurado del lado de PayPal (paypal_plan_id -- se crea una vez por cada Plan de
    este sitio, no en cada checkout; NO confundir con plan_id, el ID numérico de la fila
    local de Plan). Devuelve la URL de aprobación. custom_id lleva usuario_id+plan_id
    (local) + región/país, mismo motivo que en el checkout de curso.
    """
    token = _paypal_access_token()
    resp = requests.post(
        f'{_paypal_base_url()}/v1/billing/subscriptions',
        headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'},
        json={
            "plan_id": paypal_plan_id,
            "custom_id": _referencia(usuario_id, 'plan', plan_id, region_cobro, pais_detectado),
            "application_context": {"return_url": back_url, "cancel_url": back_url},
        },
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    for link in data.get('links', []):
        if link.get('rel') == 'approve':
            return link['href']
    raise PagosNoConfiguradoError("PayPal no devolvió un link de aprobación para la Subscription creada.")


def capturar_orden_paypal(order_id):
    """
    Captura (efectiviza) una Order de PayPal ya aprobada por el usuario -- con
    intent=CAPTURE, la aprobación del usuario en el checkout de PayPal NO efectiviza el
    cobro sola, hace falta este POST aparte. Se llama desde checkout_retorno() (ver
    pagos/views.py) cuando el usuario vuelve del checkout de PayPal. El webhook
    PAYMENT.CAPTURE.COMPLETED (ver pagos/webhooks.py) es la confirmación real que crea
    CompraIndividual -- esta función solo dispara la captura, no otorga acceso por sí
    misma (misma disciplina que el resto del checkout: nunca confiar en el camino
    síncrono del navegador para otorgar acceso).
    """
    token = _paypal_access_token()
    resp = requests.post(
        f'{_paypal_base_url()}/v2/checkout/orders/{order_id}/capture',
        headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def obtener_suscripcion_paypal(subscription_id):
    """
    GET /v1/billing/subscriptions/{id} -- status y billing_info.next_billing_time (fecha
    real del próximo cobro) en vivo. confirmado contra el schema OpenAPI oficial
    (paypal/paypal-rest-api-specifications, billing_subscriptions_v1.json): "status" es
    top-level, "custom_id" se combina al objeto vía allOf pero funciona igual como
    sub['custom_id'] en la respuesta real, y next_billing_time vive bajo billing_info.

    A diferencia de los webhooks que ya traen el recurso completo inline (ACTIVATED/
    CANCELLED/PAYMENT.FAILED), esta consulta aparte hace falta para PAYMENT.SALE.COMPLETED
    (el recurso ahí es el Sale/pago, no la Subscription -- no trae custom_id utilizable,
    ver _aplicar_evento_paypal()) y para reconciliar_suscripciones (que no parte de
    ningún webhook).
    """
    token = _paypal_access_token()
    resp = requests.get(
        f'{_paypal_base_url()}/v1/billing/subscriptions/{subscription_id}',
        headers={'Authorization': f'Bearer {token}'},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def verificar_firma_paypal(request, payload):
    """
    Verifica un webhook de PayPal vía su API "Verify Webhook Signature"
    (POST /v1/notifications/verify-webhook-signature) -- a diferencia de MercadoPago, no
    es un HMAC que se recalcula localmente, es una llamada server-to-server contra la
    propia API de PayPal. Necesita los headers que PayPal manda con cada webhook
    (PAYPAL-TRANSMISSION-ID/TIME/CERT-URL/AUTH-ALGO/TRANSMISSION-SIG) más el webhook_id
    configurado para este endpoint (PAYPAL_WEBHOOK_ID_*, un objeto separado por
    sandbox/prod en el dashboard de PayPal).

    Nunca levanta excepción -- cualquier error de red/timeout/config faltante resuelve a
    False (tratar una verificación que no se pudo completar como "no verificado", nunca
    como válida por defecto).
    """
    try:
        webhook_id = _get_env('PAYPAL_WEBHOOK_ID')
        token = _paypal_access_token()
    except (PagosNoConfiguradoError, requests.RequestException) as e:
        logger.warning(f"pagos.providers: no se pudo preparar la verificación de firma de PayPal -- {e}")
        return False

    headers = request.headers
    requeridos = ('PAYPAL-TRANSMISSION-ID', 'PAYPAL-TRANSMISSION-TIME', 'PAYPAL-CERT-URL', 'PAYPAL-AUTH-ALGO', 'PAYPAL-TRANSMISSION-SIG')
    if not all(headers.get(h) for h in requeridos):
        return False

    try:
        resp = requests.post(
            f'{_paypal_base_url()}/v1/notifications/verify-webhook-signature',
            headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'},
            json={
                "transmission_id": headers.get('PAYPAL-TRANSMISSION-ID'),
                "transmission_time": headers.get('PAYPAL-TRANSMISSION-TIME'),
                "cert_url": headers.get('PAYPAL-CERT-URL'),
                "auth_algo": headers.get('PAYPAL-AUTH-ALGO'),
                "transmission_sig": headers.get('PAYPAL-TRANSMISSION-SIG'),
                "webhook_id": webhook_id,
                "webhook_event": payload,
            },
            timeout=10,
        )
        resp.raise_for_status()
        return resp.json().get('verification_status') == 'SUCCESS'
    except requests.RequestException as e:
        logger.warning(f"pagos.providers: fallo de red verificando firma de PayPal -- {e}")
        return False
