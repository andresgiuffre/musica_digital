"""
Lógica musical pura (music21) para el Círculo de Quintas interactivo --
identificación de acorde, membresía acorde→tonalidad, intersección de la
sesión con detección de modulación, y cercanía tonalidad→tonalidad. Sin
estado: cada función toma los datos de la llamada actual; el estado de
sesión vive en la lista `acordes` que manda el cliente en cada request
(ver vista api_midi_armonia_analizar en views.py) -- este módulo nunca
persiste nada.

El frontend/el componente del círculo no calculan nombres de nota ni
tonalidades -- reciben el resultado ya resuelto de acá y dibujan (ver
CLAUDE.md, sección Círculo de Quintas).
"""
import music21


# ---------------------------------------------------------------------------
# Las 12 posiciones del círculo: FIJAS, nunca derivadas dinámicamente por
# tonalidad -- decisión (c) del plan. Usan la ortografía más estándar de
# cualquier círculo de quintas impreso (Fa#/Re# del lado de sostenidos,
# Reb/Lab/Mib/Sib/Fa del lado de bemoles -- nunca Do#/Solb en el punto más
# lejano). Formato de altura de music21 (sin octava, '-' = bemol): el nombre
# visible en el idioma activo se resuelve recién al armar la respuesta, vía
# _a_solfeo() (trainer/views.py, ya usado en el resto del sitio) -- nunca se
# hardcodea en español acá. Mismo índice = par relativo mayor/menor (el
# círculo dibuja ambos anillos en el mismo ángulo).
# ---------------------------------------------------------------------------
POSICIONES_MAYOR = ['C', 'G', 'D', 'A', 'E', 'B', 'F#', 'D-', 'A-', 'E-', 'B-', 'F']
POSICIONES_MENOR = ['A', 'E', 'B', 'F#', 'C#', 'G#', 'D#', 'B-', 'F', 'C', 'G', 'D']

INTERVALOS_MAYOR = (0, 2, 4, 5, 7, 9, 11)
INTERVALOS_MENOR_NATURAL = (0, 2, 3, 5, 7, 8, 10)
INTERVALOS_MENOR_ARMONICA = (0, 2, 3, 5, 7, 8, 11)


def _escala_pcs(tonica_pc, intervalos):
    return tuple((tonica_pc + iv) % 12 for iv in intervalos)


def _acordes_diatonicos_de_escala(escala):
    """
    escala: tupla de 7 clases de altura (grados I..VII, en ese orden). Devuelve
    el set de frozensets de los acordes diatónicos REALES de esta escala --
    tríada y tétrada construidas apilando terceras por grado (grado, grado+2,
    grado+4[, grado+6], todo mod 7 sobre los índices de la escala).

    PUNTO 2 del plan post-revisión: esto es deliberadamente DISTINTO de tomar
    el conjunto de clases de altura de la escala y testear subconjuntos --
    esa forma más simple produce falsos positivos. Caso real que lo prueba:
    Fa disminuido (clases 5, 8, 11) NO es un acorde diatónico de La menor,
    aunque sus 3 notas por separado aparezcan sueltas entre la menor natural
    (clases 9,11,0,2,4,5,7) y la armónica (que agrega el 8, Sol#) -- la unión
    de esas dos listas SÍ contiene {5,8,11} como subconjunto, pero ningún
    grado real de ninguna de las dos escalas construye ese acorde (ver test
    test_fa_disminuido_no_es_diatonico_a_la_menor). Por eso acá se construye
    acorde por acorde, grado por grado, nunca por unión de notas sueltas.
    """
    acordes = set()
    n = len(escala)
    for grado in range(n):
        triada = frozenset({escala[grado % n], escala[(grado + 2) % n], escala[(grado + 4) % n]})
        tetrada = frozenset({
            escala[grado % n], escala[(grado + 2) % n],
            escala[(grado + 4) % n], escala[(grado + 6) % n],
        })
        acordes.add(triada)
        acordes.add(tetrada)
    return acordes


