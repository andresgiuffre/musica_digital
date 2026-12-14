from .geo import geoip_info


def atribucion_geoip(request):
    """
    Expone geoip_activo a TODOS los templates (registrado en config/settings.py,
    TEMPLATES[0]['OPTIONS']['context_processors']) para que templates/base.html pueda
    mostrar la atribución a DB-IP en el footer global SOLO cuando la base realmente está
    en uso -- la licencia CC BY 4.0 de DB-IP Lite exige atribución por usar sus datos
    (link visible a db-ip.com en toda página que muestre/use resultados de la base), no
    por tenerla simplemente mencionada en el código; mientras GEOIP_DB_PATH no apunte a
    un archivo real, el sitio no está usando esos datos y no corresponde mostrar el link.
    """
    return {'geoip_activo': geoip_info()['activo']}
