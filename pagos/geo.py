import os
import time
import logging

from django.conf import settings

logger = logging.getLogger(__name__)

# Ver plan de la sesión que introdujo esto para la justificación completa: resolución de
# país offline (.mmdb local + paquete geoip2), no una API de lookup en vivo -- evita
# depender de salida a internet en el hosting (PythonAnywhere restringe esto en tiers
# bajos) y no agrega latencia/dependencia externa en la página de checkout. El archivo
# .mmdb vive FUERA del repo (mismo patrón que SCORE_FILE_ENCRYPTION_KEY: se genera/
# descarga una vez, nunca se commitea), la ruta se lee de GEOIP_DB_PATH. Si falta el
# archivo, o el lookup falla por cualquier motivo (IP privada/local en dev, IP malformada,
# archivo corrupto), resolver_region() cae directo al default genérico sin crashear.
#
# Proveedor de la base: "IP to Country Lite" de DB-IP (https://db-ip.com/db/lite.php),
# NO MaxMind GeoLite2 -- GeoLite2 nunca se llegó a configurar en producción (requiere
# cuenta + clave de licencia; se descartó por eso), y DB-IP Lite se descarga sin cuenta.
# El archivo .mmdb de DB-IP usa el mismo "record layout" que GeoLite2 (confirmado en la
# documentación del proyecto que empaqueta esta misma base: "software written for
# GeoLite2 files can read them without changes"), así que el código de este módulo
# (geoip2.database.Reader + reader.country(ip).country.iso_code) no cambia -- es
# agnóstico de qué proveedor generó el .mmdb, siempre que respete ese layout. Ver
# CLAUDE.md para la URL de descarga exacta, la licencia (CC BY 4.0, exige atribución --
# ver el footer del sitio) y cómo ubicar el archivo en PythonAnywhere.
_DB_PATH_ENV = 'GEOIP_DB_PATH'

# Umbral para el aviso de "base vieja" en el management command probar_geoip -- DB-IP
# Lite se actualiza mensualmente; 60 días da un margen de un mes completo antes de avisar,
# sin generar ruido por una descarga que todavía está al día.
GEOIP_DIAS_AVISO_DESACTUALIZADO = 60

PAISES_ARS = {'AR'}


def _geoip2_disponible():
    """
    Si el paquete geoip2 se puede importar -- independiente de si el archivo .mmdb
    existe. Chequeado aparte (no asumido) porque en producción se instala con
    `pip install --no-deps geoip2 maxminddb` (ver requirements.txt) para evitar jalar
    aiohttp -- un error de instalación ahí deja GEOIP_DB_PATH apuntando a un archivo real
    pero sin forma de leerlo, un modo de falla real y distinto de "no configurado" que
    antes pasaba casi desapercibido (geoip_info() no lo distinguía de nada).
    """
    try:
        import geoip2.database  # noqa: F401
        import geoip2.errors  # noqa: F401
    except ImportError:
        return False
    return True


def geoip_info():
    """
    Estado actual de la base GeoIP configurada vía GEOIP_DB_PATH -- NUNCA lanza, es
    puramente informativo. Usado por el management command probar_geoip (diagnóstico de
    consola) y por pagos/views.py:planes() (aviso SOLO para staff de que la detección
    automática de país no está funcionando -- ver ahí por qué nunca se le muestra esto a
    un usuario común).

    Devuelve siempre las 5 claves:
      - 'activo': bool -- True solo si 'archivo_existe' Y 'paquete_disponible' son
        ambos True, es decir, si una resolución real de país podría funcionar ahora
        mismo. Las otras 4 claves existen para que el consumidor (el aviso staff, sobre
        todo) pueda distinguir POR QUÉ 'activo' es False en vez de limitarse a decir
        "inactivo" sin más -- "nunca se configuró nada" y "se configuró pero el paquete
        no se instaló bien" son dos problemas con remedios distintos.
      - 'ruta': el valor de GEOIP_DB_PATH tal cual (puede ser None si ni siquiera está
        definida la variable de entorno).
      - 'archivo_existe': bool -- True si 'ruta' apunta a un archivo que existe.
      - 'paquete_disponible': bool -- True si `import geoip2.database` funciona, sin
        importar si 'archivo_existe'.
      - 'edad_dias': antigüedad del archivo en días (mtime), o None si 'archivo_existe'
        es False. Independiente de 'paquete_disponible' -- la antigüedad del archivo no
        depende de si el paquete que lo lee está instalado.
      - 'desactualizado': True si 'edad_dias' supera GEOIP_DIAS_AVISO_DESACTUALIZADO.
    """
    db_path = os.environ.get(_DB_PATH_ENV)
    archivo_existe = bool(db_path) and os.path.isfile(db_path)
    paquete_disponible = _geoip2_disponible()

    if not archivo_existe:
        return {
            'activo': False,
            'ruta': db_path or None,
            'archivo_existe': False,
            'paquete_disponible': paquete_disponible,
            'edad_dias': None,
            'desactualizado': False,
        }

    edad_dias = int((time.time() - os.path.getmtime(db_path)) / 86400)
    return {
        'activo': paquete_disponible,
        'ruta': db_path,
        'archivo_existe': True,
        'paquete_disponible': paquete_disponible,
        'edad_dias': edad_dias,
        'desactualizado': edad_dias > GEOIP_DIAS_AVISO_DESACTUALIZADO,
    }


