/* Funciones custom del add-in OMS Bonos (runtime compartido con el taskpane).
 *
 * Motor: UNA sola conexión por libro — sondea /excel/v1/seq (entero plano)
 * cada 1 s y sólo cuando la secuencia avanzó baja /excel/v1/snapshot; todas
 * las celdas suscritas se actualizan en batch desde ese único snapshot. Mismo
 * patrón seq→refresh que la web (static/js/app.js). Vanilla JS, sin libs.
 *
 * Desde v29 el snapshot se baja POR DIFERENCIAS: el primero viene completo y
 * los siguientes piden `?since=<seq>&ts=<ts>` (la base que ya tenemos); el
 * server manda sólo las filas que cambiaron y las secciones chicas que
 * cambiaron, y acá se fusionan (snapFusionar). Si la base no le sirve al
 * server, responde el completo de siempre.
 */
/* global CustomFunctions, Office, OfficeRuntime, Excel */
"use strict";

// Sello de build: OMS.PING() lo devuelve. Sirve para confirmar que Excel cargó
// el functions.js ACTUAL y no una copia vieja cacheada (la causa #1 del #¡VALOR!
// que no se va con los reinstalar). Subir esta fecha en cada cambio del add-in.
// Versión corta: viaja en el header X-OMS-Build de cada pedido, así el server
// (pantalla Salud de la app) sabe QUÉ versión del complemento tiene cada Excel
// conectado y avisa cuando quedó una vieja en caché.
var OMS_BUILD = "v29 · 2026-12-10 (el complemento baja sólo lo que cambió: después del primer snapshot pide las cotizaciones que se movieron desde el anterior y las suma a lo que ya tiene — unos pocos KB por sondeo en vez de las ~2.000 especies cada vez; cada 5 minutos vuelve a bajar todo por las dudas. Antes v28: diagnóstico: cada pedido lleva la versión del complemento y la pantalla Salud de la app dice si hay un Excel conectado, con qué versión y cuándo fue el último cálculo; OMS.PING() muestra además a qué servidor apunta este Excel. Antes v27: las funciones de cálculo — OMS.TIREA / PRECIO / TNA / MARGEN / DURATION / TR / CASHFLOW — ya no pueden quedar en #OCUPADO: cada pedido tiene plazo, se reintenta solo una vez y si tampoco responde la celda muestra el motivo; un pedido colgado ya no deja trabada la misma fórmula hasta recargar el complemento. Antes v26: OMS.CASHFLOW: cuadro de flujos de la ficha en spill — fecha de cupón y de pago hábil, intereses, amortización, ajuste y total; 'cpn' / 'pmt' elige qué fecha va primero, 'pendientes' (por cobrar, default) / 'todos' (cronograma completo), plazo o fecha de liquidación, fechas como texto o serial de Excel, nominales opcionales para la columna Monto. Antes v25: OMS.MACRO EN VIVO: la celda se actualiza sola cuando la app refresca el dato del BCRA — a3500 / badlar / tamar / cer / uva / inflamom / tamar5 / badlar5 viajan en la sección 'macro' del snapshot, como OMS.FX('a3500'); ya no hace falta tocar la celda ni Ctrl+Alt+F9; fila MACRO|<serie> en la hoja OMS_DATA del modo cruda. Antes: OMS.TABLA('rofex_min') / ('futuros_min') = futuros minoristas, canal 'minorista'/'mayorista' en OMS.ROFEX; ayuda completa en el panel + botón Recalcular puntuales; OMS.FX('a3500') = A3500 OFICIAL con 'a3500_fecha' / 'a3500_ant' / 'a3500_var', 'cierre' = cierre anterior del mayorista del feed; OMS.DURATION; OMS.VENCIMIENTO; OMS.MARGEN; poller con timeout hasta el cuerpo, un sondeo en vuelo con backoff, refresco cada 30 s)";
var OMS_V = OMS_BUILD.split(" ")[0];

// Telemetría al log del server — activa donde window.OMS_BEACON esté definida:
// functions.html (runtime clásico headless, p=functions) y taskpane.html
// (runtime compartido, p=shared). Jamás tira.
function _beacon(st, d) {
  try {
    if (typeof window !== "undefined" && window.OMS_BEACON) { window.OMS_BEACON(st, d); }
  } catch (e) { /* noop */ }
}

