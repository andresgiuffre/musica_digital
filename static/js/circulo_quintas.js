/*
 * Componente puro de dibujo del Círculo de Quintas interactivo (sección
 * Armonía, ver CLAUDE.md). Sin fetch, sin Web MIDI, sin lógica musical --
 * cada render() recibe el JSON que ya devuelve api_midi_armonia_analizar
 * (ver trainer/circulo_quintas.py::procesar_sesion) y dibuja. Nunca calcula
 * nombres de nota ni tonalidades: el campo 'posiciones' (las 24 entradas
 * fijas del círculo, ya localizadas por el backend) es lo que permite
 * rotular TODAS las posiciones aunque solo unas pocas estén iluminadas.
 *
 * DOS CAPAS independientes, dibujadas por separado (pedido explícito del
 * segundo rediseño):
 *
 * CAPA 1 ("funciona en"): pivote diatónico + intersección de la sesión
 * (datos.donde_estoy / datos.adonde_puedo_ir / datos.origen / datos.
 * modulacion) -- se dibuja con el relleno/resplandor "rueda de tonos" de
 * cada sector (tono fijo por posición, brillo UNIFORME según el estado:
 * 'actual' > 'candidata' > 'neutral', sin gradiente de cercanía -- ese
 * gradiente vivía antes en 'cercania' dentro de adonde_puedo_ir; el
 * contrato ya no lo manda, ver CLAUDE.md). El contorno punteado blanco de
 * 'origen' es independiente y se combina con cualquier estado.
 *
 * CAPA 2 ("relaciones desde una tonalidad de referencia", datos.
 * tonica_referencia / datos.relaciones): un segundo anillo de trazo propio
 * por sector (grosor/patrón de guiones, SIN depender del tono de la capa
 * 1 -- un único color de acento fijo para las 8 relaciones) más una
 * insignia corta (T/R/V/IV/Rv/IVr/P/M), reusando el mismo slot de insignia
 * que antes mostraba R/P de la cercanía (ahora libre, ya que CAPA 1 no
 * tiene insignias). Los 24 sectores son clickeables (mouse Y teclado) para
 * elegir la tonalidad de referencia -- ver opciones.onElegirReferencia más
 * abajo; el componente solo REENVÍA el click/Enter/Espacio, nunca decide
 * qué pasa con él (eso es lógica de la página, no del componente puro).
 *
 * Para que la transición entre acordes sea animada en vez de instantánea,
 * los 24 sectores + sus elementos (CAPA1: resplandor/relleno/contorno de
 * origen; CAPA2: anillo de relación/insignia; texto) se crean UNA SOLA VEZ
 * por contenedor (cache en un WeakMap) y en cada render() siguiente se les
 * actualiza el estilo in-place.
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

    // Tono fijo por posición (0-11) -- NO por modo: mayor y menor de la
    // misma posición comparten tono.
    function hueDePosicion(posicion) {
        return (posicion * 30 + 200) % 360;
    }

    function hsl(h, s, l) { return 'hsl(' + h + ', ' + s + '%, ' + l + '%)'; }
    function hsla(h, s, l, a) { return 'hsla(' + h + ', ' + s + '%, ' + l + '%, ' + a + ')'; }

    // --- CAPA 1: solo 3 estados, uniformes (sin gradiente de cercanía) ---
    const ESTILOS = {
        neutral: { fillL: 15, fillS: 35, borderL: 28, borderS: 30, borderW: 1, glowW: 0, glowOp: 0 },
        candidata: { fillL: 48, fillS: 70, borderL: 66, borderS: 78, borderW: 1.5, glowW: 8, glowOp: 0.26 },
        actual: { fillL: 74, fillS: 92, borderL: 92, borderS: 95, borderW: 3, glowW: 16, glowOp: 0.40 },
    };
    const TEXTO_OSCURO = { neutral: false, candidata: true, actual: true };

    // --- CAPA 2: un color de acento FIJO (no depende de la posición) para
    // las 8 relaciones -- la identidad de cada tipo la dan la insignia y el
    // patrón de trazo, nunca el color (pedido explícito: "no depende del
    // color"). Mismo color para las 8 porque variar el color POR TIPO
    // reintroduciría justo el problema que se pidió evitar.
    const COLOR_RELACION = '#f0b438';
    const RELACIONES = {
        tonica: { insignia: 'T', dash: null, width: 3.5 },
        relativa: { insignia: 'R', dash: '7 3', width: 2 },
        dominante: { insignia: 'V', dash: '2 2', width: 2 },
        subdominante: { insignia: 'IV', dash: '2 2', width: 2 },
        relativa_dominante: { insignia: 'Rv', dash: '1 3', width: 1.5 },
        relativa_subdominante: { insignia: 'IVr', dash: '1 3', width: 1.5 },
        paralela: { insignia: 'P', dash: '5 2 1 2', width: 2 },
        mediantica: { insignia: 'M', dash: '4 3', width: 1.75 },
    };

    const ORDEN_LEYENDA_CAPA1 = ['actual', 'candidata'];
    const ORDEN_LEYENDA_RELACIONES = [
        'tonica', 'relativa', 'dominante', 'subdominante',
        'relativa_dominante', 'relativa_subdominante', 'paralela', 'mediantica',
    ];
    // Leyenda en gris neutro (saturación 0): la leyenda enseña el PATRÓN
    // (brillo/borde/insignia/trazo), nunca un tono real -- pedido explícito
    // tras el problema confirmado de la versión anterior ("todas las
    // muestras son de tonos azules parecidos y no se entiende").
    const GRIS_LEYENDA_H = 0, GRIS_LEYENDA_S = 0;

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

    // --- Construcción de los elementos persistentes (una sola vez por
    // contenedor) -- esto es lo que permite que las transiciones de CSS
    // animen entre el estado viejo y el nuevo en vez de simplemente
    // "saltar", porque el mismo <path>/<text> sigue existiendo entre
    // llamadas a render().
    function crearElementosDeSlice(grupos, posicion, modo, rInt, rExt, onElegirReferencia) {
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
        anilloRelacion.setAttribute('d', d);
        anilloRelacion.setAttribute('class', 'circulo-quintas__anillo-relacion');
        anilloRelacion.style.fill = 'none';
        anilloRelacion.style.stroke = COLOR_RELACION;
        anilloRelacion.style.opacity = '0';
        anilloRelacion.style.pointerEvents = 'none';
        grupos.relacion.appendChild(anilloRelacion);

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

        // Insignia de CAPA 2 (T/R/V/IV/Rv/IVr/P/M) -- reusa el slot que,
        // antes del segundo rediseño, mostraba R/P de la cercanía de
        // CAPA 1 (ya sin uso, ver circulo_quintas.py).
        const insigniaCirculo = crearSvg('circle');
        insigniaCirculo.setAttribute('cx', pIns.x);
        insigniaCirculo.setAttribute('cy', pIns.y);
        insigniaCirculo.setAttribute('r', 9);
        insigniaCirculo.setAttribute('class', 'circulo-quintas__insignia-circulo');
        insigniaCirculo.style.fill = 'var(--surface)';
        insigniaCirculo.style.stroke = COLOR_RELACION;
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
        insigniaTexto.style.fontSize = '9px';
        insigniaTexto.style.fontWeight = '700';
        insigniaTexto.style.fill = COLOR_RELACION;
        insigniaTexto.style.opacity = '0';
        insigniaTexto.style.pointerEvents = 'none';
        grupos.insignia.appendChild(insigniaTexto);

        return {
            glow: glow, fondo: fondo, contornoOrigen: contornoOrigen,
            anilloRelacion: anilloRelacion, texto: texto,
            insigniaCirculo: insigniaCirculo, insigniaTexto: insigniaTexto,
        };
    }

    function construirEstructura(contenedor, onElegirReferencia) {
        contenedor.innerHTML = '';

        const svg = crearSvg('svg');
        svg.setAttribute('viewBox', '0 0 ' + (CENTRO * 2) + ' ' + (CENTRO * 2));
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
            sectores.set(posicion + '|mayor', crearElementosDeSlice(grupos, posicion, 'mayor', R_MAYOR_INT, R_MAYOR_EXT, onElegirReferencia));
            sectores.set(posicion + '|menor', crearElementosDeSlice(grupos, posicion, 'menor', R_MENOR_INT, R_MENOR_EXT, onElegirReferencia));
        }

        // Centro del círculo: nombre del acorde actual, tonalidad(es)
        // donde_estoy, "viene de..." cuando hubo modulación, y la
        // tonalidad de referencia de CAPA 2.
        const gCentro = crearSvg('g');
        gCentro.setAttribute('class', 'circulo-quintas__centro');
        const textoAcorde = crearSvg('text');
        textoAcorde.setAttribute('x', CENTRO); textoAcorde.setAttribute('y', CENTRO - 18);
        textoAcorde.setAttribute('text-anchor', 'middle'); textoAcorde.setAttribute('dominant-baseline', 'middle');
        textoAcorde.style.fontFamily = 'var(--font-display)';
        textoAcorde.style.fontSize = '22px';
        textoAcorde.style.fontWeight = '600';
        textoAcorde.style.fill = 'var(--ink)';
        textoAcorde.style.pointerEvents = 'none';
        const textoTonalidad = crearSvg('text');
        textoTonalidad.setAttribute('x', CENTRO); textoTonalidad.setAttribute('y', CENTRO + 6);
        textoTonalidad.setAttribute('text-anchor', 'middle'); textoTonalidad.setAttribute('dominant-baseline', 'middle');
        textoTonalidad.style.fontFamily = 'var(--font-body)';
        textoTonalidad.style.fontSize = '12px';
        textoTonalidad.style.fill = 'var(--ink-soft)';
        textoTonalidad.style.pointerEvents = 'none';
        const textoVieneDe = crearSvg('text');
        textoVieneDe.setAttribute('x', CENTRO); textoVieneDe.setAttribute('y', CENTRO + 24);
        textoVieneDe.setAttribute('text-anchor', 'middle'); textoVieneDe.setAttribute('dominant-baseline', 'middle');
        textoVieneDe.style.fontFamily = 'var(--font-body)';
        textoVieneDe.style.fontSize = '11px';
        textoVieneDe.style.fill = 'var(--ink-soft)';
        textoVieneDe.style.opacity = '0';
        textoVieneDe.style.pointerEvents = 'none';
        const textoReferencia = crearSvg('text');
        textoReferencia.setAttribute('x', CENTRO); textoReferencia.setAttribute('y', CENTRO + 42);
        textoReferencia.setAttribute('text-anchor', 'middle'); textoReferencia.setAttribute('dominant-baseline', 'middle');
        textoReferencia.style.fontFamily = 'var(--font-body)';
        textoReferencia.style.fontSize = '11px';
        textoReferencia.style.fill = COLOR_RELACION;
        textoReferencia.style.opacity = '0';
        textoReferencia.style.pointerEvents = 'none';
        gCentro.appendChild(textoAcorde);
        gCentro.appendChild(textoTonalidad);
        gCentro.appendChild(textoVieneDe);
        gCentro.appendChild(textoReferencia);
        svg.appendChild(gCentro);

        contenedor.appendChild(svg);
        const leyenda = construirLeyenda();
        contenedor.appendChild(leyenda.el);

        return {
            svg: svg, sectores: sectores,
            centro: { acorde: textoAcorde, tonalidad: textoTonalidad, vieneDe: textoVieneDe, referencia: textoReferencia },
            leyenda: leyenda,
        };
    }

    function actualizarSlice(elementos, h, estado) {
        const estilo = ESTILOS[estado];

        elementos.fondo.style.fill = hsl(h, estilo.fillS, estilo.fillL);
        elementos.fondo.style.stroke = hsl(h, estilo.borderS, estilo.borderL);
        elementos.fondo.style.strokeWidth = String(estilo.borderW);

        // El color del resplandor se deriva del BORDE del mismo estado --
        // la maqueta fija ancho+opacidad del resplandor pero no un color
        // propio, así que se reusa el del borde en vez de inventar un
        // tercer valor.
        elementos.glow.style.stroke = hsla(h, estilo.borderS, estilo.borderL, estilo.glowOp);
        elementos.glow.style.strokeWidth = estilo.glowW + 'px';

        elementos.texto.style.fill = TEXTO_OSCURO[estado] ? hsl(h, 60, 8) : hsl(h, 25, 72);
        elementos.texto.style.fontWeight = estado === 'actual' ? '700' : '500';
    }

    function actualizarAnilloRelacion(elementos, relacion) {
        const estilo = relacion ? RELACIONES[relacion.relacion] : null;
        if (!estilo) {
            elementos.anilloRelacion.style.opacity = '0';
            elementos.insigniaCirculo.style.opacity = '0';
            elementos.insigniaTexto.style.opacity = '0';
            return;
        }
        elementos.anilloRelacion.style.strokeWidth = estilo.width + 'px';
        elementos.anilloRelacion.style.strokeDasharray = estilo.dash || 'none';
        elementos.anilloRelacion.style.opacity = '1';
        elementos.insigniaCirculo.style.opacity = '1';
        elementos.insigniaTexto.style.opacity = '1';
        elementos.insigniaTexto.textContent = estilo.insignia;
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
            estado = construirEstructura(contenedor, opts.onElegirReferencia);
            cacheContenedores.set(contenedor, estado);
        }

        const mapaActual = indexarPorClave(datosSeguro.donde_estoy);
        const mapaAdonde = indexarPorClave(datosSeguro.adonde_puedo_ir);
        const mapaOrigen = indexarPorClave(datosSeguro.origen);
        const mapaRelaciones = indexarPorClave(datosSeguro.relaciones);
        const sinMovimiento = prefiereMovimientoReducido();

        posiciones.forEach(function (entry) {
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
            actualizarSlice(elementos, h, estadoSlice);
            actualizarAnilloRelacion(elementos, mapaRelaciones.get(clave));

            elementos.contornoOrigen.style.opacity = mapaOrigen.has(clave) ? '1' : '0';

            // Pulso breve en el sector de la tonalidad recién confirmada --
            // se dispara en cada render() para los sectores en estado
            // 'actual': como el elemento persiste entre llamadas,
            // Element.animate() reinicia el pulso cada vez que llega un
            // acorde nuevo, sin necesidad de rastrear "qué cambió" a mano.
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

        if (datosSeguro.tonica_referencia) {
            const t = opts.textos || {};
            const sufijo = datosSeguro.tonica_referencia.por_defecto ?
                (t.referenciaAutomatica || '(auto)') : (t.referenciaElegida || '(elegida)');
            estado.centro.referencia.textContent = (t.referenciaPrefijo || 'Ref:') + ' ' + datosSeguro.tonica_referencia.tonalidad + ' ' + sufijo;
            estado.centro.referencia.style.opacity = '1';
        } else {
            estado.centro.referencia.style.opacity = '0';
        }

        actualizarLeyenda(estado.leyenda, opts.textos);
    }

    // --- Leyenda: un ejemplo en miniatura (SVG) por cada estado/relación,
    // en GRIS NEUTRO (nunca un tono real) -- la leyenda enseña el PATRÓN
    // (brillo/borde/insignia/trazo), no el color de ninguna posición.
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

    function construirSwatchRelacion(estilo) {
        const svg = crearSvg('svg');
        svg.setAttribute('viewBox', '0 0 32 32');
        svg.setAttribute('class', 'circulo-quintas__swatch-svg');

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
        return svg;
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
            filasPorClave[clave] = etiqueta;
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

        ORDEN_LEYENDA_RELACIONES.forEach(function (clave) {
            const fila = document.createElement('div');
            fila.className = 'circulo-quintas__leyenda-fila';
            fila.appendChild(construirSwatchRelacion(RELACIONES[clave]));
            const etiqueta = document.createElement('span');
            fila.appendChild(etiqueta);
            cont.appendChild(fila);
            filasPorClave[clave] = etiqueta;
        });

        const caption = document.createElement('p');
        caption.className = 'circulo-quintas__leyenda-caption';
        cont.appendChild(caption);

        return { el: cont, filasPorClave: filasPorClave, etiquetaOrigen: etiquetaOrigen, caption: caption };
    }

    function actualizarLeyenda(leyenda, textos) {
        const t = textos || {};
        ORDEN_LEYENDA_CAPA1.concat(ORDEN_LEYENDA_RELACIONES).forEach(function (clave) {
            leyenda.filasPorClave[clave].textContent = t[clave] || clave;
        });
        leyenda.etiquetaOrigen.textContent = t.origen || 'origen';
        leyenda.caption.textContent = t.leyendaCaption || '';
    }

    // Se inyecta una sola vez (guardado idempotente) -- cualquier página
    // que use este componente no necesita duplicar este CSS a mano.
    function asegurarEstilosBase() {
        if (document.getElementById('circulo-quintas-estilos')) return;
        const style = document.createElement('style');
        style.id = 'circulo-quintas-estilos';
        style.textContent =
            '.circulo-quintas__svg { width: 100%; max-width: 460px; display: block; margin: 0 auto; }' +
            '.circulo-quintas__sector { cursor: pointer; transition: fill ' + DURACION_TRANSICION_MS + 'ms ease, stroke ' + DURACION_TRANSICION_MS + 'ms ease, stroke-width ' + DURACION_TRANSICION_MS + 'ms ease; }' +
            '.circulo-quintas__sector:focus-visible { outline: 2px solid ' + COLOR_RELACION + '; outline-offset: 2px; }' +
            '.circulo-quintas__glow { transition: stroke ' + DURACION_TRANSICION_MS + 'ms ease, stroke-width ' + DURACION_TRANSICION_MS + 'ms ease; }' +
            '.circulo-quintas__contorno-origen, .circulo-quintas__anillo-relacion, .circulo-quintas__insignia-circulo, .circulo-quintas__insignia-texto { transition: opacity ' + DURACION_TRANSICION_MS + 'ms ease; }' +
            '.circulo-quintas__texto { transition: fill ' + DURACION_TRANSICION_MS + 'ms ease; }' +
            '@media (prefers-reduced-motion: reduce) { .circulo-quintas__sector, .circulo-quintas__glow, .circulo-quintas__contorno-origen, .circulo-quintas__anillo-relacion, .circulo-quintas__insignia-circulo, .circulo-quintas__insignia-texto, .circulo-quintas__texto { transition: none !important; } }' +
            '.circulo-quintas__leyenda { display: flex; flex-wrap: wrap; gap: 0.6rem 1.1rem; justify-content: center; align-items: center; margin-top: 1.1rem; font-size: 0.8125rem; color: var(--ink-soft); }' +
            '.circulo-quintas__leyenda-fila { display: flex; align-items: center; gap: 0.4rem; }' +
            '.circulo-quintas__swatch-svg { width: 1.6rem; height: 1.6rem; flex-shrink: 0; }' +
            '.circulo-quintas__swatch-origen { width: 1.1rem; height: 1.1rem; min-width: 1.1rem; border-radius: 50%; display: inline-block; box-sizing: border-box; border: 2px dashed #ffffff; }' +
            '.circulo-quintas__leyenda-caption { width: 100%; text-align: center; font-size: 0.75rem; color: var(--ink-soft); margin: 0.3rem 0 0; }' +
            '@media (max-width: 480px) { .circulo-quintas__texto { font-size: 11px !important; } .circulo-quintas__leyenda { font-size: 0.7rem; gap: 0.45rem 0.7rem; } }';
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
