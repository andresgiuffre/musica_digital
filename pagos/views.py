from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from .access import suscripcion_vigente, tiene_acceso
from .geo import geoip_info, resolver_region
from .models import Plan
from .providers import (
    PagosNoConfiguradoError,
    capturar_orden_paypal,
    crear_checkout_mercadopago_curso,
    crear_checkout_mercadopago_plan,
    crear_checkout_paypal_curso,
    crear_checkout_paypal_plan,
)


def _back_url(request):
    return request.build_absolute_uri(reverse('checkout_retorno'))


@login_required
def checkout_iniciar_plan(request, plan_codigo):
    """
    Arranca el flujo de pago para una suscripción a `plan`, eligiendo proveedor/moneda
    según pagos/geo.py:resolver_region() (geoip + override manual por ?region=).
    NO crea Suscripcion acá -- eso pasa solo cuando llega el webhook confirmando el pago
    (confiar en el retorno síncrono del navegador para otorgar acceso sería confiar en
    un valor que el usuario podría manipular).

    Mismo criterio que checkout_iniciar_curso: si el usuario YA tiene una suscripción
    vigente (cualquier plan, no solo este), no se inicia un checkout nuevo -- sin este
    chequeo, volver a clickear "Elegir <plan>" (el mismo que ya tiene, u otro) creaba una
    segunda Preapproval/Subscription del lado del proveedor sin ningún control (hallazgo
    real, ver CLAUDE.md). Redirige a 'planes', que ahora sí existe y muestra "Tu plan
    actual: X, vence el DD/MM" en vez de un simple rebote -- antes de que esa vista
    existiera esto apuntaba a 'dashboard'.

    Interruptor PAGOS_VENTAS_HABILITADAS (settings, ver config/settings.py): mientras
    esté apagado, esta vista nunca llega ni a resolver el Plan -- "no disponible" siempre,
    sin importar si el plan/mercadopago_plan_id/paypal_plan_id están cargados. Esto es lo
    que impide que alguien pague por URL directa aunque la página de planes esté mostrando
    los botones como "Próximamente".
    """
    if not settings.PAGOS_VENTAS_HABILITADAS:
        return render(request, 'pagos/checkout_no_disponible.html', status=503)

    plan = get_object_or_404(Plan, codigo=plan_codigo, activo=True)
    if suscripcion_vigente(request.user) is not None:
        return redirect('planes')

    region_code, moneda, proveedor, pais_detectado = resolver_region(request)
    back_url = _back_url(request)

    try:
        if proveedor == 'mercadopago':
            if not plan.mercadopago_plan_id:
                raise PagosNoConfiguradoError(f"Plan {plan.codigo!r} no tiene mercadopago_plan_id configurado.")
            url = crear_checkout_mercadopago_plan(
                request.user.id, plan.id, plan.mercadopago_plan_id, request.user.email, back_url,
                region_cobro=region_code, pais_detectado=pais_detectado,
            )
        else:
            if not plan.paypal_plan_id:
                raise PagosNoConfiguradoError(f"Plan {plan.codigo!r} no tiene paypal_plan_id configurado.")
            url = crear_checkout_paypal_plan(
                request.user.id, plan.id, plan.paypal_plan_id, back_url,
                region_cobro=region_code, pais_detectado=pais_detectado,
            )
    except PagosNoConfiguradoError:
        return render(request, 'pagos/checkout_no_disponible.html', status=503)

    return redirect(url)