def _obtener_ip_cliente(request):
    """
    IP real del cliente detrás del proxy de PythonAnywhere -- esta función es la única
    frontera de confianza de todo el módulo, así que lo que lea de acá tiene que ser lo
    que el PROXY puso, nunca algo que un cliente pueda inyectar.

    Confirmado contra la documentación oficial de PythonAnywhere
    (https://help.pythonanywhere.com/pages/WebAppClientIPAddresses/), citada tal cual:
    "Our loadbalancer puts the real IP address that we received the request from into
    the X-Real-IP header" -- y sobre X-Forwarded-For: "malicious or broken clients or
    proxies anywhere between the client and your web app can put anything they want in
    there [...] The only thing we at PythonAnywhere can guarantee is the last item on
    the list" (la lista es cliente-primero, proxies-intermedios-en-el-medio,
    PythonAnywhere-al-final).

    Antes, este código hacía `forwarded.split(',')[0].strip()` -- el PRIMER valor, que
    es exactamente el que un cliente puede falsificar mandando su propio header
    X-Forwarded-For (confirmado real, no hipotético -- ver el test con headers
    falsificados en pagos/tests.py). Ahora: X-Real-IP primero (PythonAnywhere lo pone
    él mismo, no es una lista que un cliente pueda "agregarle" un valor por delante); si
    no está presente (dev local sin ese proxy, u otro hosting futuro), se usa el ÚLTIMO
    valor de X-Forwarded-For -- el único que PythonAnywhere garantiza por escrito --,
    nunca el primero. REMOTE_ADDR como último recurso (runserver sin ningún proxy
    adelante, donde Django ya ve la conexión real directamente).
    """
    x_real_ip = request.META.get('HTTP_X_REAL_IP')
    if x_real_ip:
        return x_real_ip.strip()

    forwarded = request.META.get('HTTP_X_FORWARDED_FOR')
    if forwarded:
        return forwarded.split(',')[-1].strip()

    return request.META.get('REMOTE_ADDR')


def _override_de_region_permitido(request):
    """
    El override manual ?region=AR/?region=OTHER (ver resolver_region) sólo se respeta
    para un superusuario, o para cualquier usuario si PAGOS_REGION_OVERRIDE_PERMITIDO
    (settings, default False) está prendido -- cambio de diseño explícito: la
    moneda/proveedor de un usuario común se decide SOLO por el país detectado, nunca por
    un parámetro que el propio cliente controla. PAGOS_REGION_OVERRIDE_PERMITIDO es una
    setting aparte, no DJANGO_DEBUG -- mismo criterio ya establecido para PAGOS_MODO
    (ver CLAUDE.md): mezclar DEBUG con una decisión de pagos deja la puerta abierta a que
    alguien prenda DEBUG por un motivo no relacionado y, sin darse cuenta, habilite el
    override de región también.
    """
    usuario = getattr(request, 'user', None)
    if usuario is not None and getattr(usuario, 'is_authenticated', False) and getattr(usuario, 'is_superuser', False):
        return True
    return settings.PAGOS_REGION_OVERRIDE_PERMITIDO


def _pais_desde_ip(ip):
    info = geoip_info()
    if not info['activo']:
        if info['archivo_existe'] and not info['paquete_disponible']:
            logger.warning("pagos.geo: GEOIP_DB_PATH apunta a un archivo real pero el paquete geoip2 no se puede importar -- se omite la detección automática de región.")
        return None

    import geoip2.database
    import geoip2.errors
    try:
        with geoip2.database.Reader(info['ruta']) as reader:
            return reader.country(ip).country.iso_code
    except (geoip2.errors.AddressNotFoundError, ValueError, OSError) as e:
        logger.info(f"pagos.geo: no se pudo resolver país para IP -- {e}")
        return None


def resolver_region(request):
    """
    Devuelve (region_code, moneda, proveedor, pais_detectado) -- decisión SOLO por el
    país detectado vía IP (geoip); el usuario común no puede elegir moneda/proveedor a
    mano (cambio de diseño explícito, ver el plan de la sesión que lo introdujo). Mismo
    valor para checkout_iniciar_plan/checkout_iniciar_curso y para la página de planes
    -- un único lugar que decide esto, nunca una segunda lectura ad hoc de la IP en otro
    lado.

    pais_detectado (4to valor, agregado para la auditoría de Suscripcion/
    CompraIndividual -- ver esos modelos) es SIEMPRE el país real que resolvió la IP
    (o None si no se pudo determinar), calculado ANTES de mirar el override -- a
    propósito: un superusuario probando ?region=AR desde fuera de Argentina tiene que
    quedar registrado con pais_detectado real (ej. 'FR') y region_cobro='AR', para que
    ese desajuste se vea y se entienda como "fue un override, no un bug" en vez de
    desaparecer.

    Override manual ?region=AR/?region=OTHER: existe SOLO para poder probar el otro lado
    del mundo sin viajar -- ver _override_de_region_permitido() para quién puede usarlo
    (superusuario, o cualquiera si PAGOS_REGION_OVERRIDE_PERMITIDO está prendido). Para
    cualquier otro usuario, ese parámetro se ignora directo, ni siquiera se lee.
    """
    ip = _obtener_ip_cliente(request)
    pais_detectado = _pais_desde_ip(ip) if ip else None

    override = request.GET.get('region')
    if override and _override_de_region_permitido(request):
        if override == 'AR':
            return 'AR', 'ARS', 'mercadopago', pais_detectado
        if override == 'OTHER':
            return 'OTHER', 'USD', 'paypal', pais_detectado

    if pais_detectado in PAISES_ARS:
        return 'AR', 'ARS', 'mercadopago', pais_detectado
    # Default genérico (incluye "no se pudo determinar") -- USD/PayPal, no ARS/MercadoPago,
    # porque MercadoPago solo es correcto para Argentina específicamente mientras que
    # USD/PayPal es la opción razonable para "cualquier otro lugar, incluido desconocido".
    return 'OTHER', 'USD', 'paypal', pais_detectado
