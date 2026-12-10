// Minimal client-side glue: htmx + Alpine + the "live" engine.
//
// Live engine (zero new deps):
//   1) SSE (/market/events): el server PUSHEA la seq del store cuando avanza
//      — un tick llega a pantalla en ~250 ms, sin requests de sondeo (clave
//      en el celular: la radio no se despierta 1×/s). Si EventSource no
//      conecta (proxy viejo, 401, browser raro) cae solo al plan B: poll de
//      /market/seq cada 1 s, el motor anterior. En ambos casos, al avanzar
//      la seq se dispara un único `md-update` en <body> — cada panel con
//      `hx-trigger="md-update from:body, …"` se re-renderiza. Sin mercado,
//      nada se re-renderiza.
//   2) Pause completely while the tab is hidden; catch up on return.
//   3) Tick flashes: before each swap of a `[data-flash-scope]` container we
//      snapshot its numeric cells (key = first cell of the row + column);
//      after the swap, cells whose value moved get .tick-up / .tick-down
//      (a CSS background flash, like a broker terminal).
//   4) Live dot in the topbar: green pulse while ticks flow, gray when the
//      market is quiet, amber if the feed is unreachable.

// El riel del dólar se oculta con Alpine (x-show) pero queda en el DOM, así que
// sin esto seguía polleando /dolares/rail en cada md-update + cada 30s aunque
// estuviera plegado. El trigger del riel usa [fxRailOpen()] como filtro htmx.
window.fxRailOpen = function () {
  var l = document.querySelector('.layout');
  return !l || !l.classList.contains('rail-closed');
};

// localStorage seguro para expresiones Alpine (que no admiten try/catch).
window.lsSet = function (k, v) {
  try { localStorage.setItem(k, v); } catch (e) { }
};

// ── Skip de swaps idénticos ────────────────────────────────────────────────
// Los paneles live refetchean en cada md-update (~1/s en rueda), pero la
// MAYORÍA de los ticks no cambian ESE panel: el server ya cachea el render
// por seq, y acá cortamos el resto — si el HTML que llegó es idéntico al
// último aplicado, se cancela el swap (cero teardown de DOM, cero re-init de
// Alpine, cero diff de flashes, el sort/scroll del usuario ni se entera).
// Registrado ANTES que los hooks de flash, así un swap cancelado tampoco
// paga el snapshot de celdas. Opt-in: [data-flash-scope] o [data-skip-same].
(function () {
  document.body.addEventListener('htmx:beforeSwap', function (evt) {
    var t = evt.detail.target;
    if (!t || !t.hasAttribute) return;
    if (!t.hasAttribute('data-flash-scope') && !t.hasAttribute('data-skip-same')) return;
    var html = evt.detail.serverResponse;
    if (typeof html !== 'string') return;
    if (t.__lastHtml === html) { evt.detail.shouldSwap = false; return; }
    t.__lastHtml = html;
  });
})();