// ── Motor de datos compartido ────────────────────────────────────────────────
var OMSFeed = (function () {
  var POLL_MS = 1000;
  // Refresco máximo por TIEMPO aunque el seq no avance: la salud del feed y
  // los pollers MAE no mueven el seq del store (sólo el feed BYMA lo hace),
  // así que con seq quieto el add-in se quedaba con precios y estado viejos
  // para siempre. El snapshot está cacheado en el server: cuesta ~nada.
  var MAX_AGE_MS = 30000;
  var SEQ_TIMEOUT_MS = 8000;      // un sondeo colgado no puede acumular otros
  var SNAP_TIMEOUT_MS = 20000;
  var BACKOFF_MAX_MS = 30000;
  // Snapshot por diferencias (v29): cada tanto se vuelve a bajar TODO aunque
  // los deltas vengan bien — red de seguridad por si alguno se aplicó mal.
  var FULL_EVERY_MS = 5 * 60 * 1000;
  var token = "";
  var snap = null;        // snapshot vigente: el último completo + los deltas fusionados
  var lastSeq = null;
  var lastTs = null;      // `ts` de ese snapshot: con `seq` es la base del próximo delta
  var lastSnapAt = 0;     // Date.now() del último snapshot bajado (completo o delta)
  var lastFullAt = 0;     // Date.now() del último snapshot COMPLETO
  var pedirCompleto = false;   // el próximo pedido va sin `since` (un delta no correspondía)
  var timer = null;
  var status = "off";     // off | live | idle | stale | down | auth | error
  var sinks = [];         // callbacks (celdas + taskpane)
  var lastErr = "";       // detalle del último error de red (para el beacon)
  var beaconed = {};      // estados ya reportados (1 beacon por estado y vida)
  var inflight = false;   // UN solo sondeo en vuelo (antes: uno nuevo por tick)
  var errs = 0;           // errores seguidos → backoff exponencial
  var nextTryAt = 0;

  // fetch con plazo que cubre el request ENTERO, cuerpo incluido: la carrera
  // contra el timeout envuelve fetch + text()/json(). La versión anterior
  // cortaba el timer al llegar los headers, y un cuerpo que nunca terminaba
  // (proxy / WebView2 colgado a mitad de la respuesta) dejaba el sondeo "en
  // vuelo" para siempre → el poller no volvía a pedir nada (auditoría R09).
  // AbortController donde existe (WebView2); un runtime viejo sin él también
  // corta la espera (el request queda huérfano pero el poller sigue).
  // Resuelve {auth: true} ante 401, si no {body: <texto | JSON>}.
  function fetchBody(url, ms, kind) {
    var ctrl = (typeof AbortController !== "undefined") ? new AbortController() : null;
    var opts = { headers: headers(), cache: "no-store" };
    if (ctrl) { opts.signal = ctrl.signal; }
    var tm = null;
    var guard = new Promise(function (_resolve, reject) {
      tm = setTimeout(function () {
        try { if (ctrl) { ctrl.abort(); } } catch (e) { /* noop */ }
        reject(new Error("timeout " + ms + " ms: " + url));
      }, ms);
    });
    var work = fetch(url, opts).then(function (r) {
      if (r.status === 401) { return { auth: true }; }
      if (!r.ok) { throw new Error("http " + r.status); }
      return (kind === "json" ? r.json() : r.text()).then(function (body) { return { body: body }; });
    });
    return Promise.race([work, guard]).then(function (v) {
      clearTimeout(tm); return v;
    }, function (e) {
      clearTimeout(tm); throw e;
    });
  }

  function getTokenSync() { return token; }

  // Token embebido en la URL de la página (?token=… del manifest per-usuario).
  // Con el runtime COMPARTIDO (manifest 1.2) el token del panel ya es la misma
  // instancia de OMSFeed que usan las celdas, así que esto es sólo el arranque
  // sin panel abierto. En el modelo clásico (manifests viejos, functions.html
  // headless) sigue siendo la fuente MÁS confiable: ese runtime es SEPARADO
  // del panel y OfficeRuntime.storage no siempre le comparte el token.
  var _urlToken = null;
  function urlToken() {
    if (_urlToken !== null) { return _urlToken; }
    _urlToken = "";
    try {
      var m = (window.location.search || "").match(/[?&]token=([^&]+)/);
      if (m) { _urlToken = decodeURIComponent(m[1]); }
    } catch (e) { /* noop */ }
    return _urlToken;
  }

  function loadToken() {
    return new Promise(function (resolve) {
      var done = false;
      function fin() { if (!done) { done = true; resolve(token); } }
      // 1) URL de la página (manifest per-usuario) — determinístico.
      var ut = urlToken();
      if (ut) { token = ut; fin(); return; }
      // 2) OfficeRuntime.storage (compartido cuando el build lo soporta).
      // 3) localStorage de fallback (mismo origen).
      function fromLS() {
        try { token = window.localStorage.getItem("oms_token") || token; } catch (e) { /* noop */ }
      }
      // OfficeRuntime.storage puede COLGARSE en algunas builds (la promise no
      // resuelve nunca) y como tick() espera loadToken(), eso frenaba TODO el
      // poll del feed sin error visible → tope de 1,5 s y seguimos con lo que
      // haya (URL / localStorage).
      var guard = setTimeout(function () { fromLS(); fin(); }, 1500);
      try {
        OfficeRuntime.storage.getItem("oms_token").then(function (t) {
          clearTimeout(guard);
          if (t) { token = t; } else { fromLS(); }
          fin();
        }, function () { clearTimeout(guard); fromLS(); fin(); });
      } catch (e) {
        clearTimeout(guard);
        fromLS();
        fin();
      }
    });
  }

  function setToken(t) {
    token = (t || "").trim();
    try { OfficeRuntime.storage.setItem("oms_token", token); } catch (e) { /* noop */ }
    try { window.localStorage.setItem("oms_token", token); } catch (e) { /* noop */ }
    snap = null; lastSeq = null; lastTs = null;   // fuerza re-fetch (completo) con el token nuevo
    tick();
  }

  function headers() { return { "X-OMS-Token": token, "X-OMS-Build": OMS_V }; }

  function notify() {
    // La PRIMERA vez que el feed pisa cada estado lo reporta al server (live/
    // idle/auth/error una vez por vida del runtime, no por tick): con eso el
    // log muestra si este runtime llegó a datos o dónde quedó trabado.
    if (!beaconed[status]) {
      beaconed[status] = 1;
      _beacon("feed-" + status,
              status === "error" ? lastErr : (lastSeq != null ? "seq " + lastSeq : ""));
    }
    for (var i = 0; i < sinks.length; i++) {
      try { sinks[i](snap, status); } catch (e) { /* una celda rota no frena al resto */ }
    }
  }

  // Estado a partir del flag que manda /excel/v1/seq ("<seq>" o "<seq> stale"
  // / "<seq> down") y de la salud que viaja en el snapshot. "stale"/"down"
  // pisan a live/idle: puede haber snapshot nuevo con precios BYMA viejos.
  function healthStatus(flag, data, avanzo) {
    if (flag === "down") { return "down"; }
    if (flag === "stale" || (data && data.health && data.health.warn)) { return "stale"; }
    return avanzo ? "live" : "idle";
  }

  // Base del próximo pedido: {seq, ts} del snapshot que tenemos, o null si
  // toca bajarlo completo (primer sondeo, server sin `ts`, un delta que no
  // correspondía, o el completo periódico de seguridad).
  function baseDelta() {
    if (snap === null || pedirCompleto) { return null; }
    if (typeof lastSeq !== "number" || typeof lastTs !== "number") { return null; }
    if ((Date.now() - lastFullAt) >= FULL_EVERY_MS) { return null; }
    return { seq: lastSeq, ts: lastTs };
  }

  function snapUrl(base) {
    return "/excel/v1/snapshot" +
      (base ? "?since=" + base.seq + "&ts=" + encodeURIComponent(String(base.ts)) : "");
  }

  // Aplica una respuesta de /excel/v1/snapshot. Completa (sin "delta": el
  // server no pudo o no quiso responder por diferencias, o no se le pidió):
  // reemplaza todo. Delta: se fusiona SÓLO si su base es exactamente el
  // snapshot que tenemos ahora. Devuelve false si no se aplicó nada.
  function recibir(data, base) {
    if (data.delta === true) {
      if (snap === null || data.base !== lastSeq || data.base_ts !== lastTs) {
        // No es continuación de lo nuestro. Si lo nuestro no cambió mientras
        // el pedido viajaba (no hubo un rescate one-shot en el medio), el
        // server respondió otra base: el próximo pedido va completo.
        if (!base || (base.seq === lastSeq && base.ts === lastTs)) { pedirCompleto = true; }
        return false;
      }
      var fusion;
      try { fusion = snapFusionar(snap, data); }
      catch (e) { pedirCompleto = true; return false; }    // no se pudo fusionar: se baja entero
      snap = fusion;
    } else {
      snap = data; lastFullAt = Date.now(); pedirCompleto = false;
    }
    lastSeq = snap.seq; lastTs = snap.ts; lastSnapAt = Date.now();
    return true;
  }

  function tick() {
    if (inflight) { return; }                              // ya hay un sondeo en vuelo
    if (errs > 0 && Date.now() < nextTryAt) { return; }    // backoff tras errores
    inflight = true;
    function done() { inflight = false; }
    loadToken().then(function () {
      if (!token) { status = "auth"; notify(); return null; }
      return fetchBody("/excel/v1/seq", SEQ_TIMEOUT_MS, "text")
        .then(function (res) {
          if (res.auth) { status = "auth"; notify(); return null; }
          var parts = String(res.body).trim().split(/\s+/);
          var s = parseInt(parts[0], 10);
          var flag = parts[1] || "";
          var fresco = snap !== null && s === lastSeq && (Date.now() - lastSnapAt) < MAX_AGE_MS;
          if (fresco) {
            status = healthStatus(flag, snap, false);
            notify(); return null;
          }
          var avanzo = (lastSeq === null) || (s !== lastSeq);
          var base = baseDelta();
          return fetchBody(snapUrl(base), SNAP_TIMEOUT_MS, "json")
            .then(function (res2) {
              if (res2.auth) { status = "auth"; notify(); return null; }
              var data = res2.body;
              if (!data) { return null; }
              if (!recibir(data, base)) { return null; }   // delta ajeno: el próximo sondeo lo resuelve
              // La salud se lee del snapshot FUSIONADO: un delta no repite la
              // sección `health` si no cambió.
              status = healthStatus(flag, snap, avanzo);
              notify();
              return null;
            });
        });
    }).then(function () {
      errs = 0;
    }, function (e) {
      errs += 1;
      nextTryAt = Date.now() + Math.min(BACKOFF_MAX_MS, POLL_MS * Math.pow(2, errs - 1));
      if (status !== "auth") { status = "error"; }
      lastErr = String((e && e.message) || e);
      notify();
    }).then(done, done);                                   // inflight se libera SIEMPRE
  }

  function start() {
    if (!timer) { timer = setInterval(tick, POLL_MS); tick(); }
  }

  // Rescate one-shot: baja el snapshot por HTTP directo cuando una celda llegó
  // a su timeout sin datos (p. ej. el poller del runtime no arrancó — la causa
  // del #¡OCUPADO! eterno en algunas builds). Single-flight: N celdas en
  // timeout → 1 solo fetch; si funciona, inyecta el snapshot y notifica a
  // TODAS las suscripciones (el poller sigue reintentando por su lado). Con
  // el mismo plazo que el poller: antes no tenía ninguno y un rescate colgado
  // bloqueaba todos los rescates siguientes.
  var _oneshot = null;
  function oneshot() {
    if (_oneshot) { return _oneshot; }
    _oneshot = loadToken().then(function () {
      if (!token) { status = "auth"; notify(); return null; }
      return fetchBody("/excel/v1/snapshot", SNAP_TIMEOUT_MS, "json")
        .then(function (res) {
          if (res.auth) { status = "auth"; notify(); return null; }
          var data = res.body;
          if (data && recibir(data, null)) {               // sin `since`: siempre viene completo
            status = (data.health && data.health.warn) ? "stale" : "live";
            notify();
          }
          return data || null;
        });
    }).catch(function () { return null; }).then(function (d) { _oneshot = null; return d; });
    return _oneshot;
  }

  function subscribe(fn) {
    sinks.push(fn);
    start();
    if (snap !== null || status !== "off") {
      try { fn(snap, status); } catch (e) { /* noop */ }
    }
    return function () {
      var i = sinks.indexOf(fn);
      if (i >= 0) { sinks.splice(i, 1); }
    };
  }

  return { subscribe: subscribe, setToken: setToken, loadToken: loadToken,
           getToken: getTokenSync, snapshot: function () { return snap; },
           status: function () { return status; }, tick: tick, oneshot: oneshot };
})();

// ── Fusión de un delta sobre el snapshot (v29) ───────────────────────────────
// `d` = respuesta de /excel/v1/snapshot?since=… con "delta": true. Trae:
//   quotes  {especie: {plazo: fila}}  sólo los símbolos que cambiaron
//   extras  {símbolo: fila}           ídem (índices y símbolos crudos)
//   <sección>                         las secciones chicas que cambiaron
//                                     (fx, futuros, cauciones, mae, …), enteras
//   drop    [sección, …]              las que dejaron de existir (p. ej. health)
// Cada FILA reemplaza a la anterior entera — no se mezclan campos: uno que
// pasó a no tener dato no viaja, y no puede quedar con el valor viejo.
// Pura: devuelve un snapshot NUEVO y no toca `base` (copia sólo lo que cambia:
// el objeto de arriba, `quotes` / `extras` y la especie que recibió una fila;
// el resto se comparte). Quien se quedó con el snapshot anterior — la hoja
// cruda mientras escribe OMS_DATA — lo sigue viendo entero y con su `seq`.
// La prueba el harness en Node.
var DELTA_META = { seq: 1, ts: 1, delta: 1, base: 1, base_ts: 1, quotes: 1, extras: 1, drop: 1 };

