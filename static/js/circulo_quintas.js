/*
 * Componente puro de dibujo del Círculo de Quintas interactivo (sección
 * Armonía, ver CLAUDE.md). Sin fetch, sin Web MIDI, sin estado propio entre
 * llamadas -- cada render() recibe el JSON que ya devuelve
 * api_midi_armonia_analizar (ver trainer/circulo_quintas.py::procesar_sesion)
 * y dibuja. Nunca calcula nombres de nota ni tonalidades: el campo
 * 'posiciones' (las 24 entradas fijas del círculo, 12 posiciones x 2 modos,
 * ya localizadas por el backend) es lo que le permite rotular TODAS las
 * posiciones aunque solo unas pocas estén iluminadas en un momento dado --
 * sin él, el componente tendría que adivinar nombres de nota por su cuenta,
 * violando la restricción de arquitectura del plan (el frontend nunca
 * computa teoría musical, solo dibuja lo que ya viene resuelto).
 *
 * Pensado para reusarse fuera de esta página (Cursos, a futuro) -- por eso
 * no sabe nada de MIDI/fetch/CSRF, y 'opciones.textos' es la única vía de
 * texto visible (nunca hardcodea español ni inglés acá).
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

    // 30° por posición, con un hueco chico entre sectores para que se note
    // dónde empieza/termina cada uno (igual criterio que cualquier círculo
    // de quintas impreso en papel).
    const ANCHO_SECTOR_DEG = 27;
    const CENTRO = 230;
    const R_MAYOR_INT = 150, R_MAYOR_EXT = 215;
    const R_MENOR_INT = 82, R_MENOR_EXT = 147;

    // Un solo bucket por candidata -- 'cercania' en adonde_puedo_ir ya es un
    // único valor entre estos (ver _label_por_compartidas/_mejor_cercania en
    // circulo_quintas.py), nunca una combinación de varios a la vez. El
    // requisito de "no depender solo del color" se resuelve con grosor de
    // borde DECRECIENTE a medida que la cercanía se aleja (vecina > media >
    // lejana), más una insignia de texto propia para relativa/paralela (que
    // comparten la misma cantidad de notas que 'media' pero son relaciones
    // cualitativamente distintas) -- la leyenda explica cada uno.
    const ESTILOS = {
        actual: { opacidad: 0.88, grosor: 4, insignia: null },
        en_origen: { opacidad: 0.55, grosor: 3, insignia: null },
        relativa: { opacidad: 0.40, grosor: 2.5, insignia: 'R' },
        paralela: { opacidad: 0.40, grosor: 2.5, insignia: 'P' },
        vecina: { opacidad: 0.26, grosor: 2, insignia: null },
        media: { opacidad: 0.15, grosor: 1.25, insignia: null },
        lejana: { opacidad: 0.07, grosor: 0.75, insignia: null },
        // cercania === null: todavía no hay 'origen' (primer acorde de la
        // sesión) -- es candidata (el acorde pertenece a esta tonalidad)
        // pero sin referencia para medir gradiente todavía.
        candidata: { opacidad: 0.12, grosor: 1, insignia: null },
        neutral: { opacidad: 0, grosor: 1, insignia: null },
    };

    const ORDEN_LEYENDA = ['actual', 'en_origen', 'relativa', 'paralela', 'vecina', 'media', 'lejana', 'candidata'];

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

    function dibujarAnillo(svg, lista, rInt, rExt, mapaActual, mapaAdonde, mapaOrigen, modo) {
        lista.forEach(function (entry) {
            const clave = entry.posicion + '|' + entry.modo;
            const estado = estadoDeSlice(clave, mapaActual, mapaAdonde);
            const estilo = ESTILOS[estado];
            const angulo = anguloCentroDeg(entry.posicion);

            const path = crearSvg('path');
            path.setAttribute('d', pathSector(rInt, rExt, angulo, ANCHO_SECTOR_DEG));
            path.style.fill = 'var(--primary)';
            path.style.fillOpacity = String(estilo.opacidad);
            path.style.stroke = estado === 'neutral' ? 'var(--line)' : 'var(--primary-dark)';
            path.style.strokeWidth = String(estilo.grosor);
            svg.appendChild(path);

            // Contorno punteado del origen: INDEPENDIENTE del estado de
            // relleno de arriba (una posición puede ser 'origen' sin ser la
            // candidata iluminada del acorde actual, si ese acorde ya no
            // pertenece a la tonalidad de la que se vino -- ver
            // procesar_sesion). Nunca pisa el color del estado.
            if (mapaOrigen.has(clave)) {
                const contorno = crearSvg('path');
                contorno.setAttribute('d', pathSector(rInt, rExt, angulo, ANCHO_SECTOR_DEG));
                contorno.style.fill = 'none';
                contorno.style.stroke = 'var(--ink)';
                contorno.style.strokeWidth = '2';
                contorno.style.strokeDasharray = '5 4';
                svg.appendChild(contorno);
            }

            const pMid = puntoPolar((rInt + rExt) / 2, angulo);
            const texto = crearSvg('text');
            texto.setAttribute('x', pMid.x);
            texto.setAttribute('y', pMid.y);
            texto.setAttribute('text-anchor', 'middle');
            texto.setAttribute('dominant-baseline', 'middle');
            texto.style.fill = estilo.opacidad >= 0.45 ? '#ffffff' : (estado === 'neutral' ? 'var(--ink-soft)' : 'var(--ink)');
            texto.style.fontFamily = 'var(--font-body)';
            texto.style.fontSize = modo === 'mayor' ? '15px' : '13px';
            texto.style.fontWeight = estado === 'actual' ? '700' : '500';
            texto.style.pointerEvents = 'none';
            texto.textContent = etiquetaCorta(entry.tonalidad, modo);
            svg.appendChild(texto);

            if (estilo.insignia) {
                const pIns = puntoPolar(rExt - 16, angulo);
                const circ = crearSvg('circle');
                circ.setAttribute('cx', pIns.x);
                circ.setAttribute('cy', pIns.y);
                circ.setAttribute('r', 8);
                circ.style.fill = 'var(--surface)';
                circ.style.stroke = 'var(--primary-dark)';
                circ.style.strokeWidth = '1.5';
                svg.appendChild(circ);

                const tIns = crearSvg('text');
                tIns.setAttribute('x', pIns.x);
                tIns.setAttribute('y', pIns.y);
                tIns.setAttribute('text-anchor', 'middle');
                tIns.setAttribute('dominant-baseline', 'middle');
                tIns.style.fill = 'var(--primary-dark)';
                tIns.style.fontSize = '10px';
                tIns.style.fontWeight = '700';
                tIns.style.pointerEvents = 'none';
                tIns.textContent = estilo.insignia;
                svg.appendChild(tIns);
            }
        });
    }

    function construirLeyenda(textos) {
        const t = textos || {};
        const cont = document.createElement('div');
        cont.className = 'circulo-quintas__leyenda';

        ORDEN_LEYENDA.forEach(function (clave) {
            const estilo = ESTILOS[clave];
            const fila = document.createElement('div');
            fila.className = 'circulo-quintas__leyenda-fila';

            const swatch = document.createElement('span');
            swatch.className = 'circulo-quintas__swatch';
            swatch.style.opacity = String(Math.max(estilo.opacidad, 0.12));
            swatch.style.borderWidth = estilo.grosor + 'px';
            if (estilo.insignia) swatch.textContent = estilo.insignia;
            fila.appendChild(swatch);

            const etiqueta = document.createElement('span');
            etiqueta.textContent = t[clave] || clave;
            fila.appendChild(etiqueta);

            cont.appendChild(fila);
        });

        // Fila aparte para el contorno punteado de "origen" -- no es un
        // estado de relleno, es independiente (ver dibujarAnillo).
        const filaOrigen = document.createElement('div');
        filaOrigen.className = 'circulo-quintas__leyenda-fila';
        const swatchOrigen = document.createElement('span');
        swatchOrigen.className = 'circulo-quintas__swatch circulo-quintas__swatch--origen';
        filaOrigen.appendChild(swatchOrigen);
        const etiquetaOrigen = document.createElement('span');
        etiquetaOrigen.textContent = t.origen || 'origen';
        filaOrigen.appendChild(etiquetaOrigen);
        cont.appendChild(filaOrigen);

        return cont;
    }

    // Se inyecta una sola vez (guardado idempotente, mismo criterio que
    // otros monkeypatches/inyecciones de una sola vez del proyecto) -- así
    // cualquier página que use este componente no necesita duplicar este
    // CSS a mano. Los nombres de variable (--primary, --surface, etc.) son
    // los tokens "Gabinete de estudio" ya definidos en gabinete.css/
    // base.html; se resuelven en el elemento donde se usan, no importa
    // dónde viva este <style>.
    function asegurarEstilosBase() {
        if (document.getElementById('circulo-quintas-estilos')) return;
        const style = document.createElement('style');
        style.id = 'circulo-quintas-estilos';
        style.textContent =
            '.circulo-quintas__svg { width: 100%; max-width: 460px; display: block; margin: 0 auto; }' +
            '.circulo-quintas__leyenda { display: flex; flex-wrap: wrap; gap: 0.6rem 1.1rem; justify-content: center; margin-top: 1.1rem; font-size: 0.8125rem; color: var(--ink-soft); }' +
            '.circulo-quintas__leyenda-fila { display: flex; align-items: center; gap: 0.4rem; }' +
            '.circulo-quintas__swatch { width: 1.1rem; height: 1.1rem; min-width: 1.1rem; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center; box-sizing: border-box; border-style: solid; border-color: var(--primary-dark); background: var(--primary); font-size: 0.625rem; font-weight: 700; color: var(--primary-dark); }' +
            '.circulo-quintas__swatch--origen { background: transparent; border: 2px dashed var(--ink); }';
        document.head.appendChild(style);
    }

    /**
     * contenedor: elemento DOM donde dibujar (se limpia y reconstruye en
     * cada llamada -- este componente no mantiene estado propio).
     * datos: la forma de respuesta de api_midi_armonia_analizar (sin
     * 'status'): {acorde_actual, donde_estoy, adonde_puedo_ir, modulacion,
     * origen, posiciones}. 'posiciones' es obligatorio para poder rotular
     * el círculo completo -- sin él no se dibuja nada (ver más abajo).
     * opciones.textos: strings localizados para la leyenda, claves iguales
     * a ORDEN_LEYENDA más 'origen' (ver data-* en midi_armonia.html).
     */
    function render(contenedor, datos, opciones) {
        asegurarEstilosBase();
        const opts = opciones || {};
        contenedor.innerHTML = '';

        const posiciones = (datos && datos.posiciones) || [];
        if (posiciones.length === 0) return; // sin tabla fija todavía no hay nada para dibujar

        const mayores = posiciones.filter(function (e) { return e.modo === 'mayor'; });
        const menores = posiciones.filter(function (e) { return e.modo === 'menor'; });

        const mapaActual = indexarPorClave(datos.donde_estoy);
        const mapaAdonde = indexarPorClave(datos.adonde_puedo_ir);
        const mapaOrigen = indexarPorClave(datos.origen);

        const svg = crearSvg('svg');
        svg.setAttribute('viewBox', '0 0 ' + (CENTRO * 2) + ' ' + (CENTRO * 2));
        svg.setAttribute('class', 'circulo-quintas__svg');
        svg.setAttribute('role', 'img');
        if (opts.textos && opts.textos.tituloSvg) svg.setAttribute('aria-label', opts.textos.tituloSvg);

        dibujarAnillo(svg, mayores, R_MAYOR_INT, R_MAYOR_EXT, mapaActual, mapaAdonde, mapaOrigen, 'mayor');
        dibujarAnillo(svg, menores, R_MENOR_INT, R_MENOR_EXT, mapaActual, mapaAdonde, mapaOrigen, 'menor');

        contenedor.appendChild(svg);
        contenedor.appendChild(construirLeyenda(opts.textos));
    }

    // Fixture real (no inventado) -- la misma respuesta que devolvió
    // /api/midi/armonia/analizar/ para la secuencia Do-Fa-Sol-Re del plan
    // aprobado (ver CLAUDE.md), regenerada después de agregar 'posiciones'.
    // Permite ver el círculo armado sin teclado MIDI, desde la consola:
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