(function () {
  // htmx custom event hooks (debug logging behind a flag). localStorage puede
  // TIRAR (Safari con "bloquear todas las cookies" / datos de sitio): si esta
  // línea explota, muere el resto del archivo — motor live incluido.
  var debug = false;
  try { debug = window.localStorage.getItem('yas_debug') === '1'; } catch (e) { /* sin storage */ }
  if (debug) {
    document.body.addEventListener('htmx:afterRequest', function (evt) {
      console.log('[htmx]', evt.detail.requestConfig.verb, evt.detail.requestConfig.path, evt.detail.xhr.status);
    });
  }

  // ── 1+2+4: motor live (SSE con fallback a polling) ────────────────────
  var POLL_MS = 1000;       // cadencia del fallback
  var QUIET_AFTER_MS = 20000; // sin avances por 20s → dot "quieto"
  var HEALTH_MS = 15000;      // cada ~15s chequeo el estado del feed
  var HEALTH_TIMEOUT_MS = 6000; // plazo del /market/health (colgado ≠ estado congelado)
  var ESTADO_MS = 5000;       // re-render del dot sin seq nueva (live → idle, salud)
  var SSE_OPEN_MS = 8000;     // EventSource sin onopen/mensaje en 8 s → polling
  var HTMX_TIMEOUT_MS = 30000; // plazo global de los XHR de htmx (antes 0 = nunca)
  var lastSeq = null;
  var lastAdvance = 0;
  var failures = 0;
  var timer = null;
  var healthTimer = null;
  var estadoTimer = null;
  var feedDown = false;       // el broker tiene sesión pero el WS está caído
  var staleWarn = null;       // WS conectado pero SIN market data (precios viejos)
  var connecting = false;     // sesión recién abierta, WS del broker en handshake
  var feedAlive = false;      // el server recibió market data del broker hace < 90 s (/market/health)
  var armedAt = 0;            // cuándo se armó el motor (carga / volver a la pestaña)
  var linkDown = false;       // ESTE browser no llega al server (poll/SSE caídos) → dot 'off'
  var sse = null;             // EventSource activo (null = modo polling)
  var sseEverOk = false;      // llegó a conectar al menos una vez
  var sseWatch = null;        // watchdog de CONNECTING del EventSource

  // Plazo global de htmx: con 0 (default) un XHR encolado o colgado (proxy,
  // pool de conexiones lleno, server que no contesta) no dispara NADA y el
  // panel queda con datos viejos en silencio. Con plazo, a los 30 s sale
  // `htmx:timeout` → toast "quedó con datos viejos" (bloque de avisos, abajo)
  // y el panel vuelve a pedir en su próximo trigger. Los hx-request
  // '{"timeout":90000}' por elemento (Históricos) mandan sobre este global.
  // htmx se carga con `defer` ANTES que app.js, así que ya está; si no, se
  // setea al tener el DOM (los deferred corren antes de DOMContentLoaded).
  function setHtmxTimeout() {
    if (window.htmx && window.htmx.config) window.htmx.config.timeout = HTMX_TIMEOUT_MS;
  }
  setHtmxTimeout();
  if (!(window.htmx && window.htmx.config) && document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', setHtmxTimeout);
  }

  function dot(state, title) {
    var el = document.getElementById('live-dot');
    if (!el) return;
    title = title || '';
    if (el.dataset.state === state && el.title === title) return;   // sin escritura al DOM si no cambió
    el.dataset.state = state;
    el.title = title;
  }

  var advances = [];   // timestamps de avances (ventana 60s) → ticks/min
  // El dot + texto son un link (#live-link): /salud normalmente; con el feed
  // caído o precios viejos apunta a /conexion para reconectar ahí mismo.
  function liveLink(href, title) {
    var a = document.getElementById('live-link');
    if (!a) return;
    if (a.getAttribute('href') !== href) a.setAttribute('href', href);
    if (a.title !== title) a.title = title;
  }
  // Estado del feed EN PALABRAS junto al dot (#live-meta, 10/12; antes decía
  // "5 t/min"). Mismas condiciones y prioridad que el dot (renderEstado):
  //   Feed caído · Precios viejos   (rojo, link a /conexion)
  //   Sin conexión                  (este navegador no llega al server: dot 'off')
  //   En vivo · HH:MM               (hora del último tick que vio esta pestaña)
  //   Conectando…                   (sesión abierta, WS del broker en handshake)
  //   En vivo                       (recién abierta la pestaña, todavía sin un
  //                                  tick propio, y el server dice que el feed
  //                                  manda market data: no se anuncia "quieto"
  //                                  un mercado que está operando)
  //   Mercado quieto                (sin ticks hace más de 20 s)
  // Antes de la primera seq no se escribe nada. Los ticks por minuto (y el
  // RTT del sondeo, si no hay SSE) van al title del link. Sin escrituras al
  // DOM si el texto no cambió (el de "En vivo" cambia una vez por minuto).
  function hhmm(ms) {
    var d = new Date(ms);
    return ('0' + d.getHours()).slice(-2) + ':' + ('0' + d.getMinutes()).slice(-2);
  }
  function metaTxt(el, txt, alarma) {
    if (el.textContent !== txt) el.textContent = txt;
    if (alarma) el.classList.add('feed-down-txt'); else el.classList.remove('feed-down-txt');
  }
  function meta(rtt) {
    var el = document.getElementById('live-meta');
    if (!el) return;
    // Feed caído: aviso explícito en la topbar (el dot rojo solo puede pasar
    // desapercibido; el trader tiene que SABER que ve precios congelados).
    if (feedDown) {
      metaTxt(el, 'Feed caído', true);
      liveLink('/conexion', 'Feed caído — click para reconectar o cambiar de broker');
      return;
    }
    // Conectado pero sin market data (broker que autentica y no streamea):
    // los precios pueden ser los persistidos de la última rueda — avisar
    // igual de fuerte que la caída, porque a la vista parecen normales.
    if (staleWarn) {
      metaTxt(el, 'Precios viejos', true);
      liveLink('/conexion', 'Precios posiblemente viejos — click para reconectar o cambiar de broker');
      return;
    }
    var now = Date.now();
    while (advances.length && now - advances[0] > 60000) advances.shift();
    var txt = '';
    if (linkDown) txt = 'Sin conexión';
    else if (lastAdvance && now - lastAdvance <= QUIET_AFTER_MS) txt = 'En vivo · ' + hhmm(lastAdvance);
    else if (connecting) txt = 'Conectando…';
    else if (feedAlive && now - armedAt <= QUIET_AFTER_MS) txt = 'En vivo';
    else if (lastSeq !== null) txt = 'Mercado quieto';
    metaTxt(el, txt, false);
    // rtt sólo aplica al fallback de polling; con SSE (push) no hay RTT que medir.
    var det = advances.length ? advances.length + (advances.length === 1 ? ' tick' : ' ticks') + ' en el último minuto' : '';
    if (det && rtt !== null && rtt !== undefined) det += ' · ' + Math.round(rtt) + ' ms';
    liveLink('/salud', (txt ? txt + (det ? ' · ' + det : '') : 'Estado del feed y de los datos') +
                       ' — click para ver la salud de la app');
  }
  // Estado real del feed del broker (liviano, cada ~15s): distingue "feed caído"
  // (sesión abierta pero WS del broker desconectado → precios congelados) de
  // "mercado quieto" (conectado, sin operaciones). Sin esto el dot mostraba
  // 'idle' en ambos casos y el trader no sabía que veía precios viejos.
  // Pestaña abierta a través de un deploy: el server manda su versión de
  // estáticos en /market/health y la página lleva la suya en
  // <body data-asset-v>. Si difieren, el JS de esta pestaña es VIEJO contra un
  // server nuevo (paneles que "se caen", pedidos a rutas que cambiaron): aviso
  // fijo con click para recargar — nunca recarga sola (puede haber un ticket a
  // medio cargar). Una vez por versión vista.
  var avisadoV = null;
  function checkVersion(h) {
    var mine = (document.body && document.body.dataset) ? document.body.dataset.assetV : null;
    var suya = (h && h.asset_v !== null && h.asset_v !== undefined) ? String(h.asset_v) : null;
    if (!mine || !suya || mine === suya || avisadoV === suya) return;
    avisadoV = suya;
    var box = document.createElement('div');
    box.className = 'toast show';
    box.setAttribute('role', 'status');
    box.textContent = 'Hay una versión nueva de la app · click acá para recargar la pestaña';
    box.addEventListener('click', function () { window.location.reload(); });
    document.body.appendChild(box);
  }
  // El server avisa que el código en disco ya no es el del proceso que atiende
  // (otra PC actualizó y OneDrive trajo los archivos; la app sigue con la
  // versión con la que arrancó: services/version_proceso). Recargar la pestaña
  // no alcanza — hay que cerrar la app y volver a abrirla —, así que el cartel
  // lo dice y lleva a Salud, que explica qué pasó. Una vez por pestaña.
  var avisadoReinicio = false;
  function checkReinicio(h) {
    if (!h || !h.reiniciar || avisadoReinicio) return;
    if (!document.createElement || !document.body || !document.body.appendChild) return;
    avisadoReinicio = true;
    var box = document.createElement('div');
    box.className = 'toast show';
    box.setAttribute('role', 'status');
    box.textContent = 'La app se actualizó en esta PC · para tomar la versión nueva hay que cerrarla y volver a abrirla (click: ver Salud)';
    box.addEventListener('click', function () { window.location.href = '/salud'; });
    document.body.appendChild(box);
  }
  // Con plazo (fetchTexto, 6 s): un health que nunca vuelve antes dejaba el
  // estado previo para siempre. Gana la respuesta del ÚLTIMO pedido (gen):
  // una vieja que llega tarde (re-arm al volver a la pestaña) no pisa a la
  // nueva. Y se re-renderiza el dot ACÁ, no recién en el próximo seq: con el
  // mercado quieto (SSE sin mensajes) un feed caído / recuperado no se veía.
  var healthGen = 0;
  function checkHealth() {
    var gen = ++healthGen;
    fetchTexto('/market/health', { cache: 'no-store' }, HEALTH_TIMEOUT_MS)
      .then(function (v) { return JSON.parse(v.txt); })
      .then(function (h) {
        if (gen !== healthGen) return;                 // llegó una más nueva mientras tanto
        // `connecting`: sesión recién abierta, WS en handshake — no es caída
        // (el server lo manda como feed_down=false igual; por las dudas manda acá).
        connecting = !!(h && h.connecting);
        feedAlive = !!(h && h.feed_alive);
        feedDown = !!(h && h.feed_down && !h.connecting);
        staleWarn = (h && !feedDown && h.warn) ? h.warn : null;
        checkVersion(h);
        checkReinicio(h);
        renderEstado(false, null);
      })
      .catch(function () { /* dejamos el estado previo del feed */ });
  }

  // Coalescencia de md-update con disparo trailing (el último tick siempre
  // llega a pantalla, sólo se espacian los intermedios). Celular: 2,5 s (batería
  // del teléfono). Desktop: 600 ms — el SSE del server puede empujar hasta 4
  // seqs por segundo y cada una disparaba un refresh+swap de TODOS los paneles
  // (300 KB de DOM por panel grande); a ≤ 0,6 s de latencia se ven los mismos
  // precios con un cuarto de los requests/renders.
  var IS_MOBILE = !!(window.matchMedia &&
    window.matchMedia('(max-width: 980px), (pointer: coarse)').matches);
  var MOBILE_MIN_MS = 2500, DESKTOP_MIN_MS = 600;
  var MIN_MS = IS_MOBILE ? MOBILE_MIN_MS : DESKTOP_MIN_MS;
  var lastDispatch = 0, pendingDispatch = null;
  function dispatchUpdate() {
    if (!window.htmx) return;
    // Pestaña oculta: nadie mira — un mensaje del SSE que entra en la carrera
    // con el visibilitychange no tiene que refrescar N paneles de fondo (al
    // volver, arm() trae un baseline fresco y el primer seq refresca todo).
    if (document.hidden) return;
    var now = Date.now();
    var wait = lastDispatch + MIN_MS - now;
    if (wait <= 0) {
      lastDispatch = now;
      window.htmx.trigger(document.body, 'md-update');
    } else if (!pendingDispatch) {
      pendingDispatch = setTimeout(function () {
        pendingDispatch = null;
        if (document.hidden) return;
        lastDispatch = Date.now();
        if (window.htmx) window.htmx.trigger(document.body, 'md-update');
      }, wait);
    }
  }

  // Dot + meta de la topbar. Prioridad: caído (rojo) > datos viejos (naranja)
  // > vivo > conectando > quieto. 'stale' va ANTES que 'live': el seq puede
  // avanzar por MAE/pollers aunque el broker no mande un solo precio de BYMA
  // — ese verde era mentiroso. Lo llaman handleSeq (seq nueva), checkHealth
  // (cambio de salud con el mercado quieto) y un timer cada 5 s (la
  // transición live → idle a los 20 s no necesita que llegue otra seq; en
  // SSE con el mercado parado no llega ninguna). Con el link caído (polling
  // fallando / SSE reconectando) el dot queda en el 'off' que puso ese
  // camino: un 'idle' encima diría "sin operaciones" cuando ni llegamos al
  // server. Antes de la primera seq no se inventa un 'idle' (queda el
  // estado inicial del HTML).
  var lastRtt = null;   // rtt del último sondeo (null en SSE): el render por timer no lo borra
  function renderEstado(advanced, rtt) {
    if (rtt !== null && rtt !== undefined) lastRtt = rtt;
    rtt = lastRtt;
    if (!linkDown) {
      if (feedDown) {
        dot('down', 'Feed caído — el WS del broker está desconectado; los precios pueden estar congelados');
      } else if (staleWarn) {
        dot('stale', '⚠ ' + staleWarn);
      } else if (advanced) {
        dot('live', 'En vivo — tick hace instantes');
      } else if (connecting) {
        dot('idle', 'Conectando al broker…');
      } else if (lastSeq !== null && Date.now() - lastAdvance > QUIET_AFTER_MS) {
        dot('idle', 'Sin operaciones recientes');
      }
    }
    meta(rtt);
  }

  // Núcleo compartido SSE/polling: avanzó la seq → md-update + dot + meta.
  function handleSeq(seq, rtt) {
    if (isNaN(seq)) return;
    var advanced = (lastSeq !== null && seq !== lastSeq);
    lastSeq = seq;
    lastRtt = (rtt !== null && rtt !== undefined) ? rtt : null;   // SSE: sin rtt que mostrar
    if (advanced) {
      lastAdvance = Date.now();
      advances.push(lastAdvance);
      dispatchUpdate();
    }
    // Volvió el server después de un corte: la salud que tenemos es de antes
    // del corte — un health ya (una request) en vez de esperar hasta 15 s.
    if (linkDown) { linkDown = false; checkHealth(); }
    renderEstado(advanced, rtt);
  }

  // fetch con plazo TOTAL (headers + cuerpo): carrera contra un timer y
  // AbortController donde existe. Un request colgado (proxy, red que se
  // cae a mitad de respuesta) rechaza en `ms` en vez de quedar pendiente
  // para siempre — y con él quedaba pegado el flag "en vuelo" del que lo
  // esperaba (auditoría E03). Resuelve el texto del cuerpo.
  function fetchTexto(url, opts, ms) {
    var ctrl = (typeof AbortController !== 'undefined') ? new AbortController() : null;
    opts = opts || {};
    if (ctrl) opts.signal = ctrl.signal;
    var tm = null;
    var guard = new Promise(function (_resolve, reject) {
      tm = setTimeout(function () {
        try { if (ctrl) ctrl.abort(); } catch (e) { /* noop */ }
        reject(new Error('timeout ' + ms + ' ms: ' + url));
      }, ms);
    });
    var work = fetch(url, opts).then(function (r) {
      return r.text().then(function (txt) { return { r: r, txt: txt }; });
    });
    return Promise.race([work, guard]).then(function (v) { clearTimeout(tm); return v; },
                                            function (e) { clearTimeout(tm); throw e; });
  }

  // Fallback de polling: UN solo sondeo en vuelo, con plazo y backoff tras
  // errores seguidos. Antes cada intervalo disparaba otro fetch aunque el
  // anterior no hubiera vuelto (con la red colgada, 1 request pendiente por
  // segundo) y dos respuestas cruzadas podían llegar en desorden.
  var POLL_TIMEOUT_MS = 6000, POLL_BACKOFF_MAX_MS = 30000;
  var pollBusy = false, nextPollAt = 0;
  function poll() {
    if (document.hidden) return; // visibilitychange re-arma
    if (pollBusy) return;
    if (failures > 0 && Date.now() < nextPollAt) return;
    pollBusy = true;
    var t0 = performance.now();
    function done() { pollBusy = false; }
    fetchTexto('/market/seq', { cache: 'no-store' }, POLL_TIMEOUT_MS)
      .then(function (v) {
        failures = 0;
        handleSeq(parseInt(v.txt, 10), performance.now() - t0);
      })
      .catch(function () {
        failures += 1;
        nextPollAt = Date.now() + Math.min(POLL_BACKOFF_MAX_MS, POLL_MS * Math.pow(2, failures - 1));
        if (failures >= 3) { linkDown = true; dot('off', 'Sin conexión con el feed'); meta(null); }
      })
      .then(done, done);
  }

  function stopAll() {
    if (timer) { clearInterval(timer); timer = null; }
    if (sseWatch) { clearTimeout(sseWatch); sseWatch = null; }
    if (sse) { try { sse.close(); } catch (e) { } sse = null; }
    if (healthTimer) { clearInterval(healthTimer); healthTimer = null; }
    if (estadoTimer) { clearInterval(estadoTimer); estadoTimer = null; }
    // un md-update coalescido que quedó pendiente al ocultar la pestaña no
    // tiene que disparar N refreshes en una pestaña que nadie mira
    if (pendingDispatch) { clearTimeout(pendingDispatch); pendingDispatch = null; }
  }
  // Los `hx-trigger="every Ns"` (fallbacks de los paneles live, tape, riel,
  // blotter) seguían pidiendo al server con la pestaña OCULTA: 16 pestañas
  // de fondo eran ~1,7 requests/s sin nadie mirando. Se cancela SÓLO el
  // request que dispara el poll de htmx (`esSondeo`, más abajo) y el que
  // dispara un md-update (un tick que entró en la carrera con el
  // visibilitychange); load / change / click siguen igual. Al volver, el md-update del primer
  // seq refresca los paneles live y cada `every` sigue con su intervalo.
  // Barra de progreso global (2 px, arriba): sólo los requests que dispara el
  // USUARIO (change / click / submit / search / reveal / tecleo); los polls
  // live y los `every` no la mueven. Una sola barra por página.
  (function () {
    var bar = document.getElementById('hx-progress');
    if (!bar) {
      if (!document.createElement || !document.body || !document.body.appendChild) return;   // DOM mínimo (harness)
      bar = document.createElement('div'); bar.id = 'hx-progress'; document.body.appendChild(bar);
    }
    var vivos = 0, timer = null;
    var TIPOS = { change: 1, click: 1, submit: 1, search: 1, reveal: 1, keyup: 1, input: 1 };
    function deUsuario(e) {
      var cfg = e.detail && e.detail.requestConfig, ev = cfg && cfg.triggeringEvent;
      return !!(ev && TIPOS[ev.type]);
    }
    document.body.addEventListener('htmx:beforeRequest', function (e) {
      if (!deUsuario(e) || !e.detail.xhr) return;
      e.detail.xhr._pbar = true; vivos++;
      clearTimeout(timer); bar.classList.remove('done'); bar.classList.add('on');
    });
    document.body.addEventListener('htmx:afterRequest', function (e) {
      if (!(e.detail && e.detail.xhr && e.detail.xhr._pbar)) return;
      vivos = Math.max(0, vivos - 1);
      if (vivos) return;
      bar.classList.remove('on'); bar.classList.add('done');
      timer = setTimeout(function () { bar.classList.remove('done'); }, 450);
    });
  })();

  // ¿El pedido es el sondeo `every Ns` de htmx? htmx 2.0.4 lo dispara SIN
  // evento (triggeringEvent undefined: el `hx:poll:trigger` sólo se usa para
  // evaluar el filtro del trigger) y el `load` inicial TAMBIÉN, así que mirar
  // el tipo del evento no alcanza: hasta el 10/12 el guard de abajo no veía
  // ningún sondeo y una pestaña oculta seguía pidiendo /inicio/body, el riel,
  // el tape y el chip de cierre (medido: 6 pedidos en 65 s por pestaña).
  // Se decide por el ELEMENTO: con `every` en su hx-trigger, un pedido sin
  // evento es el sondeo, salvo el PRIMERO de un elemento que además tiene
  // `load` (ése es la carga inicial: una pestaña abierta en segundo plano
  // tiene que cargar igual). El resto de los pedidos sin evento (load a secas,
  // htmx.ajax) no se toca.
  var yaCargo = (typeof WeakSet === 'function') ? new WeakSet() : null;
  function esSondeo(elt, ev) {
    if (ev) return ev.type === 'hx:poll:trigger';
    if (!elt || !elt.getAttribute) return false;
    var trg = elt.getAttribute('hx-trigger') || elt.getAttribute('data-hx-trigger') || '';
    if (trg.indexOf('every ') < 0) return false;
    if (/(^|,)\s*load\b/.test(trg)) {
      if (!yaCargo) return false;                 // sin WeakSet no se distinguen: no se cancela
      if (!yaCargo.has(elt)) { yaCargo.add(elt); return false; }
    }
    return true;
  }
  // Los paneles a los que se les canceló un sondeo con la pestaña oculta se
  // piden UNA vez al volver (htmx.ajax con `source`: mismo hx-get, target,
  // swap e include que el sondeo): si no, un panel que sólo tiene `every`
  // (blotter, tasas, chip de cierre) quedaba viejo hasta su próximo intervalo.
  var pendOcultos = (typeof Set === 'function') ? new Set() : null;
  function reponerSondeos() {
    if (!pendOcultos || !pendOcultos.size) return;
    var els = [];
    pendOcultos.forEach(function (el) { els.push(el); });
    pendOcultos.clear();
    if (!window.htmx || !window.htmx.ajax) return;
    els.forEach(function (el) {
      var url = el && el.isConnected && el.getAttribute ? el.getAttribute('hx-get') : null;
      if (!url) return;
      try {
        var pr = window.htmx.ajax('GET', url, { source: el });
        if (pr && pr.catch) pr.catch(function () { /* el próximo sondeo reintenta */ });
      } catch (err) { /* noop */ }
    });
  }
  document.addEventListener('htmx:beforeRequest', function (e) {
    var d = e.detail || {}, cfg = d.requestConfig || {};
    var ev = cfg.triggeringEvent;
    var sondeo = esSondeo(d.elt, ev);             // siempre: anota la carga inicial aunque esté visible
    if (sondeo && document.hidden && pendOcultos && d.elt) pendOcultos.add(d.elt);
    if (!document.hidden) {
      // Paneles por tarjetas (Inicio): el md-update se atiende con el pedido
      // chico de las tarjetas que cambiaron (sección 5, más abajo).
      cardsAntesDePedir(e, ev);
      return;
    }
    // Pestaña oculta: no salen los sondeos ni un md-update que entró en la
    // carrera con el visibilitychange. En un panel por tarjetas los demás
    // triggers (md-update, refresh) traen evento: un pedido sin evento es su
    // respaldo de 30 s.
    if (sondeo || (ev && ev.type === 'md-update') || (!ev && cardsEsScope(d.elt))) e.preventDefault();
  });
  function armPoll() {
    if (timer) clearInterval(timer);
    timer = setInterval(poll, POLL_MS);
    poll();
  }
  // SSE primero; el primer evento trae la seq actual como baseline. Si nunca
  // conecta (404/proxy/401) → polling. Cortes transitorios los reconecta el
  // propio EventSource (retry del server); mientras, dot en 'off'.
  // Watchdog de CONNECTING: un EventSource puede quedar en readyState 0 para
  // siempre sin onerror NI onopen — pool de 6 conexiones HTTP/1.1 lleno por
  // pestañas duplicadas, proxy que no streamea — y la pestaña quedaba muda
  // sin ningún mensaje (el fallback sólo corría en onerror). Sin onopen ni
  // mensaje en 8 s (también tras un onerror transitorio, cuando el retry del
  // browser no abre más) se cierra y se cae a polling con el dot en 'off';
  // el próximo arm() (volver a la pestaña) vuelve a probar SSE.
  function startSSE() {
    if (!window.EventSource) return false;
    var es;
    try { es = new EventSource('/market/events'); } catch (e) { return false; }
    sse = es;
    var abierto = false;
    function vigilar() {
      abierto = false;
      if (sseWatch) clearTimeout(sseWatch);
      sseWatch = setTimeout(function () {
        sseWatch = null;
        if (sse !== es || abierto) return;
        caerAPolling('Sin stream del feed — sondeando');
      }, SSE_OPEN_MS);
    }
    // motivo null = entorno sin SSE (nunca conectó): polling en silencio, como
    // siempre — el server puede estar perfecto y el primer sondeo pinta el dot.
    function caerAPolling(motivo) {
      try { es.close(); } catch (e) { /* noop */ }
      if (sse === es) sse = null;
      if (motivo) { linkDown = true; dot('off', motivo); meta(null); }
      armPoll();
    }
    es.onopen = function () {
      abierto = true;
      if (sseWatch) { clearTimeout(sseWatch); sseWatch = null; }
    };
    es.onmessage = function (ev) {
      if (sse !== es) return;     // cerrado por stopAll / el watchdog
      abierto = true;
      if (sseWatch) { clearTimeout(sseWatch); sseWatch = null; }
      sseEverOk = true;
      failures = 0;
      handleSeq(parseInt(ev.data, 10), null);
    };
    es.onerror = function () {
      if (sse !== es) return;     // ya reemplazado / cerrado
      if (!sseEverOk || es.readyState === 2) {   // nunca conectó (entorno sin SSE) o CLOSED (401/404: no reintenta)
        if (sseWatch) { clearTimeout(sseWatch); sseWatch = null; }
        caerAPolling(sseEverOk ? 'Sin stream del feed — sondeando' : null);
        return;
      }
      linkDown = true;
      dot('off', 'Reconectando al feed…'); // transitorio: EventSource reintenta solo
      meta(null);
      vigilar();                           // …y si el retry no abre en 8 s, polling
    };
    vigilar();
    return true;
  }
  function arm() {
    stopAll();
    if (document.hidden) return;   // nadie mira: el visibilitychange arma al mostrarse
    armedAt = Date.now();
    checkHealth();
    healthTimer = setInterval(function () { if (!document.hidden) checkHealth(); }, HEALTH_MS);
    // live → idle a los 20 s y los cambios de salud se ven aunque no llegue
    // ninguna seq (SSE con el mercado parado): un render barato cada 5 s.
    estadoTimer = setInterval(function () { if (!document.hidden) renderEstado(false, null); }, ESTADO_MS);
    if (!startSSE()) armPoll();
  }
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) { arm(); reponerSondeos(); } // al volver: reconexión inmediata + baseline fresco
    else stopAll();              // oculto: ni SSE abierto ni polls (batería)
  });
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', arm);
  } else { arm(); }

  // ── 3: tick flashes ────────────────────────────────────────────────────
  var MAX_CELLS = 1500; // tope de trabajo por swap (tablas gigantes: skip)

  // '1.234,56' / '7,23%' / '▲ 0,33' → float (es-AR). null si no es número.
  // Con los sufijos de ar_hum (k / M / MM / B): sin el multiplicador, un
  // volumen que pasaba de 950,0k a 1,0M flasheaba en ROJO (950 → 1).
  var SUF_HUM = { k: 1e3, M: 1e6, MM: 1e9, B: 1e12 };
  function num(txt) {
    if (!txt) return null;
    var s = txt.replace(/[▲▼%\s]/g, ''), mult = 1;
    var m = /^([+\-]?\d[\d.]*(?:,\d+)?)(MM|B|M|k)$/.exec(s);
    if (m) { s = m[1]; mult = SUF_HUM[m[2]]; }
    s = s.replace(/\./g, '').replace(',', '.');
    if (s === '' || s === '—' || s === '-') return null;
    var v = parseFloat(s);
    return isNaN(v) ? null : v * mult;
  }

  // key por (índice de tabla | 1ª celda de la fila | nº de columna): en Dólares
  // conviven varias tablas con los mismos tickers — sin el índice colisionan.
  function snapshot(root) {
    var map = {};
    var tables = root.querySelectorAll('table');
    var n = 0;
    for (var ti = 0; ti < tables.length; ti++) {
      var rows = tables[ti].querySelectorAll('tbody tr');
      for (var i = 0; i < rows.length; i++) {
        var cells = rows[i].cells;
        if (!cells || !cells.length) continue;
        var key = ti + '|' + (cells[0].textContent || '').trim();
        if (key === ti + '|') continue;
        for (var j = 1; j < cells.length; j++) {
          if (++n > MAX_CELLS) return map;
          // data-noflash (what-if de Curvas): el valor que pintó el usuario no
          // es mercado — sin registro previo, el swap siguiente no flashea.
          if (cells[j].hasAttribute('data-noflash')) continue;
          map[key + '|' + j] = (cells[j].textContent || '').trim();
        }
      }
    }
    // riel del dólar: .rail-l (label) → .rail-v (valor)
    var items = root.querySelectorAll('.rail-item');
    for (var k = 0; k < items.length; k++) {
      var l = items[k].querySelector('.rail-l');
      var v = items[k].querySelector('.rail-v');
      if (l && v) map['rail|' + (l.textContent || '').trim()] = (v.textContent || '').trim();
    }
    // genérico: cualquier valor con [data-fl="clave"] (barra de activos, etc.)
    var fls = root.querySelectorAll('[data-fl]');
    for (var f = 0; f < fls.length; f++) {
      map['fl|' + fls[f].getAttribute('data-fl')] = (fls[f].textContent || '').trim();
    }
    return map;
  }

  // Flash en DOS fases para evitar layout thrashing: durante el diff sólo se
  // ENCOLA (remove de clases, sin tocar layout); al final, UN único reflow
  // forzado reinicia todas las animaciones y recién ahí se agregan las
  // clases. Antes `void el.offsetWidth` corría POR CELDA flasheada: un tick
  // normal de Mercado (~500-900 celdas) forzaba esa cantidad de reflows
  // síncronos de una tabla de 3.000 celdas, cada uno invalidado por el
  // classList de la celda anterior — jank de main thread a 1 swap/s.
  var flashQ = [];
  function flash(el, cls) {
    el.classList.remove('tick-up', 'tick-down');
    flashQ.push(el, cls);
  }
  function flashFlush() {
    if (!flashQ.length) return;
    void document.body.offsetWidth; // 1 solo reflow: reinicia TODAS las animaciones
    for (var i = 0; i < flashQ.length; i += 2) {
      var el = flashQ[i], cls = flashQ[i + 1];
      el.classList.add(cls);
      (function (el, cls) {
        el.addEventListener('animationend', function h(e) {
          // Sólo el animationend del flash de color (nombre = cls) remueve la
          // clase: si algún día vuelve a haber una segunda animación más corta
          // (hubo un tick-pop de escala, sacado el 02/10 porque cambiaba el
          // tamaño del recuadro en cada tick), su fin no corta el flash.
          if (e.animationName !== cls) return;
          el.classList.remove(cls);
          el.removeEventListener('animationend', h);
        });
      })(el, cls);
    }
    flashQ = [];
  }

  // Diff de `t` (contenido NUEVO) contra el snapshot `old` de lo que había:
  // encola el flash de cada celda cuyo número cambió. No hace el flush: lo
  // comparten el swap completo de htmx (abajo) y el reemplazo de una tarjeta
  // (sección 5), que flashea varias tarjetas con UN solo reflow.
  function flashDiff(t, old) {
    var tables = t.querySelectorAll('table');
    var n = 0;
    for (var ti = 0; ti < tables.length; ti++) {
      var rows = tables[ti].querySelectorAll('tbody tr');
      for (var i = 0; i < rows.length; i++) {
        var cells = rows[i].cells;
        if (!cells || !cells.length) continue;
        var key = ti + '|' + (cells[0].textContent || '').trim();
        if (key === ti + '|') continue;
        for (var j = 1; j < cells.length; j++) {
          if (++n > MAX_CELLS) return;
          // data-noflash: celdas derivadas que cambian en cada tick (el Acum
          // del libro corre con cada nivel nuevo) — flashearlas es ruido.
          if (cells[j].hasAttribute('data-noflash')) continue;
          var was = num(old[key + '|' + j]);
          var now = num((cells[j].textContent || '').trim());
          if (was === null || now === null || was === now) continue;
          flash(cells[j], now > was ? 'tick-up' : 'tick-down');
        }
      }
    }
    var items = t.querySelectorAll('.rail-item');
    for (var k = 0; k < items.length; k++) {
      var l = items[k].querySelector('.rail-l');
      var v = items[k].querySelector('.rail-v');
      if (!l || !v) continue;
      var was2 = num(old['rail|' + (l.textContent || '').trim()]);
      var now2 = num((v.textContent || '').trim());
      if (was2 === null || now2 === null || was2 === now2) continue;
      flash(v, now2 > was2 ? 'tick-up' : 'tick-down');
    }
    var fls = t.querySelectorAll('[data-fl]');
    for (var q = 0; q < fls.length; q++) {
      var was3 = num(old['fl|' + fls[q].getAttribute('data-fl')]);
      var now3 = num((fls[q].textContent || '').trim());
      if (was3 === null || now3 === null || was3 === now3) continue;
      flash(fls[q], now3 > was3 ? 'tick-up' : 'tick-down');
    }
  }

  // Paneles por tarjetas (sección 5): el cuerpo entero que trae htmx (respaldo
  // cada 30 s, `refresh`) se aplica tarjeta por tarjeta y el swap se cancela.
  // Registrado ANTES que el snapshot de flashes y el de scroll: un swap que no
  // va a ocurrir no paga el snapshot de todas las celdas del panel.
  document.body.addEventListener('htmx:beforeSwap', cardsAntesDelSwap);

  var pre = {};
  document.body.addEventListener('htmx:beforeSwap', function (evt) {
    if (evt.detail.shouldSwap === false) return;   // swap cancelado (HTML idéntico)
    var t = evt.detail.target;
    if (t && t.hasAttribute && t.hasAttribute('data-flash-scope')) {
      pre[t.id || 'x'] = snapshot(t);
    }
  });
  document.body.addEventListener('htmx:afterSwap', function (evt) {
    // Swap outerHTML sobre sí mismo (el libro: hx-target="this"): con htmx 2
    // detail.target es el nodo VIEJO, ya fuera del DOM, y el evento se dispara
    // sobre el NUEVO (evt.target). Diffear contra el viejo = nunca flashea.
    var t = evt.detail.target;
    if (t && !t.isConnected && evt.target && evt.target.hasAttribute) t = evt.target;
    if (!t || !t.hasAttribute || !t.hasAttribute('data-flash-scope')) return;
    var old = pre[t.id || 'x'];
    delete pre[t.id || 'x'];
    if (!old) return;
    flashDiff(t, old);
    flashFlush();
  });

  // ── 4: paneles live por FILAS (delta) ──────────────────────────────────
  // Un contenedor [data-delta-scope] (Mercado) ya no hace el swap completo en
  // cada md-update: si adentro hay una table[data-delta], se pide
  //   data-delta + &since=<data-seq>&order=<data-order>
  // y el server devuelve sólo los <tr data-code> cuyo símbolo cambió desde
  // esa seq (header X-Seq = la nueva). Cada fila se reemplaza en el lugar y
  // el flash sale del diff celda a celda de ESA fila — chau snapshot de 1.500
  // celdas y re-layout de la tabla entera por tick. X-Full=1 (cambió el
  // conjunto/orden de filas, panel de acciones, MAE), un error de red, una
  // fila desconocida o una tabla sin data-delta → swap completo de htmx
  // ('refresh' en el contenedor; el `every 30s` sigue de red de seguridad).
  var deltaBusy = {};
  function deltaFull(scope) {
    if (window.htmx) window.htmx.trigger(scope, 'refresh');
  }
  function deltaApply(tbl, html) {
    var tpl = document.createElement('template');
    tpl.innerHTML = '<table><tbody>' + html + '</tbody></table>';
    var nuevas = tpl.content.querySelectorAll('tr[data-code]');
    var n = 0, aplicadas = [];
    for (var i = 0; i < nuevas.length; i++) {
      var nu = nuevas[i], code = nu.getAttribute('data-code') || '';
      if (/["\\]/.test(code)) return false;
      var old = tbl.querySelector('tbody tr[data-code="' + code + '"]');
      if (!old) return false;                       // fila nueva → cambió la estructura
      var oc = old.cells, nc = nu.cells, difs = [];
      if (oc.length === nc.length) {
        for (var j = 1; j < nc.length; j++) {
          var was = num((oc[j].textContent || '').trim());
          var now = num((nc[j].textContent || '').trim());
          if (was !== null && now !== null && was !== now) difs.push(j, now > was ? 'tick-up' : 'tick-down');
        }
      }
      // Fila oculta por el filtro de la tabla: la nueva entra oculta (sin un
      // frame a la vista) y el filtro se re-evalúa abajo con sus valores nuevos.
      if (old.style && old.style.display === 'none') nu.style.display = 'none';
      old.replaceWith(nu);
      if (window.htmx) window.htmx.process(nu);   // hx-get del libro en la fila nueva
      for (var d = 0; d < difs.length; d += 2) {
        if (++n > MAX_CELLS) break;
        flash(nu.cells[difs[d]], difs[d + 1]);
      }
      aplicadas.push(nu);
    }
    flashFlush();
    // anchos congelados: una fila nueva más ancha que su columna la ensancha (ratchet)
    if (window.__anchosCol) window.__anchosCol.chequear(tbl, aplicadas);
    // Los filtros de tabla sólo se re-aplicaban en htmx:afterSwap: con el
    // delta, cada fila que operaba volvía sin `display:none` y las filtradas
    // reaparecían de a una hasta el próximo swap completo.
    if (aplicadas.length && typeof CustomEvent === 'function') {
      try { document.body.dispatchEvent(new CustomEvent('tables:delta', { detail: { table: tbl } })); } catch (e) { /* noop */ }
    }
    return true;
  }
  // Plazo total del delta (headers + cuerpo): un fetch que nunca vuelve
  // dejaba `deltaBusy` en true para siempre y ese panel no se actualizaba
  // más (ni el swap de la tabla lo liberaba). Con plazo, el tick vencido
  // pide el swap completo y el flag se libera SIEMPRE (auditoría E03).
  var DELTA_TIMEOUT_MS = 8000;
  function deltaTick(scope) {
    var tbl = scope.querySelector('table[data-delta]');
    if (!tbl) { deltaFull(scope); return; }          // panel sin delta (acciones, MAE)
    var id = scope.id || 'x';
    if (deltaBusy[id]) return;
    var url = tbl.getAttribute('data-delta');
    var seq = tbl.getAttribute('data-seq') || '0', order = tbl.getAttribute('data-order') || '';
    if (!url) { deltaFull(scope); return; }
    deltaBusy[id] = true;
    function done() { deltaBusy[id] = false; }
    fetchTexto(url + (url.indexOf('?') >= 0 ? '&' : '?') + 'since=' + encodeURIComponent(seq) + '&order=' + encodeURIComponent(order),
               { credentials: 'same-origin', headers: { 'X-Delta': '1' } }, DELTA_TIMEOUT_MS)
      .then(function (x) {
        var t2 = scope.querySelector('table[data-delta]');   // puede haber sido swapeada
        if (!t2) return;
        if (!x.r.ok || x.r.headers.get('X-Full') === '1') { deltaFull(scope); return; }
        var newSeq = parseInt(x.r.headers.get('X-Seq') || '0', 10);
        var curSeq = parseInt(t2.getAttribute('data-seq') || '0', 10);
        if (newSeq && newSeq < curSeq) return;             // llegó una tabla más nueva mientras tanto
        if (x.txt && x.txt.trim() && !deltaApply(t2, x.txt)) { deltaFull(scope); return; }
        if (newSeq) t2.setAttribute('data-seq', String(newSeq));
      })
      .catch(function () { deltaFull(scope); })
      .then(done, done);
  }
  document.body.addEventListener('md-update', function () {
    if (document.hidden) return;
    var scopes = document.querySelectorAll('[data-delta-scope]');
    for (var i = 0; i < scopes.length; i++) deltaTick(scopes[i]);
  });
  window.__mercadoDelta = { tick: deltaTick, apply: deltaApply };   // tests visuales

  // ── 5: paneles live por TARJETAS ───────────────────────────────────────
  // Un contenedor [data-cards-scope] (Inicio) está hecho de tarjetas con
  // identidad (`data-card`) y la huella de su contenido (`data-h`, la calcula
  // el server sobre el HTML de la tarjeta). En cada md-update NO se pide ni se
  // swapea el cuerpo entero: se mandan las huellas que hay en pantalla a la
  // ruta de `data-cards` y el server contesta sólo las tarjetas distintas
  // (204 = ninguna: el DOM no se toca). Cada tarjeta que llega reemplaza a la
  // suya en el lugar y recibe lo mismo que le daba el swap de htmx, pero sólo
  // ella: flashes (snapshot de la vieja → diff de la nueva), scroll
  // horizontal, botón ⧉ y anchos de columna congelados.
  //   - `X-Full: 1` (el conjunto / orden de tarjetas no es el del server), un
  //     error, el plazo vencido o una tarjeta desconocida → `refresh` = el
  //     pedido completo de htmx.
  //   - El cuerpo entero (ese `refresh`, el respaldo `every 30s`) TAMBIÉN se
  //     aplica por tarjeta: mismas tarjetas en el mismo orden → se reemplazan
  //     las de huella distinta y el swap se cancela; conjunto distinto → swap
  //     completo de htmx, la red de seguridad de siempre.
  //   - Sin `data-cards` en el contenedor, el md-update sigue pidiendo el
  //     cuerpo entero (que se aplica por tarjeta igual).
  //   - Un pedido a la vez por contenedor (tarjetas o cuerpo entero): las
  //     respuestas se aplican en el orden en que se pidieron, así una vieja no
  //     pisa a una nueva. El tick que llega con un pedido en vuelo queda
  //     anotado y se pide al terminar: el último tick siempre llega a pantalla.
  // El trigger del contenedor sigue siendo `md-update from:body, every 30s`
  // (+ `refresh`): con un app.js viejo en caché la página anda como antes.
  var CARDS_TIMEOUT_MS = 8000;      // plazo total del pedido de tarjetas (como el delta)
  var CARDS_FULL_MAX_MS = 40000;    // un pedido completo "en vuelo" más viejo que esto se da por perdido
  var cardsSt = {};                 // por id de contenedor: { busy, full, pend }
  function cardsEstado(scope) {
    var k = scope.id || 'x';
    return cardsSt[k] || (cardsSt[k] = { busy: false, full: 0, pend: false });
  }
  function cardsEsScope(el) { return !!(el && el.hasAttribute && el.hasAttribute('data-cards-scope')); }
  function cardsHuellas(scope) {
    var cs = scope.querySelectorAll('[data-card]'), out = [];
    for (var i = 0; i < cs.length; i++) out.push(cs[i].getAttribute('data-card') + ':' + (cs[i].getAttribute('data-h') || ''));
    return out.join(',');
  }
  function cardsFull(scope) {
    if (window.htmx) window.htmx.trigger(scope, 'refresh');
  }
  // Aplica `html` (tarjetas) sobre el contenedor. `parcial` = la respuesta trae
  // sólo algunas tarjetas (cada una tiene que existir en pantalla); si no, es
  // el cuerpo entero (mismo conjunto y orden que en pantalla). Devuelve false
  // sin tocar nada cuando no se puede aplicar por tarjeta → swap completo.
  function cardsAplicar(scope, html, parcial) {
    var viejas = scope.querySelectorAll('[data-card]'), porId = {}, i, k;
    if (!viejas.length) return false;
    for (i = 0; i < viejas.length; i++) porId[viejas[i].getAttribute('data-card')] = viejas[i];
    var tpl = document.createElement('template');
    tpl.innerHTML = html;
    var nuevas = tpl.content.querySelectorAll('[data-card]');
    if (!nuevas.length) return false;                 // sin tarjetas (un error renderizado, otro formato)
    if (parcial) {
      for (i = 0; i < nuevas.length; i++) { if (!porId[nuevas[i].getAttribute('data-card')]) return false; }
    } else {
      if (nuevas.length !== viejas.length) return false;
      for (i = 0; i < nuevas.length; i++) {
        if (nuevas[i].getAttribute('data-card') !== viejas[i].getAttribute('data-card')) return false;
      }
      // misma armazón alrededor de las tarjetas (las grillas del contenedor)
      var tc = tpl.content.children, sc = scope.children;
      if (tc && sc && tc.length !== sc.length) return false;
    }
    // 1) qué cambió + lecturas de lo viejo (celdas para el flash, scroll
    //    horizontal) ANTES de escribir nada: una sola pasada de layout.
    var camb = [];
    for (i = 0; i < nuevas.length; i++) {
      var nu = nuevas[i], old = porId[nu.getAttribute('data-card')], h = nu.getAttribute('data-h');
      if (h && h === old.getAttribute('data-h')) continue;
      var os = old.querySelectorAll('.table-scroll'), sl = [];
      for (k = 0; k < os.length; k++) sl.push(os[k].scrollLeft || 0);
      camb.push({ old: old, nu: nu, snap: snapshot(old), sl: sl });
    }
    if (!camb.length) return true;                    // todo igual: el DOM no se toca
    // 2) reemplazo en el lugar + diff de flashes de cada tarjeta nueva
    var ids = [];
    for (i = 0; i < camb.length; i++) {
      camb[i].old.replaceWith(camb[i].nu);
      flashDiff(camb[i].nu, camb[i].snap);
      ids.push(camb[i].nu.getAttribute('data-card'));
    }
    // 3) lo que el swap de htmx le daba al contenido nuevo, sólo en estas
    //    tarjetas y antes del primer paint: ⧉ de copiar tabla, hx-* (si
    //    alguna los tuviera), anchos congelados (ratchet por id de tabla, todas
    //    las tablas en una pasada) y el scroll horizontal que tenía.
    var conEv = typeof CustomEvent === 'function', vivas = [];
    for (i = 0; i < camb.length; i++) {
      var c = camb[i].nu;
      vivas.push(c);
      if (conEv) {
        try { document.body.dispatchEvent(new CustomEvent('tables:injected', { detail: { root: c } })); } catch (e) { /* noop */ }
      }
      if (window.htmx && window.htmx.process) window.htmx.process(c);
    }
    if (window.__anchosCol) window.__anchosCol.todas(vivas);
    for (i = 0; i < camb.length; i++) {
      var ns = camb[i].nu.querySelectorAll('.table-scroll'), sl2 = camb[i].sl;
      for (k = 0; k < ns.length && k < sl2.length; k++) { if (sl2[k]) ns[k].scrollLeft = sl2[k]; }
    }
    flashFlush();
    // El skip de swaps idénticos compara contra el último cuerpo ENTERO que
    // vio: después de un cambio parcial ya no describe lo que hay en pantalla.
    if (parcial) scope.__lastHtml = null;
    if (conEv) {
      try { document.body.dispatchEvent(new CustomEvent('cards:aplicadas', { detail: { scope: scope, ids: ids } })); } catch (e) { /* noop */ }
    }
    return true;
  }
  function cardsTick(scope) {
    var url = scope.getAttribute('data-cards'), st = cardsEstado(scope);
    if (!url) { cardsFull(scope); return; }
    if (st.busy || (st.full > 0 && Date.now() - st.full < CARDS_FULL_MAX_MS)) { st.pend = true; return; }
    st.busy = true;
    st.pend = false;
    fetchTexto(url + (url.indexOf('?') >= 0 ? '&' : '?') + 'h=' + encodeURIComponent(cardsHuellas(scope)),
               { credentials: 'same-origin', headers: { 'X-Cards': '1' } }, CARDS_TIMEOUT_MS)
      .then(function (x) {
        st.busy = false;                               // antes del `refresh`: ese pedido no es "con tarjetas en vuelo"
        if (!x.r.ok || x.r.headers.get('X-Full') === '1') { cardsFull(scope); return; }
        if (x.r.status === 204 || !x.txt || !x.txt.trim()) return;     // nada cambió: no se toca el DOM
        if (!cardsAplicar(scope, x.txt, true)) cardsFull(scope);
      })
      .catch(function () { st.busy = false; cardsFull(scope); })
      .then(function () {
        // llegó un tick mientras tanto: se pide ahora (si salió un pedido
        // completo, lo hace su afterRequest)
        if (st.pend && !st.full && !document.hidden) cardsTick(scope);
      });
  }
  // htmx:beforeRequest del contenedor (lo llama el guard de pestaña oculta,
  // más arriba, sólo con la pestaña visible).
  function cardsAntesDePedir(e, ev) {
    var scope = e.detail && e.detail.elt;
    if (!cardsEsScope(scope)) return;
    var tipo = ev && ev.type;
    if (tipo === 'md-update') {
      if (!scope.getAttribute('data-cards')) return;   // sin ruta de tarjetas: sigue el pedido del cuerpo entero
      e.preventDefault();
      cardsTick(scope);
    } else if ((!ev || tipo === 'hx:poll:trigger') && cardsEstado(scope).busy) {
      // El respaldo `every 30s` (htmx lo dispara sin evento) con un pedido de
      // tarjetas en vuelo: no hace falta, vuelve en su próxima vuelta.
      e.preventDefault();
    }
  }
  function cardsAntesDelSwap(evt) {
    var d = evt.detail;
    if (!d || d.shouldSwap === false || d.isError) return;     // idéntico al último / error
    if (!cardsEsScope(d.target) || typeof d.serverResponse !== 'string') return;
    var ok = false;
    try { ok = cardsAplicar(d.target, d.serverResponse, false); } catch (e) { ok = false; }   // ante la duda, swap completo
    if (ok) d.shouldSwap = false;
  }
  document.body.addEventListener('htmx:beforeSend', function (e) {
    var scope = e.detail && e.detail.elt;
    if (cardsEsScope(scope)) cardsEstado(scope).full = Date.now();
  });
  document.body.addEventListener('htmx:afterRequest', function (e) {
    var scope = e.detail && e.detail.elt;
    if (!cardsEsScope(scope)) return;
    var st = cardsEstado(scope);
    st.full = 0;
    if (st.pend && !document.hidden) cardsTick(scope);
  });
  window.__tarjetas = { tick: cardsTick, aplicar: cardsAplicar, huellas: cardsHuellas, estado: cardsEstado };   // tests
})();