function snapFusionar(base, d) {
  var own = Object.prototype.hasOwnProperty;
  function copia(o) {
    var c = {}, key;
    for (key in o) { if (own.call(o, key) && key !== "__proto__") { c[key] = o[key]; } }
    return c;
  }
  var q = d.quotes || {}, x = d.extras || {}, drop = d.drop || [];
  var out = copia(base);
  var code, plazo, k, i, dst;
  out.quotes = copia(base.quotes || {});
  out.extras = copia(base.extras || {});
  for (code in q) {
    if (!own.call(q, code) || code === "__proto__") { continue; }
    dst = out.quotes[code] = own.call(out.quotes, code) ? copia(out.quotes[code]) : {};
    for (plazo in q[code]) {
      if (own.call(q[code], plazo) && plazo !== "__proto__") { dst[plazo] = q[code][plazo]; }
    }
  }
  for (k in x) {
    if (own.call(x, k) && k !== "__proto__") { out.extras[k] = x[k]; }
  }
  for (k in d) {
    if (own.call(d, k) && !own.call(DELTA_META, k) && k !== "__proto__") { out[k] = d[k]; }
  }
  for (i = 0; i < drop.length; i++) {
    if (!own.call(DELTA_META, drop[i])) { delete out[drop[i]]; }
  }
  out.seq = d.seq; out.ts = d.ts;
  return out;
}

// ── Normalización de argumentos ──────────────────────────────────────────────
var FIELD_ALIASES = {
  "": "last", "last": "last", "ultimo": "last", "último": "last", "px": "last",
  "bid": "bid", "compra": "bid", "ask": "ask", "offer": "ask", "venta": "ask",
  "bid_size": "bid_size", "volbid": "bid_size", "ask_size": "ask_size", "volask": "ask_size",
  "last_size": "last_size", "open": "open", "apertura": "open",
  "close": "close", "cierre": "close", "close_date": "close_date", "fechacierre": "close_date",
  "high": "high", "max": "high", "low": "low", "min": "low",
  "vol": "vol", "volumen": "vol", "monto": "vol", "nominal": "nominal", "nominales": "nominal",
  "trades": "trades", "operaciones": "trades", "vwap": "vwap",
  "var": "var", "variacion": "var", "variación": "var", "last_ts": "last_ts", "hora": "last_ts",
  "oi": "oi", "interes_abierto": "oi", "interés_abierto": "oi"
};
var MAE_FIELDS = {
  "last": "last", "close": "close", "var": "var_pct", "vol": "volumen",
  "nominal": "volumen", "monto": "monto", "high": "max", "low": "min",
  "plazo": "plazo", "moneda": "moneda", "segmento": "segmento"
};

function normField(campo) {
  var k = String(campo == null ? "" : campo).trim().toLowerCase();
  return FIELD_ALIASES[k] || k;
}

function normPlazo(plazo) {
  var p = String(plazo == null ? "" : plazo).trim().toLowerCase();
  if (p === "" || p === "24" || p === "24hs" || p === "48" || p === "48hs" ||
      p === "t1" || p === "t+1" || p === "t2" || p === "t+2") { return "24hs"; }
  if (p === "ci" || p === "0" || p === "t0" || p === "t+0" || p === "contado") { return "CI"; }
  return "24hs";
}

function naError(msg) {
  return new CustomFunctions.Error(CustomFunctions.ErrorCode.notAvailable, msg || "Sin dato");
}

// ── Getters contra el snapshot ───────────────────────────────────────────────
function quoteGet(s, especie, campo, plazo, mercado) {
  var code = String(especie || "").trim().toUpperCase();
  var f = normField(campo);
  var mkt = String(mercado || "byma").trim().toLowerCase();
  if (!code) { return naError("Especie vacía"); }
  if (mkt === "mae") {
    var m = (s.mae || {})[code] || (s.mae || {})[code.replace(/[CD]$/, "")];
    if (!m) { return naError("Sin dato MAE para " + code); }
    // Plazo EXPLÍCITO → fila de ese segmento (CI / 24hs). Antes se ignoraba y
    // pedir CI devolvía la fila default (mayor volumen = t+1) en silencio.
    if (plazo != null && String(plazo).trim() !== "") {
      var pn = normPlazo(plazo);
      var pp = (m.plazos || {})[pn];
      if (!pp) { return naError("Sin dato MAE " + pn + " para " + code); }
      m = pp;
    }
    var mv = m[MAE_FIELDS[f] || f];
    return mv == null ? "" : mv;
  }
  var q = (s.quotes || {})[code];
  var row = q ? q[normPlazo(plazo)] : null;
  if (!row) { row = (s.extras || {})[code]; }
  if (!row) { return naError("Sin dato para " + code); }
  var v = row[f];
  return v == null ? "" : v;
}

function fxGet(s, tipo) {
  var t = String(tipo || "").trim().toLowerCase();
  var fx = s.fx || {}, may = s.mayorista || {};
  if (t === "mep" || t === "usb") { return fx.mep == null ? "" : fx.mep; }
  if (t === "ccl" || t === "cable" || t === "usd") { return fx.ccl == null ? "" : fx.ccl; }
  if (t === "canje") { return fx.canje == null ? "" : fx.canje; }
  if (t === "mep_ci") { return fx.mep_ci == null ? "" : fx.mep_ci; }
  if (t === "ccl_ci") { return fx.ccl_ci == null ? "" : fx.ccl_ci; }
  if (t === "mayorista" || t === "oficial" || t === "siopel") { return may.last == null ? "" : may.last; }
  // A3500 OFICIAL (Com. BCRA, serie en memoria del server) — antes "a3500" era
  // el cierre anterior del mayorista del feed y no se movía cuando el BCRA
  // publicaba el dato del día. "cierre" conserva ese cierre del feed.
  var a35 = s.a3500 || {};
  if (t === "a3500") { return a35.last != null ? a35.last : (may.close == null ? "" : may.close); }
  if (t === "a3500_fecha") { var ser = isoToSerial(a35.date); return ser == null ? "" : ser; }
  if (t === "a3500_ant" || t === "a3500_anterior") { return a35.close == null ? "" : a35.close; }
  if (t === "a3500_var") { return a35.var_pct == null ? "" : a35.var_pct; }
  if (t === "cierre") { return may.close == null ? "" : may.close; }
  if (t === "mep_base") { return fx.mep_base || ""; }
  if (t === "ccl_base") { return fx.ccl_base || ""; }
  // Dólar BNA (Banco Nación): billete y divisa, compra / venta, con la fecha
  // del dato (serial de Excel). Sección `bna` del snapshot — la refresca un
  // poller horario del server, la celda se entera sola en el próximo tick.
  if (t.indexOf("bna") === 0) {
    var bna = s.bna || {};
    var bk = t.replace(/[\s\-\.]+/g, "_");
    if (bk === "bna" || bk === "bna_billete" || bk === "bna_billete_venta") { return bna.billete_venta == null ? "" : bna.billete_venta; }
    if (bk === "bna_billete_compra") { return bna.billete_compra == null ? "" : bna.billete_compra; }
    if (bk === "bna_divisa" || bk === "bna_divisa_venta") { return bna.divisa_venta == null ? "" : bna.divisa_venta; }
    if (bk === "bna_divisa_compra") { return bna.divisa_compra == null ? "" : bna.divisa_compra; }
    if (bk === "bna_fecha" || bk === "bna_billete_fecha") { var sb = isoToSerial(bna.billete_fecha); return sb == null ? "" : sb; }
    if (bk === "bna_divisa_fecha") { var sd = isoToSerial(bna.divisa_fecha); return sd == null ? "" : sd; }
  }
  return naError("Tipo desconocido: " + t);
}

// Canal de futuros: "may" / "mayorista" (default) · "min" / "minorista".
function futCanal(canal) {
  var c = String(canal == null ? "" : canal).trim().toLowerCase();
  return (c === "min" || c === "minorista") ? "min" : "may";
}

function rofexRow(s, contrato, canal) {
  var rows = ((s.futuros || {})[futCanal(canal)]) || [];
  if (typeof contrato === "number") { return rows[contrato - 1] || null; }
  var c = String(contrato || "").trim().toUpperCase();
  if (!c) { return null; }
  if (/^\d+$/.test(c)) { return rows[parseInt(c, 10) - 1] || null; }
  for (var i = 0; i < rows.length; i++) {
    if (rows[i].code.toUpperCase() === c || rows[i].label.toUpperCase() === c) { return rows[i]; }
  }
  return null;
}

function rofexGet(s, contrato, campo, canal) {
  var r = rofexRow(s, contrato, canal);
  if (!r) { return naError("Contrato no encontrado"); }
  var f = normField(campo);
  var map = { "last": "last", "bid": "bid", "ask": "offer", "close": "close",
              "var": "var_pct", "vol": "volume", "tna": "tna", "tem": "tem",
              "tea": "tea", "tir": "tea", "td": "td", "directo": "td",
              "dias": "dias", "vto": "vto",
              "label": "label", "code": "code", "tna_bid": "tna_bid", "tna_ask": "tna_offer",
              "oi": "oi", "bid_size": "bid_size", "ask_size": "offer_size" };
  var v = r[map[f] || f];
  return v == null ? "" : v;
}