def _tabla_tonalidades():
    tabla = []
    for pos in range(12):
        tonica_mayor_pc = music21.pitch.Pitch(POSICIONES_MAYOR[pos]).pitchClass
        escala_mayor = _escala_pcs(tonica_mayor_pc, INTERVALOS_MAYOR)
        tabla.append({
            'posicion': pos,
            'modo': 'mayor',
            'pitch_nombre': POSICIONES_MAYOR[pos],
            'tonica_pc': tonica_mayor_pc,
            'escala_natural_pcs': frozenset(escala_mayor),
            'acordes_diatonicos': _acordes_diatonicos_de_escala(escala_mayor),
        })

        tonica_menor_pc = music21.pitch.Pitch(POSICIONES_MENOR[pos]).pitchClass
        escala_menor_natural = _escala_pcs(tonica_menor_pc, INTERVALOS_MENOR_NATURAL)
        escala_menor_armonica = _escala_pcs(tonica_menor_pc, INTERVALOS_MENOR_ARMONICA)
        # Decisión (a): membresía de acorde evalúa natural Y armónica, por
        # separado, unidas acá solo como el resultado FINAL de acordes reales
        # (no como unión de notas sueltas -- cada una ya pasó por
        # _acordes_diatonicos_de_escala por su cuenta).
        acordes_menor = (
            _acordes_diatonicos_de_escala(escala_menor_natural)
            | _acordes_diatonicos_de_escala(escala_menor_armonica)
        )
        tabla.append({
            'posicion': pos,
            'modo': 'menor',
            'pitch_nombre': POSICIONES_MENOR[pos],
            'tonica_pc': tonica_menor_pc,
            # Decisión (d): la cercanía SOLO usa la escala natural (acá, en
            # ambos lados de la comparación) -- es una cuenta distinta de la
            # membresía de acordes de arriba, que sí usa también la armónica.
            'escala_natural_pcs': frozenset(escala_menor_natural),
            'acordes_diatonicos': acordes_menor,
        })
    return tabla


TABLA_TONALIDADES = _tabla_tonalidades()


def membresia_acorde(pitch_classes):
    """
    pitch_classes: iterable de clases de altura (0-11) del acorde tocado (3 o
    4 elementos, ver regla de registro en el frontend). Devuelve la lista de
    entradas de TABLA_TONALIDADES donde ese conjunto EXACTO es uno de sus
    acordes diatónicos reales. La inversión no importa -- es una comparación
    de conjuntos, nunca de orden/nota más grave (ver identificar_acorde para
    la fundamental, que es un concepto aparte).
    """
    pcs = frozenset(pitch_classes)
    return [e for e in TABLA_TONALIDADES if pcs in e['acordes_diatonicos']]


def _notas_compartidas(entry_a, entry_b):
    return len(entry_a['escala_natural_pcs'] & entry_b['escala_natural_pcs'])


def _misma_tonalidad(entry_a, entry_b):
    return entry_a['posicion'] == entry_b['posicion'] and entry_a['modo'] == entry_b['modo']


def _label_por_compartidas(entry_a, entry_b, compartidas):
    """Decisión (d): paralela se detecta aparte (misma tónica, otro modo) y
    pisa la clasificación genérica -- si no, cae en el mismo bucket numérico
    que 'media' porque comparte igual cantidad de notas."""
    if entry_a['tonica_pc'] == entry_b['tonica_pc'] and entry_a['modo'] != entry_b['modo']:
        return 'paralela'
    if compartidas == 7:
        return 'relativa'
    if compartidas == 6:
        return 'vecina'
    if compartidas >= 4:
        return 'media'
    return 'lejana'


def cercania(entry_a, entry_b):
    """Relación entre dos tonalidades distintas. None si son la misma."""
    if _misma_tonalidad(entry_a, entry_b):
        return None
    return _label_por_compartidas(entry_a, entry_b, _notas_compartidas(entry_a, entry_b))