// ── Anchos de columna estables en las tablas live (ratchet) ───────────────
// Con table-layout auto cada columna mide lo que mide su celda más ancha:
// cuando el valor más largo de una columna cambia de cantidad de dígitos
// (999,50 → 1.000,50; un size de 7 a 8 cifras; el VWAP que pierde un dígito)
// la columna se ensancha o se achica y TODO lo que está a su derecha se corre
// unos px — con ticks a 1/s la tabla "respira" y se lee como parpadeo del
// recuadro (medido: VWAP 85 → 73 px y las 6 columnas siguientes corridas).
// Acá, tras el primer render, se miden los anchos naturales de la cabecera,
// se fijan como width de cada <th> y la tabla pasa a table-layout: fixed: un
// tick no mueve columnas. Los anchos sólo CRECEN (ratchet): si una celda
// nueva desborda su columna (scrollWidth > clientWidth) se vuelve a medir
// con layout auto y se toma el máximo entre lo medido y lo guardado — un
// corrimiento una sola vez, nunca el ida y vuelta. Las medidas viven por id
// de tabla + textos de la cabecera (sobreviven al swap completo: se reaplican
// en afterSwap, antes del primer paint) y se descartan cuando cambia el
// juego de columnas (otro panel, TIREA↔Margen). Columnas ocultas por CSS
// (OCLH / MAE, las que se ocultan solas con `oc-N`) no se miden ni cuentan:
// table-layout fixed sólo mira las celdas visibles de la primera fila. Con
// width: 100 % el sobrante se reparte igual que antes; si la suma supera el
// ancho, scrollea como siempre.
// Una columna que estaba OCULTA cuando se midió y ahora se ve (Margen al pasar
// de LECAP a TAMAR con el mismo id y la misma cabecera; 5D % o MAE cuando
// llega el dato; OCLH al tildarlo) no tiene ancho guardado: con layout fijo
// se queda con el sobrante, que puede ser CERO — la columna está, con sus
// valores, y no se ve (desk 10/12: "en Curvas no aparece el margen de los
// TAMAR"). Una celda de ancho cero tampoco "desborda" (scrollWidth =
// clientWidth = 0), así que el ratchet no la veía: se detecta aparte
// (`faltaAncho`) y se mide de nuevo, fresco, porque cambió el juego de
// columnas a la vista.
(function () {
  var memo = {};
  // Mercado / Curvas / matriz de forwards + toda tabla de un panel live
  // ([data-flash-scope]: el libro con sus puntas y la tenencia, …).
  var SEL = 'table.mercado-table, table.curve-table, [data-flash-scope] table.cashflows';
  function ths(tbl) {
    var fila = tbl.tHead && tbl.tHead.rows[0];
    if (!fila) return [];
    var cs = Array.prototype.slice.call(fila.cells);
    // Cabecera agrupada (colspan / rowspan): las celdas no mapean 1:1 a las
    // columnas y el layout fixed las repartiría distinto — esa tabla se deja.
    for (var i = 0; i < cs.length; i++) { if (cs[i].colSpan > 1 || cs[i].rowSpan > 1) return []; }
    return cs;
  }
  function visible(el) { return el.offsetParent !== null || el.getClientRects().length > 0; }
  function clave(tbl, cab) {
    var t = [];
    for (var i = 0; i < cab.length; i++) t.push((cab[i].textContent || '').trim());
    return (tbl.id || '') + '|' + t.join('\u001f');
  }
  // table-layout: fixed va por un atributo del PADRE de la tabla (CSS
  // `[data-cols-fijas] > table`), no por style inline en la <table>: htmx 2
  // asienta (settle, 20 ms después del swap) los nodos nuevos CON id
  // re-escribiendo sus atributos tal como vinieron del server — un
  // style="table-layout: fixed" puesto en afterSwap sobre <table id="…">
  // desaparecía y la tabla volvía a auto (medido en Curvas). Los <th> no
  // tienen id y conservan su width; el padre (.table-scroll) tampoco.
  function padre(tbl) { return tbl.parentNode && tbl.parentNode.setAttribute ? tbl.parentNode : null; }
  // Mide con layout auto (sin widths): ancho natural de cada th visible.
  function medir(tbl, cab) {
    var p = padre(tbl);
    if (p) p.removeAttribute('data-cols-fijas');
    for (var i = 0; i < cab.length; i++) cab[i].style.width = '';
    var ws = [];
    // 0 = columna oculta; una a la vista que midiera 0 lleva un mínimo, para
    // que `faltaAncho` no la tome por "sin medir" en cada swap.
    for (var j = 0; j < cab.length; j++) ws.push(visible(cab[j]) ? (cab[j].getBoundingClientRect().width || 0.01) : 0);
    return ws;
  }
  // ¿Hay una columna a la vista sin ancho guardado (estaba oculta al medir)?
  function faltaAncho(cab, ws) {
    for (var i = 0; i < cab.length; i++) { if (!(ws[i] > 0) && visible(cab[i])) return true; }
    return false;
  }
  // Medida nueva para las columnas a la vista; las que ahora están ocultas
  // conservan la guardada (cuando vuelvan no hace falta medir otra vez).
  function fresco(ws, medida) {
    var out = [];
    for (var i = 0; i < Math.max(ws.length, medida.length); i++) out.push(medida[i] > 0 ? medida[i] : (ws[i] || 0));
    return out;
  }
  function aplicar(tbl, cab, ws) {
    for (var i = 0; i < cab.length; i++) { if (ws[i] > 0) cab[i].style.width = ws[i] + 'px'; }
    var p = padre(tbl);
    if (p) p.setAttribute('data-cols-fijas', '');
  }
  function desborda(rows) {
    for (var r = 0; r < rows.length; r++) {
      var cs = rows[r].cells;
      for (var c = 0; c < cs.length; c++) {
        if (cs[c].scrollWidth > cs[c].clientWidth + 1) return true;
      }
    }
    return false;
  }
  function maximo(a, b) {
    var out = [];
    for (var i = 0; i < Math.max(a.length, b.length); i++) out.push(Math.max(a[i] || 0, b[i] || 0));
    return out;
  }
  // Congela la tabla con lo memorizado (o mide si es la primera vez) y, si
  // alguna fila desborda, ensancha (ratchet) una vez.
  function congelar(tbl, rows) {
    var cab = ths(tbl);
    if (!cab.length || !visible(tbl)) return;
    var k = clave(tbl, cab), ws = memo[k];
    if (!ws) {
      ws = medir(tbl, cab);
      if (!ws.some(function (w) { return w > 0; })) return;   // sin layout (pestaña oculta): no tocar
      memo[k] = ws;
    }
    aplicar(tbl, cab, ws);
    if (faltaAncho(cab, ws)) {                    // apareció una columna que estaba oculta al medir
      ws = memo[k] = fresco(ws, medir(tbl, cab));
      aplicar(tbl, cab, ws);
    }
    var filas = rows || (tbl.tBodies[0] ? tbl.tBodies[0].rows : []);
    if (desborda(filas)) {
      memo[k] = maximo(ws, medir(tbl, cab));
      aplicar(tbl, cab, memo[k]);
    }
  }
  // Varias tablas de una pasada, por FASES: primero todo lo que escribe
  // (anchos memorizados + data-cols-fijas), después todo lo que lee (¿alguna
  // celda desborda?). Con `congelar` tabla por tabla cada una forzaba su
  // pasada de layout (escribir sus anchos → leer si desborda → escribir los
  // de la siguiente…): en Inicio, una por cada una de sus 9 tablas en cada
  // swap; así es UNA en total, sea el swap completo o las tarjetas que
  // cambiaron en un tick. Sólo la tabla sin anchos memorizados (primer render
  // de ese juego de columnas) necesita estar visible y medirse; una que
  // desborda se re-mide al final (ratchet), como siempre.
  function congelarVarias(ts) {
    var pend = [], i, p;
    for (i = 0; i < ts.length; i++) {
      var tbl = ts[i], cab = ths(tbl);
      if (!cab.length) continue;
      var k = clave(tbl, cab), ws = memo[k];
      if (!ws) {
        if (!visible(tbl)) continue;
        ws = medir(tbl, cab);
        if (!ws.some(function (w) { return w > 0; })) continue;   // sin layout (pestaña oculta): no tocar
        memo[k] = ws;
      }
      pend.push({ tbl: tbl, cab: cab, k: k, ws: ws, desb: false, falta: false });
      tbl.__clsAlCongelar = tbl.className;         // para `asentadas`: ¿el settle de htmx le cambió las clases?
    }
    for (i = 0; i < pend.length; i++) aplicar(pend[i].tbl, pend[i].cab, pend[i].ws);
    for (i = 0; i < pend.length; i++) {            // fase de LECTURA: las dos preguntas, una pasada de layout
      p = pend[i];
      p.falta = faltaAncho(p.cab, p.ws);
      p.desb = !p.falta && desborda(p.tbl.tBodies[0] ? p.tbl.tBodies[0].rows : []);
    }
    for (i = 0; i < pend.length; i++) {
      p = pend[i];
      if (p.falta) {                               // apareció una columna que estaba oculta al medir
        p.ws = memo[p.k] = fresco(p.ws, medir(p.tbl, p.cab));
        aplicar(p.tbl, p.cab, p.ws);
        if (!desborda(p.tbl.tBodies[0] ? p.tbl.tBodies[0].rows : [])) continue;
      } else if (!p.desb) continue;
      memo[p.k] = maximo(p.ws, medir(p.tbl, p.cab));
      aplicar(p.tbl, p.cab, memo[p.k]);
    }
  }
  // `root`: un elemento o una lista de elementos (las tarjetas que cambiaron).
  function todas(root) {
    var roots = (root && typeof root.length === 'number' && !root.querySelectorAll) ? root : [root];
    var ts = [];
    for (var r = 0; r < roots.length; r++) {
      var el = roots[r];
      if (!el || !el.querySelectorAll) continue;
      var q = el.querySelectorAll(SEL);
      for (var i = 0; i < q.length; i++) ts.push(q[i]);
      if (el.matches && el.matches(SEL)) ts.push(el);
    }
    if (ts.length) congelarVarias(ts);
  }
  // Nodo vivo del swap: detail.target, salvo en un outerHTML sobre sí mismo
  // (el libro), donde ese nodo ya no está en el DOM y el nuevo es evt.target.
  function vivo(evt) {
    var t = evt.detail && evt.detail.target;
    return (t && t.isConnected) ? t : evt.target;
  }
  // htmx 2 asienta (settle, 20 ms después del swap) los atributos de los nodos
  // nuevos CON id: durante afterSwap la <table id> nueva lleva todavía las
  // clases de la VIEJA. Al pasar de una curva con Margen oculta (`oc-16`) a
  // una que la usa, en afterSwap la columna seguía oculta (no se medía, o se
  // aplicaban anchos sin ella) y recién el settle la mostraba: sin ancho. Se
  // vuelve a mirar al asentar, y sólo la tabla cuyas clases cambiaron en el
  // settle (una comparación de strings: en el tick normal no se lee nada).
  function asentadas(root) {
    if (!root || !root.querySelectorAll) return;
    var q = root.querySelectorAll(SEL);
    for (var i = 0; i < q.length; i++) {
      var tbl = q[i];
      if (tbl.__clsAlCongelar === undefined || tbl.__clsAlCongelar === tbl.className) continue;
      tbl.__clsAlCongelar = tbl.className;
      congelar(tbl);
    }
  }
  document.body.addEventListener('htmx:afterSwap', function (evt) { todas(vivo(evt)); });
  document.body.addEventListener('htmx:afterSettle', function (evt) { asentadas(vivo(evt)); });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', function () { todas(document); });
  else todas(document);
  // Cambió el ancho de la ventana: los anchos medidos eran para ese ancho
  // (con layout auto una tabla que entra reparte el sobrante entre columnas);
  // se olvidan y se vuelve a medir, así una ventana más angosta no gana una
  // barra de scroll que antes no tenía.
  var rsz = null;
  if (window.addEventListener) {                 // el harness de Node no tiene window real
    window.addEventListener('resize', function () {
      clearTimeout(rsz);
      rsz = setTimeout(function () {
        for (var k in memo) { if (Object.prototype.hasOwnProperty.call(memo, k)) delete memo[k]; }
        todas(document);
      }, 150);
    });
  }
  window.__anchosCol = { congelar: congelar, chequear: congelar, todas: todas, asentadas: asentadas, _memo: memo };
})();

// ── Scroll horizontal de las tablas a través de un swap completo ──────────
// Un swap innerHTML recrea el .table-scroll y el nuevo arranca en scrollLeft
// 0: en el panel de acciones de Mercado (swap completo en cada tick) quien
// había scrolleado a la derecha para ver Vol / Últ. op volvía al principio
// cada segundo; en Renta Fija pasaba con el swap de respaldo cada 30 s. Se
// guarda el scrollLeft de cada .table-scroll del target antes del swap y se
// repone en afterSwap (síncrono, antes del primer paint → sin salto). Vale
// para cualquier target de htmx; un swap cancelado (HTML idéntico) no entra.
(function () {
  var guardado = {};
  function key(t) { return t.id || '_'; }
  document.body.addEventListener('htmx:beforeSwap', function (evt) {
    if (evt.detail.shouldSwap === false) return;
    var t = evt.detail.target;
    if (!t || !t.querySelectorAll) return;
    var ts = t.querySelectorAll('.table-scroll'), sl = [], alguno = false;
    for (var i = 0; i < ts.length; i++) { sl.push(ts[i].scrollLeft || 0); if (sl[i] > 0) alguno = true; }
    if (alguno) guardado[key(t)] = sl; else delete guardado[key(t)];
  });
  document.body.addEventListener('htmx:afterSwap', function (evt) {
    var t = evt.detail.target;
    var k = t ? key(t) : '_';                       // la key es la del target original
    if (t && !t.isConnected) t = evt.target;        // outerHTML sobre sí mismo: el nuevo
    if (!t || !t.querySelectorAll) return;
    var sl = guardado[k];
    if (!sl) return;
    delete guardado[k];
    var ts = t.querySelectorAll('.table-scroll');
    for (var i = 0; i < ts.length && i < sl.length; i++) { if (sl[i]) ts[i].scrollLeft = sl[i]; }
  });
})();

// ── Orden por columna (client-side, genérico) ─────────────────────────────
// Tablas con [data-sortable]: click en un th[data-sort] ordena por esa
// columna (numérico es-AR si se puede, si no alfabético). El estado se
// guarda por id de tabla y se re-aplica tras cada swap de htmx, así el
// orden elegido sobrevive a los refrescos live. Cero requests.
(function () {
  var state = {}; // tableId -> { idx, dir }

  function cellVal(row, idx) {
    var c = row.cells[idx];
    if (!c) return '';
    if (c.dataset && c.dataset.sort != null && c.dataset.sort !== '') return c.dataset.sort;
    var inp = c.querySelector('input');
    return (inp ? inp.value : c.textContent || '').trim();
  }
  // Valor de orden de una celda es-AR. Además del número: fechas DD/MM/AAAA
  // (antes parseFloat("09/11/2026") = 9: ordenaba por día del mes), AAAA-MM-DD,
  // horas HH:MM[:SS] y los sufijos de ar_hum (k / M / MM / B: "1,2M" valía 1,2
  // y quedaba debajo de "950,0k").
  var SUF = { k: 1e3, M: 1e6, MM: 1e9, B: 1e12 };
  function parseAr(txt) {
    if (!txt) return null;
    var t = String(txt).trim(), f;
    if ((f = /^(\d{1,2})\/(\d{1,2})\/(\d{4}|\d{2})$/.exec(t))) {
      var y = +f[3]; if (y < 100) y += 2000;
      return y * 10000 + (+f[2]) * 100 + (+f[1]);
    }
    if ((f = /^(\d{4})-(\d{2})-(\d{2})$/.exec(t))) return (+f[1]) * 10000 + (+f[2]) * 100 + (+f[3]);
    if ((f = /^(\d{1,2}):(\d{2})(?::(\d{2}))?$/.exec(t))) return (+f[1]) * 3600 + (+f[2]) * 60 + (+(f[3] || 0));
    var s = t.replace(/[▲▼%\s]/g, '').replace(/\u2212/g, '-'), mult = 1;
    var m = /^([+\-]?\d[\d.]*(?:,\d+)?)(MM|B|M|k)$/.exec(s);
    if (m) { s = m[1]; mult = SUF[m[2]]; }
    s = s.replace(/\./g, '').replace(',', '.');
    if (s === '' || s === '—' || s === '-' || s === '·') return null;
    var v = parseFloat(s);
    return isNaN(v) ? null : v * mult;
  }
  function applySort(table) {
    var st = state[table.id];
    if (!st) return;
    var tbody = table.tBodies[0];
    if (!tbody) return;
    // Filas fijadas (tr[data-pin], p. ej. el índice Merval arriba del panel
    // líderes): quedan primeras en el orden que traen, no entran al sort.
    var all = Array.prototype.slice.call(tbody.rows), rows = [], pinned = [];
    for (var p = 0; p < all.length; p++) (all[p].hasAttribute('data-pin') ? pinned : rows).push(all[p]);
    for (var p2 = 0; p2 < pinned.length; p2++) tbody.appendChild(pinned[p2]);
    function cmp(a, b) {
      var va = cellVal(a, st.idx), vb = cellVal(b, st.idx);
      var na = parseAr(va), nb = parseAr(vb);
      var r;
      if (na !== null && nb !== null) r = na - nb;
      else if (na !== null) r = -1;          // números antes que texto/vacíos
      else if (nb !== null) r = 1;
      else r = va.localeCompare(vb, 'es');
      return st.dir * r;
    }
    // Tabla agrupada (encabezados .pos-grp): se ordena DENTRO de cada grupo
    // y los encabezados mantienen su posición — el sort no rompe las ramas.
    var hasGrp = false;
    for (var h = 0; h < rows.length; h++) if (rows[h].classList.contains('pos-grp')) { hasGrp = true; break; }
    if (hasGrp) {
      var segs = [{ g: null, rows: [] }], cur = segs[0];
      for (var s = 0; s < rows.length; s++) {
        if (rows[s].classList.contains('pos-grp')) { cur = { g: rows[s], rows: [] }; segs.push(cur); }
        else cur.rows.push(rows[s]);
      }
      for (var s2 = 0; s2 < segs.length; s2++) {
        segs[s2].rows.sort(cmp);
        if (segs[s2].g) tbody.appendChild(segs[s2].g);
        for (var r2 = 0; r2 < segs[s2].rows.length; r2++) tbody.appendChild(segs[s2].rows[r2]);
      }
    } else {
      rows.sort(cmp);
      for (var i = 0; i < rows.length; i++) tbody.appendChild(rows[i]);
    }
    var ths = table.querySelectorAll('th[data-sort]');
    for (var j = 0; j < ths.length; j++) ths[j].classList.remove('sort-asc', 'sort-desc');
    var th = table.rows[0] && table.rows[0].cells[st.idx];
    if (th) th.classList.add(st.dir > 0 ? 'sort-asc' : 'sort-desc');
  }
  document.body.addEventListener('click', function (evt) {
    var th = evt.target.closest && evt.target.closest('th[data-sort]');
    if (!th) return;
    var table = th.closest('table[data-sortable]');
    if (!table || !table.id) return;
    var idx = th.cellIndex;
    var st = state[table.id];
    state[table.id] = { idx: idx, dir: (st && st.idx === idx) ? -st.dir : 1 };
    applySort(table);
  });
  document.body.addEventListener('htmx:afterSwap', function (evt) {
    var t = evt.detail.target;
    if (!t || !t.querySelectorAll) return;
    var tables = t.querySelectorAll('table[data-sortable]');
    for (var i = 0; i < tables.length; i++) applySort(tables[i]);
  });
})();