function caucionGet(s, dias, campo, moneda) {
  var m = String(moneda || "ARS").trim().toUpperCase() === "USD" ? "USD" : "ARS";
  var rows = ((s.cauciones || {})[m]) || [];
  var n = parseInt(dias, 10);
  var row = null;
  for (var i = 0; i < rows.length; i++) { if (rows[i]._n === n) { row = rows[i]; break; } }
  if (!row) { return naError("Sin caución a " + dias + "D"); }
  var f = normField(campo);
  var map = { "last": "tasa", "tasa": "tasa", "bid": "bid", "ask": "offer",
              "close": "close", "var": "var", "vol": "volumen", "plazo": "plazo" };
  var v = row[map[f] || f];
  return v == null ? "" : v;
}

// ── Tablas (spill) ───────────────────────────────────────────────────────────
function nn(v) { return v == null ? "" : v; }

function tablaGet(s, panel, opcion) {
  var p = String(panel || "").trim().toLowerCase();
  var i, r, out;
  // "futuros" / "rofex" (canal en `opcion`, default mayorista) o el canal en el
  // nombre del panel: "rofex_min" / "futuros_min" (minorista), "rofex_may".
  var fut = /^(futuros|rofex)(?:[_ -]?(may|min|mayorista|minorista))?$/.exec(p);
  if (fut) {
    var rows = ((s.futuros || {})[futCanal(fut[2] || opcion)]) || [];
    out = [["Contrato", "Vto", "Días", "Últ", "Bid", "Ask", "Cierre", "Var %", "TNA", "TEM", "Directo", "Vol"]];
    for (i = 0; i < rows.length; i++) {
      r = rows[i];
      out.push([r.code, nn(r.vto), nn(r.dias), nn(r.last), nn(r.bid), nn(r.offer),
                nn(r.close), nn(r.var_pct), nn(r.tna), nn(r.tem), nn(r.td), nn(r.volume)]);
    }
    return out;
  }
  if (p === "cauciones") {
    var m = String(opcion || "ARS").trim().toUpperCase() === "USD" ? "USD" : "ARS";
    var crows = ((s.cauciones || {})[m]) || [];
    out = [["Plazo", "TNA", "Bid", "Ask", "Cierre", "Var (pp)", "Vol"]];
    for (i = 0; i < crows.length; i++) {
      r = crows[i];
      out.push([r.plazo, nn(r.tasa), nn(r.bid), nn(r.offer), nn(r.close), nn(r.var), nn(r.volumen)]);
    }
    return out;
  }
  if (p === "fx" || p === "dolares" || p === "dólares") {
    var fx = s.fx || {}, may = s.mayorista || {}, a35t = s.a3500 || {}, bnat = s.bna || {};
    var a35d = String(a35t.date || "");
    var dmy = function (iso) { var d = String(iso || ""); return d.length >= 10 ? d.slice(8, 10) + "/" + d.slice(5, 7) + "/" + d.slice(0, 4) : ""; };
    return [["Tipo", "Valor"],
            ["MEP", nn(fx.mep)], ["CCL", nn(fx.ccl)], ["Canje", nn(fx.canje)],
            ["MEP CI", nn(fx.mep_ci)], ["CCL CI", nn(fx.ccl_ci)],
            ["Mayorista", nn(may.last)], ["A3500 (cierre)", nn(a35t.last != null ? a35t.last : may.close)],
            ["A3500 fecha", dmy(a35d)],
            ["Mayorista (cierre feed)", nn(may.close)],
            ["BNA billete compra", nn(bnat.billete_compra)], ["BNA billete venta", nn(bnat.billete_venta)],
            ["BNA billete fecha", dmy(bnat.billete_fecha)],
            ["BNA divisa compra", nn(bnat.divisa_compra)], ["BNA divisa venta", nn(bnat.divisa_venta)],
            ["BNA divisa fecha", dmy(bnat.divisa_fecha)]];
  }
  if (p === "mae") {
    var mae = s.mae || {};
    out = [["Ticker", "Últ", "Cierre", "Var %", "Mín", "Máx", "VN", "Monto", "Plazo", "Moneda"]];
    var ks = Object.keys(mae).sort();
    for (i = 0; i < ks.length; i++) {
      r = mae[ks[i]];
      if (!r) { continue; }
      out.push([ks[i], nn(r.last), nn(r.close), nn(r.var_pct), nn(r.min), nn(r.max),
                nn(r.volumen), nn(r.monto), nn(r.plazo), nn(r.moneda)]);
    }
    return out;
  }
  if (p === "quotes" || p === "especies" || p === "cruda") {
    var plazo = opcion ? normPlazo(opcion) : null;
    var qs = s.quotes || {};
    out = [["Especie", "Plazo", "Últ", "Bid", "Ask", "Vol Bid", "Vol Ask",
            "Cierre", "F. cierre", "Var", "Vol $", "Nominal", "VWAP"]];
    var codes = Object.keys(qs).sort();
    for (i = 0; i < codes.length; i++) {
      var byPlazo = qs[codes[i]];
      var plazos = plazo ? [plazo] : Object.keys(byPlazo);
      for (var j = 0; j < plazos.length; j++) {
        r = byPlazo[plazos[j]];
        if (!r) { continue; }
        out.push([codes[i], plazos[j], nn(r.last), nn(r.bid), nn(r.ask), nn(r.bid_size),
                  nn(r.ask_size), nn(r.close), nn(r.close_date), nn(r.var), nn(r.vol),
                  nn(r.nominal), nn(r.vwap)]);
      }
    }
    return out;
  }
  return naError("Panel desconocido: " + p);
}

// ── Registro de funciones streaming ──────────────────────────────────────────
// Cada celda se suscribe al feed; en cada snapshot nuevo recalcula su valor y
// sólo pushea si cambió (evita repaints de celdas quietas).
var _celdaOkReportada = false;   // 1 beacon "celda-ok" por vida del runtime

function makeStreaming(nombre, getter) {
  return function () {
    var args = Array.prototype.slice.call(arguments);
    var invocation = args.pop();
    var lastPushed, got = false;
    // Si en 6 s no llegó ningún snapshot, ANTES de errorear se intenta un
    // snapshot one-shot por HTTP (si el poller del runtime no arrancó, esto
    // resuelve igual y alimenta a todas las celdas). Si tampoco, error LEGIBLE
    // con el motivo real — distinguiendo "runtime sin token" (manifest
    // universal instalado) de red/feed — en vez de #¡OCUPADO! eterno.
    var t = setTimeout(function () {
      if (got) { return; }
      _beacon("celda-timeout", nombre + "(" + String(args[0] == null ? "" : args[0]) +
              ") estado=" + OMSFeed.status());
      OMSFeed.oneshot().then(function (d) {
        if (got || d) { return; }          // la inyección ya resolvió via sink
        try {
          invocation.setResult(naError(!OMSFeed.getToken()
            ? "El runtime de funciones no tiene token: instalá el manifest “⬇ con token” de tu usuario desde /admin (el manifest universal no autentica las celdas en este Excel)"
            : "Sin datos del feed (estado: " + OMSFeed.status() + "). Revisá el token en " +
              "el panel YieldVertex y que el servidor esté corriendo."));
        } catch (e) { /* noop */ }
      });
    }, 6000);
    var un = OMSFeed.subscribe(function (s, status) {
      var v;
      if (status === "auth") {
        v = naError(OMSFeed.getToken()
          ? "Token de Excel inválido o deshabilitado (revisá /admin o el panel YieldVertex)"
          : "El runtime de funciones no tiene token: instalá el manifest “⬇ con token” de tu usuario desde /admin");
      } else if (!s) {
        return;                               // todavía sin primer snapshot
      } else {
        try { v = getter.apply(null, [s].concat(args)); }
        catch (e) { v = naError(String(e && e.message || e)); }
      }
      got = true;
      if (!_celdaOkReportada && typeof CustomFunctions !== "undefined" &&
          !(v instanceof CustomFunctions.Error)) {
        _celdaOkReportada = true;
        _beacon("celda-ok", nombre + "(" + String(args[0] == null ? "" : args[0]) + ")");
      }
      var key = JSON.stringify(v);
      if (key !== lastPushed) { lastPushed = key; invocation.setResult(v); }
    });
    invocation.onCanceled = function () { clearTimeout(t); if (un) { un(); } };
  };
}

// Las funciones de CÁLCULO son async CLÁSICAS: devuelven una Promise y Office
// espera el resultado. Es el MISMO camino (POST /excel/v1/calc) que el botón
// "Probar" del panel, que funciona siempre. El streaming quedó para los datos
// EN VIVO (QUOTE/TABLA/…): en algunas builds el runtime de funciones no logra
// sondear el feed y esas celdas quedan en #¡OCUPADO! — pero el cálculo puntual
// no depende del feed, sólo del POST, así que va por la vía confiable.
//
// `guard(fn)` sólo normaliza los throws SÍNCRONos (p. ej. calcItem valida y
// tira ValueError) a un CustomFunctions.Error → #N/A con motivo, en vez de
// #¡VALOR! sin mensaje. Los rechazos async ya salen como Error via calcField.
function guard(fn) {
  return function () {
    try {
      return Promise.resolve(fn.apply(null, arguments)).catch(function (e) {
        return Promise.reject(
          (typeof CustomFunctions !== "undefined" && e instanceof CustomFunctions.Error)
            ? e : naError(String((e && e.message) || e)));
      });
    } catch (e) {
      return Promise.reject(
        (typeof CustomFunctions !== "undefined" && e instanceof CustomFunctions.Error)
          ? e : naError(String((e && e.message) || e)));
    }
  };
}

