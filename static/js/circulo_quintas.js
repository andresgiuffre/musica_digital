/*
 * Componente puro de dibujo del Círculo de Quintas interactivo (sección
 * Armonía, ver CLAUDE.md). Sin fetch, sin Web MIDI, sin lógica musical --
 * cada render() recibe el JSON que ya devuelve api_midi_armonia_analizar
 * (ver trainer/circulo_quintas.py::procesar_sesion) y dibuja. Nunca calcula
 * nombres de nota ni tonalidades: el campo 'posiciones' (las 24 entradas
 * fijas del círculo, ya localizadas por el backend) es lo que permite
 * rotular TODAS las posiciones aunque solo unas pocas estén iluminadas.
 *
 * DOS CAPAS independientes, dibujadas por separado:
 *
 * CAPA 1 ("funciona en"): pivote diatónico + intersección de la sesión
 * (datos.donde_estoy / datos.adonde_puedo_ir / datos.origen / datos.
 * modulacion) -- brillo/resplandor UNIFORME según el estado: 'actual' >
 * 'candidata' > 'neutral', sin gradiente de cercanía. El contorno punteado
 * blanco de 'origen' es independiente y se combina con cualquier estado.
 *
 * CAPA 2 ("relaciones desde una tonalidad de referencia", datos.
 * tonica_referencia / datos.relaciones): un segundo anillo de trazo propio
 * por sector (grosor/patrón de guiones, color de acento fijo -- nunca el
 * tono de la capa 1) más una insignia corta (T/R/V/IV/Rv/IVr/P/M). Por
 * defecto solo se muestran T/V/IV/R/P (pedido: que un alumno sin armonía lo
 * entienda) -- un interruptor "Ver más relaciones" en la leyenda habilita
 * también Rv/IVr/M, tanto en el círculo como en la leyenda (ver
 * RELACIONES_BASICAS/RELACIONES_EXTENDIDAS y estado.mostrarExtendidas más
 * abajo). Los 24 sectores son clickeables (mouse Y teclado) para elegir la
 * tonalidad de referencia -- ver opciones.onElegirReferencia más abajo; el
 * componente solo REENVÍA el click/Enter/Espacio, nunca decide qué pasa con
 * él (eso es lógica de la página, no del componente puro).
 *
 * ELEVACIÓN del sector tocado: el sector cuyo (posicion, modo) coincide con
 * datos.acorde_actual.posicion/modo (ver trainer/circulo_quintas.py,
 * _elevacion_desde_acorde -- null/null si el acorde no es una tríada/
 * tétrada mayor-de-dominante o menor reconocible) se dibuja una segunda vez,
 * desplazado hacia afuera y agrandado, en una capa SVG dedicada por encima
 * de las demás (nunca reordenando los 24 sectores persistentes -- eso
 * reiniciaría las transiciones de CSS). Esa copia se hace con <use>, que
 * refleja en vivo cualquier cambio de estilo/contenido del sector original
 * -- por eso lo que "pertenece" al sector (insignia, resplandor, contorno de
 * origen) viaja con él sin lógica extra. El sector base sigue siendo el
 * único elemento clickeable/foco de teclado (la capa de elevación tiene
 * pointer-events: none) -- elegir una tonalidad de referencia sigue
 * funcionando igual, elevada o no.
 *
 * Para que la transición entre acordes sea animada en vez de instantánea,
 * los 24 sectores + sus elementos se crean UNA SOLA VEZ por contenedor
 * (cache en un WeakMap) y en cada render() siguiente se les actualiza el
 * estilo in-place.
 *
 * Uso típico:
 *   CirculoQuintas.render(document.getElementById('mi-circulo'), datosDeLaApi, {
 *       textos: {...},
 *       onElegirReferencia: function (posicion, modo) { ... },
 *   });
 *
 * Para ver el círculo sin hardware MIDI (consola del navegador, con la
 * página midi_armonia.html abierta):
 *   CirculoQuintas.render(
 *       document.getElementById('circulo-quintas-svg-wrap'),
 *       CirculoQuintas.FIXTURE_EJEMPLO_DO_FA_SOL_RE,
 *       { textos: window.__circuloQuintasTextos }
 *   );
 */