def _mejor_cercania(entry_candidata, entradas_origen):
    """
    Si la candidata ya está en el origen (misma posición Y modo que alguna
    entrada del origen), el usuario no se está moviendo a ningún lado nuevo
    -- se marca 'en_origen', sin gradiente ni 'relativa' (ajuste post-plan:
    antes esto podía salir 'relativa' si OTRA entrada del origen resultaba
    ser su relativa, lo cual es cierto musicalmente pero confunde la lectura
    de "adónde puedo ir" cuando la candidata ya es, ella misma, el lugar
    donde se está).

    Si no está en el origen, se mide contra la tonalidad del origen con MÁS
    notas compartidas -- la más cercana de todas (PUNTO 1 del plan: cuando
    el origen tiene varias tonalidades). Devuelve None si entradas_origen
    está vacía (no hay referencia todavía, ver procesar_sesion).
    """
    if any(_misma_tonalidad(entry_candidata, origen) for origen in entradas_origen):
        return 'en_origen'

    mejor = None
    for origen in entradas_origen:
        compartidas = _notas_compartidas(entry_candidata, origen)
        if mejor is None or compartidas > mejor[0]:
            mejor = (compartidas, _label_por_compartidas(entry_candidata, origen, compartidas))
    return mejor[1] if mejor else None


def _nombre_tonalidad(entry):
    from django.utils.translation import gettext as _trans
    # Import local -- evita import circular (views.py importa este módulo
    # para la vista/endpoint), mismo criterio que el resto del proyecto para
    # imports entre trainer/views.py y sus módulos de apoyo.
    from .views import _a_solfeo
    nombre_nota = _a_solfeo(entry['pitch_nombre'])
    sufijo = _trans('mayor') if entry['modo'] == 'mayor' else _trans('menor')
    return f"{nombre_nota} {sufijo}"


def _tonalidad_simple(entry):
    """Para donde_estoy/origen -- 'cercania' no aplica (no son candidatas que
    se estén comparando contra nada, son el propio estado/referencia)."""
    return {
        'tonalidad': _nombre_tonalidad(entry),
        'modo': entry['modo'],
        'posicion': entry['posicion'],
    }


def _tonalidad_con_cercania(entry, cercania_label):
    """Para adonde_puedo_ir -- siempre lleva 'cercania' (puede ser None si
    todavía no hay origen, ver procesar_sesion).

    DEAD CODE desde la CAPA 2 (relaciones desde una tonalidad de
    referencia, ver relaciones_desde_tonica/procesar_sesion más abajo): el
    contrato ya no manda 'cercania' en adonde_puedo_ir -- CAPA 1 se dibuja
    con brillo/resplandor uniformes, sin gradiente (pedido explícito). Esta
    función, cercania(), _mejor_cercania(), _label_por_compartidas() y
    _notas_compartidas()/_misma_tonalidad() ya no tienen ningún llamador
    real fuera de los tests (confirmado por grep en todo el proyecto) --
    se dejan sin borrar a propósito, para que el usuario confirme antes de
    eliminarlas (y sus tests: test_cercania_vecina_relativa_paralela_lejana,
    partes de test_candidata_ya_en_el_origen_sale_en_origen_no_relativa,
    test_primer_acorde_de_la_sesion_no_tiene_gradiente_de_cercania), en vez
    de borrarlas en silencio.
    """
    return {**_tonalidad_simple(entry), 'cercania': cercania_label}


# ---------------------------------------------------------------------------
# Identificación de acorde (nombre a mostrar)
# ---------------------------------------------------------------------------