// OMS.HIST: UNA promesa en vuelo por (serie, días) — un recálculo con 20 celdas
// HIST iguales hacía 20 fetches idénticos — y plazo total (el runtime headless
// no tiene forma de cortar un fetch colgado: la celda quedaba en #¡OCUPADO!).
var HIST_TIMEOUT_MS = 20000;
var histInflight = {};
function histFn(serie, dias) {
  var qs = dias ? ("?days=" + encodeURIComponent(dias)) : "";
  var k = String(serie || "").trim().toUpperCase() + "|" + (dias || "");
  if (histInflight[k]) return histInflight[k];
  var ctrl = (typeof AbortController !== "undefined") ? new AbortController() : null;
  var tm = null;
  var guard = new Promise(function (_resolve, reject) {
    tm = setTimeout(function () {
      try { if (ctrl) ctrl.abort(); } catch (e) { /* noop */ }
      reject(naError("Sin respuesta del server (HIST " + serie + ")"));
    }, HIST_TIMEOUT_MS);
  });
  var work = OMSFeed.loadToken().then(function (t) {
    var opts = { headers: { "X-OMS-Token": t, "X-OMS-Build": OMS_V }, cache: "no-store" };
    if (ctrl) opts.signal = ctrl.signal;
    return fetch("/excel/v1/hist/" + encodeURIComponent(String(serie || "").trim()) + qs, opts);
  }).then(function (r) {
    if (r.status === 401) { throw naError("Token de Excel inválido"); }
    if (!r.ok) { throw naError("HTTP " + r.status); }
    return r.json();
  }).then(function (data) {
    var pts = data.points || [];
    if (!pts.length) { throw naError("Serie vacía o desconocida: " + serie); }
    var out = [["Fecha", data.label || data.serie || String(serie)]];
    for (var i = 0; i < pts.length; i++) { out.push([pts[i][0], pts[i][1]]); }
    return out;
  });
  var p = Promise.race([work, guard]).then(function (v) {
    clearTimeout(tm); delete histInflight[k]; return v;
  }, function (e) {
    clearTimeout(tm); delete histInflight[k]; throw e;
  });
  histInflight[k] = p;
  return p;
}

// ── Calculadora YAS en celdas (TIREA / PRECIO / TNA / TICKET / CALC) ────────
// Anti-carga: estas funciones NO streamean — corren sólo cuando Excel
// recalcula. Todas las celdas que recalculan juntas se juntan en UN POST
// batch (ventana de 80 ms, dedup en vuelo) y el resultado se memoiza por
// argumentos, así arrastrar una fórmula por 200 filas es 5 requests chicos
// una única vez, y F9 sin cambios no pega al server.
var OMSCalc = (function () {
  var BATCH_MS = 80;
  var CHUNK = 40;          // límite del server por batch
  var MEMO_MAX = 800;
  // TTL del memo: el server re-keyea su cache por el fingerprint del índice
  // (CER/TAMAR/A3500) y este memo local NO lo ve — sin TTL, un libro abierto
  // desde la mañana seguía mostrando el valor pre-publicación del índice todo
  // el día (y con TZ ≠ BA, el TIREA de ayer horas después del rollover).
  var MEMO_TTL_MS = 5 * 60 * 1000;
  // Plazo TOTAL de cada POST /excel/v1/calc (cuerpo incluido) por intento: el
  // primero corto, el reintento con más aire. Antes el fetch no tenía plazo
  // ni reintento: un pedido que se colgaba entre Excel y el puente https (o un
  // webview que Office suspendió a mitad de la respuesta) dejaba la celda en
  // #¡OCUPADO! y, peor, `pending[k]` vivo para siempre — cada F9 de la MISMA
  // fórmula se colgaba del pedido muerto hasta recargar el complemento ("a
  // veces anda, a veces no", desk 18/11). El cálculo es puro (no cursa nada):
  // repetirlo es seguro, y el server ya tiene cacheado lo que alcanzó a hacer.
  var CALC_TIMEOUTS_MS = [10000, 20000];
  var CALC_RETRY_PAUSE_MS = 400;
  var CALC_LENTO_MS = 3000;        // un cálculo sano tarda ms: de acá para arriba se reporta
  var memo = {}, memoN = 0;
  var noMemo = {};         // keys "a precio de mercado": re-resolver en cada recálculo
  var pending = {};        // key → [{resolve, reject}]
  var queue = [];          // items únicos a mandar
  var flushTimer = null;

  function keyOf(it) {
    // El DÍA local va en la key: el server keyea su cache por fecha de
    // liquidación (que rueda con el día), pero este memo cortaba antes de
    // llegar al server → un libro abierto de ayer devolvía el TIREA de AYER
    // en cada F9 hasta recargar el add-in.
    return [it.code, it.modo, (it.valor == null ? "@mercado" : it.valor),
            it.plazo, it.settle || "", it.fx || "", it.nominales || "",
            it.tipo || "", it.tir_salida == null ? "" : it.tir_salida,
            it.fecha_salida || "", it.alcance || "", new Date().toDateString()].join("|");
  }

  function request(it) {
    var k = keyOf(it);
    // Sin precio explícito el server resuelve el last del MOMENTO: no se
    // memoiza (cada F9 re-pide); el dedup en vuelo del mismo tick sí corre.
    // La ficha estática (tipo "meta": OMS.VENCIMIENTO) y el cuadro de flujos
    // (tipo "cashflow": OMS.CASHFLOW) no dependen del mercado y sí se memoizan
    // (con el TTL de siempre). OMS.MACRO ya no pasa por acá: desde v25
    // streamea desde la sección `macro` del snapshot (macroGet).
    var live = (it.valor == null) && it.tipo !== "meta" && it.tipo !== "cashflow";
    if (!live && Object.prototype.hasOwnProperty.call(memo, k)) {
      var m = memo[k];
      if ((Date.now() - m.t) < MEMO_TTL_MS) { return Promise.resolve(m.v); }
      delete memo[k]; memoN--;
    }
    return new Promise(function (resolve, reject) {
      if (pending[k]) { pending[k].push({ resolve: resolve, reject: reject }); return; }
      pending[k] = [{ resolve: resolve, reject: reject }];
      if (live) { noMemo[k] = 1; }
      // La key viaja JUNTO al item: keyOf() lleva el día local adentro, y
      // recalcularla al llegar la respuesta (como antes) hacía que un batch
      // en vuelo cruzando la medianoche no encontrara pending[k] — NINGUNA
      // celda del chunk se resolvía (#¡OCUPADO! permanente) y el resultado,
      // calculado con el settle de AYER, se memoizaba bajo la key de HOY.
      queue.push({ k: k, it: it });
      if (!flushTimer) { flushTimer = setTimeout(flush, BATCH_MS); }
    });
  }

  function settle(k, val, err) {
    var subs = pending[k] || [];
    delete pending[k];
    // `val.error` NO se memoiza: el server marca los errores como _nocache
    // (transitorios: índice sin cargar, warmup, sin precio de mercado) pero el
    // memo del cliente los retenía para SIEMPRE → celdas en #N/D permanente
    // hasta recargar el add-in, aunque el server ya estuviera sano.
    if (val && !err && !val.error && !noMemo[k]) {
      if (memoN >= MEMO_MAX) { memo = {}; memoN = 0; }
      memo[k] = { v: val, t: Date.now() }; memoN++;
    }
    delete noMemo[k];
    // Rechazar SIEMPRE con CustomFunctions.Error: un reject con Error pelado
    // (p.ej. TypeError "failed to fetch" con el server caído) Office lo pinta
    // #¡VALOR! sin mensaje; envuelto sale #N/A con el motivo visible.
    if (err && typeof CustomFunctions !== "undefined" &&
        !(err instanceof CustomFunctions.Error)) {
      err = naError(String((err && err.message) || err));
    }
    for (var i = 0; i < subs.length; i++) {
      if (err) { subs[i].reject(err); } else { subs[i].resolve(val); }
    }
  }

  // Un POST con plazo total. Rechaza con `reintentable` cuando el pedido no
  // llegó a una respuesta útil (plazo vencido, red, 5xx del puente / server,
  // cuerpo cortado); un 401 / 4xx es definitivo.
  function postCalc(items, ms) {
    var ctrl = (typeof AbortController !== "undefined") ? new AbortController() : null;
    var tm = null;
    function transitorio(msg) { var e = new Error(msg); e.reintentable = true; return e; }
    var guard = new Promise(function (_resolve, reject) {
      tm = setTimeout(function () {
        try { if (ctrl) { ctrl.abort(); } } catch (e) { /* noop */ }
        reject(transitorio("sin respuesta en " + Math.round(ms / 1000) + " s"));
      }, ms);
    });
    var work = OMSFeed.loadToken().then(function (t) {
      var opts = {
        method: "POST",
        headers: { "X-OMS-Token": t, "X-OMS-Build": OMS_V, "Content-Type": "application/json" },
        body: JSON.stringify({ items: items }),
        cache: "no-store"
      };
      if (ctrl) { opts.signal = ctrl.signal; }
      return fetch("/excel/v1/calc", opts);
    }).then(function (r) {
      if (r.status === 401) { throw naError("Token de Excel inválido"); }
      if (r.status >= 500) { throw transitorio("HTTP " + r.status); }
      if (!r.ok) { throw naError("HTTP " + r.status); }
      return r.json().then(null, function (e) {
        throw transitorio("respuesta cortada (" + String((e && e.message) || e) + ")");
      });
    }, function (e) {                       // fetch rechazó: sin red / server caído / abort
      throw transitorio(String((e && e.message) || e));
    });
    return Promise.race([work, guard]).then(function (v) {
      clearTimeout(tm); return v;
    }, function (e) {
      clearTimeout(tm); throw e;
    });
  }

  function descChunk(entries) {
    var it = entries[0].it;
    return entries.length + " item(s), 1º " + String(it.tipo || it.modo || "calc") + " " + String(it.code || "");
  }

  function sendChunk(entries, intento) {
    intento = intento || 0;
    var items = entries.map(function (e) { return e.it; });
    var t0 = Date.now();
    var ms = CALC_TIMEOUTS_MS[Math.min(intento, CALC_TIMEOUTS_MS.length - 1)];
    postCalc(items, ms).then(function (data) {
      var dt = Date.now() - t0;
      if (intento > 0) { _beacon("calc-reintento-ok", descChunk(entries) + " en " + dt + " ms"); }
      else if (dt >= CALC_LENTO_MS) { _beacon("calc-lento", descChunk(entries) + " en " + dt + " ms"); }
      var res = (data && data.results) || [];
      for (var i = 0; i < entries.length; i++) {
        settle(entries[i].k, res[i] || { error: "sin resultado" }, null);
      }
    }, function (e) {
      var msg = String((e && e.message) || e);
      if (e && e.reintentable && intento + 1 < CALC_TIMEOUTS_MS.length) {
        _beacon("calc-reintento", descChunk(entries) + " — " + msg);
        setTimeout(function () { sendChunk(entries, intento + 1); }, CALC_RETRY_PAUSE_MS);
        return;
      }
      if (e && e.reintentable) {
        _beacon("calc-fallo", descChunk(entries) + " — " + msg + " (" + (intento + 1) + " intentos)");
        e = naError("El servidor no respondió el cálculo (" + msg + ", " + (intento + 1) +
                    " intentos). Revisá que la app esté corriendo y recalculá la celda.");
      }
      for (var j = 0; j < entries.length; j++) { settle(entries[j].k, null, e); }
    });
  }

  function flush() {
    flushTimer = null;
    var items = queue.splice(0, queue.length);
    while (items.length) { sendChunk(items.splice(0, CHUNK)); }
  }

  // Vacía el memo: lo usa el botón «Recalcular puntuales» del panel antes del
  // recálculo completo, así HIST / calculadora vuelven a pedir al server
  // aunque no hayan pasado los 5 min del TTL.
  function reset() { memo = {}; memoN = 0; }

  return { request: request, reset: reset };
})();