// Filtros de tabla client-side (texto + reglas numéricas por columna). Un
// contenedor <div data-table-filters="#id"> con [data-f-text] (filtro por
// ticker), [data-f-col]/[data-f-op]/[data-f-val]/[data-f-add] (regla numérica
// ≥/≤ sobre una columna) y [data-f-chips] (reglas activas). Vive FUERA del
// contenedor que swapea htmx → persiste y se re-aplica tras cada refresh live.
// Cero requests, sin tocar formatos: parsea los valores ya renderizados
// (es-AR + sufijos k/M/MM/B de ar_hum).
(function () {
  function parseNum(txt) {
    if (txt == null) return null;
    var s = String(txt).replace(/[▲▼%]/g, '').trim();
    if (s === '' || s === '—' || s === '-' || s === '·') return null;
    var mult = 1, m = s.match(/(MM|B|M|k)\s*$/);   // sufijos de ar_hum (MM antes que M)
    if (m) { mult = { k: 1e3, M: 1e6, MM: 1e9, B: 1e12 }[m[1]]; s = s.slice(0, m.index); }
    s = s.replace(/\s/g, '').replace(/\./g, '').replace(',', '.');  // es-AR: '.' miles, ',' decimal
    var v = parseFloat(s);
    return isNaN(v) ? null : v * mult;
  }
  function cellVal(row, idx) {
    var c = row.cells[idx]; if (!c) return '';
    var inp = c.querySelector('input');
    return inp ? inp.value : (c.textContent || '');
  }
  var state = {}; // sel -> { text, rules:[{idx,label,op,val,valTxt}] }

  function st(sel) { return state[sel] || (state[sel] = { text: '', rules: [] }); }

  function buildCols(bar, table) {
    var colSel = bar.querySelector('[data-f-col]');
    if (!colSel || colSel.options.length) return;        // ya armado
    var ths = table.querySelectorAll('thead th'), html = '';
    for (var i = 0; i < ths.length; i++) {
      if (!ths[i].hasAttribute('data-sort')) continue;   // sólo columnas de dato
      html += '<option value="' + i + '">' + (ths[i].textContent || '').trim() + '</option>';
    }
    colSel.innerHTML = html;
  }
  function chips(bar, sel) {
    var box = bar.querySelector('[data-f-chips]'); if (!box) return;
    box.innerHTML = '';
    st(sel).rules.forEach(function (r, i) {
      var sp = document.createElement('span'); sp.className = 'mix-chip';
      sp.appendChild(document.createTextNode(r.label + ' ' + (r.op === '>=' ? '≥' : '≤') + ' ' + r.valTxt + ' '));
      var b = document.createElement('button'); b.type = 'button'; b.textContent = '✕';
      b.onclick = function () { st(sel).rules.splice(i, 1); apply(sel); chips(bar, sel); };
      sp.appendChild(b); box.appendChild(sp);
    });
  }
  function apply(sel) {
    var s = st(sel), table = document.querySelector(sel);
    if (!table || !table.tBodies[0]) return;
    var q = (s.text || '').toLowerCase(), rows = table.tBodies[0].rows;
    for (var i = 0; i < rows.length; i++) {
      var r = rows[i];
      if (r.classList.contains('pos-grp')) continue;   // encabezados: abajo
      var ok = !q || (r.textContent || '').toLowerCase().indexOf(q) >= 0;
      for (var k = 0; ok && k < s.rules.length; k++) {
        var rule = s.rules[k], v = parseNum(cellVal(r, rule.idx));
        ok = (v !== null) && (rule.op === '>=' ? v >= rule.val : v <= rule.val);
      }
      r.style.display = ok ? '' : 'none';
    }
    // Encabezado de grupo visible sólo si le queda alguna fila que matchee
    for (var gi = 0; gi < rows.length; gi++) {
      var gr = rows[gi];
      if (!gr.classList.contains('pos-grp')) continue;
      var vis = false;
      for (var m = gi + 1; m < rows.length && !rows[m].classList.contains('pos-grp'); m++)
        if (rows[m].style.display !== 'none') { vis = true; break; }
      gr.style.display = vis ? '' : 'none';
    }
  }
  function initAll() {
    document.querySelectorAll('[data-table-filters]').forEach(function (bar) {
      var sel = bar.getAttribute('data-table-filters'), table = document.querySelector(sel);
      if (table) { st(sel); buildCols(bar, table); chips(bar, sel); }
    });
  }
  document.body.addEventListener('input', function (e) {
    var t = e.target;
    if (t && t.hasAttribute && t.hasAttribute('data-f-text')) {
      var bar = t.closest('[data-table-filters]'), sel = bar.getAttribute('data-table-filters');
      st(sel).text = t.value; apply(sel);
    }
  });
  document.body.addEventListener('click', function (e) {
    var btn = e.target.closest && e.target.closest('[data-f-add]');
    if (!btn) return;
    var bar = btn.closest('[data-table-filters]'), sel = bar.getAttribute('data-table-filters');
    var col = bar.querySelector('[data-f-col]'), op = bar.querySelector('[data-f-op]'), val = bar.querySelector('[data-f-val]');
    var num = parseNum(val.value);
    if (num === null || !col.options.length) return;
    st(sel).rules.push({ idx: +col.value, label: col.options[col.selectedIndex].text, op: op.value, val: num, valTxt: val.value.trim() });
    val.value = ''; apply(sel); chips(bar, sel);
  });
  function reaplicar() {
    document.querySelectorAll('[data-table-filters]').forEach(function (bar) {
      var sel = bar.getAttribute('data-table-filters');
      if (state[sel] && (state[sel].text || state[sel].rules.length)) apply(sel);
    });
  }
  document.body.addEventListener('htmx:afterSwap', reaplicar);
  // delta por filas de Mercado (no pasa por htmx): mismas reglas sobre las filas nuevas
  document.body.addEventListener('tables:delta', reaplicar);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initAll);
  else initAll();
})();