@login_required
def checkout_iniciar_curso(request, curso_codigo):
    """
    Arranca el flujo de pago para la compra individual de un curso (identificado por
    codigo, no por una fila puntual de Curso -- ver pagos/access.py). Toma nombre/precio
    de cualquier fila de Curso que comparta ese codigo (todas las variantes de idioma
    tienen el mismo precio -- si eso cambia, ajustar acá).

    Mismo interruptor PAGOS_VENTAS_HABILITADAS que checkout_iniciar_plan -- ver el
    comentario grande ahí.
    """
    if not settings.PAGOS_VENTAS_HABILITADAS:
        return render(request, 'pagos/checkout_no_disponible.html', status=503)

    from trainer.models import Curso

    curso = get_object_or_404(Curso, codigo=curso_codigo, activo=True)
    if tiene_acceso(request.user, curso=curso):
        return redirect('curso_detail', curso.id)

    region_code, moneda, proveedor, pais_detectado = resolver_region(request)
    back_url = _back_url(request)

    try:
        if proveedor == 'mercadopago':
            url = crear_checkout_mercadopago_curso(
                request.user.id, curso.id, curso.nombre, curso.precio_ars, back_url,
                region_cobro=region_code, pais_detectado=pais_detectado,
            )
        else:
            url = crear_checkout_paypal_curso(
                request.user.id, curso.id, curso.nombre, curso.precio_usd, back_url,
                region_cobro=region_code, pais_detectado=pais_detectado,
            )
    except PagosNoConfiguradoError:
        return render(request, 'pagos/checkout_no_disponible.html', status=503)

    return redirect(url)


@login_required
def planes(request):
    """
    Página de precios -- comparación Básico/Pro, precio en la moneda resuelta para este
    usuario (misma resolver_region() que usa el checkout -- un único lugar que decide
    esto, nunca una detección separada), y el estado real de su suscripción si tiene una.
    Nunca otorga ni inicia nada acá -- cada link "Elegir" apunta a checkout_iniciar_plan,
    que es quien de verdad aplica todos los gates (interruptor de ventas, anti-doble-
    suscripción, configuración de proveedor) y vuelve a llamar a resolver_region() con la
    misma request, llegando al mismo resultado. Sin toggle de moneda ni ?region= en el
    link de "Elegir" -- cambio de diseño explícito: el usuario común no elige moneda/
    proveedor a mano, solo se decide por el país detectado (ver
    pagos/geo.py:resolver_region() para el único mecanismo de excepción, acotado a
    superusuarios o a un entorno de desarrollo).

    Upgrade/downgrade (cambiar de un plan a otro con una suscripción ya vigente) queda
    FUERA de esta v1 a propósito -- decisión explícita, no un olvido: no hay ningún flujo
    que cancele la suscripción vieja del lado del proveedor antes de iniciar una nueva sin
    arriesgar un doble cobro. Un usuario con suscripción vigente ve "Tu plan actual" en esa
    tarjeta y, en cualquier OTRA tarjeta, "Para cambiar de plan, escribinos" con un mailto
    a PAGOS_EMAIL_CONTACTO (settings) en vez de un botón -- nunca un link roto si esa
    variable no está configurada (se omite el mailto, queda solo el texto).
    """
    from django.utils.translation import gettext as _trad

    region_code, moneda, proveedor, pais_detectado = resolver_region(request)
    suscripcion = suscripcion_vigente(request.user)

    # Leyenda de medio de pago por región -- ajustada a lo que se pudo confirmar
    # investigando la documentación real de cada proveedor para SUSCRIPCIONES
    # recurrentes (no pagos únicos), no asumido:
    #   - MercadoPago (Preapproval): su propia documentación solo da "tarjeta de
    #     crédito" como ejemplo de medio de pago de una suscripción -- no hay
    #     confirmación de que admita débito para este flujo, así que no se menciona acá.
    #   - PayPal (Subscriptions): pagar con tarjeta SIN cuenta de PayPal en una
    #     suscripción no es el camino general -- requiere un alta aparte ("Advanced
    #     Card Processing"/habilitar tarjetas sin cuenta), limitada a comercios de
    #     EE.UU./Australia según la documentación de PayPal, y este proyecto no tiene
    #     eso configurado. Varios reportes (no documentación oficial) coinciden en que
    #     una suscripción común pide cuenta de PayPal. Por eso la leyenda dice
    #     "cuenta de PayPal", no "tarjeta o PayPal".
    medio_pago_texto = _trad("Tarjeta de crédito o cuenta de MercadoPago") if moneda == 'ARS' else _trad("Cuenta de PayPal")

    # Staff-only: aviso de que la detección automática de país no está funcionando, para
    # que no haga falta ir a mirar el servidor para notarlo. NUNCA se le muestra a un
    # usuario común -- para cualquiera sin acceso real de pago, el resultado siempre es
    # el mismo default seguro (USD/PayPal) funcione o no la detección, nada roto que
    # justifique mostrarle un aviso técnico. Dos causas distintas, dos textos distintos
    # -- "nunca se configuró nada" y "se configuró pero el paquete no se instaló bien en
    # el servidor" tienen remedios diferentes, y la segunda antes pasaba casi
    # desapercibida (geoip_info() no la distinguía de "inactivo" sin más).
    aviso_geoip_staff = None
    if request.user.is_staff:
        info_geoip = geoip_info()
        if info_geoip['archivo_existe'] and not info_geoip['paquete_disponible']:
            aviso_geoip_staff = _trad(
                "Aviso solo para staff: la detección automática de país está configurada "
                "pero no funciona (falta instalar un componente en el servidor). Todas las "
                "visitas ven el precio en dólares por ahora."
            )
        elif not info_geoip['activo']:
            aviso_geoip_staff = _trad(
                "Aviso solo para staff: la detección automática de país está inactiva. "
                "Todas las visitas ven el precio en dólares por ahora."
            )

    planes_data = []
    for plan in Plan.objects.filter(activo=True).order_by('precio_ars'):
        precio = plan.precio_ars if moneda == 'ARS' else plan.precio_usd
        plan_id_proveedor = plan.mercadopago_plan_id if proveedor == 'mercadopago' else plan.paypal_plan_id
        planes_data.append({
            'plan': plan,
            'precio': precio,
            # PAGOS_VENTAS_HABILITADAS manda primero: apagado, TODOS los botones son
            # "Próximamente" aunque el plan_id del proveedor actual esté cargado (pedido
            # explícito -- ver el comentario grande en checkout_iniciar_plan).
            'disponible': settings.PAGOS_VENTAS_HABILITADAS and bool(plan_id_proveedor),
            'es_actual': suscripcion is not None and suscripcion.plan_id == plan.id,
            # Sin ?region= -- la región se resuelve SOLO server-side, nunca por un
            # parámetro que el cliente controla (cambio de diseño explícito). El link
            # de "Elegir" apunta liso a checkout_iniciar_plan, que vuelve a llamar a
            # resolver_region() con la misma request y llega exactamente al mismo
            # resultado que ya se calculó acá arriba.
            'checkout_url': reverse('checkout_iniciar_plan', args=[plan.codigo]),
        })

    return render(request, 'pagos/planes.html', {
        'planes_data': planes_data,
        'moneda': moneda,
        'suscripcion': suscripcion,
        'email_contacto': settings.PAGOS_EMAIL_CONTACTO,
        'medio_pago_texto': medio_pago_texto,
        'aviso_geoip_staff': aviso_geoip_staff,
    })