var FECHA_RE = /^\s*\d{1,2}[\/\-]\d{1,2}[\/\-]\d{2,4}\s*$/;
var ISO_RE = /^\s*\d{4}-\d{1,2}-\d{1,2}\s*$/;
var PLAZOS_OK = /^(|24|24hs|48|48hs|t1|t\+1|t2|t\+2|ci|0|t0|t\+0|contado)$/;

function pad2(n) { return (n < 10 ? "0" : "") + n; }

// Normaliza el 3er argumento a fecha DD/MM/AAAA, o null si no es una fecha.
// CLAVE: una celda con FECHA REAL llega como el SERIAL de Excel en texto
// ("46249") — antes caía al fallback de plazo y se calculaba con el settle de
// HOY en silencio (una serie histórica de TIRs salía toda a la fecha de hoy).
// Acepta además ISO (AAAA-MM-DD), guiones y año corto, y los normaliza al
// DD/MM/AAAA que espera el server.
function settleFromArg(p) {
  var s = String(p == null ? "" : p).trim();
  if (!s) { return null; }
  if (/^\d+([.,]\d+)?$/.test(s)) {                 // serial de Excel (fecha[+hora])
    var n = Number(s.replace(",", "."));
    // Ventana hoy±10 años (antes 20000..80000 ≈ 1954-2119): un número suelto
    // (nominales/VN mal referenciado) fuera de ese rango ya no se disfraza de
    // fecha — cae al naError visible de calcItem. Dentro de la ventana la
    // ambigüedad número-vs-serial es irresoluble (las series históricas del
    // desk usan settles de años atrás a propósito).
    var hoySerial = Math.floor(Date.now() / 86400000) + 25569;
    if (isFinite(n) && Math.abs(n - hoySerial) <= 3650) {
      var d = new Date(Math.round((n - 25569) * 86400000));   // 25569 = 01/01/1970
      return pad2(d.getUTCDate()) + "/" + pad2(d.getUTCMonth() + 1) + "/" + d.getUTCFullYear();
    }
    return null;
  }
  if (ISO_RE.test(s)) {
    var t = s.split("-");
    return pad2(+t[2]) + "/" + pad2(+t[1]) + "/" + t[0];
  }
  if (FECHA_RE.test(s)) {
    var q = s.split(/[\/\-]/);
    var dd = +q[0], mm = +q[1], yy = +q[2];
    // Rango DD/MM validado: "12/25/2026" (costumbre M/D) antes viajaba como
    // día 12 / mes 25 y volvía un ValueError crudo del server — ahora cae al
    // naError visible con el formato esperado. Año corto con pivote:
    // 26→2026, 95→1995 (antes 95→2095).
    if (dd < 1 || dd > 31 || mm < 1 || mm > 12) { return null; }
    if (yy < 100) { yy += (yy < 70 ? 2000 : 1900); }
    return pad2(dd) + "/" + pad2(mm) + "/" + yy;
  }
  return null;
}

function calcItem(especie, modo, valor, plazo, nominales, fx) {
  var code = String(especie == null ? "" : especie).trim().toUpperCase();
  if (!code) { throw naError("Especie vacía"); }
  var it = { code: code, modo: modo };
  // Precio omitido (sólo modo precio): el server usa el last del mercado —
  // puntual, sin anidar QUOTE (streaming anidada da #¡VALOR! en Office).
  if (valor == null || valor === "") {
    if (modo !== "precio") { throw naError("Falta el valor (TIR/TNA no tienen default)"); }
  } else {
    var v = Number(valor);
    if (!isFinite(v)) { throw naError("Valor inválido: " + valor); }
    it.valor = v;
  }
  // El 3er argumento admite plazo (CI/24hs) O una fecha de liquidación custom
  // (DD/MM/AAAA, ISO, o una CELDA CON FECHA — llega como serial y se
  // convierte) — mismo settle_custom que la ficha YAS. Un valor no reconocido
  // es ERROR VISIBLE: el viejo fallback silencioso a 24hs calculaba con el
  // settle de hoy y el usuario no se enteraba.
  var p = String(plazo == null ? "" : plazo).trim();
  var f = settleFromArg(p);
  if (f) { it.settle = f; it.plazo = "24hs"; }
  else if (PLAZOS_OK.test(p.toLowerCase())) { it.plazo = normPlazo(p); }
  else { throw naError("3er argumento inválido: '" + p + "' — usá 24hs | CI | una fecha DD/MM/AAAA o una celda con fecha"); }
  if (nominales != null && nominales !== "") { it.nominales = Number(nominales); }
  if (fx != null && fx !== "") {
    var f = Number(fx);
    if (!isFinite(f) || f <= 0) { throw naError("FX inválido: " + fx); }
    it.fx = f;                           // FX custom, como en la ficha YAS
  }
  return it;
}

function calcField(it, campo) {
  return OMSCalc.request(it).then(function (m) {
    if (m.error) { throw naError(m.error); }
    var v = m[campo];
    if (v === undefined || v === null) { throw naError("Sin " + campo + " para " + it.code); }
    return v;
  });
}

function tireaFn(especie, precio, plazo, fx) {
  return calcField(calcItem(especie, "precio", precio, plazo, null, fx), "tirea");
}

function precioFn(especie, tir, plazo, fx) {
  // TIR decimal (0,1388 = 13,88 %) → precio en la CONVENCIÓN DE MERCADO del
  // bono (clean para GD/AL CLEAN-quoted; dirty para CER/lecaps/DLK…): el
  // inverso exacto de OMS.TIREA. Antes devolvía precio_clean_pct siempre y en
  // un DIRTY amortizado (TX26, VR 20%) daba el clean-por-residual (~5× el
  // precio de pantalla).
  return calcField(calcItem(especie, "tir", tir, plazo, null, fx), "precio_mercado_pct");
}

function tnaFn(especie, precio, plazo, fx) {
  return calcField(calcItem(especie, "precio", precio, plazo, null, fx), "tna");
}

// Margen TNA sobre el benchmark (TAMAR / BADLAR: promedio de las últimas 5
// obs. del BCRA) de un bono a tasa variable, a un precio dado. Decimal:
// 0,05 = +500 pb sobre el índice. Mismo `margen_tna` de la ficha YAS. Un bono
// a tasa fija no tiene margen → #N/A con el motivo (no un #¡VALOR! mudo).
function margenFn(especie, precio, plazo, fx) {
  var it = calcItem(especie, "precio", precio, plazo, null, fx);
  return OMSCalc.request(it).then(function (m) {
    if (m.error) { throw naError(m.error); }
    var v = m.margen_tna;
    if (v === undefined || v === null) {
      throw naError("Sin margen para " + it.code + ": OMS.MARGEN es sólo para bonos a tasa variable (TAMAR / BADLAR)");
    }
    return v;
  });
}