// ── Posiciones: Last editable + retorno ponderado del día ────────────────
// Todo client-side: ret_i = Last_ajustado / PxVal − 1 (escala automática por
// potencias de 10 — el Excel valúa por VN 1 y BYMA cotiza por VN 100), y el
// retorno del fondo = Σ (valor_i/Σvalor) · ret_i. Las ediciones del usuario
// se guardan por especie y se re-aplican tras cada refresh live.
(function () {
  var overrides = {}; // especie -> string editado por el usuario

  function parseAr(txt) {
    if (!txt) return null;
    var s = String(txt).replace(/\s/g, '').replace(/\./g, '').replace(',', '.');
    if (s === '' || s === '—') return null;
    var v = parseFloat(s);
    return isNaN(v) ? null : v;
  }
  function fmtPct(x) {
    var s = (x * 100).toFixed(2).replace('.', ',');
    return (x > 0 ? '+' : '') + s + '%';
  }
  function recalc() {
    var tbl = document.getElementById('pos-tbl');
    if (!tbl || !tbl.tBodies[0]) return;
    var rows = tbl.tBodies[0].rows;
    var totV = 0, acc = 0, any = false;
    // Subtotal de retorno por grupo (encabezados .pos-grp): mismo ponderado
    // por valor, pero dentro de la rama — se pinta en la celda .pos-grp-ret.
    var curGrp = null, gTot = 0, gAcc = 0;
    function flushGrp() {
      if (!curGrp) return;
      var gc = curGrp.querySelector('.pos-grp-ret');
      if (!gc) return;
      gc.classList.remove('var-up', 'var-down');
      if (gTot > 0) {
        var gr = gAcc / gTot;
        gc.textContent = fmtPct(gr);
        gc.classList.add(gr >= 0 ? 'var-up' : 'var-down');
      } else gc.textContent = '—';
    }
    for (var i = 0; i < rows.length; i++) {
      var tr = rows[i];
      if (tr.classList.contains('pos-grp')) { flushGrp(); curGrp = tr; gTot = 0; gAcc = 0; continue; }
      var pxv = parseFloat(tr.dataset.pxval);
      var valor = parseFloat(tr.dataset.valor);
      var inp = tr.querySelector('.pos-last');
      var last = inp ? parseAr(inp.value) : null;
      var ret = null;
      if (pxv > 0 && last !== null && last > 0) {
        var f = 1, k = 0;
        while (last * f / pxv > 5 && k < 8) { f /= 10; k++; }
        while (last * f / pxv < 0.2 && k < 16) { f *= 10; k++; }
        var ratio = last * f / pxv;
        if (ratio > 0.2 && ratio < 5) ret = ratio - 1;
      }
      if (ret !== null && valor > 0) { totV += valor; acc += valor * ret; any = true; gTot += valor; gAcc += valor * ret; }
      var cell = tr.querySelector('.pos-ret');
      if (cell) {
        cell.textContent = ret === null ? '—' : fmtPct(ret);
        cell.classList.remove('var-up', 'var-down');
        if (ret !== null) cell.classList.add(ret >= 0 ? 'var-up' : 'var-down');
      }
    }
    flushGrp();
    var chip = document.getElementById('pos-day-ret');
    if (chip) {
      if (any && totV > 0) {
        var r = acc / totV;
        chip.textContent = 'Ret. día ' + fmtPct(r);
        chip.classList.remove('var-up', 'var-down');
        chip.classList.add(r >= 0 ? 'var-up' : 'var-down');
      } else {
        chip.textContent = 'Ret. día —';
        chip.classList.remove('var-up', 'var-down');
      }
    }
  }
  function reapply() {
    var tbl = document.getElementById('pos-tbl');
    if (!tbl || !tbl.tBodies[0]) return;
    var rows = tbl.tBodies[0].rows;
    for (var i = 0; i < rows.length; i++) {
      var esp = rows[i].dataset.esp;
      var inp = rows[i].querySelector('.pos-last');
      if (esp && inp && overrides[esp] !== undefined) inp.value = overrides[esp];
    }
    recalc();
  }
  document.body.addEventListener('input', function (evt) {
    var inp = evt.target;
    if (!inp.classList || !inp.classList.contains('pos-last')) return;
    var tr = inp.closest('tr');
    if (tr && tr.dataset.esp) overrides[tr.dataset.esp] = inp.value;
    recalc();
  });
  document.body.addEventListener('htmx:afterSwap', function (evt) {
    var t = evt.detail.target;
    if (t && (t.id === 'pos-fondo' || (t.querySelector && t.querySelector('#pos-tbl')))) reapply();
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', reapply);
  else reapply();
})();

// ── Posiciones: TIR y Duration del FONDO ponderadas por valor ──────────────
// Igual que Ret. día: 100% en el navegador, cero requests. TIR_f = Σ w·TIR/Σ w
// y Dur_f = Σ w·Dur/Σ w con w = valor de mercado de la fila. TODAS las tasas
// de la tabla son inputs (.pos-tir en %, .pos-dur en años) precargados con el
// valor calculado del MODO activo:
//   base  → data-tirea / data-dur (la TIR real/actual de cada ficha)
//   proy. → data-tirea-proy / data-dur-proy (CER vía ficha hermana j, DLK
//           compuesto con la deva implícita de ROFEX — para leer un fondo
//           en PESOS; donde no aplica, igual a la base)
// Editar un input alimenta SOLO el ponderado (jamás toca precios ni pega al
// server); los overrides se guardan por (modo, especie) y sobreviven a los
// refresh. El toggle #pos-proy se persiste por fondo en localStorage. El chip
// muestra entre paréntesis la COBERTURA: % del valor del fondo con dato.
(function () {
  var manual = { base: {}, proy: {} }; // modo -> especie -> {tir: str, dur: str}

  function parseAr(txt) {
    if (!txt) return null;
    var s = String(txt).replace(/\s/g, '').replace(/\./g, '').replace(',', '.');
    if (s === '' || s === '—') return null;
    var v = parseFloat(s);
    return isNaN(v) ? null : v;
  }
  function fmt(x, dec) { return x.toFixed(dec).replace('.', ','); }
  function chipEl() { return document.getElementById('pos-fondo-tirdur'); }
  function modo() {
    var c = document.getElementById('pos-proy');
    return c && c.checked ? 'proy' : 'base';
  }
  function lsKey() {
    var ch = chipEl();
    return 'pos-proy:' + ((ch && ch.getAttribute('data-fondo')) || '');
  }
  function defRaw(tr, m, esTir) {
    // default crudo del modo: proy cae a base si el atributo proy vino vacío
    var v = esTir
      ? parseFloat(m === 'proy' ? (tr.dataset.tireaProy || tr.dataset.tirea) : tr.dataset.tirea)
      : parseFloat(m === 'proy' ? (tr.dataset.durProy || tr.dataset.dur) : tr.dataset.dur);
    return isFinite(v) ? v : null;
  }

  function fill() {
    // Precarga cada input con el override del modo o el default calculado.
    var tbl = document.getElementById('pos-tbl');
    if (!tbl || !tbl.tBodies[0]) return;
    var m = modo(), rows = tbl.tBodies[0].rows;
    for (var i = 0; i < rows.length; i++) {
      var tr = rows[i];
      if (tr.classList.contains('pos-grp')) continue;
      var ov = manual[m][tr.dataset.esp] || {};
      var it = tr.querySelector('.pos-tir'), id = tr.querySelector('.pos-dur');
      if (it) {
        var dt = defRaw(tr, m, true);
        it.value = ov.tir !== undefined ? ov.tir : (dt === null ? '' : fmt(dt * 100, 2));
        it.classList.toggle('edited', ov.tir !== undefined);
      }
      if (id) {
        var dd = defRaw(tr, m, false);
        id.value = ov.dur !== undefined ? ov.dur : (dd === null ? '' : fmt(dd, 2));
        id.classList.toggle('edited', ov.dur !== undefined);
      }
    }
  }

  function recalc() {
    // Fuente ÚNICA del ponderado: lo que dicen los inputs (default o tipeado).
    var tbl = document.getElementById('pos-tbl');
    var chip = chipEl();
    if (!tbl || !tbl.tBodies[0] || !chip) return;
    var rows = tbl.tBodies[0].rows;
    var tot = 0, wT = 0, sT = 0, wD = 0, sD = 0;
    for (var i = 0; i < rows.length; i++) {
      var tr = rows[i];
      if (tr.classList.contains('pos-grp')) continue;
      var v = parseFloat(tr.dataset.valor);
      if (!isFinite(v) || v <= 0) continue;   // sin valor no hay peso (mismo criterio que Ret. día)
      tot += v;
      var it = tr.querySelector('.pos-tir');
      var mt = it ? parseAr(it.value) : null;           // en %
      if (mt !== null) { wT += v; sT += v * (mt / 100); }
      var id = tr.querySelector('.pos-dur');
      var md = id ? parseAr(id.value) : null;           // en años
      if (md !== null) { wD += v; sD += v * md; }
    }
    var pref = modo() === 'proy' ? 'TIR proy. ' : 'TIR ';
    var cobT = tot > 0 ? ' (' + (wT / tot * 100).toFixed(0) + '%)' : '';
    var cobD = tot > 0 ? ' (' + (wD / tot * 100).toFixed(0) + '%)' : '';
    chip.textContent =
      (wT > 0 ? pref + fmt(sT / wT * 100, 2) + '%' + cobT : pref + '—') + ' · ' +
      (wD > 0 ? 'Dur ' + fmt(sD / wD, 2) + cobD : 'Dur —');
  }

  function reapply() {
    var c = document.getElementById('pos-proy');
    if (c) { try { c.checked = localStorage.getItem(lsKey()) === '1'; } catch (e) {} }
    fill();
    recalc();
  }

  document.body.addEventListener('input', function (evt) {
    var el = evt.target;
    if (!el.classList) return;
    var esT = el.classList.contains('pos-tir'), esD = el.classList.contains('pos-dur');
    if (!esT && !esD) return;
    var tr = el.closest('tr');
    if (tr && tr.dataset.esp) {
      var m = manual[modo()][tr.dataset.esp] = manual[modo()][tr.dataset.esp] || {};
      if (esT) m.tir = el.value; else m.dur = el.value;
      el.classList.add('edited');
    }
    recalc();
  });
  document.body.addEventListener('change', function (evt) {
    if (evt.target && evt.target.id === 'pos-proy') {
      try { localStorage.setItem(lsKey(), evt.target.checked ? '1' : '0'); } catch (e) {}
      fill();
      recalc();
    }
  });
  document.body.addEventListener('click', function (evt) {
    var b = evt.target.closest && evt.target.closest('#pos-tirdur-reset');
    if (!b) return;
    manual[modo()] = {};
    fill();
    recalc();
  });
  document.body.addEventListener('htmx:afterSwap', function (evt) {
    var t = evt.detail.target;
    if (t && (t.id === 'pos-fondo' || (t.querySelector && t.querySelector('#pos-tbl')))) reapply();
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', reapply);
  else reapply();
})();

// ── Pata dólar cruzada: TIR reconvertida (default) o al precio que entra ────
// El selector `[data-leg-dir]` (Curvas / Mercado) no viaja solo: cambia el
// VALOR de las opciones USD / USB del select de pata ("USB" ↔ "USB.dir") y
// dispara su change. El modo va adentro de `leg`, así todo lo que ya manda la
// pata (tabla, delta por filas, libro, what-if, gráfico) queda en el mismo modo.
document.addEventListener('change', function (e) {
  var sw = e.target;
  if (!sw || !sw.matches || !sw.matches('select[data-leg-dir]')) return;
  var sel = document.querySelector('select[name=leg]');
  if (!sel) return;
  var on = !!sw.value;
  for (var i = 0; i < sel.options.length; i++) {
    var b = sel.options[i].getAttribute('data-leg');
    if (b) sel.options[i].value = on ? b + '.dir' : b;
  }
  var cur = sel.options[sel.selectedIndex];
  if (cur && cur.getAttribute('data-leg')) sel.dispatchEvent(new Event('change', { bubbles: true }));
});

// ── Posiciones: ramas por Categoría plegables (estilo Excel de carteras) ───
// Click en el encabezado de grupo pliega/despliega sus filas. El estado se
// guarda por nombre de grupo y se re-aplica tras cada swap de htmx (igual que
// el sort). Independiente de los filtros: plegar usa la clase .grp-hide, los
// filtros usan style.display — no se pisan.
(function () {
  var collapsed = {}; // data-grp -> true
  function applyCollapse() {
    var tbl = document.getElementById('pos-tbl');
    if (!tbl || !tbl.tBodies[0]) return;
    var rows = tbl.tBodies[0].rows, cur = null;
    for (var i = 0; i < rows.length; i++) {
      var r = rows[i];
      if (r.classList.contains('pos-grp')) {
        cur = r.getAttribute('data-grp');
        var caret = r.querySelector('.grp-caret');
        if (caret) caret.textContent = collapsed[cur] ? '▸' : '▾';
      } else if (cur !== null) {
        r.classList.toggle('grp-hide', !!collapsed[cur]);
      }
    }
  }
  document.body.addEventListener('click', function (e) {
    if (e.target.closest && e.target.closest('input, a, button')) return;
    var tr = e.target.closest && e.target.closest('tr.pos-grp');
    if (!tr) return;
    var g = tr.getAttribute('data-grp');
    collapsed[g] = !collapsed[g];
    applyCollapse();
  });
  document.body.addEventListener('htmx:afterSwap', function (evt) {
    var t = evt.detail.target;
    if (t && (t.id === 'pos-fondo' || (t.querySelector && t.querySelector('#pos-tbl')))) applyCollapse();
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', applyCollapse);
  else applyCollapse();
})();

// Composición por categoría: tocar una fila abre la dona de esa dimensión con
// la porción resaltada (segundo toque la cierra); tocar una porción de
// "Categoría" lleva al grupo en la tabla de tenencias (lo despliega si estaba
// plegado y lo destella). Todo client-side: la dona viene en el HTML.
(function () {
  function select(dim, i, toggle) {
    var rows = dim.querySelectorAll('tr.comp-row'), svg = dim.querySelector('.comp-svg');
    var row = dim.querySelector('tr.comp-row[data-i="' + i + '"]');
    var was = dim.classList.contains('open') && row && row.classList.contains('sel');
    Array.prototype.forEach.call(rows, function (r) { r.classList.remove('sel'); });
    Array.prototype.forEach.call(dim.querySelectorAll('.comp-slice, .comp-lg'), function (n) { n.classList.remove('sel'); });
    if (toggle && was) { dim.classList.remove('open'); if (svg) svg.classList.remove('has-sel'); return; }
    dim.classList.add('open');
    if (row) row.classList.add('sel');
    if (svg) svg.classList.add('has-sel');
    Array.prototype.forEach.call(dim.querySelectorAll('.comp-slice[data-i="' + i + '"], .comp-lg[data-i="' + i + '"]'), function (n) { n.classList.add('sel'); });
  }
  function irAlGrupo(cat) {
    var tbl = document.getElementById('pos-tbl');
    if (!tbl) return;
    var grp = null;
    Array.prototype.forEach.call(tbl.querySelectorAll('tr.pos-grp'), function (tr) { if (!grp && tr.getAttribute('data-grp') === cat) grp = tr; });
    if (!grp) return;
    var caret = grp.querySelector('.grp-caret');
    if (caret && caret.textContent === '▸') grp.click();     // plegado: desplegar (misma lógica del collapse)
    grp.scrollIntoView({ behavior: 'smooth', block: 'center' });
    grp.classList.remove('pos-grp-flash'); void grp.offsetWidth; grp.classList.add('pos-grp-flash');
  }
  document.body.addEventListener('click', function (e) {
    var row = e.target.closest && e.target.closest('tr.comp-row');
    if (row) { var dim = row.closest('.comp-dim'); if (dim) select(dim, row.getAttribute('data-i'), true); return; }
    var sl = e.target.closest && e.target.closest('.comp-slice, .comp-lg');
    if (sl) {
      var d2 = sl.closest('.comp-dim');
      if (!d2) return;
      select(d2, sl.getAttribute('data-i'), false);
      var cat = sl.getAttribute('data-cat') || (d2.querySelector('tr.comp-row[data-i="' + sl.getAttribute('data-i') + '"]') || {}).getAttribute && d2.querySelector('tr.comp-row[data-i="' + sl.getAttribute('data-i') + '"]').getAttribute('data-cat');
      // Fondo de acciones: la tabla agrupa la renta variable por sector y el
      // data-grp de esos grupos lleva el prefijo (posiciones_fondo.html).
      var dimN = d2.getAttribute('data-dim');
      if (dimN === 'Categoría' && cat) irAlGrupo(cat);
      else if (dimN === 'Sector' && cat) irAlGrupo('Sector · ' + cat);
    }
  });
})();

// Frescura de la tabla de tenencias: "precios 13:52 · hace 4 min" (la tabla
// no se refresca sola); a los 15 min se marca stale (ámbar).
(function () {
  function tick() {
    Array.prototype.forEach.call(document.querySelectorAll('.pos-fresh[data-ts]'), function (el) {
      var ts = parseFloat(el.getAttribute('data-ts')) || 0, ago = el.querySelector('.pos-fresh-ago');
      if (!ts || !ago) return;
      var min = Math.max(0, Math.round((Date.now() / 1000 - ts) / 60));
      ago.textContent = min < 1 ? ' · recién' : (min < 60 ? ' · hace ' + min + ' min' : ' · hace ' + Math.floor(min / 60) + ' h ' + (min % 60) + ' min');
      el.classList.toggle('stale', min >= 15);
    });
  }
  setInterval(tick, 30000);
  document.body.addEventListener('htmx:afterSwap', tick);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', tick); else tick();
})();

// ── Ctrl+K: búsqueda global (bonos → YAS · pestañas · acciones · recientes) ─
// Overlay client-side puro: el universo se baja UNA vez (/market/codes, cache
// en memoria) y las pestañas se leen del nav ya renderizado (respeta el rol).
// Cero costo por request: filtrar es un loop en JS sobre ~550 códigos.
// Glow-up D (06/11): además ACCIONES (salud, novedades, reconectar, tema,
// riel, atajos), "+CODE" = agregar el bono a mi pizarra sin ir a Inicio, y
// RECIENTES (lo último elegido, en localStorage `ck_recent`, sincronizado al
// server con las prefs) arriba de todo cuando el campo está vacío. Iconos
// del sprite SVG de la página (#i-…), no emojis.
(function () {
  var codes = null, codesBusy = false, box = null, inp = null, list = null, sel = 0, items = [];
  var RECENT_KEY = "ck_recent", RECENT_MAX = 8;

  function ico(name) { return '<svg class="ico ck-ico" aria-hidden="true"><use href="#i-' + name + '"/></svg>'; }
  function ensureBox() {
    if (box) return;
    box = document.createElement("div");
    box.id = "ck-overlay";
    box.innerHTML = '<div id="ck-panel"><input id="ck-input" type="text" ' +
      'placeholder="Bono, pestaña o acción · +BONO = a mi pizarra" autocomplete="off">' +
      '<ul id="ck-list"></ul><div id="ck-hint" class="muted">↑↓ moverse · Enter abrir · Esc cerrar · ? atajos</div></div>';
    document.body.appendChild(box);
    inp = box.querySelector("#ck-input");
    list = box.querySelector("#ck-list");
    box.addEventListener("click", function (e) { if (e.target === box) close(); });
    inp.addEventListener("input", render);
    inp.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown") { mover(1); e.preventDefault(); }
      else if (e.key === "ArrowUp") { mover(-1); e.preventDefault(); }
      else if (e.key === "Enter") { go(); e.preventDefault(); }
      else if (e.key === "Escape") { close(); }
      else if (e.key === "?" && !inp.value) { close(); if (window.yvShortcuts) window.yvShortcuts(); e.preventDefault(); }
    });
  }
  // Mueve la selección saltando los encabezados de sección (no son elegibles).
  function mover(d) {
    var i = sel;
    do { i += d; } while (items[i] && items[i].kind === "hdr");
    if (i >= 0 && i < items.length) { sel = i; paint(); }
  }
  // Las pestañas salen del nav ya renderizado (respeta el rol). La barra las
  // agrupa en desplegables (Mercado / Análisis / …) pero acá se listan en el
  // orden de siempre, el de auth.TABS: cada link lleva su posición en data-ord.
  function tabs() {
    var out = [];
    document.querySelectorAll(".topbar nav a[href]").forEach(function (a, i) {
      var label = (a.textContent || "").trim();
      var ord = parseInt(a.getAttribute("data-ord"), 10);
      if (label) out.push({ kind: "tab", label: label, href: a.getAttribute("href"), ico: "table", ord: isNaN(ord) ? 1000 + i : ord });
    });
    out.sort(function (x, y) { return x.ord - y.ord; });
    return out;
  }
  // El menú de usuario (Alpine, base.html themeSwitcher) sigue al atributo
  // data-theme con un MutationObserver: alcanza con escribirlo acá.
  function setTheme(name) {
    document.documentElement.setAttribute("data-theme", name);
    try { localStorage.setItem("yas_theme", name); } catch (e) {}
  }
  function actions() {
    var out = [
      { kind: "act", label: "Salud de la app", sub: "feed, cierre, archivos, carteras", href: "/salud", ico: "info" },
      { kind: "act", label: "Qué hay de nuevo", sub: "últimos cambios", href: "/novedades", ico: "news" },
      { kind: "act", label: "Reconectar el feed", sub: "elegir broker / reconectar", href: "/conexion", ico: "plug" },
      { kind: "act", label: "Tema oscuro", sub: "Bloomberg", run: function () { setTheme("dark"); }, ico: "settings" },
      { kind: "act", label: "Tema claro", sub: "light", run: function () { setTheme("light"); }, ico: "settings" },
      { kind: "act", label: "Tema Delta", sub: "delta", run: function () { setTheme("delta"); }, ico: "settings" },
      { kind: "act", label: "Mostrar / ocultar el panel del dólar", sub: "riel de la izquierda", ico: "dollar",
        run: function () { try { window.dispatchEvent(new CustomEvent("yv-rail")); } catch (e) {} } },
      { kind: "act", label: "Atajos de teclado", sub: "tecla ?", run: function () { if (window.yvShortcuts) window.yvShortcuts(); }, ico: "keyboard" }
    ];
    if (document.querySelector('.topbar nav a[href="/posiciones"]')) {
      out.push({ kind: "act", label: "Releer carteras", sub: "Posiciones / Matriz", href: "/posiciones?refresh=1", ico: "refresh" });
    }
    return out;
  }
  function recents() {
    try { var r = JSON.parse(localStorage.getItem(RECENT_KEY) || "[]"); return Array.isArray(r) ? r.filter(function (x) { return x && x.href && x.label; }) : []; }
    catch (e) { return []; }
  }
  function remember(it) {
    if (!it || !it.href) return;
    var r = recents().filter(function (x) { return x.href !== it.href; });
    r.unshift({ kind: it.kind, label: it.label, sub: it.sub || "", href: it.href, ico: it.ico || "" });
    try { localStorage.setItem(RECENT_KEY, JSON.stringify(r.slice(0, RECENT_MAX))); } catch (e) {}
  }
  function open() {
    ensureBox();
    box.style.display = "flex";
    inp.value = ""; sel = 0;
    // Un fallo (503, corte) deja `codes` en null: la próxima apertura lo
    // vuelve a pedir. Antes quedaba `[]` ("ya bajado") y el buscador no
    // encontraba bonos hasta recargar la página.
    if (!codes && !codesBusy) {
      codesBusy = true;
      fetch("/market/codes").then(function (r) { if (!r.ok) throw new Error("http " + r.status); return r.json(); })
        .then(function (d) { codes = (d && d.items) || []; codesBusy = false; render(); })
        .catch(function () { codes = null; codesBusy = false; });
    }
    render();
    inp.focus();
  }
  function close() { if (box) box.style.display = "none"; }
  function bondItem(b, add) {
    if (add) return { kind: "piz", label: "Agregar " + b.c + " a mi pizarra", sub: "vto " + b.v, code: b.c, ico: "pie" };
    return { kind: "bond", label: b.c, sub: b.v, href: "/yas?code=" + encodeURIComponent(b.c), ico: "chart-line" };
  }
  function render() {
    var raw = (inp.value || "").trim(), add = raw.charAt(0) === "+";
    var q = (add ? raw.slice(1) : raw).trim().toUpperCase();
    items = [];
    if (q) {
      if (!add) {
        tabs().forEach(function (t) { if (t.label.toUpperCase().indexOf(q) >= 0) items.push(t); });
        actions().forEach(function (a) { if ((a.label + " " + (a.sub || "")).toUpperCase().indexOf(q) >= 0) items.push(a); });
      }
      (codes || []).forEach(function (b) {
        if (items.length >= 12) return;
        if (b.c.toUpperCase().indexOf(q) === 0) items.push(bondItem(b, add));
      });
      if (items.length < 12) (codes || []).forEach(function (b) {
        if (items.length >= 12) return;
        if (b.c.toUpperCase().indexOf(q) > 0) items.push(bondItem(b, add));
      });
    } else {
      var r = recents();
      if (r.length) { items.push({ kind: "hdr", label: "Recientes" }); items = items.concat(r); }
      items.push({ kind: "hdr", label: "Pestañas" });
      items = items.concat(tabs().slice(0, 10));
      items.push({ kind: "hdr", label: "Acciones" });
      items = items.concat(actions());
    }
    sel = 0;
    while (items[sel] && items[sel].kind === "hdr") sel++;
    paint();
  }
  function paint() {
    list.innerHTML = "";
    items.forEach(function (it, i) {
      var li = document.createElement("li");
      if (it.kind === "hdr") { li.className = "ck-hdr"; li.textContent = it.label; list.appendChild(li); return; }
      li.className = i === sel ? "ck-sel" : "";
      li.innerHTML = ico(it.ico || (it.kind === "bond" ? "chart-line" : "table")) + "<b></b>" +
        (it.sub ? ' <span class="muted"></span>' : "");
      li.querySelector("b").textContent = it.label;
      if (it.sub) li.querySelector("span").textContent = (it.kind === "bond" ? "vto " : "") + it.sub;
      li.addEventListener("click", function () { sel = i; go(); });
      list.appendChild(li);
    });
    var cur = list.children[sel];
    if (cur && cur.scrollIntoView) cur.scrollIntoView({ block: "nearest" });
  }
  function go() {
    var it = items[sel];
    if (!it || it.kind === "hdr") return;
    if (it.kind === "piz") {
      // El server responde 200 con la pizarra re-renderizada aunque falle
      // (duplicado, tope, código inválido): el error viaja en X-Pizarra-Error
      // y el texto en el alert del partial → toast, sin navegar.
      var fd = new FormData(); fd.append("code", it.code); fd.append("tipo", "cotizacion"); fd.append("plazo", "24hs");
      fetch("/inicio/pizarra/agregar", { method: "POST", body: fd, credentials: "same-origin" })
        .then(function (r) {
          if (!r.ok || r.headers.get("X-Pizarra-Error")) {
            return r.text().then(function (html) {
              var m = /<div class="alert[^"]*">([\s\S]*?)<\/div>/.exec(html || "");
              var msg = m ? m[1].replace(/<[^>]+>/g, "").replace(/\s+/g, " ").trim() : "";
              if (window.yvToast) window.yvToast("No se agregó " + it.code + (msg ? ": " + msg : " a la pizarra"));
            });
          }
          window.location.href = "/inicio";
        })
        .catch(function () { if (window.yvToast) window.yvToast("No se pudo agregar " + it.code + " (sin respuesta del server)"); });
      close();
      return;
    }
    remember(it);
    if (it.run) { close(); it.run(); return; }
    if (it.href) window.location.href = it.href;
  }
  document.addEventListener("keydown", function (e) {
    if ((e.ctrlKey || e.metaKey) && (e.key === "k" || e.key === "K")) {
      e.preventDefault();
      (box && box.style.display === "flex") ? close() : open();
    }
  });
  // Entrada visible (botón 🔍 de la topbar) — además es la ÚNICA entrada en
  // el celu, donde no hay Ctrl+K.
  window.ckOpen = open;
  window.ckIsOpen = function () { return !!(box && box.style.display === "flex"); };
})();

// ── Atajos de teclado con leyenda (glow-up D) ────────────────────────────────
// `?` abre la leyenda; `g` + letra navega (g i Inicio · g m Mercado · g c
// Curvas · g y YAS · g f Futuros · g d Dólares · g h Históricos · g g
// Gráficos · g p Posiciones · g t Matriz · g s Salud · g n Novedades · g o
// Conexión); sólo a pestañas que el nav muestra (respeta el rol). Nunca con el
// foco en un input / textarea / select ni con el overlay de Ctrl+K abierto.
(function () {
  var CHORD = { i: "/inicio", m: "/mercado", c: "/curves", y: "/yas", f: "/futuros", d: "/dolares",
                h: "/historicos", g: "/graficos", p: "/posiciones", t: "/matriz",
                s: "/salud", n: "/novedades", o: "/conexion" };
  var SIEMPRE = { "/salud": 1, "/novedades": 1, "/conexion": 1, "/inicio": 1 };
  var pendiente = 0, leg = null;
  function enCampo(e) {
    var t = e.target;
    if (!t || !t.tagName) return false;
    var tag = t.tagName.toUpperCase();
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || !!t.isContentEditable;
  }
  function permitida(path) {
    if (SIEMPRE[path]) return true;
    return !!document.querySelector('.topbar nav a[href="' + path + '"]');
  }
  function filas() {
    var out = [["Ctrl / Cmd + K", "Buscar: bono, pestaña, acción · +BONO = a mi pizarra"], ["?", "Esta leyenda"], ["Esc", "Cerrar"]];
    var nombres = { i: "Inicio", m: "Mercado", c: "Curvas", y: "YAS", f: "Futuros", d: "Dólares", h: "Históricos",
                    g: "Gráficos", p: "Posiciones", t: "Matriz", s: "Salud", n: "Qué hay de nuevo", o: "Conexión" };
    Object.keys(CHORD).forEach(function (k) { if (permitida(CHORD[k])) out.push(["g " + k, "Ir a " + nombres[k]]); });
    return out;
  }
  function mostrar() {
    if (!leg) {
      leg = document.createElement("div");
      leg.id = "kb-overlay";
      leg.addEventListener("click", function (e) { if (e.target === leg) ocultar(); });
      document.body.appendChild(leg);
    }
    var h = '<div id="kb-panel"><div class="kb-title">Atajos de teclado</div><table class="kb-table"><tbody>';
    filas().forEach(function (f) { h += "<tr><td><kbd>" + f[0] + "</kbd></td><td>" + f[1] + "</td></tr>"; });
    h += '</tbody></table><div class="muted u-note">Las letras de "g" se tipean una después de la otra (no juntas).</div></div>';
    leg.innerHTML = h;
    leg.style.display = "flex";
  }
  function ocultar() { if (leg) leg.style.display = "none"; }
  window.yvShortcuts = mostrar;
  document.addEventListener("keydown", function (e) {
    if (e.ctrlKey || e.metaKey || e.altKey || e.repeat) return;      // auto-repeat de `g` sostenida: no es un acorde
    if (e.key === "Escape") { ocultar(); return; }
    if (enCampo(e) || (window.ckIsOpen && window.ckIsOpen())) return;
    if (e.key === "?") { e.preventDefault(); (leg && leg.style.display === "flex") ? ocultar() : mostrar(); return; }
    var now = Date.now();
    if (pendiente && now - pendiente < 900) {
      pendiente = 0;
      var path = CHORD[(e.key || "").toLowerCase()];
      if (path && permitida(path)) { e.preventDefault(); window.location.href = path; }
      return;
    }
    if (e.key === "g" || e.key === "G") pendiente = now;
  });
})();

// ── Prefs por usuario en el server (glow-up D) ───────────────────────────────
// Las preferencias chicas que viven en localStorage (tema, riel, métrica del
// libro, fondo de Posiciones, recientes de Ctrl+K, …) se sincronizan con
// /prefs: al cargar, las del server completan las que ESTE navegador no tiene
// (PC nueva = misma app que en la otra); después, cada 30 s y al ocultar la
// pestaña, se mandan sólo las que cambiaron. Un GET + POSTs chicos y raros.
(function () {
  if (typeof fetch !== "function" || !document.body) return;
  var KEYS = ["yas_theme", "fx_rail", "book-y", "pos_fondo", "graf_tabla_open", "graf_emis", "graf_emis_open",
              "graf_emis_ref", "hc_labels", "curvas_combos", "ck_recent", "qp_excl",
              "tbl_densidad"];
  var visto = {}, listo = false;
  function get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function set(k, v) { try { localStorage.setItem(k, v); } catch (e) {} }
  // `sabido` = el GET respondió: una clave que este navegador YA tenía y el
  // server no (guardada antes de que existiera /prefs) queda marcada para
  // subirse una vez — antes nunca viajaba hasta que cambiaba, y una PC nueva
  // no la recibía. Con el GET caído no se marca nada (no se pisa el server a
  // ciegas) ni un valor que el server no guarda (> 4000: reintentaría siempre).
  function aplicar(prefs, sabido) {
    KEYS.forEach(function (k) {
      var local = get(k), remoto = prefs[k];
      if (local === null && typeof remoto === "string") {
        set(k, remoto);
        if (k === "yas_theme") document.documentElement.setAttribute("data-theme", remoto);
      }
      var falta = sabido && local !== null && typeof remoto !== "string" && local.length <= 4000;
      visto[k] = falta ? null : get(k);
    });
    listo = true;
  }
  function diff() {
    var out = null;
    KEYS.forEach(function (k) {
      var v = get(k);
      if (v !== visto[k]) { out = out || {}; out[k] = v; }
    });
    return out;
  }
  // `visto` se actualiza recién cuando el server aceptó: un POST fallido (red,
  // 503 del archivo) se reintenta en la próxima vuelta con el mismo diff.
  function push(beacon) {
    if (!listo) return;
    var d = diff();
    if (!d) return;
    var body = JSON.stringify(d);
    function ok() { Object.keys(d).forEach(function (k) { visto[k] = d[k]; }); }
    if (beacon && navigator.sendBeacon) {
      try { if (navigator.sendBeacon("/prefs", new Blob([body], { type: "application/json" }))) { ok(); return; } } catch (e) {}
    }
    fetch("/prefs", { method: "POST", headers: { "Content-Type": "application/json" }, body: body, credentials: "same-origin" })
      .then(function (r) { if (r.ok) ok(); }).catch(function () {});
  }
  fetch("/prefs", { credentials: "same-origin" }).then(function (r) { return r.ok ? r.json() : null; })
    .then(function (d) {
      var ok = !!(d && d.prefs && typeof d.prefs === "object");
      aplicar(ok ? d.prefs : {}, ok); push(false);
    })
    .catch(function () { aplicar({}, false); });
  setInterval(function () { push(false); }, 30000);
  document.addEventListener("visibilitychange", function () { if (document.hidden) push(true); });
  window.addEventListener("pagehide", function () { push(true); });
  window.yvPrefsPush = function () { push(false); };
})();

// ── Campana de alertas (topbar, sólo superuser) ────────────────────────────
// El server sólo renderiza #alert-bell para el superuser; acá se sondea
// /alertas/estado cada 30 s y se pinta el badge con las DISPARADAS sin
// re-armar. Sin campana en el DOM → cero requests.
(function () {
  var bell = null;
  function poll() {
    if (document.hidden || !bell) return;
    fetch('/alertas/estado', { cache: 'no-store' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        var badge = document.getElementById('alert-bell-badge');
        if (!badge) return;
        var n = d.disparadas || 0;
        badge.hidden = n === 0;
        badge.textContent = n > 9 ? '9+' : String(n);
        bell.title = n > 0 ? (n + ' alerta' + (n > 1 ? 's' : '') + ' disparada' + (n > 1 ? 's' : '') + ' — click para ver')
                           : 'Alertas de precio/TIR';
      })
      .catch(function () { });
  }
  function arm() {
    bell = document.getElementById('alert-bell');
    if (!bell) return;
    poll();
    setInterval(poll, 30000);
    document.addEventListener('visibilitychange', function () { if (!document.hidden) poll(); });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', arm);
  else arm();
})();

// ── Relojes de mercado ARG/NY (topbar) ─────────────────────────────────────
// Client-side puro (cero requests): hora local de cada plaza vía Intl con su
// timezone — el DST de NY lo resuelve el navegador solo. Verde si el mercado
// está abierto por HORARIO (BYMA 11:00–17:00 BA, NYSE 9:30–16:00 ET, lun-vie);
// feriados no se contemplan. Un setInterval de 1 s con dos formatToParts: µs.
(function () {
  // Feriados con mercado CERRADO, por plaza ('YYYY-MM-DD' en el tz local de
  // cada una). ACTUALIZAR UNA VEZ POR AÑO (los trasladables/puentes ARG salen
  // por decreto; acá van los confirmados). Año sin datos → cae al criterio
  // de horario+finde solo (como antes).
  var FERIADOS = {
    ARG: ['2026-01-01', '2026-02-16', '2026-02-17', '2026-03-24', '2026-04-02',
          '2026-04-03', '2026-05-01', '2026-05-25', '2026-06-17', '2026-07-09',
          '2026-08-17', '2026-10-12', '2026-11-20', '2026-12-08', '2026-12-25',
          '2027-01-01', '2027-02-08', '2027-02-09', '2027-03-24', '2027-03-25',
          '2027-03-26', '2027-04-02', '2027-05-01', '2027-05-25', '2027-06-17',
          '2027-07-09', '2027-12-08', '2027-12-25'],
    NY:  ['2026-01-01', '2026-01-19', '2026-02-16', '2026-04-03', '2026-05-25',
          '2026-06-19', '2026-07-03', '2026-09-07', '2026-11-26', '2026-12-25',
          '2027-01-01', '2027-01-18', '2027-02-15', '2027-03-26', '2027-05-31',
          '2027-06-18', '2027-07-05', '2027-09-06', '2027-11-25', '2027-12-24'],
  };
  // Horarios configurables desde el server (MKT_HORARIO_ARG / MKT_HORARIO_NY,
  // "HH:MM-HH:MM" en data-arg/data-ny del contenedor). Fallback: BYMA
  // 10:30-17:00, NYSE 9:30-16:00.
  function rango(s, defO, defC) {
    var m = /^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$/.exec(s || '');
    if (!m) return [defO, defC];
    return [(+m[1]) * 60 + (+m[2]), (+m[3]) * 60 + (+m[4])];
  }
  var cfg = document.querySelector('.mkt-clocks');
  var rAR = rango(cfg && cfg.getAttribute('data-arg'), 10 * 60 + 30, 17 * 60);
  var rNY = rango(cfg && cfg.getAttribute('data-ny'), 9 * 60 + 30, 16 * 60);
  function hhmm(mins) {
    return ('0' + Math.floor(mins / 60)).slice(-2) + ':' + ('0' + (mins % 60)).slice(-2);
  }
  var MKTS = [
    { id: 'clock-ar', label: 'ARG', tz: 'America/Argentina/Buenos_Aires', open: rAR[0], close: rAR[1],
      plaza: 'BYMA ' + hhmm(rAR[0]) + '–' + hhmm(rAR[1]) },
    { id: 'clock-ny', label: 'NY', tz: 'America/New_York', open: rNY[0], close: rNY[1],
      plaza: 'NYSE ' + hhmm(rNY[0]) + '–' + hhmm(rNY[1]) + ' ET' },
  ];
  var fmts;
  try {
    fmts = MKTS.map(function (m) {
      // en-GB: 24 h con 2 dígitos y weekday 'Sat'/'Sun' estable para detectar finde.
      return new Intl.DateTimeFormat('en-GB', { timeZone: m.tz, hour12: false,
        weekday: 'short', year: 'numeric', month: '2-digit', day: '2-digit',
        hour: '2-digit', minute: '2-digit', second: '2-digit' });
    });
  } catch (e) { return; }                      // sin soporte de TZ: dejamos los --:--:--
  function tick() {
    if (document.hidden) return;               // el interval de una pestaña oculta ya
    var now = new Date();                      // viene throttled; esto lo hace gratis
    for (var i = 0; i < MKTS.length; i++) {
      var el = document.getElementById(MKTS[i].id);
      if (!el) return;
      var parts = {};
      fmts[i].formatToParts(now).forEach(function (p) { parts[p.type] = p.value; });
      var mins = (parseInt(parts.hour, 10) % 24) * 60 + parseInt(parts.minute, 10);
      var finde = parts.weekday === 'Sat' || parts.weekday === 'Sun';
      var fecha = parts.year + '-' + parts.month + '-' + parts.day;
      var feriado = (FERIADOS[MKTS[i].label] || []).indexOf(fecha) >= 0;
      var abierto = !finde && !feriado && mins >= MKTS[i].open && mins < MKTS[i].close;
      el.textContent = MKTS[i].label + ' ' + (parseInt(parts.hour, 10) % 24 < 10 ? '0' : '') +
        (parseInt(parts.hour, 10) % 24) + ':' + parts.minute + ':' + parts.second;
      el.classList.toggle('mkt-open', abierto);
      el.classList.toggle('mkt-closed', !abierto);
      el.title = MKTS[i].label + (abierto ? ' — mercado abierto' : (feriado ? ' — feriado' : ' — mercado cerrado')) +
        ' (' + MKTS[i].plaza + ')';
    }
  }
  document.addEventListener('visibilitychange', function () { if (!document.hidden) tick(); });
  setInterval(tick, 1000);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', tick);
  else tick();
})();

// ── Menús desplegables de la barra (menú de usuario + «Más» de las pestañas) ──
// Un desplegable es `[data-dd]` = un botón `[data-dd-btn]` + un `.dd-menu` con
// items `[role^="menuitem"]`. Lo usan el menú de usuario y el «Más» de las
// pestañas que no entran (más abajo). Hay uno abierto a la vez (`.open` en el
// contenedor, aria-expanded en el botón). El 10/12 la nav fue por GRUPOS con
// desplegables (Mercado / Análisis / …); al desk no le gustó y volvieron las
// pestañas en fila, a un click.
//   · click en el botón: abre / cierra. Click o toque afuera y Esc: cierra
//     (Esc devuelve el foco al botón). Un link, o un item con data-dd-close,
//     cierra al activarse; el tema y el panel del dólar lo dejan abierto.
//   · teclado en el botón: Enter / Espacio / ↓ abren con el foco en el primer
//     item, ↑ en el último. En la barra, ← → pasan al vecino (y lo abren si
//     había un menú abierto, como una barra de menús).
//   · teclado adentro: ↑ ↓ con vuelta, Inicio / Fin; Tab cierra y sigue.
//   · al abrir se corre el menú lo necesario para que no se salga de la
//     pantalla (celular / ventana angosta) y se le pone tope de alto.
// Delegación en document: ningún listener por menú, nada por tick.
(function () {
  var abierto = null;                       // el [data-dd] abierto
  var MARGEN = 8;                           // px contra el borde de la ventana
  function lista(nodos) { return Array.prototype.slice.call(nodos || []); }
  function btnDe(dd) { return dd.querySelector('[data-dd-btn]'); }
  function menuDe(dd) { return dd.querySelector('.dd-menu'); }
  function itemsDe(dd) { var m = menuDe(dd); return m ? lista(m.querySelectorAll('[role^="menuitem"]')) : []; }
  function foco(el) { if (el && el.focus) el.focus(); }
  function ubicar(dd) {
    var m = menuDe(dd);
    if (!m || !m.getBoundingClientRect || !m.style) return;
    m.style.transform = '';
    m.style.maxHeight = '';
    var r = m.getBoundingClientRect();
    var de = document.documentElement || {};
    var vw = de.clientWidth || window.innerWidth || 0, vh = window.innerHeight || de.clientHeight || 0;
    var dx = 0;
    if (vw) {
      if (r.right > vw - MARGEN) dx = vw - MARGEN - r.right;
      if (r.left + dx < MARGEN) dx = MARGEN - r.left;
    }
    if (dx) m.style.transform = 'translateX(' + Math.round(dx) + 'px)';
    if (vh && r.bottom > vh - MARGEN) m.style.maxHeight = Math.max(140, Math.round(vh - MARGEN - r.top)) + 'px';
  }
  function cerrar(dd, devolverFoco) {
    dd = dd || abierto;
    if (!dd) return;
    dd.classList.remove('open');
    var b = btnDe(dd);
    if (b) { b.setAttribute('aria-expanded', 'false'); if (devolverFoco) foco(b); }
    if (abierto === dd) abierto = null;
  }
  // focoEn: 'first' | 'last' | null (con el mouse el foco queda en el botón)
  function abrir(dd, focoEn) {
    if (abierto && abierto !== dd) cerrar(abierto, false);
    dd.classList.add('open');
    var b = btnDe(dd);
    if (b) b.setAttribute('aria-expanded', 'true');
    abierto = dd;
    ubicar(dd);
    if (focoEn) { var its = itemsDe(dd); foco(focoEn === 'last' ? its[its.length - 1] : its[0]); }
  }
  // ← → entre los items de primer nivel de la barra (links sueltos y botones
  // de grupo: todos llevan .tab; los de adentro de un menú, .dd-item).
  function vecino(el, d, e, focoEn) {
    var nav = el.closest ? el.closest('.tabs') : null;
    if (!nav) return;                       // el menú de usuario no tiene vecinos
    var tops = lista(nav.querySelectorAll('.tab')).filter(function (x) {
      return !(x.classList && x.classList.contains('tab-overflow'));        // las que pasaron a «Más» no reciben foco
    });
    var i = tops.indexOf(el);
    if (i < 0 || tops.length < 2) return;
    e.preventDefault();
    var n = tops[(i + d + tops.length) % tops.length];
    var habia = !!abierto;
    if (abierto) cerrar(abierto, false);
    foco(n);
    if (habia && n.hasAttribute('data-dd-btn')) abrir(n.closest('[data-dd]'), focoEn || null);
  }
  document.addEventListener('click', function (e) {
    var t = e.target;
    if (!t || !t.closest) return;
    var b = t.closest('[data-dd-btn]');
    if (b) {
      var dd = b.closest('[data-dd]');
      if (!dd) return;
      // detail 0 = click que viene del teclado (Enter / Espacio): foco al primer item
      if (dd === abierto) cerrar(dd, false); else abrir(dd, e.detail === 0 ? 'first' : null);
      return;
    }
    if (!abierto) return;
    if (!abierto.contains(t)) { cerrar(abierto, false); return; }          // click afuera
    if (t.closest('a[href], [data-dd-close]')) cerrar(abierto, false);     // navegó, o acción que cierra
  });
  // Toque / click afuera: en iOS un `click` sobre un elemento no interactivo
  // no llega a document — pointerdown sí.
  document.addEventListener('pointerdown', function (e) {
    if (abierto && e.target && !abierto.contains(e.target)) cerrar(abierto, false);
  });
  document.addEventListener('keydown', function (e) {
    var k = e.key;
    if (k === 'Escape' || k === 'Esc') {
      if (abierto) cerrar(abierto, abierto.contains(document.activeElement));
      return;
    }
    var t = e.target;
    if (!t || !t.closest || e.ctrlKey || e.metaKey || e.altKey) return;
    var lado = (k === 'ArrowRight' || k === 'Right') ? 1 : ((k === 'ArrowLeft' || k === 'Left') ? -1 : 0);
    var abajo = k === 'ArrowDown' || k === 'Down', arriba = k === 'ArrowUp' || k === 'Up';
    var b = t.closest('[data-dd-btn]');
    if (b) {
      var dd = b.closest('[data-dd]');
      if (!dd) return;
      if (abajo) { e.preventDefault(); abrir(dd, 'first'); }
      else if (arriba) { e.preventDefault(); abrir(dd, 'last'); }
      else if (lado) vecino(b, lado, e, null);
      return;
    }
    var m = t.closest('.dd-menu');
    if (m && abierto && abierto.contains(m)) {
      var its = itemsDe(abierto), i = its.indexOf(t.closest('[role^="menuitem"]'));
      if (abajo) { e.preventDefault(); foco(its[(i + 1) % its.length]); }
      else if (arriba) { e.preventDefault(); foco(its[(i < 0 ? 0 : i - 1 + its.length) % its.length]); }
      else if (k === 'Home') { e.preventDefault(); foco(its[0]); }
      else if (k === 'End') { e.preventDefault(); foco(its[its.length - 1]); }
      else if (k === 'Tab') cerrar(abierto, false);                        // el foco sigue su camino
      else if (lado) { var bt = btnDe(abierto); if (bt) vecino(bt, lado, e, 'first'); }
      return;
    }
    var top = lado ? t.closest('.tab') : null;                             // link suelto de la barra (Inicio)
    if (top) vecino(top, lado, e, null);
  });
  // Cambió el ANCHO de la ventana (girar el celular, achicar la ventana): el
  // menú quedaría mal ubicado → se cierra. Un resize de sólo alto no cuenta:
  // en el celular la barra de direcciones lo dispara al scrollear.
  var anchoVisto = window.innerWidth;
  window.addEventListener('resize', function () {
    if (window.innerWidth === anchoVisto) return;
    anchoVisto = window.innerWidth;
    if (abierto) cerrar(abierto, false);
  });
  window.yvMenus = { cerrar: function () { cerrar(abierto, false); }, abierto: function () { return abierto; } };
})();

// ── Pestañas que no entran: pasan al menú «Más» ───────────────────────────
// Las pestañas van en fila, a un click (son 20+ y no entran todas). Se mide
// cuántas caben — con el botón «Más» ya puesto, que vive FUERA del nav porque
// .tabs recorta (overflow: hidden) — y el resto queda en su menú, en el mismo
// orden. La ACTIVA queda siempre a la vista: si cayó en el desborde entra en
// lugar de las últimas que cabían (las que haga falta: puede ser más ancha).
// El menú son CLONES (los originales siguen en el nav, ocultos, para volver a
// medir; Ctrl+K y los atajos g + letra leen el nav). Corre al cargar, al
// cambiar el ancho de la ventana y cuando cambia el ancho del propio nav (el
// buscador se achica, aparece la campana): una pasada de offsetWidth sobre
// ~24 anchors, nada por tick.
(function () {
  var t = null, ultimo = '';
  function layout() {
    var nav = document.getElementById('nav-tabs');
    var more = document.getElementById('nav-more');
    var menu = document.getElementById('nav-more-menu');
    if (!nav || !more || !menu) return;
    var links = Array.prototype.slice.call(nav.querySelectorAll('a.tab'));
    if (!links.length) { more.hidden = true; return; }
    // reset: todo visible para medir anchos reales; con «Más» a la vista el
    // nav ya descuenta su ancho
    more.hidden = false;
    links.forEach(function (a) { a.classList.remove('tab-overflow'); });
    var avail = nav.clientWidth - 2;
    var used = 0, cut = links.length;
    for (var i = 0; i < links.length; i++) {
      used += links[i].offsetWidth + 4;        // gap
      if (used > avail) { cut = i; break; }
    }
    if (cut >= links.length) {                 // entran todas → sin «Más»
      more.hidden = true;
      if (window.yvMenus && window.yvMenus.abierto() === more) window.yvMenus.cerrar();
      if (ultimo !== '') { menu.innerHTML = ''; ultimo = ''; }
      return;
    }
    links.slice(cut).forEach(function (a) { a.classList.add('tab-overflow'); });
    var act = nav.querySelector('a.tab.active.tab-overflow');
    if (act && cut > 0) {
      act.classList.remove('tab-overflow');
      var vis = links.slice(0, cut);
      var total = act.offsetWidth + 4;
      vis.forEach(function (a) { total += a.offsetWidth + 4; });
      while (vis.length && total > avail) {
        var last = vis.pop();
        var lw = last.offsetWidth;             // medir ANTES de ocultar (display:none → 0)
        last.classList.add('tab-overflow');
        total -= lw + 4;
      }
    }
    // menú = clones de las ocultas; no se rearma si son las mismas (un resize
    // que no cambia el corte no toca el DOM)
    var ocultas = links.filter(function (a) { return a.classList.contains('tab-overflow'); });
    var firma = ocultas.map(function (a) { return a.getAttribute('href'); }).join('|');
    if (firma === ultimo) return;
    ultimo = firma;
    menu.innerHTML = '';
    ocultas.forEach(function (a) {
      var c = document.createElement('a');
      c.className = 'dd-item';
      c.setAttribute('role', 'menuitem');
      c.setAttribute('href', a.getAttribute('href'));
      c.textContent = (a.textContent || '').trim();
      menu.appendChild(c);
    });
  }
  function pedir() {
    if (t) clearTimeout(t);
    t = setTimeout(layout, 120);
  }
  function arm() {
    layout();
    // el ancho del nav cambia sin que cambie el de la ventana (el buscador
    // cede, aparece la campana, carga la fuente): se vuelve a medir
    var nav = document.getElementById('nav-tabs');
    if (nav && typeof ResizeObserver === 'function') {
      var visto = nav.clientWidth;
      new ResizeObserver(function () {
        if (nav.clientWidth === visto) return;
        visto = nav.clientWidth;
        pedir();
      }).observe(nav);
    }
  }
  window.addEventListener('resize', pedir);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', arm);
  else arm();
  window.yvNavTabs = { layout: layout };
})();

// ── Copiar tabla al portapapeles (TSV → pega como celdas en Excel) ──────────
// Un botoncito ⧉ re sutil inyectado como hermano ANTES de cada .table-scroll
// — y de cada <table> suelta (sin .table-scroll) — (margen negativo: cero
// corrimiento). Delegación global: sobrevive a todos los swaps de htmx sin
// ── Libro: métrica por nivel (TIREA / TEM / TNA / Margen) ─────────────────
// Los chips del libro piden el partial con ?y=…; la elección se guarda en
// localStorage y se agrega a CUALQUIER pedido del libro que no la traiga
// (click en una fila de Mercado, /ordenes/quote al tipear la especie), así el
// desk ve siempre la métrica que eligió. El partial se refresca solo con su
// propio hx-get, que ya lleva el y= elegido.
(function () {
  var KEY = 'book-y';
  function saved() {
    try { return window.localStorage.getItem(KEY) || ''; } catch (e) { return ''; }
  }
  // Se guarda en pointerdown, ANTES del blur: en Órdenes el input de la
  // especie pierde el foco con el click y dispara su `change` → un pedido
  // nuevo de /ordenes/quote que se lleva la elección recién guardada (y que,
  // si llega después, pisa el swap del chip con la misma métrica). `click`
  // queda para la activación por teclado.
  function guardar(evt) {
    var b = evt.target.closest && evt.target.closest('[data-book-y]');
    if (!b) return;
    try { window.localStorage.setItem(KEY, b.getAttribute('data-book-y') || 'tirea'); } catch (e) { /* privado */ }
  }
  document.body.addEventListener('pointerdown', guardar);
  document.body.addEventListener('click', guardar);
  document.body.addEventListener('htmx:configRequest', function (evt) {
    var d = evt.detail;
    if (!d || d.verb !== 'get') return;
    var p = d.path || '';
    if (p.indexOf('/mercado/book/') < 0 && p.indexOf('/ordenes/quote') < 0) return;
    if (/[?&]y=/.test(p) || (d.parameters && d.parameters.y)) return;
    var v = saved();
    if (v && d.parameters) d.parameters.y = v;
  });
})();

// re-bindear nada.
(function () {
  function mkBtn() {
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'tbl-copy';
    b.title = 'Copiar tabla (pegar en Excel)';
    b.textContent = '⧉';
    return b;
  }
  function inject(root) {
    if (!root || !root.querySelectorAll) return;
    root.querySelectorAll('.table-scroll').forEach(function (ts) {
      // Sólo si adentro hay una tabla: Series diarias / Curva por fechas
      // envuelven un svg solo en .card-body.table-scroll y recibían un ⧉ de
      // "copiar tabla" que no copiaba nada, encimado al ⧉ del gráfico (22/10).
      if (!ts.querySelector('table')) return;
      var prev = ts.previousElementSibling;
      if (prev && prev.classList && prev.classList.contains('tbl-copy')) return;
      ts.parentNode.insertBefore(mkBtn(), ts);
    });
    // Tablas sin .table-scroll (cashflows de YAS, tickets, books, resúmenes):
    // el mismo botón, pegado antes de la tabla. Se saltea lo que ya está
    // dentro de un .table-scroll (lo cubre el bloque de arriba).
    root.querySelectorAll('table').forEach(function (t) {
      if (t.closest('.table-scroll') || t.closest('.matriz-pane')) return;
      if (t.rows.length < 2) return;                          // sin cuerpo: nada que copiar
      var prev = t.previousElementSibling;
      if (prev && prev.classList && prev.classList.contains('tbl-copy')) return;
      var parent = t.parentNode;
      // En un padre grid/flex (el libro: .book-grid con bid | offer) un botón
      // hermano ocupa una CELDA propia y corre la tabla de columna — bid y
      // offer quedaban apilados a la derecha. Ahí botón y tabla van juntos en
      // un wrapper, que es el único hijo que ve la grilla.
      var disp = '';
      try { disp = window.getComputedStyle(parent).display || ''; } catch (e) { disp = ''; }
      if (disp.indexOf('grid') >= 0 || disp.indexOf('flex') >= 0) {
        var w = document.createElement('div');
        w.className = 'tbl-wrap';
        parent.insertBefore(w, t);
        w.appendChild(mkBtn());
        w.appendChild(t);
        return;
      }
      parent.insertBefore(mkBtn(), t);
    });
  }

  // Todas las <table> del contenedor, en orden: la Matriz parte cabecera y
  // filas en varias tablas (trozos con content-visibility) — se copian como
  // una sola. Filas ocultas por un filtro (display:none) no van; en un trozo
  // no renderizado innerText puede venir vacío → cae a textContent.
  function tsvOf(tables) {
    var out = [];
    tables.forEach(function (table) {
      // Columnas que no se ven (ocultas por vacías o con los tildes OCLH / MAE):
      // se copia lo que se ve, igual que el CSV. La regla vive en el bloque
      // "Encabezado en una línea + tablas densas" (window.yvColsOcultas).
      var oc = window.yvColsOcultas ? window.yvColsOcultas(table) : null;
      table.querySelectorAll('tr').forEach(function (tr) {
        if (tr.style && tr.style.display === 'none') return;
        var row = [];
        tr.querySelectorAll('th,td').forEach(function (c) {
          if (oc && tr.cells.length === oc.n && oc.idx[c.cellIndex]) return;
          var t = c.innerText;
          if (!t) t = c.textContent || '';
          row.push(t.replace(/\s+/g, ' ').trim());
        });
        if (row.length) out.push(row.join('\t'));
      });
    });
    return out.join('\n');
  }

  function feedback(b) {
    b.textContent = '✓';
    b.classList.add('ok');
    setTimeout(function () { b.textContent = '⧉'; b.classList.remove('ok'); }, 1200);
  }

  document.body.addEventListener('click', function (evt) {
    var b = evt.target.closest && evt.target.closest('.tbl-copy');
    if (!b) return;
    var ts = b.nextElementSibling;
    if (!ts) return;
    // hermano = .table-scroll (varias tablas adentro) o la <table> misma
    var tables = ts.tagName === 'TABLE' ? [ts] : (ts.querySelectorAll ? ts.querySelectorAll('table') : []);
    if (!tables.length) return;
    var txt = tsvOf(tables);
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(txt).then(function () { feedback(b); }, function () { fallback(txt, b); });
    } else {
      fallback(txt, b);
    }
  });

  function fallback(txt, b) {
    // http-sobre-LAN sin Clipboard API: textarea + execCommand.
    var ta = document.createElement('textarea');
    ta.value = txt;
    ta.style.cssText = 'position:fixed;left:-9999px';
    document.body.appendChild(ta);
    ta.select();
    try { if (document.execCommand('copy')) feedback(b); } catch (e) { /* noop */ }
    ta.remove();
  }

  // En afterSwap (síncrono, antes del primer paint del contenido nuevo) y no
  // sólo en afterSettle (20 ms después): el botón vive adentro del swap y el
  // panel de acciones de Mercado se swapea entero en cada tick — con la
  // inyección diferida la esquina quedaba sin ⧉ un frame por tick (02/10).
  // inject() es idempotente (mira si el hermano anterior ya es el botón).
  document.body.addEventListener('htmx:afterSwap', function (evt) { inject(evt.detail.elt || evt.target); });
  document.body.addEventListener('htmx:afterSettle', function (evt) { inject(evt.detail.elt || evt.target); });
  // Tablas armadas por JS (p. ej. "Ver datos" de Macro) avisan con este evento.
  document.body.addEventListener('tables:injected', function (evt) { inject(evt.detail && evt.detail.root); });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', function () { inject(document); });
  else inject(document);
})();

// ── Copiar gráfico al portapapeles (PNG) — uPlot y SVG ──────────────────────
// Botón ⧉ arriba a la derecha de cada gráfico. Copia la imagen al portapapeles
// (ClipboardItem: Chrome/Edge/Safari en contexto seguro — localhost/https); si
// no se puede (http por LAN/Tailscale), la descarga como PNG. Los SVG del
// server usan var(--x) del tema: se resuelven a color antes de rasterizar (una
// imagen suelta no ve el CSS de la página). Fondo sólido del tema.
(function () {
  function cssVar(name, fb) {
    try { return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fb; }
    catch (e) { return fb; }
  }
  function feedback(b, ok) {
    var t = b.textContent;
    b.textContent = ok ? '✓' : '⤓';
    b.classList.add('ok');
    setTimeout(function () { b.textContent = t; b.classList.remove('ok'); }, 1200);
  }
  function download(blob, name) {
    var a = document.createElement('a');
    a.download = (name || 'grafico') + '.png';
    a.href = URL.createObjectURL(blob);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); }, 5000);
  }
  function toPng(canvas) {
    return new Promise(function (resolve, reject) {
      canvas.toBlob(function (blob) { if (blob) resolve(blob); else reject(new Error('toBlob')); }, 'image/png');
    });
  }
  // Safari sólo deja escribir en el portapapeles DENTRO del gesto del click, y
  // rasterizar (SVG → <img> → canvas → PNG) es async: el ClipboardItem se arma
  // ya con la PROMESA del PNG (patrón del Async Clipboard API; Chrome/Edge/
  // Firefox también lo aceptan). Si el browser no admite promesas ahí, se
  // reintenta con el Blob resuelto (el camino de siempre); sin Clipboard API
  // (http por LAN/Tailscale) se descarga el PNG.
  function deliver(png, name, btn) {
    var can = !!(navigator.clipboard && navigator.clipboard.write && window.ClipboardItem);
    var fail = function () { feedback(btn, false); };
    if (!can) {
      png.then(function (blob) { download(blob, name); feedback(btn, false); }, fail);
      return;
    }
    var conBlob = function () {
      png.then(function (blob) {
        try {
          navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })])
            .then(function () { feedback(btn, true); }, function () { download(blob, name); feedback(btn, false); });
        } catch (e) { download(blob, name); feedback(btn, false); }
      }, fail);
    };
    try {
      navigator.clipboard.write([new ClipboardItem({ 'image/png': png })])
        .then(function () { feedback(btn, true); }, conBlob);
    } catch (e) { conBlob(); }
  }
  function withBg(src, w, h) {
    var c = document.createElement('canvas');
    c.width = w; c.height = h;
    var ctx = c.getContext('2d');
    ctx.fillStyle = cssVar('--bg', '#0b0e13');
    ctx.fillRect(0, 0, w, h);
    if (src) ctx.drawImage(src, 0, 0, w, h);
    return c;
  }
  // uPlot: el canvas ya está dibujado (fondo transparente) → fondo + copia.
  function copyUplot(box, name, btn) {
    var src = box.querySelector('canvas');
    if (!src) return;
    deliver(toPng(withBg(src, src.width, src.height)), name, btn);
  }
  // Una imagen suelta no ve el CSS de la página: todo lo que el SVG toma de
  // clases (.fut-chart .pa-band1 { fill: var(--accent); opacity: .14 }, .hc-*,
  // estado hover/apagado) o de var(--x) se pierde y cae al default de SVG
  // (relleno NEGRO, sin stroke, fuente serif) — el price action salía como una
  // banda negra sin línea. Se copia el estilo CALCULADO (colores ya resueltos
  // al tema activo) como style inline en un clon, sólo pintura + tipografía.
  // Corre únicamente al click (~1 ms por cada 100 nodos): no toca el motor live.
  var PAINT = ['fill', 'fill-opacity', 'stroke', 'stroke-width', 'stroke-dasharray', 'stroke-linecap',
               'stroke-linejoin', 'stroke-opacity', 'opacity'];
  var TEXT = ['font-family', 'font-size', 'font-weight', 'font-style', 'letter-spacing', 'text-anchor',
              'dominant-baseline'];
  var NO_RENDER = { title: 1, desc: 1, metadata: 1, defs: 1, style: 1, script: 1 };
  function inlineComputed(svg, clone) {
    var src = svg.querySelectorAll('*'), dst = clone.querySelectorAll('*');
    for (var i = 0; i < src.length && i < dst.length; i++) {
      var el = src[i], tag = el.tagName.toLowerCase();
      if (NO_RENDER[tag]) continue;
      var cs = getComputedStyle(el), st = dst[i].style, j;
      if (cs.display === 'none') { st.display = 'none'; continue; }       // etiquetas apagadas
      if (cs.visibility === 'hidden') { st.visibility = 'hidden'; continue; }
      for (j = 0; j < PAINT.length; j++) st.setProperty(PAINT[j], cs.getPropertyValue(PAINT[j]));
      if (tag === 'text' || tag === 'tspan') for (j = 0; j < TEXT.length; j++) st.setProperty(TEXT[j], cs.getPropertyValue(TEXT[j]));
    }
    var rs = getComputedStyle(svg);
    clone.style.fontFamily = rs.fontFamily;
    clone.style.fontSize = rs.fontSize;
    clone.style.fontVariantNumeric = rs.fontVariantNumeric;
  }
  // SVG: clon con estilos calculados + var(--x) resueltas → <img> → canvas 2× → copia.
  function copySvg(svg, name, btn) {
    var r = svg.getBoundingClientRect();
    var w = Math.max(1, Math.round(r.width || svg.clientWidth || 800));
    var h = Math.max(1, Math.round(r.height || svg.clientHeight || 400));
    var clone = svg.cloneNode(true);
    try { inlineComputed(svg, clone); } catch (e) { /* sin estilos calculados: igual se copia */ }
    clone.setAttribute('width', w);
    clone.setAttribute('height', h);
    var s = new XMLSerializer().serializeToString(clone);
    s = s.replace(/var\(--([\w-]+)(?:\s*,\s*([^()]*))?\)/g, function (m, v, fb) { return cssVar('--' + v, (fb || '#888').trim()); });
    if (!/xmlns=/.test(s)) s = s.replace('<svg', '<svg xmlns="http://www.w3.org/2000/svg"');
    // La promesa del PNG se entrega YA (dentro del gesto del click, ver deliver);
    // el <img> la resuelve cuando termina de decodificar el SVG.
    var png = new Promise(function (resolve, reject) {
      var img = new Image();
      img.onload = function () {
        var c = withBg(null, w * 2, h * 2);
        c.getContext('2d').drawImage(img, 0, 0, w * 2, h * 2);
        toPng(c).then(resolve, reject);
      };
      img.onerror = function () { reject(new Error('svg')); };
      img.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(s);
    });
    deliver(png, name, btn);
  }
  function mkBtn(title) {
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'chart-copy';
    b.title = title || 'Copiar gráfico (imagen al portapapeles; si no se puede, descarga PNG)';
    b.textContent = '⧉';
    return b;
  }
  // uPlot: charts.js llama window.chartCopyInject(box, nombre) tras crear el chart.
  window.chartCopyInject = function (box, name) {
    if (!box || box.querySelector(':scope > .chart-copy')) return;
    var b = mkBtn();
    if (box.querySelector(':scope > .graf-dl')) b.classList.add('chart-copy-shift');   // convive con ⤓ PNG
    b.onclick = function () { copyUplot(box, name, b); };
    box.style.position = box.style.position || 'relative';
    box.appendChild(b);
  };
  // SVG del server (series diarias, forwards, escenario, break-even, semanal…):
  // hermano ANTES del svg, flotante y con caja de margen de alto cero (CSS
  // .chart-copy-inline): no corre el svg ni lo que sigue, esté o no.
  function injectSvg(root) {
    if (!root || !root.querySelectorAll) return;
    root.querySelectorAll('svg').forEach(function (svg) {
      if (svg.closest('.chart-copy-skip') || svg.closest('button') || svg.closest('a')) return;
      // Decorativos (aria-hidden: los sparklines de YAS, 64 px de alto): el ⧉
      // tapaba el último punto del trazo y el tooltip mín/máx (revisión 22/10).
      if (svg.getAttribute('aria-hidden') === 'true') return;
      var w = svg.getAttribute('width') || (svg.viewBox && svg.viewBox.baseVal && svg.viewBox.baseVal.width) || 0;
      if (!(svg.getAttribute('role') === 'img' || parseFloat(w) >= 200)) return;   // íconos afuera
      var prev = svg.previousElementSibling;
      if (prev && prev.classList && prev.classList.contains('chart-copy')) return;
      var b = mkBtn();
      b.classList.add('chart-copy-inline');
      b.onclick = function () { copySvg(svg, (svg.getAttribute('data-name') || 'grafico'), b); };
      svg.parentNode.insertBefore(b, svg);
    });
  }
  // En afterSwap (síncrono, antes del primer paint del contenido nuevo), como
  // el ⧉ de las tablas: el histórico de Forwards se swapea entero en cada
  // md-update y con la inyección sólo en afterSettle (20 ms después) el botón
  // faltaba un frame por tick — parpadeaba y, con el CSS viejo, movía el
  // gráfico (22/10). afterSettle queda de red; injectSvg es idempotente.
  document.body.addEventListener('htmx:afterSwap', function (evt) { injectSvg(evt.detail.elt || evt.target); });
  document.body.addEventListener('htmx:afterSettle', function (evt) { injectSvg(evt.detail.elt || evt.target); });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', function () { injectSvg(document); });
  else injectSvg(document);
})();