# Patrón de intervalos en semitonos desde la nota MÁS GRAVE (decisión 4 del
# plan: la nota más grave es la pista de fundamental -- Am7 (A-C-E-G, grave
# A) y C6 (C-E-G-A, grave C) comparten el mismo conjunto de clases de altura
# pero son acordes distintos según cuál nota está abajo). Esto es aparte de
# membresia_acorde(), que sigue siendo por conjunto sin mirar la inversión.
_PATRONES_CALIDAD = {
    frozenset({0, 4, 7}): 'mayor',
    frozenset({0, 3, 7}): 'menor',
    frozenset({0, 3, 6}): 'disminuido',
    frozenset({0, 4, 8}): 'aumentado',
    frozenset({0, 4, 7, 11}): 'Maj7',
    frozenset({0, 4, 7, 10}): '7',
    frozenset({0, 3, 7, 10}): 'm7',
    frozenset({0, 3, 6, 10}): 'm7b5',
    frozenset({0, 3, 6, 9}): 'dim7',
    frozenset({0, 3, 7, 11}): 'mMaj7',
    frozenset({0, 4, 7, 9}): '6',
    frozenset({0, 3, 7, 9}): 'm6',
}


# ---------------------------------------------------------------------------
# Elevación del sector tocado (punto 4 del pedido de pulido): qué sector del
# círculo "sube" cuando se toca un acorde. Calidades que leen inequívocamente
# como tríada/tétrada mayor o de dominante (maj7/7/6) elevan modo mayor en la
# posición de su fundamental; menores (m/m7/m6) elevan modo menor. Disminuido,
# aumentado y cualquier otra calidad (incluida mMaj7/dim7/m7b5, y "sin
# calidad" cuando el patrón de intervalos no matchea nada) no elevan nada
# -- (None, None), sin ambigüedad.
_CALIDADES_ELEVAN_MAYOR = frozenset({'mayor', 'Maj7', '7', '6'})
_CALIDADES_ELEVAN_MENOR = frozenset({'menor', 'm7', 'm6'})

# IMPORTANTE -- confirmado explícitamente con el usuario (no es una lectura
# propia): "la posición de su fundamental" se resuelve con la MISMA
# convención posicion/modo que ya usa el resto de este módulo
# (TABLA_TONALIDADES, idéntica a la que ya dibuja el círculo) -- NO con un
# cálculo genérico de "cuántas quintas desde Do" aplicado por igual a mayor y
# menor. La diferencia importa: el anillo menor de este círculo indexa por
# RELATIVA (mismo índice que su mayor relativa, ver POSICIONES_MENOR más
# arriba), así que la posición de la fundamental de un acorde menor casi
# nunca coincide con "cuántas quintas desde Do" de esa misma letra -- Re
# menor eleva la posición 11 (pareja de Fa mayor), no una posición "2"
# calculada ignorando esa indexación. Se eligió así a propósito, para que el
# sector que se eleva sea SIEMPRE el mismo sector que ya muestra la etiqueta
# de esa nota en el anillo correspondiente -- la alternativa (indexar por
# quintas-desde-Do por igual en ambos modos) elevaría, para CUALQUIER acorde
# menor, un sector con una etiqueta de nota distinta a la tocada.
_POSICION_POR_MODO_Y_TONICA = {(e['modo'], e['tonica_pc']): e['posicion'] for e in TABLA_TONALIDADES}


def _elevacion_desde_acorde(bajo_pc, calidad):
    if calidad in _CALIDADES_ELEVAN_MAYOR:
        modo = 'mayor'
    elif calidad in _CALIDADES_ELEVAN_MENOR:
        modo = 'menor'
    else:
        return None, None
    return _POSICION_POR_MODO_Y_TONICA[(modo, bajo_pc)], modo