// Modified duration (años) a un precio dado — la misma del YAS / Mercado.
// Sin precio usa el last del mercado (puntual, como TIREA).
function durationFn(especie, precio, plazo, fx) {
  return calcField(calcItem(especie, "precio", precio, plazo, null, fx), "duration");
}

// Fecha de vencimiento de la FICHA del bono: no necesita precio ni mercado
// (un bono sin cotización hoy también tiene vencimiento). Default: texto
// DD/MM/AAAA. Con formato "fecha" devuelve la fecha como número de Excel
// (serial: formatear la celda como fecha) — así se puede restar contra HOY()
// o usar en FRAC.AÑO / DIAS.
// Serial de Excel (sistema 1900: días desde el 30/12/1899) de una fecha ISO
// AAAA-MM-DD; null si no es una fecha. Lo usan VENCIMIENTO ("fecha") y MACRO
// (VERDADERO): la celda se formatea como fecha y se puede restar contra
// HOY(), DIAS o FRAC.AÑO.
function isoToSerial(iso) {
  var s = String(iso == null ? "" : iso);
  if (s.length < 10) { return null; }
  var y = +s.slice(0, 4), mo = +s.slice(5, 7), d = +s.slice(8, 10);
  if (!(y > 1900 && mo >= 1 && mo <= 12 && d >= 1 && d <= 31)) { return null; }
  return Math.round((Date.UTC(y, mo - 1, d) - Date.UTC(1899, 11, 30)) / 86400000);
}

function vencimientoFn(especie, formato) {
  var code = String(especie == null ? "" : especie).trim().toUpperCase();
  if (!code) { throw naError("Especie vacía"); }
  var fmt = String(formato == null ? "" : formato).trim().toLowerCase();
  if (fmt && fmt !== "texto" && fmt !== "fecha" && fmt !== "serial") {
    throw naError("Formato inválido: " + formato + " (texto | fecha)");
  }
  return OMSCalc.request({ code: code, tipo: "meta" }).then(function (m) {
    if (m.error) { throw naError(m.error); }
    var iso = m.vencimiento;
    if (!iso || String(iso).length < 10) { throw naError("Sin vencimiento en la ficha de " + code); }
    var serial = isoToSerial(iso);
    if (serial == null) { throw naError("Vencimiento inválido en la ficha: " + iso); }
    if (fmt === "fecha" || fmt === "serial") { return serial; }
    var s = String(iso);
    return s.slice(8, 10) + "/" + s.slice(5, 7) + "/" + s.slice(0, 4);
  });
}

// 2º argumento de OMS.MACRO: ¿la FECHA del dato en vez del valor? Booleano de
// Excel (VERDADERO/FALSO), 1/0 o texto ("si"/"fecha" · "no"/"valor"). Vacío =
// valor (default). Otra cosa → #N/A con el motivo, no un #¡VALOR! mudo.
function wantsDate(arg) {
  if (arg == null || arg === "") { return false; }
  if (typeof arg === "boolean") { return arg; }
  if (typeof arg === "number") { return arg !== 0; }
  var s = String(arg).trim().toLowerCase();
  if (s === "" || s === "0" || s === "no" || s === "false" || s === "falso" || s === "valor") { return false; }
  if (s === "1" || s === "si" || s === "sí" || s === "true" || s === "verdadero" || s === "fecha") { return true; }
  throw naError("2º argumento inválido: '" + arg + "' — VERDADERO = fecha del dato · FALSO / vacío = valor");
}

// Alias de serie de OMS.MACRO: el MISMO cuadro que _MACRO_ALIAS del server
// (case-insensitive, sin espacios / guiones / guiones bajos); "tamar5" /
// "badlar5" / "tamar aplicable" = promedio de 5 ruedas (key propia en la
// sección `macro` del snapshot). null = serie desconocida.
var MACRO_ALIAS = { a3500: "a3500", mayorista: "a3500", oficial: "a3500", dolar: "a3500", "dólar": "a3500",
                    badlar: "badlar", tamar: "tamar", cer: "cer", uva: "uva",
                    inflamom: "inflamom", inflacion: "inflamom", "inflación": "inflamom", ipc: "inflamom" };
var MACRO_SERIES_TXT = "a3500 | badlar | tamar | cer | uva | inflamom | tamar5 | badlar5";

function macroKey(serie) {
  var s = String(serie == null ? "" : serie).trim().toLowerCase().replace(/[\s_\-]/g, "");
  if (!s) { return null; }
  if (s === "tamar5" || s === "badlar5") { return s; }
  if (s === "tamaraplicable" || s === "badlaraplicable") { return s.replace("aplicable", "5"); }
  return Object.prototype.hasOwnProperty.call(MACRO_ALIAS, s) ? MACRO_ALIAS[s] : null;
}

// Último dato macro del BCRA (a3500, badlar, tamar, cer, uva, inflamom; tamar5
// / badlar5 = promedio de las últimas 5 ruedas, el benchmark de OMS.MARGEN),
// EN VIVO desde la sección `macro` del snapshot — el mismo backup que alimenta
// OMS.HIST y el riel del dólar de la web: cuando la app refresca la serie
// (cambio de día, 11:00 / 15:30, A3500 del día) la celda se mueve sola, igual
// que OMS.FX("a3500"). Hasta v24 era una async clásica con memo de 5 min y la
// celda no se enteraba hasta tocarla o un Ctrl+Alt+F9. Default el VALOR; con
// fecha=VERDADERO devuelve la FECHA del dato como número de Excel (formatear
// la celda como fecha).
function macroGet(s, serie, fecha) {
  var k = macroKey(serie);
  if (k === null) {
    var raw = String(serie == null ? "" : serie).trim();
    return naError(raw ? "Serie desconocida: '" + raw + "' (" + MACRO_SERIES_TXT + ")"
                       : "Serie vacía (" + MACRO_SERIES_TXT + ")");
  }
  var conFecha = wantsDate(fecha);              // tira #N/A legible si el 2º argumento es basura
  var sec = s.macro;
  if (!sec) { return naError("El server no manda la sección macro (actualizá la app / revisá el backup BCRA)"); }
  var m = sec[k];
  if (!m) { return naError("Sin dato para " + k); }
  if (m.error) { return naError(m.error); }
  if (conFecha) {
    var serial = isoToSerial(m.fecha);
    return serial == null ? naError("Fecha inválida en la serie " + k + ": " + m.fecha) : serial;
  }
  if (m.valor === undefined || m.valor === null) { return naError("Sin dato para " + k); }
  return m.valor;
}

var CALC_MODOS = { "": "precio", "precio": "precio", "px": "precio",
                   "tir": "tir", "tirea": "tir", "tna": "tna", "margen": "margen" };

function calcFn(especie, campo, valor, modo, plazo, fx) {
  var md = CALC_MODOS[String(modo == null ? "" : modo).trim().toLowerCase()];
  if (!md) { throw naError("Modo inválido: " + modo + " (precio | tir | tna | margen)"); }
  var c = String(campo == null ? "" : campo).trim().toLowerCase() || "tirea";
  return calcField(calcItem(especie, md, valor, plazo, null, fx), c);
}

function trFn(especie, precio, tirSalida, fechaSalida, nominales, plazo, fx) {
  var it = calcItem(especie, "precio", precio, plazo, nominales, fx);
  it.tipo = "tr";
  if (tirSalida != null && tirSalida !== "") { it.tir_salida = Number(tirSalida); }
  var fs = String(fechaSalida == null ? "" : fechaSalida).trim();
  if (fs) {
    var fsn = settleFromArg(fs);           // acepta celda con fecha / ISO / serial
    if (!fsn) { throw naError("Fecha de salida inválida: " + fechaSalida + " (DD/MM/AAAA o celda con fecha)"); }
    it.fecha_salida = fsn;
  }
  return OMSCalc.request(it).then(function (m) {
    if (m.error) { throw naError(m.error); }
    var nn = function (v) { return v != null ? v : ""; };
    return [["Concepto", "Valor"],
            ["Especie", m.codigo || it.code],
            ["Entrada (settle)", nn(m.fecha_entrada)],
            ["Salida", nn(m.fecha_salida) + (m.a_vencimiento ? " (a vencimiento)" : "")],
            ["Días", nn(m.dias)],
            ["TIR entrada", nn(m.tir_entrada)],
            ["TIR salida", nn(m.tir_salida) + (m.salida_flat ? "" : "")],
            ["Px inicial %", nn(m.px_ini_pct)],
            ["Px final %", nn(m.px_fin_pct)],
            ["P&L capital %", nn(m.pnl_capital_pct)],
            ["Cobrado %", nn(m.cobrado_pct)],
            ["TR directo", nn(m.tr)],
            ["TEA", nn(m.tea)],
            ["TNA", nn(m.tna)],
            ["P&L total $", nn(m.pnl_total_m)]];
  });
}