// ── Matriz de forwards → histórico del par con un click ─────────────────────
// Click en una celda con forward (fila = corto, columna = largo): setea los
// selects del histórico y dispara su change — el mismo request que elegirlo a
// mano, cero costo extra. Delegado en body: sobrevive los swaps de la matriz.
(function () {
  document.body.addEventListener('click', function (evt) {
    var td = evt.target.closest && evt.target.closest('td[data-fwc]');
    if (!td) return;
    var sc = document.querySelector("select[name='fw-corto']");
    var sl = document.querySelector("select[name='fw-largo']");
    if (!sc || !sl) return;
    var corto = td.dataset.fwc, largo = td.dataset.fwl;
    if (!corto || !largo) return;
    var has = function (sel, v) {
      return Array.prototype.some.call(sel.options, function (o) { return o.value === v; });
    };
    if (!has(sc, corto) || !has(sl, largo)) return;
    sc.value = corto;
    // un solo change (el del largo) para disparar UN request, no dos
    sl.value = largo;
    sl.dispatchEvent(new Event('change', { bubbles: true }));
    var hist = document.getElementById('fwd-hist');
    if (hist && hist.scrollIntoView) hist.scrollIntoView({ behavior: 'smooth', block: 'center' });
  });
})();

// ── Perfil de vencimientos (Posiciones): descarga PNG ────────────────────────
// Dibuja el gráfico en un canvas desde los data-attrs del partial (delegado en
// body: sobrevive los swaps de htmx). Colores tomados del computed style de la
// página → el PNG sale igual que el tema activo (dark o light). Misma UX que
// el ⤓ PNG de la pestaña Gráficos (toDataURL + <a download>).
(function () {
  function fmtAR(n, dec) {
    return n.toLocaleString('es-AR', { minimumFractionDigits: dec, maximumFractionDigits: dec });
  }
  document.body.addEventListener('click', function (evt) {
    var btn = evt.target.closest && evt.target.closest('.venc-dl');
    if (!btn) return;
    var card = btn.closest('.venc-chart');
    var cols = card.querySelectorAll('.venc-col');
    if (!cols.length) return;

    var cs = getComputedStyle(document.body);
    var seg = card.querySelector('.venc-seg-amort');
    var segR = card.querySelector('.venc-seg-renta');
    var cAmort = seg ? getComputedStyle(seg).backgroundColor : '#ff9f00';
    var cRenta = segR ? getComputedStyle(segR).backgroundColor : '#4cc9f0';
    var cBg = cs.backgroundColor, cTxt = cs.color;
    var cMut = getComputedStyle(card.querySelector('.venc-lbl') || card).color;

    var modo = card.dataset.m || 'pct';
    var S = 2;                                    // escala retina
    var bw = 40, gap = 6, padL = 24, padR = 24, padT = 64, padB = 64, plotH = 240;
    var W = (padL + padR + cols.length * (bw + gap) - gap) * S;
    var H = (padT + plotH + padB) * S;
    var cv = document.createElement('canvas');
    cv.width = W; cv.height = H;
    var g = cv.getContext('2d');
    g.scale(S, S);
    g.fillStyle = cBg; g.fillRect(0, 0, W, H);

    g.fillStyle = cTxt; g.font = '600 13px system-ui, sans-serif';
    g.fillText('Perfil de vencimientos · ' + (card.dataset.nombre || ''), padL, 22);
    g.font = '11px system-ui, sans-serif'; g.fillStyle = cMut;
    g.fillText('flujos proyectados (renta + amortización) · ' +
               (modo === 'pct' ? '% del fondo' : 'millones de ' + (card.dataset.unidad || 'ARS')), padL, 38);

    var maxA = 0;
    cols.forEach(function (c) { maxA = Math.max(maxA, parseFloat(c.dataset.ars) || 0); });
    var base = padT + plotH;
    cols.forEach(function (c, i) {
      var x = padL + i * (bw + gap);
      var ars = parseFloat(c.dataset.ars) || 0;
      var renta = parseFloat(c.dataset.renta) || 0;
      var amort = parseFloat(c.dataset.amort) || 0;
      var h = maxA > 0 ? (ars / maxA) * plotH : 0;
      var hR = ars > 0 ? h * (renta / ars) : 0;
      g.fillStyle = cAmort;
      g.fillRect(x, base - (h - (hR ? hR + 2 : 0)), bw, Math.max(h - hR - (hR ? 2 : 0), 1));
      if (hR >= 1) { g.fillStyle = cRenta; g.fillRect(x, base - h, bw, hR); }
      g.fillStyle = cMut; g.font = '9.5px system-ui, sans-serif'; g.textAlign = 'center';
      var pct = parseFloat(c.dataset.pct);
      var vTxt = modo === 'pct'
        ? (isNaN(pct) ? '' : fmtAR(pct * 100, 1) + '%')
        : fmtAR(ars / 1e6, card.dataset.unidad === 'USD' ? 2 : 0) + 'M';
      g.fillText(vTxt, x + bw / 2, base - h - 5);
      g.fillText(c.dataset.label || '', x + bw / 2, base + 14);
      g.textAlign = 'left';
    });
    g.strokeStyle = cMut; g.globalAlpha = 0.35;
    g.beginPath(); g.moveTo(padL, base + 0.5); g.lineTo(W / S - padR, base + 0.5); g.stroke();
    g.globalAlpha = 1;

    var ly = base + 34;
    g.fillStyle = cAmort; g.fillRect(padL, ly - 8, 9, 9);
    g.fillStyle = cMut; g.fillText('Amortización', padL + 14, ly);
    g.fillStyle = cRenta; g.fillRect(padL + 105, ly - 8, 9, 9);
    g.fillStyle = cMut; g.fillText('Interés', padL + 119, ly);
    g.fillText(card.dataset.leyenda || '', padL + 180, ly);

    var a = document.createElement('a');
    a.download = 'vencimientos-' + (card.dataset.nombre || 'fondo').replace(/[^\w-]+/g, '_') + '.png';
    a.href = cv.toDataURL('image/png');
    a.click();
  });
})();