def identificar_acorde(pitches_midi):
    """
    pitches_midi: lista de números de nota MIDI (con octava real, ej. 60 =
    Do4) de las teclas sostenidas. Devuelve {'nombre': str, 'pitch_classes':
    list[int], 'posicion': int|None, 'modo': str|None} o None si la lista
    está vacía. 'posicion'/'modo' son para la elevación del sector tocado
    (ver _elevacion_desde_acorde) -- None/None si la calidad no es
    mayor/menor-de-dominante ni menor (disminuido, aumentado, etc.).
    """
    if not pitches_midi:
        return None
    pitches = sorted(music21.pitch.Pitch(midi=p) for p in pitches_midi)
    bajo = pitches[0]
    intervalos = frozenset((p.midi - bajo.midi) % 12 for p in pitches)
    calidad = _PATRONES_CALIDAD.get(intervalos)

    from .views import _a_solfeo
    nombre_raiz = _a_solfeo(bajo.name)
    nombre = f"{nombre_raiz} {calidad}" if calidad else nombre_raiz
    posicion, modo = _elevacion_desde_acorde(bajo.pitchClass, calidad)
    return {
        'nombre': nombre,
        'pitch_classes': sorted({p.pitchClass for p in pitches}),
        'posicion': posicion,
        'modo': modo,
    }


# ---------------------------------------------------------------------------
# CAPA 2: relaciones desde una tonalidad de referencia (elegida por click, o
# por defecto a partir del primer acorde de la sesión). A diferencia de
# membresia_acorde/cercania (CAPA 1, "funciona en"), esto nunca depende de
# qué se tocó salvo para el valor por defecto -- son relaciones teóricas
# FIJAS entre tonalidades del círculo, no una medida de intersección.
# ---------------------------------------------------------------------------

# Offsets (en posiciones del círculo, sentido de quintas) de las 4
# mediánticas cromáticas del mismo modo que la referencia: a distancia de
# tercera mayor/menor ascendente/descendente. Verificado con music21 contra
# la aritmética de posiciones (no solo "a ojo") -- ver
# test_medianticas_y_relativas_contra_music21_no_solo_aritmetica.
_OFFSETS_MEDIANTICAS = (4, 9, 3, 8)

# Calidades de acorde (ver _PATRONES_CALIDAD) que identificar_acorde puede
# devolver y que leen inequívocamente como "tríada mayor/menor" para elegir
# la tónica de referencia por defecto -- ninguna tétrada (Maj7/7/m7/6/m6/
# etc.) cuenta: 'mayor'/'menor' son, literalmente, los dos únicos valores de
# _PATRONES_CALIDAD con 3 notas; una tétrada que dobla una clase de altura
# en otra octava SÍ puede leer como 'mayor'/'menor' igual (identificar_acorde
# ya es bass-aware e ignora duplicados de octava), así que esto cubre tanto
# "tríada" como "tétrada que en los hechos es una tríada doblada" -- pero
# deliberadamente NO extiende el valor por defecto a 7mas/6tas reales
# (Maj7/7/m7/6/m6), que si bien "suenan" mayor/menor no son ninguna de las
# dos calidades exactas del plan ("tríada o tétrada mayor o menor"). Marcado
# como lectura propia del pedido, no verificado con el usuario.
_MODOS_POR_CALIDAD = {'mayor': 'mayor', 'menor': 'menor'}


def _tonica_por_defecto(acordes_midi):
    """
    Decisión (b) del plan: si no hay tónica de referencia elegida por click,
    se usa la fundamental+modo del PRIMER acorde de la sesión -- solo si esa
    calidad es, literalmente, 'mayor' o 'menor' (ver _MODOS_POR_CALIDAD).
    Cualquier otra calidad (séptima, disminuido, aumentado, sin calidad
    reconocida) no tiene tónica de referencia por defecto -- devuelve None,
    igual que "sin click todavía" (ver procesar_sesion).
    """
    if not acordes_midi or not acordes_midi[0]:
        return None

    primer_acorde = identificar_acorde(acordes_midi[0])
    if not primer_acorde:
        return None

    nombre = primer_acorde['nombre']
    modo = None
    for calidad, modo_de_calidad in _MODOS_POR_CALIDAD.items():
        if nombre.endswith(' ' + calidad):
            modo = modo_de_calidad
            break
    if modo is None:
        return None

    bajo_pc = min(acordes_midi[0]) % 12
    for entry in TABLA_TONALIDADES:
        if entry['modo'] == modo and entry['tonica_pc'] == bajo_pc:
            return entry
    return None  # defensivo -- TABLA_TONALIDADES siempre cubre los 12 pcs de cada modo