@login_required
def checkout_retorno(request):
    """
    Página de aterrizaje post-pago -- PURAMENTE UX, nunca fuente de verdad de acceso: es
    un redirect de navegador con query params que el propio usuario podría manipular, no
    una confirmación server-to-server. El acceso real se otorga exclusivamente en los
    webhooks (ver pagos/webhooks.py), que pueden llegar unos segundos DESPUÉS de este
    retorno -- por eso esta vista consulta tiene_acceso() en el momento y muestra
    "confirmando tu pago" si todavía no reflejó el cambio, en vez de asumir éxito.

    Para PayPal con intent=CAPTURE específicamente: la aprobación del usuario no
    efectiviza el cobro sola, hace falta este POST de captura (ver capturar_orden_paypal
    en pagos/providers.py) -- dispara la captura, pero el acceso se otorga recién cuando
    llega el webhook PAYMENT.CAPTURE.COMPLETED confirmando que salió bien.
    """
    token = request.GET.get('token')  # PayPal Orders API: id de la Order en el query param 'token'
    if token:
        try:
            capturar_orden_paypal(token)
        except Exception:
            pass  # el webhook es la fuente de verdad -- un fallo acá solo afecta cuán rápido se refleja el acceso, no si se otorga

    return render(request, 'pagos/checkout_retorno.html')