function ticketFn(especie, precio, nominales, plazo, fx) {
  // nominales opcional: default 1.000.000 VN, el mismo del ticket del YAS.
  var nom = (nominales == null || nominales === "") ? 1000000 : Number(nominales);
  if (!isFinite(nom) || nom <= 0) { throw naError("Nominales inválidos: " + nominales); }
  var it = calcItem(especie, "precio", precio, plazo, nom, fx);
  return OMSCalc.request(it).then(function (m) {
    if (m.error) { throw naError(m.error); }
    return [["Concepto", "Valor"],
            ["Especie", m.codigo || it.code],
            ["VN", m.vn_ticket != null ? m.vn_ticket : nom],
            ["Monto total", m.monto_total != null ? m.monto_total : ""],
            ["Principal", m.principal != null ? m.principal : ""],
            ["Interés", m.interes != null ? m.interes : ""],
            ["TIREA", m.tirea != null ? m.tirea : ""],
            ["TNA (" + (m.tna_convention_label || "conv.") + ")", m.tna != null ? m.tna : ""],
            ["TEM", m.tem != null ? m.tem : ""],
            ["Duration", m.duration != null ? m.duration : ""],
            ["Liquidación", m.settle || ""]];
  });
}

// ── OMS.CASHFLOW: cuadro de flujos de la ficha (spill) ───────────────────────
// Sin precio: el cronograma sale de la ficha. `tabla` = cpn (fecha de cupón
// primero, default) | pmt (fecha hábil de pago primero); `alcance` = pendientes
// (lo que queda por cobrar después de la liquidación, default) | todos (el
// cronograma completo, pagados incluidos); `plazo` como en TIREA (24hs / CI /
// fecha); `formato` = texto (DD/MM/AAAA, default) | fecha (serial de Excel);
// `nominales` agrega la columna Monto = Total × VN. Unidades = las del
// Cashflows del YAS: Intereses / Amortización por 100 VN, Ajuste = factor del
// índice, Total = fracción del VN con ajuste.
var CF_TABLAS = { "": "cpn", "cpn": "cpn", "cupon": "cpn", "cupón": "cpn",
                  "pmt": "pmt", "pago": "pmt", "pagos": "pmt" };
var CF_ALCANCES = { "": "pendientes", "pendientes": "pendientes", "pendiente": "pendientes",
                    "por pagar": "pendientes", "porpagar": "pendientes", "remanentes": "pendientes",
                    "todos": "todos", "todo": "todos", "total": "todos", "completo": "todos" };

// Matriz de salida a partir del resultado del server ({filas: [[cpn, pmt,
// int, amort, ajuste, total], …]}). Pura: la prueba el harness en Node.
function cashflowMatrix(m, tabla, formato, nominales) {
  var filas = (m && m.filas) || [];
  if (!filas.length) { throw naError("Sin flujos " + (m && m.alcance === "todos" ? "en la ficha" : "pendientes") + " de " + ((m && m.codigo) || "")); }
  var serial = (formato === "fecha" || formato === "serial");
  var fecha = function (iso) {
    if (!iso) { return ""; }
    if (serial) { var s = isoToSerial(iso); return s == null ? "" : s; }
    var t = String(iso);
    return t.slice(8, 10) + "/" + t.slice(5, 7) + "/" + t.slice(0, 4);
  };
  var pmtPrimero = (tabla === "pmt");
  var head = pmtPrimero ? ["Fecha pago", "Fecha cupón"] : ["Fecha cupón", "Fecha pago"];
  head = head.concat(["Intereses", "Amortización", "Ajuste", "Total"]);
  if (nominales != null) { head.push("Monto"); }
  var out = [head];
  for (var i = 0; i < filas.length; i++) {
    var f = filas[i];
    var row = pmtPrimero ? [fecha(f[1]), fecha(f[0])] : [fecha(f[0]), fecha(f[1])];
    row = row.concat([f[2], f[3], f[4], f[5]]);
    if (nominales != null) { row.push(f[5] * nominales); }
    out.push(row);
  }
  return out;
}

function cashflowFn(especie, tabla, alcance, plazo, formato, nominales) {
  var code = String(especie == null ? "" : especie).trim().toUpperCase();
  if (!code) { throw naError("Especie vacía"); }
  var tb = CF_TABLAS[String(tabla == null ? "" : tabla).trim().toLowerCase()];
  if (!tb) { throw naError("Tabla inválida: " + tabla + " (cpn | pmt)"); }
  var al = CF_ALCANCES[String(alcance == null ? "" : alcance).trim().toLowerCase()];
  if (!al) { throw naError("Alcance inválido: " + alcance + " (pendientes | todos)"); }
  var fmt = String(formato == null ? "" : formato).trim().toLowerCase();
  if (fmt && fmt !== "texto" && fmt !== "fecha" && fmt !== "serial") {
    throw naError("Formato inválido: " + formato + " (texto | fecha)");
  }
  var nom = null;
  if (nominales != null && nominales !== "") {
    nom = Number(nominales);
    if (!isFinite(nom) || nom <= 0) { throw naError("Nominales inválidos: " + nominales); }
  }
  var it = { code: code, tipo: "cashflow", alcance: al };
  var p = String(plazo == null ? "" : plazo).trim();
  var f = settleFromArg(p);
  if (f) { it.settle = f; it.plazo = "24hs"; }
  else if (PLAZOS_OK.test(p.toLowerCase())) { it.plazo = normPlazo(p); }
  else { throw naError("4º argumento inválido: '" + p + "' — usá 24hs | CI | una fecha DD/MM/AAAA o una celda con fecha"); }
  return OMSCalc.request(it).then(function (m) {
    if (m.error) { throw naError(m.error); }
    return cashflowMatrix(m, tb, fmt, nom);
  });
}

// ── Diagnóstico (para cazar el #¡VALOR!) ─────────────────────────────────────
// PING: función SÍNCRONA, sin server, sin async → si esto no devuelve el texto,
// el problema es de carga/registro del add-in (metadata o JS cacheados), NO del
// cálculo. Confirma además QUÉ build cargó Excel.
// Lleva también el SERVIDOR al que apunta este Excel: si no es la app de esta
// PC (un manifest viejo o de otra máquina), las celdas no llegan nunca acá.
function pingFn() {
  var srv = "";
  try { if (typeof window !== "undefined" && window.location && window.location.host) { srv = " · servidor " + window.location.protocol + "//" + window.location.host; } } catch (e) { /* runtime sin window */ }
  return "YieldVertex " + OMS_V + srv + " — " + OMS_BUILD;
}

// DIAG: mismo camino de cálculo que TIREA pero devuelve TEXTO (nunca #¡VALOR!):
// el resultado, o el motivo del error, visible en la celda. Async "clásica"
// (devuelve la Promise, sin el canal streaming) → también sirve para comparar:
// si DIAG funciona y TIREA no, el problema es el mecanismo streaming en tu build.
function diagFn(especie, precio, plazo, fx) {
  try {
    var it = calcItem(especie, "precio", precio, plazo, null, fx);
    return OMSCalc.request(it).then(function (m) {
      if (m && m.error) { return "ERROR: " + m.error; }
      return "OK tirea=" + (m && m.tirea) + " tna=" + (m && m.tna) +
             " tem=" + (m && m.tem) + " dur=" + (m && m.duration);
    }, function (e) {
      return "REJECT: " + ((e && (e.message || e.code)) || e);
    });
  } catch (e) {
    return "THROW: " + ((e && e.message) || e);
  }
}

function registerFunctions() {
  if (typeof CustomFunctions === "undefined") {
    _beacon("sin-customfunctions", "en registerFunctions (runtime sin soporte de funciones)");
    return;
  }
  CustomFunctions.associate("PING", pingFn);
  CustomFunctions.associate("DIAG", diagFn);
  CustomFunctions.associate("QUOTE", makeStreaming("QUOTE", quoteGet));
  CustomFunctions.associate("FX", makeStreaming("FX", fxGet));
  CustomFunctions.associate("ROFEX", makeStreaming("ROFEX", rofexGet));
  CustomFunctions.associate("CAUCION", makeStreaming("CAUCION", caucionGet));
  CustomFunctions.associate("TABLA", makeStreaming("TABLA", tablaGet));
  CustomFunctions.associate("HIST", histFn);
  CustomFunctions.associate("MACRO", makeStreaming("MACRO", macroGet));
  CustomFunctions.associate("TIREA", guard(tireaFn));
  CustomFunctions.associate("PRECIO", guard(precioFn));
  CustomFunctions.associate("TNA", guard(tnaFn));
  CustomFunctions.associate("MARGEN", guard(margenFn));
  CustomFunctions.associate("DURATION", guard(durationFn));
  CustomFunctions.associate("VENCIMIENTO", guard(vencimientoFn));
  CustomFunctions.associate("TICKET", guard(ticketFn));
  CustomFunctions.associate("CALC", guard(calcFn));
  CustomFunctions.associate("TR", guard(trFn));
  CustomFunctions.associate("CASHFLOW", guard(cashflowFn));
  // Marca para el watchdog de functions.html + confirmación en el log de QUÉ
  // build registró (si esta línea no aparece, el runtime murió antes).
  try { if (typeof window !== "undefined") { window.OMS_REGISTRADO = true; } } catch (e) { /* noop */ }
  _beacon("funciones-registradas", OMS_BUILD);
}

if (typeof Office !== "undefined" && Office.onReady) {
  Office.onReady(function () { _beacon("office-ready"); registerFunctions(); });
} else {
  _beacon("sin-office", "office.js no está — registro directo");
  registerFunctions();
}
