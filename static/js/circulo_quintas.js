/*
 * Componente puro de dibujo del Círculo de Quintas interactivo (sección
 * Armonía, ver CLAUDE.md). Sin fetch, sin Web MIDI, sin lógica musical --
 * cada render() recibe el JSON que ya devuelve api_midi_armonia_analizar
 * (ver trainer/circulo_quintas.py::procesar_sesion) y dibuja. Nunca calcula
 * nombres de nota ni tonalidades: el campo 'posiciones' (las 24 entradas
 * fijas del círculo, ya localizadas por el backend) es lo que permite
 * rotular TODAS las posiciones aunque solo unas pocas estén iluminadas.
 *
 * "Rueda de tonos" (rediseño visual, solo presentación -- el contrato de
 * datos y la lógica musical no cambiaron): cada una de las 12 posiciones
 * tiene un TONO (hue) fijo propio -- h = (posicion*30 + 200) % 360, mayor y
 * menor de la misma posición comparten tono -- y el ESTADO se expresa con
 * brillo/saturación, grosor de borde y resplandor, nunca con el tono en sí.
 * Esto es justamente lo que hace que el componente SIGA necesitando una
 * señal no-color para los estados que antes se distinguían solo por color
 * (relativa/paralela: insignia 'R'/'P'; el resto: combinación de brillo +
 * borde + resplandor, ver ESTILOS más abajo).
 *
 * Para que la transición entre acordes sea animada en vez de instantánea
 * (pedido explícito), los 24 sectores + sus elementos (resplandor, borde,
 * contorno de origen, texto, insignia) se crean UNA SOLA VEZ por
 * contenedor (cache en un WeakMap) y en cada render() siguiente se les
 * actualiza el estilo in-place -- así el 'transition' de CSS tiene un
 * mismo elemento cuyo valor cambió para animar entre viejo y nuevo. Esto
 * sigue siendo "puro" en el sentido que importa acá (sin fetch, sin
 * lógica musical, resultado 100% determinado por los 'datos' de la última
 * llamada) -- es estado de presentación (qué nodo DOM ya existe), no
 * estado de sesión.
 *
 * Uso típico:
 *   CirculoQuintas.render(document.getElementById('mi-circulo'), datosDeLaApi, {textos: {...}});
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

    // Tono fijo por posición (0-11) -- NO por modo: mayor y menor de la
    // misma posición comparten tono (pedido explícito del rediseño).
    function hueDePosicion(posicion) {
        return (posicion * 30 + 200) % 360;
    }

    function hsl(h, s, l) { return 'hsl(' + h + ', ' + s + '%, ' + l + '%)'; }
    function hsla(h, s, l, a) { return 'hsla(' + h + ', ' + s + '%, ' + l + '%, ' + a + ')'; }

    /*
     * Un solo bucket por candidata -- 'cercania' en adonde_puedo_ir ya es un
     * único valor entre estos (ver _label_por_compartidas/_mejor_cercania en
     * circulo_quintas.py). Cada bucket es una combinación de brillo
     * (fillL/fillS), borde (borderL/borderS/borderW) y resplandor
     * (glowW/glowOp) -- nunca solo tono -- más una insignia de texto propia
     * para relativa/paralela (que, musicalmente, comparten intensidad con
     * otros buckets pero son relaciones cualitativamente distintas). Los
     * valores de 'vecina' y 'media' son los de la maqueta aprobada; el
     * resto de la escala (neutral/candidata/lejana por abajo,
     * en_origen/actual por arriba) se extrapoló manteniendo el mismo
     * criterio -- ver nota de contraste en el reporte de esta tarea para
     * 'candidata'/'lejana', que NO usan texto oscuro pese a estar
     * "iluminadas", a diferencia del resto.
     */
    const ESTILOS = {
        neutral: { fillL: 15, fillS: 35, borderL: 28, borderS: 30, borderW: 1, glowW: 0, glowOp: 0, textoOscuro: false, insignia: null },
        candidata: { fillL: 24, fillS: 46, borderL: 40, borderS: 40, borderW: 1, glowW: 4, glowOp: 0.14, textoOscuro: false, insignia: null },
        lejana: { fillL: 36, fillS: 62, borderL: 54, borderS: 58, borderW: 1.25, glowW: 5, glowOp: 0.17, textoOscuro: false, insignia: null },
        media: { fillL: 50, fillS: 78, borderL: 68, borderS: 85, borderW: 1.5, glowW: 6, glowOp: 0.22, textoOscuro: true, insignia: null },
        vecina: { fillL: 62, fillS: 85, borderL: 82, borderS: 90, borderW: 1.5, glowW: 11, glowOp: 0.30, textoOscuro: true, insignia: null },
        relativa: { fillL: 66, fillS: 85, borderL: 85, borderS: 90, borderW: 2, glowW: 12, glowOp: 0.33, textoOscuro: true, insignia: 'R' },
        paralela: { fillL: 66, fillS: 85, borderL: 85, borderS: 90, borderW: 2, glowW: 12, glowOp: 0.33, textoOscuro: true, insignia: 'P' },
        en_origen: { fillL: 70, fillS: 87, borderL: 88, borderS: 92, borderW: 2.5, glowW: 14, glowOp: 0.36, textoOscuro: true, insignia: null },
        actual: { fillL: 74, fillS: 92, borderL: 92, borderS: 95, borderW: 3, glowW: 16, glowOp: 0.40, textoOscuro: true, insignia: null },
    };

    const ORDEN_LEYENDA = ['actual', 'en_origen', 'relativa', 'paralela', 'vecina', 'media', 'lejana', 'candidata'];
    // Tono de referencia fijo para dibujar la leyenda -- la leyenda enseña
    // el PATRÓN de brillo/borde/resplandor de cada estado, no el tono real
    // de ninguna posición (cada posición tiene su propio tono, ver arriba).
    const HUE_REFERENCIA_LEYENDA = hueDePosicion(0);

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

    function indexarPorClave(lista) {
        const mapa = new Map();
        (lista || []).forEach(function (e) { mapa.set(e.posicion + '|' + e.modo, e); });
        return mapa;
    }

    function estadoDeSlice(clave, mapaActual, mapaAdonde) {
        if (mapaActual.has(clave)) return 'actual';
        const adonde = mapaAdonde.get(clave);
        if (adonde) return adonde.cercania || 'candidata';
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

    // --- Construcción de los elementos persistentes (una sola vez por
    // contenedor) -- ver comentario de cabecera: esto es lo que permite que
    // las transiciones de CSS animen entre el estado viejo y el nuevo en
    // vez de simplemente "saltar", porque el mismo <path>/<text> sigue
    // existiendo entre llamadas a render().
    function crearElementosDeSlice(grupos, posicion, modo, rInt, rExt) {
        const angulo = anguloCentroDeg(posicion);
        const d = pathSector(rInt, rExt, angulo, ANCHO_SECTOR_DEG);
        const pMid = puntoPolar((rInt + rExt) / 2, angulo);
        const pIns = puntoPolar(rExt - 16, angulo);

        const glow = crearSvg('path');
        glow.setAttribute('d', d);
        glow.setAttribute('class', 'circulo-quintas__glow');
        glow.style.fill = 'none';
        grupos.glow.appendChild(glow);

        const fondo = crearSvg('path');
        fondo.setAttribute('d', d);
        fondo.setAttribute('class', 'circulo-quintas__sector');
        grupos.fondo.appendChild(fondo);

        const contornoOrigen = crearSvg('path');
        contornoOrigen.setAttribute('d', d);
        contornoOrigen.setAttribute('class', 'circulo-quintas__contorno-origen');
        contornoOrigen.style.fill = 'none';
        contornoOrigen.style.stroke = '#ffffff';
        contornoOrigen.style.strokeWidth = '2';
        contornoOrigen.style.strokeDasharray = '5 4';
        contornoOrigen.style.opacity = '0';
        grupos.contorno.appendChild(contornoOrigen);

        const texto = crearSvg('text');
        texto.setAttribute('x', pMid.x);
        texto.setAttribute('y', pMid.y);
        texto.setAttribute('text-anchor', 'middle');
        texto.setAttribute('dominant-baseline', 'middle');
        texto.setAttribute('class', 'circulo-quintas__texto');
        texto.style.fontFamily = 'var(--font-body)';
        texto.style.fontSize = modo === 'mayor' ? '15px' : '13px';
        texto.style.pointerEvents = 'none';
        grupos.texto.appendChild(texto);

        const insigniaCirculo = crearSvg('circle');
        insigniaCirculo.setAttribute('cx', pIns.x);
        insigniaCirculo.setAttribute('cy', pIns.y);
        insigniaCirculo.setAttribute('r', 8);
        insigniaCirculo.setAttribute('class', 'circulo-quintas__insignia-circulo');
        insigniaCirculo.style.fill = 'var(--surface)';
        insigniaCirculo.style.strokeWidth = '1.5';
        insigniaCirculo.style.opacity = '0';
        insigniaCirculo.style.pointerEvents = 'none';
        grupos.insignia.appendChild(insigniaCirculo);

        const insigniaTexto = crearSvg('text');
        insigniaTexto.setAttribute('x', pIns.x);
        insigniaTexto.setAttribute('y', pIns.y);
        insigniaTexto.setAttribute('text-anchor', 'middle');
        insigniaTexto.setAttribute('dominant-baseline', 'middle');
        insigniaTexto.setAttribute('class', 'circulo-quintas__insignia-texto');
        insigniaTexto.style.fontSize = '10px';
        insigniaTexto.style.fontWeight = '700';
        insigniaTexto.style.opacity = '0';
        insigniaTexto.style.pointerEvents = 'none';
        grupos.insignia.appendChild(insigniaTexto);

        return { glow: glow, fondo: fondo, contornoOrigen: contornoOrigen, texto: texto, insigniaCirculo: insigniaCirculo, insigniaTexto: insigniaTexto };
    }

    function construirEstructura(contenedor) {
        contenedor.innerHTML = '';

        const svg = crearSvg('svg');
        svg.setAttribute('viewBox', '0 0 ' + (CENTRO * 2) + ' ' + (CENTRO * 2));
        svg.setAttribute('class', 'circulo-quintas__svg');
        svg.setAttribute('role', 'img');

        // 5 capas completas (todo el anillo mayor + menor en cada una),
        // nunca intercaladas por sector -- así el resplandor de un sector
        // jamás queda dibujado por encima del texto/insignia de otro.
        const grupos = {
            glow: crearSvg('g'),
            fondo: crearSvg('g'),
            contorno: crearSvg('g'),
            texto: crearSvg('g'),
            insignia: crearSvg('g'),
        };
        svg.appendChild(grupos.glow);
        svg.appendChild(grupos.fondo);
        svg.appendChild(grupos.contorno);
        svg.appendChild(grupos.texto);
        svg.appendChild(grupos.insignia);

        const sectores = new Map();
        for (let posicion = 0; posicion < 12; posicion++) {
            sectores.set(posicion + '|mayor', crearElementosDeSlice(grupos, posicion, 'mayor', R_MAYOR_INT, R_MAYOR_EXT));
            sectores.set(posicion + '|menor', crearElementosDeSlice(grupos, posicion, 'menor', R_MENOR_INT, R_MENOR_EXT));
        }

        // Centro del círculo: nombre del acorde actual, tonalidad(es)
        // donde_estoy, y "viene de..." cuando hubo modulación.
        const gCentro = crearSvg('g');
        gCentro.setAttribute('class', 'circulo-quintas__centro');
        const textoAcorde = crearSvg('text');
        textoAcorde.setAttribute('x', CENTRO); textoAcorde.setAttribute('y', CENTRO - 10);
        textoAcorde.setAttribute('text-anchor', 'middle'); textoAcorde.setAttribute('dominant-baseline', 'middle');
        textoAcorde.style.fontFamily = 'var(--font-display)';
        textoAcorde.style.fontSize = '22px';
        textoAcorde.style.fontWeight = '600';
        textoAcorde.style.fill = 'var(--ink)';
        textoAcorde.style.pointerEvents = 'none';
        const textoTonalidad = crearSvg('text');
        textoTonalidad.setAttribute('x', CENTRO); textoTonalidad.setAttribute('y', CENTRO + 14);
        textoTonalidad.setAttribute('text-anchor', 'middle'); textoTonalidad.setAttribute('dominant-baseline', 'middle');
        textoTonalidad.style.fontFamily = 'var(--font-body)';
        textoTonalidad.style.fontSize = '12px';
        textoTonalidad.style.fill = 'var(--ink-soft)';
        textoTonalidad.style.pointerEvents = 'none';
        const textoVieneDe = crearSvg('text');
        textoVieneDe.setAttribute('x', CENTRO); textoVieneDe.setAttribute('y', CENTRO + 32);
        textoVieneDe.setAttribute('text-anchor', 'middle'); textoVieneDe.setAttribute('dominant-baseline', 'middle');
        textoVieneDe.style.fontFamily = 'var(--font-body)';
        textoVieneDe.style.fontSize = '11px';
        textoVieneDe.style.fill = 'var(--ink-soft)';
        textoVieneDe.style.opacity = '0';
        textoVieneDe.style.pointerEvents = 'none';
        gCentro.appendChild(textoAcorde);
        gCentro.appendChild(textoTonalidad);
        gCentro.appendChild(textoVieneDe);
        svg.appendChild(gCentro);

        contenedor.appendChild(svg);
        const leyenda = construirLeyenda();
        contenedor.appendChild(leyenda.el);

        return { svg: svg, sectores: sectores, centro: { acorde: textoAcorde, tonalidad: textoTonalidad, vieneDe: textoVieneDe }, leyenda: leyenda };
    }

    function actualizarSlice(elementos, h, estado) {
        const estilo = ESTILOS[estado];

        elementos.fondo.style.fill = hsl(h, estilo.fillS, estilo.fillL);
        elementos.fondo.style.stroke = hsl(h, estilo.borderS, estilo.borderL);
        elementos.fondo.style.strokeWidth = String(estilo.borderW);

        // El color del resplandor se deriva del BORDE del mismo estado (su
        // tono/saturación/brillo), solo con alfa agregado -- la maqueta
        // aprobada fija ancho+opacidad del resplandor pero no un color
        // propio, así que se reusa el del borde en vez de inventar un
        // tercer valor.
        elementos.glow.style.stroke = hsla(h, estilo.borderS, estilo.borderL, estilo.glowOp);
        elementos.glow.style.strokeWidth = estilo.glowW + 'px';

        elementos.texto.style.fill = estilo.textoOscuro ? hsl(h, 60, 8) : hsl(h, 25, 72);
        elementos.texto.style.fontWeight = estado === 'actual' ? '700' : '500';

        if (estilo.insignia) {
            elementos.insigniaCirculo.style.stroke = hsl(h, estilo.borderS, estilo.borderL);
            elementos.insigniaCirculo.style.opacity = '1';
            elementos.insigniaTexto.style.fill = hsl(h, estilo.borderS, estilo.borderL);
            elementos.insigniaTexto.style.opacity = '1';
            elementos.insigniaTexto.textContent = estilo.insignia;
        } else {
            elementos.insigniaCirculo.style.opacity = '0';
            elementos.insigniaTexto.style.opacity = '0';
        }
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
            // incompleta (ver contrato de 'posiciones' en circulo_quintas.py).
            return;
        }

        if (!estado) {
            estado = construirEstructura(contenedor);
            cacheContenedores.set(contenedor, estado);
        }

        const mapaActual = indexarPorClave(datosSeguro.donde_estoy);
        const mapaAdonde = indexarPorClave(datosSeguro.adonde_puedo_ir);
        const mapaOrigen = indexarPorClave(datosSeguro.origen);
        const sinMovimiento = prefiereMovimientoReducido();

        posiciones.forEach(function (entry) {
            const clave = entry.posicion + '|' + entry.modo;
            const elementos = estado.sectores.get(clave);
            if (!elementos) return; // defensivo: una posición fuera de 0-11 nunca debería llegar

            elementos.texto.textContent = etiquetaCorta(entry.tonalidad, entry.modo);

            const estadoSlice = estadoDeSlice(clave, mapaActual, mapaAdonde);
            const h = hueDePosicion(entry.posicion);
            actualizarSlice(elementos, h, estadoSlice);

            elementos.contornoOrigen.style.opacity = mapaOrigen.has(clave) ? '1' : '0';

            // Pulso breve en el sector de la tonalidad recién confirmada
            // (requisito de animación) -- se dispara en cada render() para
            // los sectores en estado 'actual': como el elemento persiste
            // entre llamadas, Element.animate() reinicia el pulso cada vez
            // que llega un acorde nuevo, sin necesidad de rastrear "qué
            // cambió" a mano.
            if (estadoSlice === 'actual' && !sinMovimiento && typeof elementos.glow.animate === 'function') {
                const estiloActual = ESTILOS.actual;
                try {
                    elementos.glow.animate([
                        { strokeWidth: (estiloActual.glowW * 1.8) + 'px', opacity: Math.min(estiloActual.glowOp * 2, 0.9) },
                        { strokeWidth: estiloActual.glowW + 'px', opacity: 1 },
                    ], { duration: DURACION_PULSO_MS, easing: 'ease-out' });
                } catch (e) { /* navegadores sin Web Animations API: sin pulso, sin romper el render */ }
            }
        });

        estado.centro.acorde.textContent = datosSeguro.acorde_actual ? datosSeguro.acorde_actual.nombre : '—';
        estado.centro.tonalidad.textContent = (datosSeguro.donde_estoy || []).map(function (e) { return e.tonalidad; }).join(' / ');
        if (datosSeguro.modulacion && (datosSeguro.origen || []).length > 0) {
            const prefijo = (opts.textos && opts.textos.vieneDe) || 'origen:';
            estado.centro.vieneDe.textContent = prefijo + ' ' + datosSeguro.origen.map(function (e) { return e.tonalidad; }).join(', ');
            estado.centro.vieneDe.style.opacity = '1';
        } else {
            estado.centro.vieneDe.style.opacity = '0';
        }

        actualizarLeyenda(estado.leyenda, opts.textos);
    }

    // --- Leyenda: un ejemplo en miniatura (SVG, no solo un <div> de color)
    // por cada estado, con el mismo patrón de brillo/borde/resplandor que
    // los sectores reales -- usa un tono de referencia fijo (ver
    // HUE_REFERENCIA_LEYENDA) porque la leyenda enseña el ESTADO, no el
    // tono real de ninguna posición particular.
    function construirSwatch(estilo) {
        const h = HUE_REFERENCIA_LEYENDA;
        const svg = crearSvg('svg');
        svg.setAttribute('viewBox', '0 0 32 32');
        svg.setAttribute('class', 'circulo-quintas__swatch-svg');

        const glow = crearSvg('circle');
        glow.setAttribute('cx', 16); glow.setAttribute('cy', 16); glow.setAttribute('r', 9);
        glow.style.fill = 'none';
        glow.style.stroke = hsla(h, estilo.borderS, estilo.borderL, estilo.glowOp);
        glow.style.strokeWidth = estilo.glowW + 'px';
        svg.appendChild(glow);

        const fondo = crearSvg('circle');
        fondo.setAttribute('cx', 16); fondo.setAttribute('cy', 16); fondo.setAttribute('r', 9);
        fondo.style.fill = hsl(h, estilo.fillS, estilo.fillL);
        fondo.style.stroke = hsl(h, estilo.borderS, estilo.borderL);
        fondo.style.strokeWidth = String(estilo.borderW);
        svg.appendChild(fondo);

        if (estilo.insignia) {
            const texto = crearSvg('text');
            texto.setAttribute('x', 16); texto.setAttribute('y', 16);
            texto.setAttribute('text-anchor', 'middle'); texto.setAttribute('dominant-baseline', 'middle');
            texto.style.fontSize = '9px';
            texto.style.fontWeight = '700';
            texto.style.fill = hsl(h, estilo.borderS, estilo.borderL);
            texto.textContent = estilo.insignia;
            svg.appendChild(texto);
        }
        return svg;
    }

    function construirLeyenda() {
        const cont = document.createElement('div');
        cont.className = 'circulo-quintas__leyenda';

        const filasPorClave = {};
        ORDEN_LEYENDA.forEach(function (clave) {
            const fila = document.createElement('div');
            fila.className = 'circulo-quintas__leyenda-fila';
            fila.appendChild(construirSwatch(ESTILOS[clave]));
            const etiqueta = document.createElement('span');
            fila.appendChild(etiqueta);
            cont.appendChild(fila);
            filasPorClave[clave] = etiqueta;
        });

        // Fila aparte para el contorno punteado de "origen" -- no es un
        // estado de relleno, es independiente (ver actualizarSlice/render).
        const filaOrigen = document.createElement('div');
        filaOrigen.className = 'circulo-quintas__leyenda-fila';
        const swatchOrigen = document.createElement('span');
        swatchOrigen.className = 'circulo-quintas__swatch-origen';
        filaOrigen.appendChild(swatchOrigen);
        const etiquetaOrigen = document.createElement('span');
        filaOrigen.appendChild(etiquetaOrigen);
        cont.appendChild(filaOrigen);

        const caption = document.createElement('p');
        caption.className = 'circulo-quintas__leyenda-caption';
        cont.appendChild(caption);

        return { el: cont, filasPorClave: filasPorClave, etiquetaOrigen: etiquetaOrigen, caption: caption };
    }

    function actualizarLeyenda(leyenda, textos) {
        const t = textos || {};
        ORDEN_LEYENDA.forEach(function (clave) {
            leyenda.filasPorClave[clave].textContent = t[clave] || clave;
        });
        leyenda.etiquetaOrigen.textContent = t.origen || 'origen';
        leyenda.caption.textContent = t.leyendaCaption || '';
    }

    // Se inyecta una sola vez (guardado idempotente) -- cualquier página
    // que use este componente no necesita duplicar este CSS a mano. Los
    // nombres de variable (--surface, --ink, etc.) son los tokens
    // "Gabinete de estudio" ya definidos en gabinete.css/base.html; se
    // resuelven en el elemento donde se usan, no importa dónde viva este
    // <style>. prefers-reduced-motion desactiva TODAS las transiciones acá
    // -- el pulso (Web Animations API, disparado desde JS) se frena por su
    // cuenta en render() antes de llamar a animate(), ver más arriba.
    function asegurarEstilosBase() {
        if (document.getElementById('circulo-quintas-estilos')) return;
        const style = document.createElement('style');
        style.id = 'circulo-quintas-estilos';
        style.textContent =
            '.circulo-quintas__svg { width: 100%; max-width: 460px; display: block; margin: 0 auto; }' +
            '.circulo-quintas__sector { transition: fill ' + DURACION_TRANSICION_MS + 'ms ease, stroke ' + DURACION_TRANSICION_MS + 'ms ease, stroke-width ' + DURACION_TRANSICION_MS + 'ms ease; }' +
            '.circulo-quintas__glow { transition: stroke ' + DURACION_TRANSICION_MS + 'ms ease, stroke-width ' + DURACION_TRANSICION_MS + 'ms ease; }' +
            '.circulo-quintas__contorno-origen, .circulo-quintas__insignia-circulo, .circulo-quintas__insignia-texto { transition: opacity ' + DURACION_TRANSICION_MS + 'ms ease; }' +
            '.circulo-quintas__texto { transition: fill ' + DURACION_TRANSICION_MS + 'ms ease; }' +
            '@media (prefers-reduced-motion: reduce) { .circulo-quintas__sector, .circulo-quintas__glow, .circulo-quintas__contorno-origen, .circulo-quintas__insignia-circulo, .circulo-quintas__insignia-texto, .circulo-quintas__texto { transition: none !important; } }' +
            '.circulo-quintas__leyenda { display: flex; flex-wrap: wrap; gap: 0.6rem 1.1rem; justify-content: center; align-items: center; margin-top: 1.1rem; font-size: 0.8125rem; color: var(--ink-soft); }' +
            '.circulo-quintas__leyenda-fila { display: flex; align-items: center; gap: 0.4rem; }' +
            '.circulo-quintas__swatch-svg { width: 1.6rem; height: 1.6rem; flex-shrink: 0; }' +
            '.circulo-quintas__swatch-origen { width: 1.1rem; height: 1.1rem; min-width: 1.1rem; border-radius: 50%; display: inline-block; box-sizing: border-box; border: 2px dashed #ffffff; }' +
            '.circulo-quintas__leyenda-caption { width: 100%; text-align: center; font-size: 0.75rem; color: var(--ink-soft); margin: 0.3rem 0 0; }';
        document.head.appendChild(style);
    }

    // Cache de estructura persistente por contenedor (ver comentario de
    // cabecera) -- WeakMap para no retener contenedores que ya no existen
    // en el DOM.
    const cacheContenedores = new WeakMap();

    // Fixture real (no inventado) -- la misma respuesta que devolvió
    // /api/midi/armonia/analizar/ para la secuencia Do-Fa-Sol-Re del plan
    // aprobado (ver CLAUDE.md). Permite ver el círculo armado sin teclado
    // MIDI, desde la consola:
    //   CirculoQuintas.render(elElementoContenedor, CirculoQuintas.FIXTURE_EJEMPLO_DO_FA_SOL_RE, {textos: ...});
    const FIXTURE_EJEMPLO_DO_FA_SOL_RE = {
        'acorde_actual': { 'nombre': 'Re mayor', 'pitch_classes': [2, 6, 9] },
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
            { 'tonalidad': 'Sol mayor', 'modo': 'mayor', 'posicion': 1, 'cercania': 'vecina' },
            { 'tonalidad': 'Mi menor', 'modo': 'menor', 'posicion': 1, 'cercania': 'vecina' },
            { 'tonalidad': 'Re mayor', 'modo': 'mayor', 'posicion': 2, 'cercania': 'media' },
            { 'tonalidad': 'Si menor', 'modo': 'menor', 'posicion': 2, 'cercania': 'media' },
            { 'tonalidad': 'La mayor', 'modo': 'mayor', 'posicion': 3, 'cercania': 'media' },
            { 'tonalidad': 'Fa♯ menor', 'modo': 'menor', 'posicion': 3, 'cercania': 'media' },
            { 'tonalidad': 'Sol menor', 'modo': 'menor', 'posicion': 10, 'cercania': 'media' }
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
        ]
    };

    return {
        render: render,
        FIXTURE_EJEMPLO_DO_FA_SOL_RE: FIXTURE_EJEMPLO_DO_FA_SOL_RE,
    };
})();
