from django.core.management.base import BaseCommand

from pagos.geo import GEOIP_DIAS_AVISO_DESACTUALIZADO, _pais_desde_ip, geoip_info


class Command(BaseCommand):
    """
    Diagnóstico manual de la base GeoIP (GEOIP_DB_PATH) -- confirma que el archivo está
    donde se espera y qué país resuelve para una IP real, sin tener que pasar por una
    request HTTP completa. Pensado para correrse a mano después de cada descarga mensual
    de la base (ver CLAUDE.md), o para depurar un desajuste visto en el admin
    (Suscripcion/CompraIndividual: pais_detectado vs. region_cobro).

    Sale con código de salida distinto de cero si la base no está activa o está vieja --
    mismo criterio tipo Unix que reporte_eventos_fallidos, usable desde una tarea
    programada si hiciera falta en el futuro.
    """
    help = "Verifica que la base GeoIP esté activa y resuelve el país para una IP dada."

    def add_arguments(self, parser):
        parser.add_argument('ip', help="IP a resolver, ej. 200.1.2.3")

    def handle(self, *args, **options):
        info = geoip_info()

        if not info['activo']:
            if info['archivo_existe'] and not info['paquete_disponible']:
                self.stderr.write(self.style.ERROR(
                    f"GeoIP INACTIVO -- el archivo ({info['ruta']}) existe, pero el paquete "
                    "geoip2 no se puede importar (ver requirements.txt: se instala con "
                    "--no-deps en producción). Revisá la instalación. Mientras tanto, todos "
                    "los visitantes se resuelven a USD/PayPal (comportamiento seguro, no un "
                    "error de acceso)."
                ))
            else:
                self.stderr.write(self.style.ERROR(
                    f"GeoIP INACTIVO -- GEOIP_DB_PATH={info['ruta'] or '(sin definir)'} no "
                    "apunta a un archivo que exista. Mientras tanto, todos los visitantes se "
                    "resuelven a USD/PayPal (comportamiento seguro, no un error)."
                ))
            raise SystemExit(1)

        self.stdout.write(f"Base GeoIP activa: {info['ruta']} (descargada hace {info['edad_dias']} día(s)).")

        hubo_aviso = False
        if info['desactualizado']:
            hubo_aviso = True
            self.stdout.write(self.style.WARNING(
                f"AVISO: la base tiene más de {GEOIP_DIAS_AVISO_DESACTUALIZADO} días -- "
                "descargá una copia nueva (ver CLAUDE.md, sección GeoIP)."
            ))

        ip = options['ip']
        pais = _pais_desde_ip(ip)
        if pais is None:
            self.stdout.write(self.style.WARNING(f"IP {ip!r}: no se pudo resolver ningún país."))
        else:
            self.stdout.write(self.style.SUCCESS(f"IP {ip!r}: país resuelto = {pais}"))

        if hubo_aviso:
            raise SystemExit(1)