window.CirculoQuintas = (function () {

    const ANCHO_SECTOR_DEG = 27; // 30 - 3 de hueco entre sectores
    const CENTRO = 230;
    const R_MAYOR_INT = 150, R_MAYOR_EXT = 215;
    const R_MENOR_INT = 82, R_MENOR_EXT = 147;
    const DURACION_TRANSICION_MS = 300;
    const DURACION_PULSO_MS = 400;

    // Elevación del sector tocado: desplazamiento radial + escala --
    // geometría pura a partir del ángulo del sector, nunca lógica musical.
    // 13px (dentro del rango 12-14 pedido tras probar 9px en pantalla y
    // verse poco) + un halo CLARO del propio tono del sector (ver
    // actualizarElevacion/COLOR_HALO más abajo) en vez de una sombra
    // oscura -- esa sombra era invisible sobre el fondo casi negro del
    // sitio (bug real confirmado mirando la pantalla, no solo leyendo el
    // CSS).
    const ELEVACION_DIST_PX = 13;
    const ELEVACION_ESCALA = 1.06;
    // Factor que atenúa el resplandor de los sectores iluminados que NO
    // son el elevado, mientras haya uno elevado -- así la elevación queda
    // como la señal dominante en pantalla en vez de competir con el resto
    // de los resplandores de CAPA 1.
    const FACTOR_GLOW_NO_ELEVADO = 0.35;
    // Margen real de coordenadas alrededor del dibujo (más allá del propio
    // viewBox "natural" de 0..2*CENTRO) -- el desplazamiento+escala+halo de
    // la elevación puede pintar varios px más allá de R_MAYOR_EXT, y un
    // sector cerca del borde del SVG se recortaría sin este margen (pedido
    // explícito: "verificar que el sector elevado no quede recortado").
    // `overflow: visible` en el <svg> (ver asegurarEstilosBase) ya ayuda,
    // pero el margen real en el viewBox es la garantía que no depende de
    // cómo cada navegador calcule la región de un filtro CSS sobre SVG.
    const MARGEN_SVG = 40;

    // Posición radial de la etiqueta y la insignia de CAPA 2 dentro de la
    // banda de cada sector (rInt..rExt) -- antes la etiqueta vivía en el
    // radio MEDIO (fracción 0.5) y la insignia a solo 16px del borde
    // exterior; a esa distancia (16.5px de centro a centro) el texto y el
    // círculo de la insignia se superponían (bug real reportado: la "V"
    // sobre "Re", la "IV" sobre "Do", la "R" sobre "Mim", la "P" sobre
    // "Solm"). Fix: la insignia se ancla bien pegada al borde EXTERIOR
    // propio de cada sector (pedido explícito) y la etiqueta baja su radio
    // hacia el borde interior, dejando aire real entre ambas -- mismo
    // criterio para los dos anillos (ambas bandas miden 65px de radio, ver
    // R_MAYOR_*/R_MENOR_*), lo único que cambia entre anillos es el tamaño
    // de la insignia: el anillo interior es más chico en pantalla aunque
    // el ancho radial de la banda sea igual, así que ahí la insignia se
    // reduce un poco (sigue por encima de un tamaño legible en mobile).
    const FRACCION_RADIO_ETIQUETA = 0.40;
    const MARGEN_INSIGNIA_BORDE_MAYOR = 11, MARGEN_INSIGNIA_BORDE_MENOR = 10;
    const INSIGNIA_RADIO_MAYOR = 9, INSIGNIA_RADIO_MENOR = 8;
    const INSIGNIA_FUENTE_MAYOR = 9, INSIGNIA_FUENTE_MENOR = 8;

    // Tono fijo por posición (0-11) -- NO por modo: mayor y menor de la
    // misma posición comparten tono.
    function hueDePosicion(posicion) {
        return (posicion * 30 + 200) % 360;
    }

    function hsl(h, s, l) { return 'hsl(' + h + ', ' + s + '%, ' + l + '%)'; }
    function hsla(h, s, l, a) { return 'hsla(' + h + ', ' + s + '%, ' + l + '%, ' + a + ')'; }
    function oklch(l, c, h) { return 'oklch(' + l + ' ' + c + ' ' + h + ')'; }
    function oklcha(l, c, h, a) { return 'oklch(' + l + ' ' + c + ' ' + h + ' / ' + a + ')'; }

    // Feature detection ÚNICA, calculada una vez al cargar el módulo -- el
    // propio navegador decide si entiende oklch(); si no, se usan los
    // mismos valores hsl() que el sitio ya mostraba antes de este cambio
    // (ESTILOS más abajo), que siguen siendo el fallback real, no un valor
    // inventado para la ocasión.
    const SOPORTA_OKLCH = (function () {
        try {
            return !!(window.CSS && window.CSS.supports && window.CSS.supports('color', 'oklch(0.6 0.1 200)'));
        } catch (e) {
            return false;
        }
    })();

    // --- CAPA 1: solo 3 estados, uniformes (sin gradiente de cercanía) ---
    // ESTILOS (hsl, fallback) se deja TAL CUAL estaba -- es el diseño que ya
    // se veía en el sitio, sigue siendo correcto para un navegador sin
    // soporte de oklch().
    const ESTILOS = {
        neutral: { fillL: 15, fillS: 35, borderL: 28, borderS: 30, borderW: 1, glowW: 0, glowOp: 0 },
        candidata: { fillL: 48, fillS: 70, borderL: 66, borderS: 78, borderW: 1.5, glowW: 8, glowOp: 0.26 },
        actual: { fillL: 74, fillS: 92, borderL: 92, borderS: 95, borderW: 3, glowW: 16, glowOp: 0.40 },
    };
    const TEXTO_OSCURO = { neutral: false, candidata: true, actual: true };

    // --- CAPA 1, brillo percibido uniforme vía OKLCH ---
    // Bug real reportado: con hsl() a igual L/S, dos tonos distintos (ej. Fa
    // turquesa vs. Sol azul-violáceo, ambos "vecina"/candidata) se ven con
    // brillo PERCIBIDO distinto -- HSL no es perceptualmente uniforme, OKLCH
    // sí (ese es su objetivo de diseño). Mismo h=(posicion*30+200)%360 que
    // ya usa hueDePosicion -- "mismo ángulo de tono por posición que hoy" se
    // cumple literalmente reusando la MISMA fórmula/valor como ángulo OKLCH,
    // no una fórmula aparte. L fija por estado (ahí vive la uniformidad: con
    // el mismo L y el mismo C para los 12 tonos, el brillo percibido es
    // igual por definición, a diferencia de hsl donde "L=48%" no es el
    // mismo brillo percibido en cada tono). C (chroma) elegido para que
    // NINGÚN tono de los 12 se salga del gamut sRGB -- verificado con un
    // script de Node (oklch -> sRGB lineal -> gamma, fórmulas de Ottosson)
    // contra los 12 ángulos reales, no a ojo; el amarillo/azul fueron los
    // que de hecho forzaron bajar el chroma del borde de "actual" (ver
    // bordeC ahí) para no salir de gamut en esos tonos, tal como se preveía.
    // El contraste contra el texto oscuro/claro que cada estado ya usaba
    // (TEXTO_OSCURO, sin cambios) se verificó con el mismo script para los
    // 12 tonos x 3 estados -- peor caso 4.90:1 (candidata), todos ≥ 4.5:1;
    // candidata subió de L=0.62 a L=0.64 específicamente porque el primer
    // candidato daba 4.52:1 en un tono (naranja, h=50) -- técnicamente ya
    // pasaba pero con un margen casi nulo, se prefirió más aire.
    const OKLCH_ESTILOS = {
        neutral: { fillL: 0.22, fillC: 0.035, borderL: 0.33, borderC: 0.05 },
        candidata: { fillL: 0.64, fillC: 0.09, borderL: 0.76, borderC: 0.10 },
        actual: { fillL: 0.85, fillC: 0.06, borderL: 0.92, borderC: 0.022 },
    };

    // --- CAPA 2: un color de acento FIJO (no depende de la posición) para
    // las 8 relaciones -- la identidad de cada tipo la dan la insignia y el
    // patrón de trazo, nunca el color. Mismo color para las 8 porque variar
    // el color POR TIPO reintroduciría justo el problema que se pidió
    // evitar.
    const COLOR_RELACION = '#f0b438';
    const RELACIONES = {
        tonica: { insignia: 'T', dash: null, width: 3.5 },
        dominante: { insignia: 'V', dash: '2 2', width: 2 },
        subdominante: { insignia: 'IV', dash: '2 2', width: 2 },
        relativa: { insignia: 'R', dash: '7 3', width: 2 },
        paralela: { insignia: 'P', dash: '5 2 1 2', width: 2 },
        relativa_dominante: { insignia: 'Rv', dash: '1 3', width: 1.5 },
        relativa_subdominante: { insignia: 'IVr', dash: '1 3', width: 1.5 },
        mediantica: { insignia: 'M', dash: '4 3', width: 1.75 },
    };

    // Relaciones visibles por defecto ("que un alumno que no sabe armonía
    // pueda entenderlo") vs. las que solo aparecen con "Ver más
    // relaciones" activado -- afecta tanto el círculo (ring/insignia por
    // sector) como la leyenda (fila colapsada/oculta, sin ocupar espacio ni
    // ser enfocable, ver actualizarLeyenda).
    const RELACIONES_BASICAS = ['tonica', 'dominante', 'subdominante', 'relativa', 'paralela'];
    const RELACIONES_EXTENDIDAS = ['relativa_dominante', 'relativa_subdominante', 'mediantica'];

    const ORDEN_LEYENDA_CAPA1 = ['actual', 'candidata'];
    const ORDEN_LEYENDA_RELACIONES = RELACIONES_BASICAS.concat(RELACIONES_EXTENDIDAS);

    // Leyenda en gris neutro (saturación 0): la leyenda enseña el PATRÓN
    // (brillo/borde/insignia/trazo), nunca un tono real.
    const GRIS_LEYENDA_H = 0, GRIS_LEYENDA_S = 0;

    const CLAVE_LOCALSTORAGE_VER_MAS = 'circuloQuintasVerMasRelaciones';

    function crearSvg(tag) {
        return document.createElementNS('http://www.w3.org/2000/svg', tag);
    }

    function anguloCentroDeg(posicion) {
        return posicion * 30 - 90; // posición 0 arriba; ángulo crece en sentido horario
    }

    function puntoPolar(r, anguloDeg) {
        const rad = anguloDeg * Math.PI / 180;
        return { x: CENTRO + r * Math.cos(rad), y: CENTRO + r * Math.sin(rad) };
    }

    function pathSector(rInt, rExt, anguloCentro, anchoDeg) {
        const a0 = anguloCentro - anchoDeg / 2;
        const a1 = anguloCentro + anchoDeg / 2;
        const pIn0 = puntoPolar(rInt, a0), pOut0 = puntoPolar(rExt, a0);
        const pOut1 = puntoPolar(rExt, a1), pIn1 = puntoPolar(rInt, a1);
        return (
            'M ' + pIn0.x + ' ' + pIn0.y +
            ' L ' + pOut0.x + ' ' + pOut0.y +
            ' A ' + rExt + ' ' + rExt + ' 0 0 1 ' + pOut1.x + ' ' + pOut1.y +
            ' L ' + pIn1.x + ' ' + pIn1.y +
            ' A ' + rInt + ' ' + rInt + ' 0 0 0 ' + pIn0.x + ' ' + pIn0.y +
            ' Z'
        );
    }

    // Solo el arco exterior del sector (el "canto" visible cuando se eleva
    // -- un borde más claro simulando el filo superior de la pieza
    // levantada). Geometría pura, igual criterio que pathSector.
    function pathCanto(rExt, anguloCentro, anchoDeg) {
        const a0 = anguloCentro - anchoDeg / 2, a1 = anguloCentro + anchoDeg / 2;
        const p0 = puntoPolar(rExt - 1, a0), p1 = puntoPolar(rExt - 1, a1);
        return 'M ' + p0.x + ' ' + p0.y + ' A ' + (rExt - 1) + ' ' + (rExt - 1) + ' 0 0 1 ' + p1.x + ' ' + p1.y;
    }

    function indexarPorClave(lista) {
        const mapa = new Map();
        (lista || []).forEach(function (e) { mapa.set(e.posicion + '|' + e.modo, e); });
        return mapa;
    }

    function estadoDeSlice(clave, mapaActual, mapaAdonde) {
        if (mapaActual.has(clave)) return 'actual';
        if (mapaAdonde.has(clave)) return 'candidata';
        return 'neutral';
    }

    // Primer token del nombre ("Fa♯ mayor" -> "Fa♯") + sufijo 'm' para el
    // anillo menor -- el nombre completo ya viene localizado del backend
    // (_a_solfeo), acá solo se recorta para que entre en el sector.
    function etiquetaCorta(tonalidad, modo) {
        const token = (tonalidad || '').split(' ')[0];
        return modo === 'menor' ? token + 'm' : token;
    }

    function prefiereMovimientoReducido() {
        try {
            return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
        } catch (e) {
            return false;
        }
    }

    function leerPreferenciaVerMas() {
        try {
            return window.localStorage && window.localStorage.getItem(CLAVE_LOCALSTORAGE_VER_MAS) === '1';
        } catch (e) {
            return false; // localStorage bloqueado/no disponible -- el estado queda solo en memoria
        }
    }

    function guardarPreferenciaVerMas(valor) {
        try {
            if (window.localStorage) window.localStorage.setItem(CLAVE_LOCALSTORAGE_VER_MAS, valor ? '1' : '0');
        } catch (e) { /* idem -- sin romper el toggle en memoria */ }
    }

    function setHref(use, id) {
        use.setAttribute('href', '#' + id);
        use.setAttributeNS('http://www.w3.org/1999/xlink', 'xlink:href', '#' + id);
    }

    function dispararPulso(elemento, estiloActual) {
        if (typeof elemento.animate !== 'function') return;
        try {
            elemento.animate([
                { strokeWidth: (estiloActual.glowW * 1.8) + 'px', opacity: Math.min(estiloActual.glowOp * 2, 0.9) },
                { strokeWidth: estiloActual.glowW + 'px', opacity: 1 },
            ], { duration: DURACION_PULSO_MS, easing: 'ease-out' });
        } catch (e) { /* navegadores sin Web Animations API: sin pulso, sin romper el render */ }
    }

    // --- Construcción de los elementos persistentes (una sola vez por
    // contenedor) -- esto es lo que permite que las transiciones de CSS
    // animen entre el estado viejo y el nuevo en vez de simplemente
    // "saltar", porque el mismo <path>/<text> sigue existiendo entre
    // llamadas a render(). idPrefix: identifica el contenedor (único en el
    // documento) para que los ids de cada sub-elemento no choquen si hay
    // más de un círculo en la misma página -- son el href de la capa de
    // elevación (ver <use> más abajo).
    function crearElementosDeSlice(grupos, idPrefix, posicion, modo, rInt, rExt, onElegirReferencia) {
        const angulo = anguloCentroDeg(posicion);
        const d = pathSector(rInt, rExt, angulo, ANCHO_SECTOR_DEG);
        // Etiqueta hacia el borde interior de la banda, insignia pegada al
        // borde exterior -- ver el comentario de FRACCION_RADIO_ETIQUETA
        // más arriba para el porqué de estos valores específicos.
        const pMid = puntoPolar(rInt + FRACCION_RADIO_ETIQUETA * (rExt - rInt), angulo);
        const margenInsignia = modo === 'mayor' ? MARGEN_INSIGNIA_BORDE_MAYOR : MARGEN_INSIGNIA_BORDE_MENOR;
        const radioInsignia = modo === 'mayor' ? INSIGNIA_RADIO_MAYOR : INSIGNIA_RADIO_MENOR;
        const fuenteInsignia = modo === 'mayor' ? INSIGNIA_FUENTE_MAYOR : INSIGNIA_FUENTE_MENOR;
        const pIns = puntoPolar(rExt - margenInsignia, angulo);
        const idBase = idPrefix + '-' + posicion + '-' + modo;

        const glow = crearSvg('path');
        glow.setAttribute('id', idBase + '-glow');
        glow.setAttribute('d', d);
        glow.setAttribute('class', 'circulo-quintas__glow');
        glow.style.fill = 'none';
        grupos.glow.appendChild(glow);

        const fondo = crearSvg('path');
        fondo.setAttribute('id', idBase + '-fondo');
        fondo.setAttribute('d', d);
        fondo.setAttribute('class', 'circulo-quintas__sector');
        fondo.setAttribute('tabindex', '0');
        fondo.setAttribute('role', 'button');
        grupos.fondo.appendChild(fondo);

        function elegir() {
            if (typeof onElegirReferencia === 'function') onElegirReferencia(posicion, modo);
        }
        fondo.addEventListener('click', elegir);
        fondo.addEventListener('keydown', function (ev) {
            if (ev.key === 'Enter' || ev.key === ' ' || ev.key === 'Spacebar') {
                ev.preventDefault();
                elegir();
            }
        });

        const contornoOrigen = crearSvg('path');
        contornoOrigen.setAttribute('id', idBase + '-contorno');
        contornoOrigen.setAttribute('d', d);
        contornoOrigen.setAttribute('class', 'circulo-quintas__contorno-origen');
        contornoOrigen.style.fill = 'none';
        contornoOrigen.style.stroke = '#ffffff';
        contornoOrigen.style.strokeWidth = '2';
        contornoOrigen.style.strokeDasharray = '5 4';
        contornoOrigen.style.opacity = '0';
        contornoOrigen.style.pointerEvents = 'none';
        grupos.contorno.appendChild(contornoOrigen);

        // CAPA 2: segundo anillo de trazo propio (relación desde la
        // tónica de referencia) -- color de acento fijo, nunca el tono de
        // la posición (ver RELACIONES/COLOR_RELACION).
        const anilloRelacion = crearSvg('path');
        anilloRelacion.setAttribute('id', idBase + '-relacion');
        anilloRelacion.setAttribute('d', d);
        anilloRelacion.setAttribute('class', 'circulo-quintas__anillo-relacion');
        anilloRelacion.style.fill = 'none';
        anilloRelacion.style.stroke = COLOR_RELACION;
        anilloRelacion.style.opacity = '0';
        anilloRelacion.style.pointerEvents = 'none';
        grupos.relacion.appendChild(anilloRelacion);

        const texto = crearSvg('text');
        texto.setAttribute('id', idBase + '-texto');
        texto.setAttribute('x', pMid.x);
        texto.setAttribute('y', pMid.y);
        texto.setAttribute('text-anchor', 'middle');
        texto.setAttribute('dominant-baseline', 'middle');
        texto.setAttribute('class', 'circulo-quintas__texto');
        texto.style.fontFamily = 'var(--font-body)';
        texto.style.fontSize = modo === 'mayor' ? '15px' : '13px';
        texto.style.pointerEvents = 'none';
        grupos.texto.appendChild(texto);

        // Insignia de CAPA 2 (T/R/V/IV/Rv/IVr/P/M). <title> propio para el
        // hover (punto 2 del pedido) -- la lectura táctil pasa por la
        // leyenda (desplegable, ver construirFilaRelacionLeyenda), esto es
        // solo el refuerzo de mouse.
        const insigniaCirculo = crearSvg('circle');
        insigniaCirculo.setAttribute('id', idBase + '-insignia-circulo');
        insigniaCirculo.setAttribute('cx', pIns.x);
        insigniaCirculo.setAttribute('cy', pIns.y);
        insigniaCirculo.setAttribute('r', radioInsignia);
        // Clase extra en el anillo menor (interior) para poder agrandar SOLO
        // esa insignia en mobile sin tocar la del anillo mayor -- ver la
        // regla @media en asegurarEstilosBase. El anillo mayor no la
        // necesita: a 9px/9px ya tenía aire de sobra (ver el chequeo de
        // superposición de la ronda anterior).
        insigniaCirculo.setAttribute('class', 'circulo-quintas__insignia-circulo' + (modo === 'menor' ? ' circulo-quintas__insignia-circulo--menor' : ''));
        insigniaCirculo.style.fill = 'var(--surface)';
        insigniaCirculo.style.stroke = COLOR_RELACION;
        insigniaCirculo.style.strokeWidth = '1.5';
        insigniaCirculo.style.opacity = '0';
        insigniaCirculo.style.pointerEvents = 'none';
        const insigniaTitulo = crearSvg('title');
        insigniaCirculo.appendChild(insigniaTitulo);
        grupos.insignia.appendChild(insigniaCirculo);

        const insigniaTexto = crearSvg('text');
        insigniaTexto.setAttribute('id', idBase + '-insignia-texto');
        insigniaTexto.setAttribute('x', pIns.x);
        insigniaTexto.setAttribute('y', pIns.y);
        insigniaTexto.setAttribute('text-anchor', 'middle');
        insigniaTexto.setAttribute('dominant-baseline', 'middle');
        insigniaTexto.setAttribute('class', 'circulo-quintas__insignia-texto' + (modo === 'menor' ? ' circulo-quintas__insignia-texto--menor' : ''));
        insigniaTexto.style.fontSize = fuenteInsignia + 'px';
        insigniaTexto.style.fontWeight = '700';
        insigniaTexto.style.fill = COLOR_RELACION;
        insigniaTexto.style.opacity = '0';
        insigniaTexto.style.pointerEvents = 'none';
        grupos.insignia.appendChild(insigniaTexto);

        return {
            glow: glow, fondo: fondo, contornoOrigen: contornoOrigen,
            anilloRelacion: anilloRelacion, texto: texto,
            insigniaCirculo: insigniaCirculo, insigniaTexto: insigniaTexto,
            insigniaTitulo: insigniaTitulo,
            idGlow: idBase + '-glow', idFondo: idBase + '-fondo', idContorno: idBase + '-contorno',
            idRelacion: idBase + '-relacion', idTexto: idBase + '-texto',
            idInsigniaCirculo: idBase + '-insignia-circulo', idInsigniaTexto: idBase + '-insignia-texto',
        };
    }

    let contadorContenedores = 0;

    function construirEstructura(contenedor, opts) {
        contenedor.innerHTML = '';
        contadorContenedores += 1;
        const idPrefix = 'cq' + contadorContenedores;
        const onElegirReferencia = opts.onElegirReferencia;

        const svg = crearSvg('svg');
        // viewBox con MARGEN_SVG de margen real en cada lado (no 0 0
        // 2*CENTRO 2*CENTRO) -- la elevación desplaza+escala+agrega un halo
        // que puede pintar más allá de R_MAYOR_EXT, y un sector cerca del
        // borde (arriba/costados) se recortaría sin este margen.
        svg.setAttribute('viewBox', (-MARGEN_SVG) + ' ' + (-MARGEN_SVG) + ' ' + (CENTRO * 2 + MARGEN_SVG * 2) + ' ' + (CENTRO * 2 + MARGEN_SVG * 2));
        svg.setAttribute('class', 'circulo-quintas__svg');
        svg.setAttribute('role', 'img');

        // 6 capas completas (todo el anillo mayor + menor en cada una),
        // nunca intercaladas por sector -- así el resplandor/anillo de un
        // sector jamás queda dibujado por encima del texto/insignia de otro.
        const grupos = {
            glow: crearSvg('g'),
            fondo: crearSvg('g'),
            contorno: crearSvg('g'),
            relacion: crearSvg('g'),
            texto: crearSvg('g'),
            insignia: crearSvg('g'),
        };
        svg.appendChild(grupos.glow);
        svg.appendChild(grupos.fondo);
        svg.appendChild(grupos.contorno);
        svg.appendChild(grupos.relacion);
        svg.appendChild(grupos.texto);
        svg.appendChild(grupos.insignia);

        const sectores = new Map();
        for (let posicion = 0; posicion < 12; posicion++) {
            sectores.set(posicion + '|mayor', crearElementosDeSlice(grupos, idPrefix, posicion, 'mayor', R_MAYOR_INT, R_MAYOR_EXT, onElegirReferencia));
            sectores.set(posicion + '|menor', crearElementosDeSlice(grupos, idPrefix, posicion, 'menor', R_MENOR_INT, R_MENOR_EXT, onElegirReferencia));
        }

        // Capa de elevación: una copia (<use>, nunca el nodo original) del
        // sector recién tocado, dibujada por ENCIMA de las 24 persistentes
        // -- así se eleva visualmente sin reordenar el DOM de los sectores
        // (reordenar reiniciaría sus transiciones de CSS). pointer-events:
        // none en toda la capa -- el click/foco sigue viviendo únicamente
        // en el sector base, elevado o no (ver construirEstructura más
        // abajo, "mantené el click... funcionando sobre el sector
        // elevado").
        const gElevacion = crearSvg('g');
        gElevacion.setAttribute('class', 'circulo-quintas__elevado-capa');
        gElevacion.style.opacity = '0';
        gElevacion.style.pointerEvents = 'none';
        const usoGlow = crearSvg('use');
        const usoFondo = crearSvg('use');
        const usoContorno = crearSvg('use');
        const usoRelacion = crearSvg('use');
        const usoTexto = crearSvg('use');
        const usoInsigniaCirculo = crearSvg('use');
        const usoInsigniaTexto = crearSvg('use');
        [usoGlow, usoFondo, usoContorno, usoRelacion, usoTexto, usoInsigniaCirculo, usoInsigniaTexto]
            .forEach(function (u) { u.style.pointerEvents = 'none'; gElevacion.appendChild(u); });
        // El "canto" (borde superior más claro) no es una copia de nada --
        // se dibuja de cero, solo mientras el sector está elevado, con la
        // geometría del sector objetivo (ver pathCanto/actualizarElevacion).
        const canto = crearSvg('path');
        canto.setAttribute('class', 'circulo-quintas__canto');
        canto.style.fill = 'none';
        // Más brillante que la versión original (0.55 de opacidad) --
        // sobre fondo oscuro el canto es parte de la señal principal de
        // "esto está elevado", no un detalle sutil.
        canto.style.stroke = 'rgba(255, 255, 255, 0.85)';
        canto.style.strokeWidth = '3';
        canto.style.strokeLinecap = 'round';
        gElevacion.appendChild(canto);
        svg.appendChild(gElevacion);

        // Centro del círculo: SOLO el nombre del acorde tocado -- la lista
        // de tonalidades donde funciona (donde_estoy) y el origen de la
        // modulación no se repiten acá (bug real: se superponían con los
        // sectores, y de cualquier forma ya se ven iluminados en los
        // sectores / en la línea lateral de la página, ver
        // midi_armonia.html). El tamaño de fuente se ajusta por longitud
        // de texto (ajustarFuenteCentro) para que un nombre largo nunca se
        // salga del círculo interior. La tonalidad de referencia YA NO
        // vive acá (ver chipReferencia más abajo): dentro del SVG quedaba
        // demasiado chica para ser legible y, a la vez, duplicada con la
        // línea del panel lateral de la página -- ahora es un único
        // componente reutilizable, en HTML normal (no SVG), debajo del
        // círculo.
        const gCentro = crearSvg('g');
        gCentro.setAttribute('class', 'circulo-quintas__centro');
        const textoAcorde = crearSvg('text');
        textoAcorde.setAttribute('x', CENTRO); textoAcorde.setAttribute('y', CENTRO);
        textoAcorde.setAttribute('text-anchor', 'middle'); textoAcorde.setAttribute('dominant-baseline', 'middle');
        textoAcorde.style.fontFamily = 'var(--font-display)';
        textoAcorde.style.fontWeight = '600';
        textoAcorde.style.fill = 'var(--ink)';
        textoAcorde.style.pointerEvents = 'none';
        gCentro.appendChild(textoAcorde);
        svg.appendChild(gCentro);

        contenedor.appendChild(svg);

        // Componente reutilizable único para la tonalidad de referencia --
        // HTML normal (no SVG), para poder ser legible sin pelear por
        // espacio dentro del círculo. Un solo lugar en toda la página
        // (ver midi_armonia.html, de donde se sacó la línea duplicada del
        // panel lateral).
        const chipReferencia = document.createElement('div');
        chipReferencia.className = 'circulo-quintas__chip-referencia';
        chipReferencia.hidden = true;
        contenedor.appendChild(chipReferencia);

        const leyenda = construirLeyenda();
        contenedor.appendChild(leyenda.el);

        const estado = {
            svg: svg, sectores: sectores,
            centro: { acorde: textoAcorde },
            chipReferencia: chipReferencia,
            elevacion: {
                grupo: gElevacion, canto: canto,
                usoGlow: usoGlow, usoFondo: usoFondo, usoContorno: usoContorno, usoRelacion: usoRelacion,
                usoTexto: usoTexto, usoInsigniaCirculo: usoInsigniaCirculo, usoInsigniaTexto: usoInsigniaTexto,
            },
            leyenda: leyenda,
            mostrarExtendidas: leerPreferenciaVerMas(),
            ultimosDatos: null, ultimasOpts: null,
        };

        leyenda.botonVerMas.addEventListener('click', function () {
            estado.mostrarExtendidas = !estado.mostrarExtendidas;
            guardarPreferenciaVerMas(estado.mostrarExtendidas);
            if (estado.ultimosDatos) aplicarDatos(estado, estado.ultimosDatos, estado.ultimasOpts || {});
        });

        return estado;
    }

    function actualizarSlice(elementos, h, estado, factorGlow) {
        const estilo = ESTILOS[estado];

        // El color del resplandor se deriva del BORDE del mismo estado --
        // la maqueta fija ancho+opacidad del resplandor pero no un color
        // propio, así que se reusa el del borde en vez de inventar un
        // tercer valor. factorGlow (<1 mientras OTRO sector está elevado,
        // 1 en cualquier otro caso) atenúa la opacidad del resplandor para
        // que la elevación quede como la señal dominante -- ver
        // FACTOR_GLOW_NO_ELEVADO. SOPORTA_OKLCH decide una sola vez, acá y
        // en todo lugar donde se pinta un color de CAPA 1, entre el oklch()
        // de brillo uniforme (ver OKLCH_ESTILOS) y el hsl() de siempre --
        // nunca ambos para el mismo elemento al mismo tiempo.
        if (SOPORTA_OKLCH) {
            const ok = OKLCH_ESTILOS[estado];
            elementos.fondo.style.fill = oklch(ok.fillL, ok.fillC, h);
            elementos.fondo.style.stroke = oklch(ok.borderL, ok.borderC, h);
            elementos.glow.style.stroke = oklcha(ok.borderL, ok.borderC, h, estilo.glowOp * factorGlow);
        } else {
            elementos.fondo.style.fill = hsl(h, estilo.fillS, estilo.fillL);
            elementos.fondo.style.stroke = hsl(h, estilo.borderS, estilo.borderL);
            elementos.glow.style.stroke = hsla(h, estilo.borderS, estilo.borderL, estilo.glowOp * factorGlow);
        }
        elementos.fondo.style.strokeWidth = String(estilo.borderW);
        elementos.glow.style.strokeWidth = estilo.glowW + 'px';

        elementos.texto.style.fill = TEXTO_OSCURO[estado] ? hsl(h, 60, 8) : hsl(h, 25, 72);
        elementos.texto.style.fontWeight = estado === 'actual' ? '700' : '500';
    }

    function actualizarAnilloRelacion(elementos, relacion, descripciones) {
        const estilo = relacion ? RELACIONES[relacion.relacion] : null;
        if (!estilo) {
            elementos.anilloRelacion.style.opacity = '0';
            elementos.insigniaCirculo.style.opacity = '0';
            elementos.insigniaTexto.style.opacity = '0';
            elementos.insigniaTitulo.textContent = '';
            return;
        }
        elementos.anilloRelacion.style.strokeWidth = estilo.width + 'px';
        elementos.anilloRelacion.style.strokeDasharray = estilo.dash || 'none';
        elementos.anilloRelacion.style.opacity = '1';
        elementos.insigniaCirculo.style.opacity = '1';
        elementos.insigniaTexto.style.opacity = '1';
        elementos.insigniaTexto.textContent = estilo.insignia;
        elementos.insigniaTitulo.textContent = (descripciones && descripciones[relacion.relacion]) || estilo.insignia;
    }

    // Tamaño de fuente SVG (en px, como número) que evita que `texto`
    // desborde el círculo interior (diámetro ~ 2*R_MENOR_INT, con margen) --
    // geometría/estimación de ancho de texto, no lógica musical. Clampeado
    // entre un mínimo y un máximo razonables.
    function ajustarFuenteCentro(texto, maxPx, minPx, anchoDisponiblePx) {
        const longitud = Math.max((texto || '').length, 1);
        const estimado = anchoDisponiblePx / (longitud * 0.62);
        return Math.max(minPx, Math.min(maxPx, estimado));
    }

    function objetivoElevacion(datosSeguro) {
        const ac = datosSeguro.acorde_actual;
        if (!ac || ac.posicion === null || ac.posicion === undefined || !ac.modo) return null;
        return { posicion: ac.posicion, modo: ac.modo };
    }

    // Mueve la capa de elevación al sector objetivo (o la esconde si no
    // hay ninguno -- acorde sin elevación posible, o sin acorde). Nunca
    // transiciona el `transform` (solo la opacidad) -- si transicionara,
    // saltar de un sector elevado a OTRO sector distinto se vería como un
    // deslizamiento cruzando el círculo entero, que no es "subir/bajar".
    function actualizarElevacion(estado, objetivo) {
        const elev = estado.elevacion;
        if (!objetivo) {
            elev.grupo.style.opacity = '0';
            return false;
        }
        const clave = objetivo.posicion + '|' + objetivo.modo;
        const elementos = estado.sectores.get(clave);
        if (!elementos) {
            elev.grupo.style.opacity = '0';
            return false;
        }

        setHref(elev.usoGlow, elementos.idGlow);
        setHref(elev.usoFondo, elementos.idFondo);
        setHref(elev.usoContorno, elementos.idContorno);
        setHref(elev.usoRelacion, elementos.idRelacion);
        setHref(elev.usoTexto, elementos.idTexto);
        setHref(elev.usoInsigniaCirculo, elementos.idInsigniaCirculo);
        setHref(elev.usoInsigniaTexto, elementos.idInsigniaTexto);

        const rInt = objetivo.modo === 'mayor' ? R_MAYOR_INT : R_MENOR_INT;
        const rExt = objetivo.modo === 'mayor' ? R_MAYOR_EXT : R_MENOR_EXT;
        const angulo = anguloCentroDeg(objetivo.posicion);
        const pMid = puntoPolar((rInt + rExt) / 2, angulo);
        const rad = angulo * Math.PI / 180;
        const dx = Math.cos(rad) * ELEVACION_DIST_PX;
        const dy = Math.sin(rad) * ELEVACION_DIST_PX;

        elev.grupo.style.setProperty('--dx', dx.toFixed(2) + 'px');
        elev.grupo.style.setProperty('--dy', dy.toFixed(2) + 'px');
        // Halo CLARO del propio tono del sector (ver el comentario de
        // ELEVACION_DIST_PX) -- reemplaza la sombra oscura original, que
        // sobre un fondo casi negro no se veía. Se expresa como variable
        // CSS para que el filter en asegurarEstilosBase lo pueda usar sin
        // reconstruirse por sector.
        elev.grupo.style.setProperty('--halo-color', hsla(hueDePosicion(objetivo.posicion), 85, 72, 0.85));
        elev.grupo.style.transform = 'translate(var(--dx), var(--dy)) scale(' + ELEVACION_ESCALA + ')';
        elev.grupo.style.transformOrigin = pMid.x.toFixed(2) + 'px ' + pMid.y.toFixed(2) + 'px';
        elev.canto.setAttribute('d', pathCanto(rExt, angulo, ANCHO_SECTOR_DEG));

        elev.grupo.style.opacity = '1';
        return true;
    }

    function render(contenedor, datos, opciones) {
        asegurarEstilosBase();
        const opts = opciones || {};
        const datosSeguro = datos || {};
        const posiciones = datosSeguro.posiciones || [];

        let estado = cacheContenedores.get(contenedor);

        if (posiciones.length === 0) {
            // Sin la tabla fija todavía no hay nada para dibujar -- si ya
            // había un círculo armado de una llamada anterior, se deja tal
            // cual en vez de borrarlo por una respuesta transitoriamente
            // incompleta.
            return;
        }

        if (!estado) {
            estado = construirEstructura(contenedor, opts);
            cacheContenedores.set(contenedor, estado);
        }

        estado.ultimosDatos = datosSeguro;
        estado.ultimasOpts = opts;
        aplicarDatos(estado, datosSeguro, opts);
    }

    // Separado de render() para que el toggle "Ver más relaciones" pueda
    // volver a aplicar los ÚLTIMOS datos ya recibidos sin pedirle nada
    // nuevo al servidor (es un filtro de qué mostrar, no un cambio de
    // estado musical -- no hace falta un round-trip para eso).
    function aplicarDatos(estado, datosSeguro, opts) {
        const mapaActual = indexarPorClave(datosSeguro.donde_estoy);
        const mapaAdonde = indexarPorClave(datosSeguro.adonde_puedo_ir);
        const mapaOrigen = indexarPorClave(datosSeguro.origen);
        const relacionesVisibles = (datosSeguro.relaciones || []).filter(function (r) {
            return estado.mostrarExtendidas || RELACIONES_EXTENDIDAS.indexOf(r.relacion) === -1;
        });
        const mapaRelaciones = indexarPorClave(relacionesVisibles);
        const descripciones = (opts.textos && opts.textos.descripciones) || {};
        const sinMovimiento = prefiereMovimientoReducido();
        const objetivo = objetivoElevacion(datosSeguro);
        const claveElevada = objetivo ? (objetivo.posicion + '|' + objetivo.modo) : null;

        (datosSeguro.posiciones || []).forEach(function (entry) {
            const clave = entry.posicion + '|' + entry.modo;
            const elementos = estado.sectores.get(clave);
            if (!elementos) return; // defensivo: una posición fuera de 0-11 nunca debería llegar

            elementos.texto.textContent = etiquetaCorta(entry.tonalidad, entry.modo);
            elementos.fondo.setAttribute(
                'aria-label',
                (opts.textos && opts.textos.elegirReferenciaAria) ?
                    opts.textos.elegirReferenciaAria.replace('{tonalidad}', entry.tonalidad) :
                    entry.tonalidad
            );

            const estadoSlice = estadoDeSlice(clave, mapaActual, mapaAdonde);
            const h = hueDePosicion(entry.posicion);
            const factorGlow = (claveElevada && clave !== claveElevada) ? FACTOR_GLOW_NO_ELEVADO : 1;
            actualizarSlice(elementos, h, estadoSlice, factorGlow);
            actualizarAnilloRelacion(elementos, mapaRelaciones.get(clave), descripciones);

            elementos.contornoOrigen.style.opacity = mapaOrigen.has(clave) ? '1' : '0';

            // Pulso breve en el sector de la tonalidad recién confirmada --
            // se dispara en cada render() para los sectores en estado
            // 'actual'. Si ESTE sector es además el elevado, el pulso se
            // dispara en la capa de elevación (más abajo) en vez de acá,
            // para no competir con el mismo resplandor pulsando dos veces
            // a la vez (una a cada posición, base y elevada).
            if (estadoSlice === 'actual' && !sinMovimiento && clave !== claveElevada) {
                dispararPulso(elementos.glow, ESTILOS.actual);
            }
        });

        const elevado = actualizarElevacion(estado, objetivo);
        if (elevado && !sinMovimiento) {
            dispararPulso(estado.elevacion.usoGlow, ESTILOS.actual);
        }

        const t = opts.textos || {};
        const nombreAcorde = datosSeguro.acorde_actual ? datosSeguro.acorde_actual.nombre : '—';
        estado.centro.acorde.textContent = nombreAcorde;
        estado.centro.acorde.style.fontSize = ajustarFuenteCentro(nombreAcorde, 26, 14, R_MENOR_INT * 2 - 20) + 'px';

        // Único lugar en toda la página donde se muestra la tonalidad de
        // referencia (ver midi_armonia.html -- la línea del panel lateral
        // se sacó, quedaba duplicada). Sin la palabra "(automática)" salvo
        // que corresponda, y sin ningún sufijo cuando fue elegida por
        // click -- la ausencia de sufijo ya comunica eso.
        if (datosSeguro.tonica_referencia) {
            const prefijo = t.referenciaPrefijo || 'Referencia:';
            const sufijoAutomatica = datosSeguro.tonica_referencia.por_defecto ?
                ' ' + (t.referenciaAutomatica || '(automática)') : '';
            estado.chipReferencia.textContent = prefijo + ' ' + datosSeguro.tonica_referencia.tonalidad + sufijoAutomatica;
            estado.chipReferencia.hidden = false;
        } else {
            estado.chipReferencia.hidden = true;
        }

        actualizarLeyenda(estado.leyenda, t, estado.mostrarExtendidas);
    }

    // --- Leyenda ---
    function construirSwatchCapa1(estilo, textoOscuro) {
        const h = GRIS_LEYENDA_H, s = GRIS_LEYENDA_S;
        const svg = crearSvg('svg');
        svg.setAttribute('viewBox', '0 0 32 32');
        svg.setAttribute('class', 'circulo-quintas__swatch-svg');

        const glow = crearSvg('circle');
        glow.setAttribute('cx', 16); glow.setAttribute('cy', 16); glow.setAttribute('r', 9);
        glow.style.fill = 'none';
        glow.style.stroke = hsla(h, s, estilo.borderL, estilo.glowOp);
        glow.style.strokeWidth = estilo.glowW + 'px';
        svg.appendChild(glow);

        const fondo = crearSvg('circle');
        fondo.setAttribute('cx', 16); fondo.setAttribute('cy', 16); fondo.setAttribute('r', 9);
        fondo.style.fill = hsl(h, s, estilo.fillL);
        fondo.style.stroke = hsl(h, s, estilo.borderL);
        fondo.style.strokeWidth = String(estilo.borderW);
        svg.appendChild(fondo);
        return svg;
    }

    // Swatch + <title> SVG (hover) -- la lectura táctil/sin-hover pasa por
    // <details>/<summary> en construirFilaRelacionLeyenda, esto es el
    // refuerzo de mouse (punto 2 del pedido: "un <title> SVG por insignia
    // para el hover").
    function construirSwatchRelacion(estilo) {
        const svg = crearSvg('svg');
        svg.setAttribute('viewBox', '0 0 32 32');
        svg.setAttribute('class', 'circulo-quintas__swatch-svg');

        const titulo = crearSvg('title');
        svg.appendChild(titulo);

        const fondo = crearSvg('circle');
        fondo.setAttribute('cx', 16); fondo.setAttribute('cy', 16); fondo.setAttribute('r', 9);
        fondo.style.fill = hsl(GRIS_LEYENDA_H, GRIS_LEYENDA_S, 20);
        fondo.style.stroke = estilo.dash ? 'none' : COLOR_RELACION;
        svg.appendChild(fondo);

        const anillo = crearSvg('circle');
        anillo.setAttribute('cx', 16); anillo.setAttribute('cy', 16); anillo.setAttribute('r', 13);
        anillo.style.fill = 'none';
        anillo.style.stroke = COLOR_RELACION;
        anillo.style.strokeWidth = estilo.width + 'px';
        if (estilo.dash) anillo.style.strokeDasharray = estilo.dash;
        svg.appendChild(anillo);

        const texto = crearSvg('text');
        texto.setAttribute('x', 16); texto.setAttribute('y', 16);
        texto.setAttribute('text-anchor', 'middle'); texto.setAttribute('dominant-baseline', 'middle');
        texto.style.fontSize = '8px';
        texto.style.fontWeight = '700';
        texto.style.fill = COLOR_RELACION;
        texto.textContent = estilo.insignia;
        svg.appendChild(texto);
        return { svg: svg, titulo: titulo };
    }

    // Fila de relación como <details>/<summary>: en táctil (sin hover) un
    // toque despliega la descripción corta -- nativo, accesible por
    // teclado, sin JS de estado propio. Las filas "extendidas" (Rv/IVr/M)
    // se ocultan con el atributo `hidden` cuando el toggle está apagado --
    // eso las saca del flujo (no ocupan espacio) Y de la cadena de
    // tabulación (no son enfocables) al mismo tiempo, sin lógica aparte.
    function construirFilaRelacionLeyenda(clave) {
        const detalle = document.createElement('details');
        detalle.className = 'circulo-quintas__leyenda-fila--relacion';
        const resumen = document.createElement('summary');
        const swatch = construirSwatchRelacion(RELACIONES[clave]);
        resumen.appendChild(swatch.svg);
        const etiqueta = document.createElement('span');
        resumen.appendChild(etiqueta);
        detalle.appendChild(resumen);
        const descripcion = document.createElement('p');
        descripcion.className = 'circulo-quintas__leyenda-desc';
        detalle.appendChild(descripcion);
        return { detalle: detalle, etiqueta: etiqueta, descripcion: descripcion, titulo: swatch.titulo };
    }

    function construirLeyenda() {
        const cont = document.createElement('div');
        cont.className = 'circulo-quintas__leyenda';

        const filasPorClave = {};

        ORDEN_LEYENDA_CAPA1.forEach(function (clave) {
            const fila = document.createElement('div');
            fila.className = 'circulo-quintas__leyenda-fila';
            fila.appendChild(construirSwatchCapa1(ESTILOS[clave], TEXTO_OSCURO[clave]));
            const etiqueta = document.createElement('span');
            fila.appendChild(etiqueta);
            cont.appendChild(fila);
            filasPorClave[clave] = { etiqueta: etiqueta };
        });

        // Fila aparte para el contorno punteado de "origen" -- no es un
        // estado de relleno, es independiente.
        const filaOrigen = document.createElement('div');
        filaOrigen.className = 'circulo-quintas__leyenda-fila';
        const swatchOrigen = document.createElement('span');
        swatchOrigen.className = 'circulo-quintas__swatch-origen';
        filaOrigen.appendChild(swatchOrigen);
        const etiquetaOrigen = document.createElement('span');
        filaOrigen.appendChild(etiquetaOrigen);
        cont.appendChild(filaOrigen);

        // Bloque aparte (ancho completo) para las relaciones de CAPA 2 --
        // el toggle y las filas desplegables conviven mal mezcladas en la
        // fila corta de arriba (swatches chicos en línea).
        const bloqueRelaciones = document.createElement('div');
        bloqueRelaciones.className = 'circulo-quintas__leyenda-relaciones';

        const botonVerMas = document.createElement('button');
        botonVerMas.type = 'button';
        botonVerMas.className = 'circulo-quintas__boton-ver-mas';
        bloqueRelaciones.appendChild(botonVerMas);

        ORDEN_LEYENDA_RELACIONES.forEach(function (clave) {
            const fila = construirFilaRelacionLeyenda(clave);
            bloqueRelaciones.appendChild(fila.detalle);
            filasPorClave[clave] = fila;
        });
        cont.appendChild(bloqueRelaciones);

        const caption = document.createElement('p');
        caption.className = 'circulo-quintas__leyenda-caption';
        cont.appendChild(caption);

        return { el: cont, filasPorClave: filasPorClave, etiquetaOrigen: etiquetaOrigen, caption: caption, botonVerMas: botonVerMas };
    }

    function actualizarLeyenda(leyenda, textos, mostrarExtendidas) {
        const t = textos || {};
        const descripciones = t.descripciones || {};

        ORDEN_LEYENDA_CAPA1.forEach(function (clave) {
            leyenda.filasPorClave[clave].etiqueta.textContent = t[clave] || clave;
        });
        leyenda.etiquetaOrigen.textContent = t.origen || 'origen';

        ORDEN_LEYENDA_RELACIONES.forEach(function (clave) {
            const fila = leyenda.filasPorClave[clave];
            fila.etiqueta.textContent = t[clave] || clave;
            const desc = descripciones[clave] || '';
            fila.descripcion.textContent = desc;
            fila.titulo.textContent = desc;
            const esExtendida = RELACIONES_EXTENDIDAS.indexOf(clave) !== -1;
            fila.detalle.hidden = esExtendida && !mostrarExtendidas;
        });

        leyenda.botonVerMas.textContent = mostrarExtendidas ?
            (t.verMenosRelaciones || 'Ver menos relaciones') : (t.verMasRelaciones || 'Ver más relaciones');
        leyenda.botonVerMas.setAttribute('aria-pressed', mostrarExtendidas ? 'true' : 'false');

        leyenda.caption.textContent = t.leyendaCaption || '';
    }

    // Se inyecta una sola vez (guardado idempotente) -- cualquier página
    // que use este componente no necesita duplicar este CSS a mano.
    function asegurarEstilosBase() {
        if (document.getElementById('circulo-quintas-estilos')) return;
        const style = document.createElement('style');
        style.id = 'circulo-quintas-estilos';
        style.textContent =
            '.circulo-quintas__svg { width: 100%; max-width: 460px; display: block; margin: 0 auto; overflow: visible; }' +
            '.circulo-quintas__sector { cursor: pointer; transition: fill ' + DURACION_TRANSICION_MS + 'ms ease, stroke ' + DURACION_TRANSICION_MS + 'ms ease, stroke-width ' + DURACION_TRANSICION_MS + 'ms ease; }' +
            '.circulo-quintas__sector:focus-visible { outline: 2px solid ' + COLOR_RELACION + '; outline-offset: 2px; }' +
            '.circulo-quintas__glow { transition: stroke ' + DURACION_TRANSICION_MS + 'ms ease, stroke-width ' + DURACION_TRANSICION_MS + 'ms ease; }' +
            '.circulo-quintas__contorno-origen, .circulo-quintas__anillo-relacion, .circulo-quintas__insignia-circulo, .circulo-quintas__insignia-texto { transition: opacity ' + DURACION_TRANSICION_MS + 'ms ease; }' +
            '.circulo-quintas__texto { transition: fill ' + DURACION_TRANSICION_MS + 'ms ease; }' +
            '.circulo-quintas__centro text { transition: font-size ' + DURACION_TRANSICION_MS + 'ms ease; }' +
            // Capa de elevación: solo la OPACIDAD transiciona (simula
            // "subir/bajar" sin deslizar entre dos sectores distintos, ver
            // actualizarElevacion). El halo (dos drop-shadow encadenados,
            // uno ajustado blanco y uno más ancho del tono del sector via
            // --halo-color) reemplaza la sombra oscura original -- sobre
            // el fondo casi negro del sitio una sombra oscura es
            // invisible; un halo claro SÍ se ve. brightness da el "mayor
            // brillo" pedido; el "canto" (el <path> propio) ya viene con
            // su color claro fijo.
            '.circulo-quintas__elevado-capa { transition: opacity ' + DURACION_TRANSICION_MS + 'ms ease; filter: drop-shadow(0 0 4px rgba(255,255,255,0.9)) drop-shadow(0 0 18px var(--halo-color, #ffffff)) brightness(1.18); }' +
            '@media (prefers-reduced-motion: reduce) { .circulo-quintas__sector, .circulo-quintas__glow, .circulo-quintas__contorno-origen, .circulo-quintas__anillo-relacion, .circulo-quintas__insignia-circulo, .circulo-quintas__insignia-texto, .circulo-quintas__texto, .circulo-quintas__centro text, .circulo-quintas__elevado-capa { transition: none !important; } }' +
            // Componente único de la tonalidad de referencia (ver punto 4
            // del segundo pulido) -- HTML normal, legible, debajo del
            // círculo; reemplaza el texto diminuto que antes vivía dentro
            // del SVG y la línea duplicada del panel lateral de la página.
            '.circulo-quintas__chip-referencia { display: table; margin: 0.85rem auto 0; padding: 0.4rem 1rem; border-radius: 999px; border: 1px solid ' + COLOR_RELACION + '; background: color-mix(in srgb, ' + COLOR_RELACION + ' 14%, transparent); color: ' + COLOR_RELACION + '; font-family: var(--font-body); font-size: 0.95rem; font-weight: 600; text-align: center; max-width: 90%; }' +
            '.circulo-quintas__leyenda { display: flex; flex-wrap: wrap; gap: 0.6rem 1.1rem; justify-content: center; align-items: flex-start; margin-top: 1.1rem; font-size: 0.8125rem; color: var(--ink-soft); }' +
            '.circulo-quintas__leyenda-fila { display: flex; align-items: center; gap: 0.4rem; }' +
            '.circulo-quintas__swatch-svg { width: 1.6rem; height: 1.6rem; flex-shrink: 0; }' +
            '.circulo-quintas__swatch-origen { width: 1.1rem; height: 1.1rem; min-width: 1.1rem; border-radius: 50%; display: inline-block; box-sizing: border-box; border: 2px dashed #ffffff; }' +
            // Dos columnas por defecto (pedido: "reducir su alto" -- 8 filas
            // apiladas de a una hacían la leyenda muy larga) -- el botón
            // "Ver más relaciones" ocupa las dos columnas (grid-column:
            // 1/-1) para no quedar metido adentro de una de ellas. Colapsa a
            // UNA columna en pantallas angostas (@media más abajo) -- ahí sí
            // apilar de a una es lo que entra sin forzar scroll horizontal.
            '.circulo-quintas__leyenda-relaciones { width: 100%; display: grid; grid-template-columns: repeat(2, minmax(0, 22rem)); justify-content: center; gap: 0.4rem; margin-top: 0.3rem; }' +
            '.circulo-quintas__leyenda-relaciones > .circulo-quintas__boton-ver-mas { grid-column: 1 / -1; justify-self: center; }' +
            '.circulo-quintas__boton-ver-mas { border: 1px solid var(--line-input, #4a4a4a); background: transparent; color: inherit; border-radius: 999px; padding: 0.3rem 0.9rem; font-size: 0.75rem; cursor: pointer; }' +
            '.circulo-quintas__boton-ver-mas:hover { opacity: 0.8; }' +
            '.circulo-quintas__boton-ver-mas:focus-visible { outline: 2px solid ' + COLOR_RELACION + '; outline-offset: 2px; }' +
            '.circulo-quintas__leyenda-fila--relacion { width: 100%; border: 1px solid var(--line-input, #4a4a4a); border-radius: 0.6rem; padding: 0.4rem 0.6rem; box-sizing: border-box; }' +
            '.circulo-quintas__leyenda-fila--relacion[hidden] { display: none !important; }' +
            '.circulo-quintas__leyenda-fila--relacion summary { display: flex; align-items: center; gap: 0.5rem; cursor: pointer; list-style: none; }' +
            '.circulo-quintas__leyenda-fila--relacion summary::-webkit-details-marker { display: none; }' +
            '.circulo-quintas__leyenda-desc { margin: 0.35rem 0 0; font-size: 0.75rem; line-height: 1.4; }' +
            '.circulo-quintas__leyenda-caption { width: 100%; text-align: center; font-size: 0.75rem; color: var(--ink-soft); margin: 0.3rem 0 0; }' +
            '@media (max-width: 680px) { .circulo-quintas__leyenda-relaciones { grid-template-columns: minmax(0, 26rem); } }' +
            // Insignias del anillo interior (menor) un poco más grandes en
            // mobile, sin volver a pisar la etiqueta -- confirmado con el
            // mismo cálculo de separación de la ronda anterior (sigue
            // quedando ~13px de aire incluso con esta insignia más grande,
            // porque la etiqueta del anillo también se achica a 11px acá
            // mismo). `r`/font-size son propiedades CSS válidas sobre un
            // <circle>/<text> SVG (CSS Fill & Stroke) y pisan el atributo
            // puesto por JS -- no hace falta duplicar la lógica de creación
            // del elemento por breakpoint.
            '@media (max-width: 480px) { .circulo-quintas__texto { font-size: 11px !important; } .circulo-quintas__leyenda { font-size: 0.7rem; gap: 0.45rem 0.7rem; } .circulo-quintas__insignia-circulo--menor { r: 9px; } .circulo-quintas__insignia-texto--menor { font-size: 9px !important; } }';
        document.head.appendChild(style);
    }

    // Cache de estructura persistente por contenedor -- WeakMap para no
    // retener contenedores que ya no existen en el DOM.
    const cacheContenedores = new WeakMap();

    // Fixture real (no inventado) -- la misma respuesta que devolvió
    // /api/midi/armonia/analizar/ para la secuencia Do-Fa-Sol-Re (con la
    // tónica de referencia por defecto = Do mayor, primer acorde de la
    // sesión). Permite ver el círculo armado sin teclado MIDI, desde la
    // consola:
    //   CirculoQuintas.render(elElementoContenedor, CirculoQuintas.FIXTURE_EJEMPLO_DO_FA_SOL_RE, {textos: ...});
    const FIXTURE_EJEMPLO_DO_FA_SOL_RE = {
        'acorde_actual': { 'nombre': 'Re mayor', 'pitch_classes': [2, 6, 9], 'posicion': 2, 'modo': 'mayor' },
        'donde_estoy': [
            { 'tonalidad': 'Sol mayor', 'modo': 'mayor', 'posicion': 1 },
            { 'tonalidad': 'Mi menor', 'modo': 'menor', 'posicion': 1 },
            { 'tonalidad': 'Re mayor', 'modo': 'mayor', 'posicion': 2 },
            { 'tonalidad': 'Si menor', 'modo': 'menor', 'posicion': 2 },
            { 'tonalidad': 'La mayor', 'modo': 'mayor', 'posicion': 3 },
            { 'tonalidad': 'Fa♯ menor', 'modo': 'menor', 'posicion': 3 },
            { 'tonalidad': 'Sol menor', 'modo': 'menor', 'posicion': 10 }
        ],
        'adonde_puedo_ir': [
            { 'tonalidad': 'Sol mayor', 'modo': 'mayor', 'posicion': 1 },
            { 'tonalidad': 'Mi menor', 'modo': 'menor', 'posicion': 1 },
            { 'tonalidad': 'Re mayor', 'modo': 'mayor', 'posicion': 2 },
            { 'tonalidad': 'Si menor', 'modo': 'menor', 'posicion': 2 },
            { 'tonalidad': 'La mayor', 'modo': 'mayor', 'posicion': 3 },
            { 'tonalidad': 'Fa♯ menor', 'modo': 'menor', 'posicion': 3 },
            { 'tonalidad': 'Sol menor', 'modo': 'menor', 'posicion': 10 }
        ],
        'modulacion': true,
        'origen': [
            { 'tonalidad': 'Do mayor', 'modo': 'mayor', 'posicion': 0 },
            { 'tonalidad': 'La menor', 'modo': 'menor', 'posicion': 0 }
        ],
        'posiciones': [
            { 'tonalidad': 'Do mayor', 'modo': 'mayor', 'posicion': 0 },
            { 'tonalidad': 'La menor', 'modo': 'menor', 'posicion': 0 },
            { 'tonalidad': 'Sol mayor', 'modo': 'mayor', 'posicion': 1 },
            { 'tonalidad': 'Mi menor', 'modo': 'menor', 'posicion': 1 },
            { 'tonalidad': 'Re mayor', 'modo': 'mayor', 'posicion': 2 },
            { 'tonalidad': 'Si menor', 'modo': 'menor', 'posicion': 2 },
            { 'tonalidad': 'La mayor', 'modo': 'mayor', 'posicion': 3 },
            { 'tonalidad': 'Fa♯ menor', 'modo': 'menor', 'posicion': 3 },
            { 'tonalidad': 'Mi mayor', 'modo': 'mayor', 'posicion': 4 },
            { 'tonalidad': 'Do♯ menor', 'modo': 'menor', 'posicion': 4 },
            { 'tonalidad': 'Si mayor', 'modo': 'mayor', 'posicion': 5 },
            { 'tonalidad': 'Sol♯ menor', 'modo': 'menor', 'posicion': 5 },
            { 'tonalidad': 'Fa♯ mayor', 'modo': 'mayor', 'posicion': 6 },
            { 'tonalidad': 'Re♯ menor', 'modo': 'menor', 'posicion': 6 },
            { 'tonalidad': 'Re♭ mayor', 'modo': 'mayor', 'posicion': 7 },
            { 'tonalidad': 'Si♭ menor', 'modo': 'menor', 'posicion': 7 },
            { 'tonalidad': 'La♭ mayor', 'modo': 'mayor', 'posicion': 8 },
            { 'tonalidad': 'Fa menor', 'modo': 'menor', 'posicion': 8 },
            { 'tonalidad': 'Mi♭ mayor', 'modo': 'mayor', 'posicion': 9 },
            { 'tonalidad': 'Do menor', 'modo': 'menor', 'posicion': 9 },
            { 'tonalidad': 'Si♭ mayor', 'modo': 'mayor', 'posicion': 10 },
            { 'tonalidad': 'Sol menor', 'modo': 'menor', 'posicion': 10 },
            { 'tonalidad': 'Fa mayor', 'modo': 'mayor', 'posicion': 11 },
            { 'tonalidad': 'Re menor', 'modo': 'menor', 'posicion': 11 }
        ],
        'tonica_referencia': { 'tonalidad': 'Do mayor', 'modo': 'mayor', 'posicion': 0, 'por_defecto': true },
        'relaciones': [
            { 'tonalidad': 'Do mayor', 'modo': 'mayor', 'posicion': 0, 'relacion': 'tonica' },
            { 'tonalidad': 'La menor', 'modo': 'menor', 'posicion': 0, 'relacion': 'relativa' },
            { 'tonalidad': 'Sol mayor', 'modo': 'mayor', 'posicion': 1, 'relacion': 'dominante' },
            { 'tonalidad': 'Fa mayor', 'modo': 'mayor', 'posicion': 11, 'relacion': 'subdominante' },
            { 'tonalidad': 'Mi menor', 'modo': 'menor', 'posicion': 1, 'relacion': 'relativa_dominante' },
            { 'tonalidad': 'Re menor', 'modo': 'menor', 'posicion': 11, 'relacion': 'relativa_subdominante' },
            { 'tonalidad': 'Do menor', 'modo': 'menor', 'posicion': 9, 'relacion': 'paralela' },
            { 'tonalidad': 'Mi mayor', 'modo': 'mayor', 'posicion': 4, 'relacion': 'mediantica' },
            { 'tonalidad': 'Mi♭ mayor', 'modo': 'mayor', 'posicion': 9, 'relacion': 'mediantica' },
            { 'tonalidad': 'La mayor', 'modo': 'mayor', 'posicion': 3, 'relacion': 'mediantica' },
            { 'tonalidad': 'La♭ mayor', 'modo': 'mayor', 'posicion': 8, 'relacion': 'mediantica' }
        ]
    };

    return {
        render: render,
        FIXTURE_EJEMPLO_DO_FA_SOL_RE: FIXTURE_EJEMPLO_DO_FA_SOL_RE,
    };
})();