// ── Export CSV client-side ─────────────────────────────────────────────────
// Botón [data-csv-of="#id-tabla"]: serializa la tabla COMO SE VE (respeta
// filtros client-side, orden elegido y columnas ocultas por toggles) a CSV
// es-AR (';' + BOM → Excel lo abre directo) y la descarga. Cero costo en los
// refrescos: todo el trabajo pasa recién al click.
(function () {
  function esc(v) {
    v = (v == null ? '' : String(v)).replace(/\u00a0/g, ' ').trim();
    return /[;"\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v;
  }
  function visible(el) { return !!(el.offsetParent !== null || el.getClientRects().length); }
  document.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('[data-csv-of]');
    if (!b) return;
    e.preventDefault();
    var t = document.querySelector(b.getAttribute('data-csv-of'));
    if (!t) return;
    var out = [], keep = [];
    var head = t.tHead && t.tHead.rows.length ? t.tHead.rows[t.tHead.rows.length - 1] : null;
    if (head) {
      var hs = [];
      for (var i = 0; i < head.cells.length; i++) {
        if (!visible(head.cells[i])) continue;
        keep.push(i); hs.push(esc(head.cells[i].innerText));
      }
      out.push(hs.join(';'));
    }
    // Celda con input (Last ✎, TIR/Dur editables) → exporta el VALOR del
    // input (innerText de un input es vacío y la columna salía en blanco).
    function cellTxt(c) {
      if (!c) return '';
      var inp = c.querySelector && c.querySelector('input');
      return inp ? inp.value : c.innerText;
    }
    for (var bI = 0; bI < t.tBodies.length; bI++) {
      var rows = t.tBodies[bI].rows;
      for (var r = 0; r < rows.length; r++) {
        if (rows[r].style.display === 'none' || rows[r].hidden) continue;
        var cs = rows[r].cells, line = [];
        if (keep.length) {
          for (var k = 0; k < keep.length; k++) line.push(esc(cellTxt(cs[keep[k]])));
        } else {
          for (var c = 0; c < cs.length; c++) line.push(esc(cellTxt(cs[c])));
        }
        out.push(line.join(';'));
      }
    }
    var name = (t.id || 'tabla') + '_' + new Date().toISOString().slice(0, 10).replace(/-/g, '') + '.csv';
    var blob = new Blob(['\ufeff' + out.join('\r\n')], { type: 'text/csv;charset=utf-8' });
    var a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 500);
  });
})();

// ── Aviso de errores de red/servidor en los swaps de htmx ─────────────────
// Antes un panel que fallaba quedaba con datos viejos EN SILENCIO. Un toast
// discreto abajo a la derecha, con throttle (uno cada 20 s como mucho) y sin
// cubrir /market/seq ni las filas delta de Mercado (esos ya los maneja el
// motor live con el dot y "⚠ Feed caído"). Click para cerrar.
(function () {
  var lastAt = 0, box = null, hideT = null;
  function show(msg, force) {
    var now = Date.now();
    if (!force && now - lastAt < 20000) return;
    lastAt = now;
    if (!box) {
      box = document.createElement('div');
      box.className = 'toast';
      box.setAttribute('role', 'status');
      box.addEventListener('click', function () { box.classList.remove('show'); });
      document.body.appendChild(box);
    }
    box.textContent = msg;
    box.classList.add('show');
    clearTimeout(hideT);
    hideT = setTimeout(function () { box.classList.remove('show'); }, 7000);
  }
  // Toast a pedido (sin throttle): lo usan Ctrl+K y otros avisos de acción.
  window.yvToast = function (m) { show(m, true); };
  function skip(path) {
    return !path || path.indexOf('/market/seq') === 0 || path.indexOf('/mercado/rows') === 0;
  }
  function nombre(evt) {
    var t = evt.detail && evt.detail.target;
    var p = evt.detail && evt.detail.requestConfig && evt.detail.requestConfig.path;
    var card = t && t.closest ? t.closest('.card') : null;
    var ttl = card ? card.querySelector('.card-title span') : null;
    var txt = ttl ? ttl.textContent.replace(/\s+/g, ' ').trim() : '';
    return txt ? '«' + txt.slice(0, 40) + '»' : (p || 'el panel');
  }
  // Pestañas lazy (Históricos: hx-trigger="reveal"): un 500, un corte o un
  // timeout dejaban "Cargando…" para siempre (htmx no swapea en error y el
  // tab no vuelve a pedir el partial). Error a la vista + reintentar en el
  // lugar: el botón re-dispara el 'reveal' del contenedor.
  function lazyFail(evt, msg) {
    var el = evt.detail && evt.detail.elt;
    if (!el || !el.getAttribute || el.getAttribute('hx-trigger') !== 'reveal') return false;
    el.innerHTML = '<div class="alert hist-tab-error"><strong>No se pudo cargar esta pestaña.</strong> ' + msg +
      '<div class="muted" style="font-size:11px;margin-top:4px">Si vuelve a pasar, mirá la terminal donde corre la app.</div>' +
      '<button type="button" class="btn" style="margin-top:8px" onclick="htmx.trigger(this.closest(\'[hx-trigger]\'), \'reveal\')">↻ Reintentar</button></div>';
    return true;
  }
  document.body.addEventListener('htmx:responseError', function (evt) {
    var st = evt.detail.xhr ? evt.detail.xhr.status : 0;
    if (lazyFail(evt, 'El server respondió HTTP ' + st + '.')) return;
    var p = evt.detail.requestConfig && evt.detail.requestConfig.path;
    if (skip(p)) return;
    show('No se pudo actualizar ' + nombre(evt) + ' (HTTP ' + st + '). Se reintenta solo.');
  });
  document.body.addEventListener('htmx:sendError', function (evt) {
    if (lazyFail(evt, 'Sin conexión con el server.')) return;
    var p = evt.detail.requestConfig && evt.detail.requestConfig.path;
    if (skip(p)) return;
    show('Sin conexión con el server: ' + nombre(evt) + ' quedó con datos viejos.');
  });
  // htmx:timeout: el plazo global (htmx.config.timeout = 30 s, lo pone el
  // motor live) o el del elemento (hx-request '{"timeout":90000}' en las
  // pestañas lazy de Históricos). Antes sólo cubría las lazy: un panel común
  // con el XHR colgado quedaba con datos viejos EN SILENCIO (el timeout
  // global era 0 = nunca). Mismo toast que sendError, mismo skip.
  document.body.addEventListener('htmx:timeout', function (evt) {
    var cfg = (evt.detail && evt.detail.requestConfig) || {};
    var ms = cfg.timeout || (window.htmx && window.htmx.config && window.htmx.config.timeout) || 0;
    var plazo = ms ? Math.round(ms / 1000) + ' s' : 'el plazo';
    if (lazyFail(evt, 'El server no respondió en ' + plazo + '.')) return;
    if (skip(cfg.path)) return;
    show('El server no respondió en ' + plazo + ': ' + nombre(evt) + ' quedó con datos viejos.');
  });
  window.__toast = show;
})();