def resolver_tonica_referencia(acordes_midi, tonica_referencia_cliente):
    """
    tonica_referencia_cliente: None, o {'posicion': 0-11, 'modo': 'mayor'|
    'menor'} ya validado por la vista (ver api_midi_armonia_analizar).
    Devuelve (entry de TABLA_TONALIDADES o None, por_defecto: bool).
    """
    if tonica_referencia_cliente is not None:
        por_clave = {(e['posicion'], e['modo']): e for e in TABLA_TONALIDADES}
        clave = (tonica_referencia_cliente['posicion'], tonica_referencia_cliente['modo'])
        return por_clave[clave], False
    return _tonica_por_defecto(acordes_midi), True


def relaciones_desde_tonica(entry_referencia):
    """
    entry_referencia: una entrada de TABLA_TONALIDADES -- la tónica de
    referencia ya resuelta (ver resolver_tonica_referencia). Devuelve la
    lista de relaciones del plan, cada una {tonalidad, modo, posicion,
    relacion}: 'tonica' (la elegida), 'relativa' (mismo posición, modo
    opuesto), 'dominante'/'subdominante' (posición ±1, mismo modo),
    'relativa_dominante'/'relativa_subdominante' (posición ±1, modo
    opuesto), 'paralela' (misma tónica real, modo opuesto -- offset +9 si la
    referencia es mayor, +3 si es menor, ver el plan) y 4 'mediantica'
    (offsets fijos, mismo modo que la referencia -- ver _OFFSETS_MEDIANTICAS).

    Todos los offsets son mod 12 -- ver test_wrap_around_modulo_12_con_referencia_lejana
    para el caso de una referencia lejos de Do.
    """
    p = entry_referencia['posicion']
    m = entry_referencia['modo']
    opuesto = 'menor' if m == 'mayor' else 'mayor'
    por_clave = {(e['posicion'], e['modo']): e for e in TABLA_TONALIDADES}

    relaciones = []

    def agregar(posicion, modo, relacion):
        entry = por_clave[(posicion % 12, modo)]
        relaciones.append({**_tonalidad_simple(entry), 'relacion': relacion})

    agregar(p, m, 'tonica')
    agregar(p, opuesto, 'relativa')
    agregar(p + 1, m, 'dominante')
    agregar(p - 1, m, 'subdominante')
    agregar(p + 1, opuesto, 'relativa_dominante')
    agregar(p - 1, opuesto, 'relativa_subdominante')

    if m == 'mayor':
        agregar(p + 9, 'menor', 'paralela')
    else:
        agregar(p + 3, 'mayor', 'paralela')

    for offset in _OFFSETS_MEDIANTICAS:
        agregar(p + offset, m, 'mediantica')

    return relaciones


# ---------------------------------------------------------------------------
# Sesión completa: intersección con detección de modulación (punto 1)
# ---------------------------------------------------------------------------

def _interseccion_secuencial(acordes_pcs):
    """
    Aplica la regla de reinicio del punto 1 sobre una lista de conjuntos de
    clases de altura (uno por acorde, en orden). Devuelve (ventana_final,
    hubo_modulacion_en_el_ultimo_paso, ventana_previa_al_ultimo_paso).

    Un acorde sin ninguna tonalidad diatónica (membresia_acorde vacía) no
    reinicia nada ni aporta restricción -- se ignora para esta cuenta (sigue
    disponible aparte como 'acorde_actual' en la respuesta).
    """
    ventana = None  # set de (posicion, modo); None = todavía sin ningún acorde válido
    ventana_previa = None
    hubo_modulacion = False

    for pcs in acordes_pcs:
        miembros = {(e['posicion'], e['modo']) for e in membresia_acorde(pcs)}
        if not miembros:
            continue  # acorde sin tonalidad clara -- no afecta la ventana

        if ventana is None:
            ventana = miembros
            hubo_modulacion = False
            continue

        ventana_previa = ventana
        candidata = ventana & miembros
        if candidata:
            ventana = candidata
            hubo_modulacion = False
        else:
            ventana = miembros
            hubo_modulacion = True

    return ventana or set(), hubo_modulacion, ventana_previa