// ── Qué pasó: tilde por bono → promedios del segmento sin los destildados ───
// Los promedios del encabezado de cada segmento (Δ Precio, ✂ cupones, Δ TIR,
// Δ TEM, TIR/TEM prom., Dur. prom.) se rehacen en el cliente con los valores
// por bono que ya viajan en las filas del detalle (data-*): cero requests y
// la misma media simple de los que tienen dato que hace el server
// (historico_byma._avg_seg). La selección persiste por segmento en
// localStorage (`qp_excl`) y se re-aplica tras cada swap de htmx (cambio de
// ventana). El CSV y el gráfico "antes/ahora" siguen con todos los bonos.
// qpSegStats / qpSegCells son puras (tests/quepaso_harness.cjs).
(function () {
  var KEY = 'qp_excl';
  function fmt(n, dec) { return n.toLocaleString('es-AR', { minimumFractionDigits: dec, maximumFractionDigits: dec }); }
  function num(s) { if (s == null || s === '') return null; var v = parseFloat(s); return isNaN(v) ? null : v; }
  function avg(xs) { var s = 0, n = 0; for (var i = 0; i < xs.length; i++) if (xs[i] != null) { s += xs[i]; n++; } return n ? s / n : null; }
  // rows: [{code, dprice, dtir, dtem, cup, tir1, tem1, dur}] en FRACCIONES (como el server); excl: códigos fuera.
  function qpSegStats(rows, excl) {
    var ex = {}; for (var i = 0; i < (excl || []).length; i++) ex[excl[i]] = true;
    var dp = [], cup = [], dt = [], dm = [], t1 = [], m1 = [], du = [], n = 0;
    for (var j = 0; j < rows.length; j++) {
      var r = rows[j]; if (ex[r.code]) continue; n++;
      if (r.dprice != null) { dp.push(r.dprice); cup.push(r.cup != null ? r.cup : 0); }   // mismo set → Δp + cup ≈ TR
      if (r.dtir != null) dt.push(r.dtir);
      if (r.dtem != null) dm.push(r.dtem);
      if (r.tir1 != null) t1.push(r.tir1);
      if (r.tem1 != null) m1.push(r.tem1);
      if (r.dur != null) du.push(r.dur);
    }
    return { n: n, total: rows.length, dprice: avg(dp), cup: avg(cup), dtir: avg(dt), dtem: avg(dm),
             tir: avg(t1), tem: avg(m1), dur: avg(du) };
  }
  function pp(x) { return x == null ? '—' : ((x >= 0 ? '+' : '') + fmt(x * 100, 2) + ' pp'); }
  // Texto + clase de cada celda del encabezado, con los MISMOS formatos que el template Jinja.
  function qpSegCells(st) {
    return {
      n: st.n === st.total ? '(' + st.total + ')' : '(' + st.n + ' de ' + st.total + ')',
      dprice: { text: st.dprice == null ? '—' : fmt(st.dprice * 100, 2) + '%', cls: (st.dprice || 0) >= 0 ? 'px-up' : 'px-down' },
      cup: (st.cup != null && st.cup > 0.0001) ? '✂ cupones +' + fmt(st.cup * 100, 2) + '%' : '',
      dtir: { text: pp(st.dtir), cls: (st.dtir || 0) <= 0 ? 'px-up' : 'px-down' },
      dtem: { text: pp(st.dtem), cls: (st.dtem || 0) <= 0 ? 'px-up' : 'px-down' },
      tir: st.tir == null ? '—' : fmt(st.tir * 100, 1) + '%',
      tem: st.tem == null ? '—' : fmt(st.tem * 100, 2) + '%',
      dur: st.dur == null ? '—' : fmt(st.dur, 2)
    };
  }
  window.qpSegStats = qpSegStats;
  window.qpSegCells = qpSegCells;
  if (typeof document === 'undefined') return;                      // harness de Node
  function load() { try { return JSON.parse(localStorage.getItem(KEY) || '{}') || {}; } catch (e) { return {}; } }
  function save(all) { try { localStorage.setItem(KEY, JSON.stringify(all)); } catch (e) { /* Safari con cookies bloqueadas */ } }
  function rowsOf(tb) {
    var trs = tb.querySelectorAll('tr[data-code]'), out = [];
    for (var i = 0; i < trs.length; i++) {
      var d = trs[i].dataset;
      out.push({ code: d.code, dprice: num(d.dprice), dtir: num(d.dtir), dtem: num(d.dtem), cup: num(d.cup),
                 tir1: num(d.tir1), tem1: num(d.tem1), dur: num(d.dur) });
    }
    return out;
  }
  function setCell(tb, sel, v) {
    var td = tb.querySelector(sel);
    if (!td) return;
    var span = td.querySelector('.sem-v');
    if (typeof v === 'string') { (span || td).textContent = v; return; }
    (span || td).textContent = v.text;
    td.classList.remove('px-up', 'px-down');
    td.classList.add(v.cls);
  }
  function apply(tb) {
    var seg = tb.getAttribute('data-seg'), excl = load()[seg] || [];
    var ex = {}; for (var i = 0; i < excl.length; i++) ex[excl[i]] = true;
    var trs = tb.querySelectorAll('tr[data-code]');
    for (var j = 0; j < trs.length; j++) {
      var off = !!ex[trs[j].dataset.code], chk = trs[j].querySelector('.sem-chk');
      if (chk) chk.checked = !off;
      trs[j].classList.toggle('sem-off', off);
    }
    var ms = tb.querySelectorAll('.sem-m');
    for (var k = 0; k < ms.length; k++) ms[k].classList.toggle('sem-excl', !!ex[ms[k].dataset.m]);
    var st = qpSegStats(rowsOf(tb), excl), c = qpSegCells(st);
    setCell(tb, '.sem-c-n', c.n);
    setCell(tb, '.sem-c-dprice', c.dprice); setCell(tb, '.sem-c-dtir', c.dtir); setCell(tb, '.sem-c-dtem', c.dtem);
    setCell(tb, '.sem-c-tir', c.tir); setCell(tb, '.sem-c-tem', c.tem); setCell(tb, '.sem-c-dur', c.dur);
    var cup = tb.querySelector('.sem-c-cup');
    if (cup) { cup.textContent = c.cup; cup.style.display = c.cup ? '' : 'none'; }
    var nEl = tb.querySelector('.sem-c-n');
    if (nEl) nEl.classList.toggle('sem-n-excl', st.n !== st.total);
    var all = tb.querySelector('.sem-all');
    if (all) all.style.display = st.n !== st.total ? '' : 'none';
  }
  function applyAll(root) {
    var tbs = (root && root.querySelectorAll ? root : document).querySelectorAll('tbody[data-seg]');
    for (var i = 0; i < tbs.length; i++) apply(tbs[i]);
  }
  function setExcl(tb, list) {
    var all = load(), seg = tb.getAttribute('data-seg');
    if (list.length) all[seg] = list; else delete all[seg];
    save(all);
    apply(tb);
  }
  document.body.addEventListener('change', function (evt) {
    var chk = evt.target;
    if (!chk || !chk.classList || !chk.classList.contains('sem-chk')) return;
    var tb = chk.closest('tbody[data-seg]'), tr = chk.closest('tr[data-code]');
    if (!tb || !tr) return;
    var code = tr.dataset.code, list = (load()[tb.getAttribute('data-seg')] || []).filter(function (c) { return c !== code; });
    if (!chk.checked) list.push(code);
    setExcl(tb, list);
  });
  document.body.addEventListener('click', function (evt) {
    var btn = evt.target.closest && evt.target.closest('.sem-all');
    if (!btn) return;
    var tb = btn.closest('tbody[data-seg]');
    if (tb) setExcl(tb, []);
  });
  document.body.addEventListener('htmx:afterSwap', function (evt) {
    if (evt.detail && evt.detail.target) applyAll(evt.detail.target);
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', function () { applyAll(document); });
  else applyAll(document);
})();

// ── Curvas: what-if del Last (19/11) ──────────────────────────────────────
// Click en el Last de una fila → input; Enter / salir del campo = probar ese
// precio. El server valúa (GET /curves/whatif: misma ficha, pata y liquidación
// que la fila; cacheado por precio) y acá se PINTA sobre la fila: precio, TIR,
// TNA, TEM, duration, paridad, margen y Δ bps contra el mercado, en verde /
// rojo según suba o baje el precio. La tabla sigue en vivo: tras cada swap se
// re-aplica (el HTML del server no cambia: el memo por fila se conserva) y
// mientras se está tipeando la tabla NO se swapea (se perdería el foco). El
// gráfico de abajo recibe los puntos por el evento `cv-whatif` (charts.js).
// Vacío o el mismo precio de mercado = quita el what-if.
(function () {
  var wi = {};                 // code -> { txt, m }  (m = respuesta del server | null)
  var editing = false, gen = 0;
  var CELLS = ['c-last', 'c-dy', 'c-dur', 'c-tir', 'c-tna', 'c-tem', 'c-par', 'c-mar'];

  function box() { return document.getElementById('curve-table'); }
  function tbl() { return document.getElementById('curve-tbl'); }
  function num(txt) {
    var s = String(txt == null ? '' : txt).replace(/[%\s]/g, '').replace(/\./g, '').replace(',', '.');
    var v = parseFloat(s);
    return isNaN(v) ? null : v;
  }
  function cell(tr, cls) { return tr.querySelector('td.' + cls); }
  function val(name) {
    var el = document.querySelector('.curves [name="' + name + '"]');
    return el ? el.value : '';
  }
  function bps(d) {
    var s = Math.abs(d).toFixed(1).replace('.', ',');
    return (d > 0 ? '+' : (d < 0 ? '−' : '')) + s;
  }
  // HTML original (mercado) de las celdas que el what-if pisa, por fila del DOM.
  function guardar(tr) {
    if (tr.__orig) return tr.__orig;
    var o = {};
    for (var i = 0; i < CELLS.length; i++) {
      var td = cell(tr, CELLS[i]);
      if (td) o[CELLS[i]] = { html: td.innerHTML, cls: td.className, title: td.getAttribute('title') };
    }
    tr.__orig = o;
    return o;
  }
  function restaurar(tr) {
    var o = tr.__orig;
    if (!o) return;
    for (var k in o) {
      var td = cell(tr, k);
      if (!td) continue;
      td.innerHTML = o[k].html; td.className = o[k].cls;
      td.removeAttribute('data-noflash');
      if (o[k].title == null) td.removeAttribute('title'); else td.setAttribute('title', o[k].title);
    }
    tr.__orig = null;
    tr.classList.remove('wi-row');
  }
  function poner(td, txt, dir, title) {
    td.textContent = txt;
    td.classList.remove('px-up', 'px-down', 'px-flat', 'wi-err');
    td.classList.add('wi-cell');
    if (dir) td.classList.add(dir);
    td.setAttribute('data-noflash', '');
    if (title) td.setAttribute('title', title);
  }
  function pintar(tr, w) {
    var o = guardar(tr), last = cell(tr, 'c-last');
    if (!last || last.querySelector('input')) return;
    var mktTxt = o['c-last'] ? o['c-last'].html.replace(/<[^>]*>/g, '').trim() : '';
    var mkt = num(mktTxt), m = w.m;
    tr.classList.add('wi-row');
    if (m && m.error) {
      poner(last, w.txt, null, 'What-if: ' + m.error + ' · mercado ' + (mktTxt || '—'));
      last.classList.add('wi-err');
      return;
    }
    var px = m ? m.pxn : num(w.txt);
    // Color por el PRECIO: más caro que el mercado = verde, más barato = rojo.
    var dir = (mkt == null || px == null || px === mkt) ? null : (px > mkt ? 'px-up' : 'px-down');
    poner(last, m ? m.px : w.txt, dir, 'What-if · mercado ' + (mktTxt || '—') + ' · click para cambiar, vacío para volver');
    if (!m) return;
    var tirMkt = o['c-tir'] ? num(o['c-tir'].html.replace(/<[^>]*>/g, '')) : null;
    var set = { 'c-dur': m.dur, 'c-tir': m.tir, 'c-tem': m.tem, 'c-par': m.par, 'c-mar': m.mar };
    for (var k in set) { var td = cell(tr, k); if (td) poner(td, set[k], k === 'c-tir' ? dir : null, 'What-if a ' + m.px); }
    var tna = cell(tr, 'c-tna');
    if (tna) {
      poner(tna, m.tna, null, 'What-if a ' + m.px);
      if (m.tna_lbl) {
        var sp = document.createElement('span');
        sp.className = 'conv'; sp.style.cssText = 'color:var(--cyan);font-size:9.5px';
        sp.textContent = ' ' + m.tna_lbl; tna.appendChild(sp);
      }
    }
    var dy = cell(tr, 'c-dy');
    if (dy) {
      if (tirMkt != null && m.t != null) poner(dy, bps((m.t - tirMkt) * 100), dir, 'TIR what-if − TIR de mercado, en bps');
      else poner(dy, '—', null, 'Sin TIR de mercado para comparar');
    }
  }
  function filas() {
    var t = tbl();
    return (t && t.tBodies[0]) ? t.tBodies[0].rows : [];
  }
  function barra() {
    var bar = document.getElementById('cv-wi-bar'), n = document.getElementById('cv-wi-n');
    var c = Object.keys(wi).length;
    if (n) n.textContent = c;
    if (bar) bar.hidden = !c;
  }
  // Puntos para el gráfico: sólo what-if de bonos que están en la tabla y valúan.
  function emitir() {
    var pts = [], rs = filas();
    for (var i = 0; i < rs.length; i++) {
      var code = rs[i].dataset.code, w = code && wi[code];
      if (!w || !w.m || w.m.error || w.m.d == null || w.m.t == null) continue;
      var o = rs[i].__orig, mk = (o && o['c-tir']) ? num(o['c-tir'].html.replace(/<[^>]*>/g, '')) : null;
      pts.push({ c: code, d: w.m.d, t: w.m.t, px: w.m.px, tm: mk });
    }
    window.cvWhatif = pts;
    document.body.dispatchEvent(new CustomEvent('cv-whatif', { detail: { pts: pts } }));
  }
  function aplicar() {
    var rs = filas();
    for (var i = 0; i < rs.length; i++) {
      var code = rs[i].dataset.code;
      if (!code) continue;
      if (wi[code]) pintar(rs[i], wi[code]);
      else if (rs[i].__orig) restaurar(rs[i]);
    }
    barra();
    emitir();
  }
  function pedir() {
    var codes = Object.keys(wi), mine = ++gen;
    if (!codes.length) { aplicar(); return; }
    var q = 'curve=' + encodeURIComponent(val('curve')) + '&plazo=' + encodeURIComponent(val('plazo') || '24hs') +
            '&leg=' + encodeURIComponent(val('leg') || 'native');
    for (var i = 0; i < codes.length; i++) q += '&price_' + encodeURIComponent(codes[i]) + '=' + encodeURIComponent(wi[codes[i]].txt);
    fetch('/curves/whatif?' + q, { headers: { 'Accept': 'application/json' } })
      .then(function (r) { if (!r.ok) throw new Error('http ' + r.status); return r.json(); })
      .then(function (j) {
        if (mine !== gen) return;                    // llegó tarde: ya hay otro pedido
        var rows = (j && j.rows) || {};
        for (var c in wi) wi[c].m = rows[c] || { error: 'el bono no está en esta curva' };
        aplicar();
      })
      .catch(function () { /* sin red: queda el precio tipeado, sin métricas */ });
  }
  function refrescar() {
    var b = box();
    if (b && window.htmx) { b.__lastHtml = null; window.htmx.trigger(b, 'refresh'); }
  }
  function editar(td) {
    var tr = td.closest('tr'), code = tr && tr.dataset.code;
    if (!code || td.querySelector('input')) return;
    var o = guardar(tr);
    var mktTxt = o['c-last'].html.replace(/<[^>]*>/g, '').trim();
    var inp = document.createElement('input');
    inp.type = 'text'; inp.inputMode = 'decimal'; inp.autocomplete = 'off';
    inp.className = 'cell-edit cv-wi-inp';
    inp.value = wi[code] ? wi[code].txt : (mktTxt === '—' ? '' : mktTxt);
    td.textContent = ''; td.appendChild(inp);
    editing = true;
    var hecho = false;
    function cerrar(guardarlo) {
      if (hecho) return;
      hecho = true; editing = false;
      var v = inp.value.trim();
      if (inp.parentNode) inp.parentNode.removeChild(inp);
      if (guardarlo) {
        if (v === '' || v === mktTxt || (num(v) != null && num(v) === num(mktTxt))) delete wi[code];
        else if (!wi[code] || wi[code].txt !== v) wi[code] = { txt: v, m: null };
      }
      restaurar(tr);
      aplicar();
      if (guardarlo) pedir();
      refrescar();               // la tabla estuvo quieta mientras se tipeaba: ponerla al día
    }
    inp.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { e.preventDefault(); cerrar(true); }
      else if (e.key === 'Escape') { e.preventDefault(); cerrar(false); }
    });
    inp.addEventListener('blur', function () { cerrar(true); });
    inp.focus(); inp.select();
  }
  document.body.addEventListener('click', function (e) {
    var t = e.target;
    if (!t || !t.closest) return;
    if (t.id === 'cv-wi-clear') { wi = {}; gen++; aplicar(); return; }
    var td = t.closest('td.c-last');
    if (td && td.closest('#curve-tbl') && t.tagName !== 'INPUT') editar(td);
  });
  // Mientras se tipea: ni pedidos ni swaps de la tabla (el input se destruiría).
  document.body.addEventListener('htmx:beforeRequest', function (e) {
    if (editing && e.detail && e.detail.target === box()) e.preventDefault();
  });
  document.body.addEventListener('htmx:beforeSwap', function (e) {
    if (!editing || !e.detail || e.detail.target !== box()) return;
    e.detail.shouldSwap = false;
    e.detail.target.__lastHtml = null;     // el skip de swaps idénticos no debe darlo por aplicado
  });
  document.body.addEventListener('htmx:afterSwap', function (e) {
    var t = e.detail && e.detail.target;
    if (t && t.id === 'curve-table') aplicar();
  });
  // Cambió curva / plazo / pata: la valuación del what-if depende de los tres.
  document.body.addEventListener('change', function (e) {
    var n = e.target && e.target.name;
    if ((n === 'curve' || n === 'plazo' || n === 'leg') && e.target.closest && e.target.closest('.curves') &&
        document.getElementById('curve-table') && Object.keys(wi).length) pedir();
  });
})();

// ── Encabezado en una línea + tablas densas (10/12) ─────────────────────────
// El HTML de cada <tr> de Curvas / Mercado está memoizado por fila en el
// server y Mercado lo reemplaza por delta: nada de esto toca la fila. La
// plantilla de la TABLA pone clases (`tbl-dens`, `oc-N`, data-conv, data-oc),
// el CSS hace el resto y acá queda lo que necesita al usuario o a una fila
// que cambió:
//  1. «? Cómo se usa» (partials/_page_head.html, un <details>): Esc lo cierra
//     y devuelve el foco al botón.
//  2. Compacta / Cómoda: <html data-densidad="comoda"> (compacta = sin
//     atributo). Un script del encabezado lo pone ANTES de dibujar la tabla;
//     acá van el click, el guardado (localStorage `tbl_densidad`, que viaja a
//     /prefs con el resto) y la re-medida de los anchos congelados, porque el
//     padding horizontal cambia con la densidad.
//  3. Convención de la TNA como tooltip de la celda: el <span class="conv">
//     sigue en la fila, oculto por CSS; el `title` se pone recién al pasar el
//     mouse (cero trabajo por swap).
//  4. Columnas que la tabla ocultó por vacías: si una fila trae dato (delta
//     de Mercado, what-if de Curvas) la columna vuelve con `ver-N` en el PADRE
//     de la tabla — sin id, htmx no le repone los atributos al asentar el
//     swap — y el aviso del pie se actualiza.
//  5. `yvColsOcultas(table)`: las columnas que no se ven, para que ⧉ copie lo
//     mismo que baja el CSV.
// Funciones en `window.yvTablas` para tests/ui_pages_harness.cjs.
(function () {
  var KEY = 'tbl_densidad';
  var root = document.documentElement;

  // 1 ─ ayuda de la pantalla
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape' || !e.target || !e.target.closest) return;
    var d = e.target.closest('details.ph-help');
    if (!d || !d.open) return;
    d.open = false;
    var s = d.querySelector('summary');
    if (s && s.focus) s.focus();
  });

  // 2 ─ densidad de las tablas
  function leer() { try { return localStorage.getItem(KEY); } catch (e) { return null; } }
  function actual() { return root.getAttribute('data-densidad') === 'comoda' ? 'comoda' : 'compacta'; }
  function marcar() {
    var v = actual(), bs = document.querySelectorAll('[data-dens-set]');
    for (var i = 0; i < bs.length; i++) {
      bs[i].setAttribute('aria-pressed', bs[i].getAttribute('data-dens-set') === v ? 'true' : 'false');
    }
  }
  // Los anchos de columna congelados se midieron con el padding de la otra
  // densidad: se olvidan y se miden de nuevo (una vez, al cambiar).
  function remedir() {
    var a = window.__anchosCol;
    if (!a) return;
    for (var k in a._memo) { if (Object.prototype.hasOwnProperty.call(a._memo, k)) delete a._memo[k]; }
    a.todas(document);
  }
  function poner(v, guardar) {
    v = v === 'comoda' ? 'comoda' : 'compacta';
    var cambia = actual() !== v;
    if (v === 'comoda') root.setAttribute('data-densidad', 'comoda'); else root.removeAttribute('data-densidad');
    if (guardar) {
      try { localStorage.setItem(KEY, v); } catch (e) { /* storage bloqueado: vale para esta página */ }
      if (window.yvPrefsPush) window.yvPrefsPush();
    }
    marcar();
    if (cambia) remedir();
    return cambia;
  }
  // Lo guardado manda sobre lo que hay: otra pestaña, o una PC nueva donde
  // /prefs completa el localStorage un rato después de cargar la página.
  function sincronizar() {
    var v = leer();
    if (v && v !== actual()) poner(v, false); else marcar();
  }
  document.addEventListener('click', function (e) {
    var b = e.target && e.target.closest && e.target.closest('[data-dens-set]');
    if (b) poner(b.getAttribute('data-dens-set'), true);
  });
  sincronizar();
  setTimeout(sincronizar, 1500);
  setTimeout(sincronizar, 6000);
  document.addEventListener('visibilitychange', function () { if (!document.hidden) sincronizar(); });

  // 3 ─ convención de la TNA de cada bono, como tooltip
  document.addEventListener('mouseover', function (e) {
    var td = e.target && e.target.closest && e.target.closest('td.c-tna');
    if (!td || td.getAttribute('title')) return;
    var sp = td.querySelector('.conv');
    var t = sp ? (sp.textContent || '').trim() : '';
    if (t) td.setAttribute('title', 'Convención de la TNA: ' + t);
  });

  // 4 ─ columnas ocultas por vacías que reciben dato
  function vacio(t) {
    t = (t == null ? '' : String(t)).replace(/\s+/g, '');
    return t === '' || t === '—' || t === '·' || t === '-';
  }
  // data-oc = "10:5D %;21,22,23,24:MAE" → [{ cols: [10], nombre: '5D %' }, …].
  // La primera columna de cada grupo es la que se vigila; las demás vuelven con ella.
  function grupos(spec) {
    var out = [], ps = String(spec || '').split(';');
    for (var i = 0; i < ps.length; i++) {
      var k = ps[i].indexOf(':');
      if (k < 0) continue;
      var cs = ps[i].slice(0, k).split(','), ns = [];
      for (var j = 0; j < cs.length; j++) { var n = parseInt(cs[j], 10); if (n > 0) ns.push(n); }
      if (ns.length) out.push({ cols: ns, nombre: ps[i].slice(k + 1).trim() });
    }
    return out;
  }
  function nota(tbl, quedan) {
    var card = tbl.closest ? tbl.closest('.card') : null;
    var n = card && card.querySelector ? card.querySelector('[data-oc-nota]') : null;
    if (!n) return;
    if (!quedan.length) { n.hidden = true; return; }
    n.textContent = quedan.join(' y ') + (quedan.length > 1 ? ' ocultas: ' : ' oculta: ') + (n.getAttribute('data-oc-suf') || '');
  }
  function revisar(tbl) {
    if (!tbl || !tbl.getAttribute) return false;
    var spec = tbl.getAttribute('data-oc');
    if (!spec) return false;
    var p = tbl.parentNode, body = tbl.tBodies && tbl.tBodies[0];
    if (!p || !p.classList || !body) return false;
    var gs = grupos(spec), rows = body.rows, quedan = [], cambio = false;
    for (var g = 0; g < gs.length; g++) {
      var c0 = gs[g].cols[0];
      if (!tbl.classList.contains('oc-' + c0) || p.classList.contains('ver-' + c0)) continue;   // no está oculta
      var hay = false;
      for (var r = 0; r < rows.length && !hay; r++) {
        var c = rows[r].cells[c0 - 1];
        if (c && !vacio(c.textContent)) hay = true;
      }
      if (!hay) { quedan.push(gs[g].nombre); continue; }
      for (var j = 0; j < gs[g].cols.length; j++) p.classList.add('ver-' + gs[g].cols[j]);
      cambio = true;
    }
    if (!cambio) return false;
    nota(tbl, quedan);
    // La columna que vuelve entra a los anchos congelados: no tenía ancho
    // guardado (estaba oculta al medir) y `congelar` la mide (`faltaAncho`).
    if (window.__anchosCol) window.__anchosCol.congelar(tbl);
    return true;
  }
  if (document.body) {
    document.body.addEventListener('tables:delta', function (e) { revisar(e.detail && e.detail.table); });
    // el what-if de Curvas pinta sobre la fila después de cada swap y avisa con este evento
    document.body.addEventListener('cv-whatif', function () { revisar(document.getElementById('curve-tbl')); });
  }

  // 5 ─ columnas que no se ven, para «copiar tabla» (⧉)
  // { n: columnas de la cabecera, idx: { índice: true } } o null si se ven
  // todas. Sólo con una cabecera de UNA fila sin colspan (si no, el índice de
  // la celda no es el de la columna y se copia todo, como siempre).
  window.yvColsOcultas = function (table) {
    var head = (table && table.tHead && table.tHead.rows.length === 1) ? table.tHead.rows[0] : null;
    if (!head || !window.getComputedStyle) return null;
    var idx = {}, alguna = false;
    for (var i = 0; i < head.cells.length; i++) {
      var c = head.cells[i], d = '';
      if (c.colSpan > 1) return null;
      try { d = window.getComputedStyle(c).display; } catch (e) { d = ''; }
      if (d === 'none') { idx[i] = true; alguna = true; }
    }
    return alguna ? { n: head.cells.length, idx: idx } : null;
  };

  window.yvTablas = { vacio: vacio, grupos: grupos, revisar: revisar, densidad: poner, actual: actual, sincronizar: sincronizar };
})();