def procesar_sesion(acordes_midi, tonica_referencia_cliente=None):
    """
    acordes_midi: lista de listas de números de nota MIDI, una por acorde
    tocado en la sesión, en orden (ver contrato de datos, CLAUDE.md). Sin
    estado -- se recalcula todo desde cero en cada llamada.

    tonica_referencia_cliente: None, o {'posicion': 0-11, 'modo': 'mayor'|
    'menor'} ya validado por la vista -- la tónica de referencia de la CAPA
    2 (ver resolver_tonica_referencia/relaciones_desde_tonica), elegida por
    click en el círculo. Si es None, se usa el valor por defecto (primer
    acorde de la sesión, solo si es tríada mayor o menor).

    Devuelve el dict de respuesta completo: acorde_actual, donde_estoy,
    adonde_puedo_ir, modulacion, origen, posiciones, tonica_referencia,
    relaciones.

    'posiciones' es agregado para la página/el componente del círculo
    (circulo_quintas.js): las 24 entradas FIJAS del círculo (12 posiciones x
    2 modos), ya con nombre localizado, para que el frontend pueda rotular
    las 24 posiciones del dibujo aunque la mayoría no esté iluminada en un
    momento dado -- sin esto, el componente tendría que calcular nombres de
    nota por su cuenta para las posiciones no resaltadas, lo cual viola la
    restricción de arquitectura del plan (el frontend nunca computa teoría
    musical, solo dibuja lo que ya viene resuelto). Es estático por request
    (no depende de los acordes tocados) pero se devuelve en cada respuesta
    para que el cliente nunca tenga que cachear/adivinar esta tabla por su
    cuenta.

    'adonde_puedo_ir' ya NO lleva 'cercania' (CAPA 1 se dibuja con brillo/
    resplandor uniformes, sin gradiente -- ver _tonalidad_con_cercania más
    arriba para qué queda muerto por esto).
    """
    por_clave = {(e['posicion'], e['modo']): e for e in TABLA_TONALIDADES}
    acordes_pcs = [{p % 12 for p in acorde} for acorde in acordes_midi]

    ultimo_pitches = acordes_midi[-1] if acordes_midi else []
    acorde_actual = identificar_acorde(ultimo_pitches)

    ventana_final, hubo_modulacion, ventana_previa = _interseccion_secuencial(acordes_pcs)

    donde_estoy = [_tonalidad_simple(por_clave[clave]) for clave in sorted(ventana_final)]

    origen_entries = [por_clave[clave] for clave in sorted(ventana_previa)] if ventana_previa else []
    pivote_pcs = acordes_pcs[-1] if acordes_pcs else set()
    pivote_miembros = membresia_acorde(pivote_pcs)

    adonde_puedo_ir = [_tonalidad_simple(entry) for entry in pivote_miembros]

    tonica_entry, por_defecto = resolver_tonica_referencia(acordes_midi, tonica_referencia_cliente)
    if tonica_entry is not None:
        tonica_referencia = {**_tonalidad_simple(tonica_entry), 'por_defecto': por_defecto}
        relaciones = relaciones_desde_tonica(tonica_entry)
    else:
        tonica_referencia = None
        relaciones = []

    return {
        'acorde_actual': acorde_actual,
        'donde_estoy': donde_estoy,
        'adonde_puedo_ir': adonde_puedo_ir,
        'modulacion': hubo_modulacion,
        'origen': [_tonalidad_simple(e) for e in origen_entries],
        'posiciones': [_tonalidad_simple(e) for e in TABLA_TONALIDADES],
        'tonica_referencia': tonica_referencia,
        'relaciones': relaciones,
    }
