// Harness de la revisión de frontend del 09/12: corre el JS REAL de
// static/js/charts.js y static/js/app.js en un VM de Node con un DOM mínimo y
// un uPlot falso (sin jsdom: CI no lo tiene). Lo invoca
// tests/test_auditoria_0912_front.py; imprime JSON {caso: true | detalle}.
//   1. Gráficos: el gráfico grande sigue los ticks (antes quedaba en la primera
//      foto: flag de zoom prendido desde la creación + setData(data, false),
//      que en uPlot no repinta); con zoom conserva la ventana y repinta.
//   2. Mercado: el delta por filas conserva el filtro de la tabla.
//   3. Orden por columna y flashes con sufijos k / M / MM / B y fechas.
//   4. Gráficos: un cambio de filtro pisado por el refresh en vivo recrea igual.
//   6. Los uPlot de contenido que htmx reemplaza se destruyen.
//   7. Estados que quedaban pegados: cartel del cuadro, error de carga con
//      reintento en Históricos, Ctrl+K con /market/codes caído.
//   8. Tooltip de las ★ con el texto del usuario escapado.
//   9. Ejes es-AR (coma decimal) sin depender del idioma del navegador.
//   +  Prefs: una clave que este navegador ya tenía y el server no, se sube.
"use strict";
const fs = require("fs"), vm = require("vm"), path = require("path");
const DIR = path.join(__dirname, "..", "backend", "static", "js");
// En Windows el checkout deja los .js con CRLF: los cortes por texto de este
// harness usan anclas de varias líneas ("…{\n    ensureBox();"), así que se
// normaliza a LF al leer (el CI de Windows fallaba sólo por eso).
const leer = (f) => fs.readFileSync(path.join(DIR, f), "utf8").replace(/\r\n/g, "\n");
const chartsJs = leer("charts.js");
const appJs = leer("app.js");
const out = {};
const eq = (x, y) => (JSON.stringify(x) === JSON.stringify(y) ? true : { got: x, want: y });
const flush = () => new Promise((r) => setImmediate(r));
// un caso que usa algo que el código todavía no tiene falla ÉL, no el harness entero
const t = (f) => { try { return f(); } catch (e) { return { error: String(e) }; } };
async function flushN(n) { for (let i = 0; i < (n || 6); i++) await flush(); }
function corte(src, desde, hasta, nombre) {
  const a = src.indexOf(desde), b = a < 0 ? -1 : src.indexOf(hasta, a);
  if (a < 0 || b < 0) throw new Error("No encuentro el bloque " + nombre);
  return src.slice(a, b);
}

// ── DOM mínimo ──────────────────────────────────────────────────────────────
function compuesto(s) {
  const c = { tag: null, id: null, cls: [], attrs: [] };
  s = s.replace(/:not\([^)]*\)/g, "");
  s = s.replace(/\[([\w-]+)(?:=["']?([^"'\]]*)["']?)?\]/g, (m, k, v) => { c.attrs.push([k, v]); return ""; });
  s = s.replace(/#([\w-]+)/g, (m, v) => { c.id = v; return ""; });
  s = s.replace(/\.([\w-]+)/g, (m, v) => { c.cls.push(v); return ""; });
  if (s && s !== "*") c.tag = s.toUpperCase();
  return c;
}
function casa(el, c) {
  if (el.nodeType !== 1) return false;
  if (c.tag && el.tagName !== c.tag) return false;
  if (c.id && el.id !== c.id) return false;
  for (const k of c.cls) if (!el._cls.has(k)) return false;
  for (const [k, v] of c.attrs) {
    if (!(k in el.attrs)) return false;
    if (v !== undefined && String(el.attrs[k]) !== v) return false;
  }
  return true;
}
function casaSel(el, sel) {
  return sel.split(",").some((alt) => {
    const partes = alt.trim().split(/\s+/).map(compuesto);
    if (!casa(el, partes[partes.length - 1])) return false;
    let k = partes.length - 2, n = el.parentNode;
    while (k >= 0 && n) { if (casa(n, partes[k])) k--; n = n.parentNode; }
    return k < 0;
  });
}
function mkDom() {
  const raiz = { nodeType: 9, parentNode: null };
  class El {
    constructor(tag) {
      this.nodeType = tag === "#text" ? 3 : 1; this.tagName = String(tag).toUpperCase(); this.children = []; this.parentNode = null;
      this.attrs = {}; this.dataset = {}; this._cls = new Set(); this._h = {}; this._txt = ""; this._html = "";
      this.style = { setProperty() {} }; this.hidden = false; this.value = ""; this.checked = false; this.disabled = false; this.open = false;
      const self = this;
      this.classList = { add() { for (const a of arguments) self._cls.add(a); }, remove() { for (const a of arguments) self._cls.delete(a); },
                         contains(a) { return self._cls.has(a); },
                         toggle(a, on) { if (on === undefined) on = !self._cls.has(a); if (on) self._cls.add(a); else self._cls.delete(a); return on; } };
    }
    get id() { return this.attrs.id || ""; } set id(v) { this.attrs.id = v; }
    get name() { return this.attrs.name; } get type() { return this.attrs.type; } set type(v) { this.attrs.type = v; }
    get className() { return Array.from(this._cls).join(" "); }
    set className(v) { this._cls = new Set(String(v).split(/\s+/).filter(Boolean)); }
    get childNodes() { return this.children; }
    get isConnected() { let n = this; while (n) { if (n === raiz) return true; n = n.parentNode; } return false; }
    get textContent() { return this._txt + this.children.map((c) => c.textContent).join(""); }
    set textContent(v) { this.children.forEach((c) => { c.parentNode = null; }); this.children = []; this._txt = String(v); this._html = ""; }
    get innerHTML() { return this._html; }
    set innerHTML(v) { this.children.forEach((c) => { c.parentNode = null; }); this.children = []; this._txt = ""; this._html = String(v); }
    get clientWidth() { return 900; } get clientHeight() { return 460; } get offsetWidth() { return 80; } get offsetHeight() { return 30; }
    setAttribute(k, v) { this.attrs[k] = String(v); } getAttribute(k) { return (k in this.attrs) ? this.attrs[k] : null; }
    hasAttribute(k) { return k in this.attrs; } removeAttribute(k) { delete this.attrs[k]; }
    appendChild(c) { if (c.parentNode && c.parentNode.removeChild) c.parentNode.removeChild(c); c.parentNode = this; this.children.push(c); return c; }
    removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); c.parentNode = null; return c; }
    remove() { if (this.parentNode && this.parentNode.removeChild) this.parentNode.removeChild(this); }
    addEventListener(ev, fn) { (this._h[ev] = this._h[ev] || []).push(fn); }
    dispatchEvent(e) {
      if (!e.target) e.target = this;
      (this._h[e.type] || []).slice().forEach((f) => f(e));
      if (e.bubbles && this.parentNode && this.parentNode.dispatchEvent) this.parentNode.dispatchEvent(e);
      return true;
    }
    click() { this.dispatchEvent({ type: "click", bubbles: true }); }
    matches(sel) { return casaSel(this, sel); }
    closest(sel) { let n = this; while (n && n.nodeType === 1) { if (casaSel(n, sel)) return n; n = n.parentNode; } return null; }
    querySelectorAll(sel) {
      const r = [];
      (function baja(n) { n.children.forEach((c) => { if (c.nodeType === 1 && casaSel(c, sel)) r.push(c); baja(c); }); })(this);
      return r;
    }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
    scrollIntoView() {}
    focus() {}
  }
  const html = new El("html"), body = new El("body");
  html.parentNode = raiz; html.appendChild(body);
  function h(tag, attrs, hijos) {
    const e = new El(tag);
    Object.keys(attrs || {}).forEach((k) => {
      if (k === "class") e.className = attrs[k]; else if (k === "value") e.value = attrs[k];
      else if (k === "text") e.textContent = attrs[k]; else e.setAttribute(k, attrs[k]);
    });
    (hijos || []).forEach((c) => e.appendChild(c));
    return e;
  }
  const document = {
    readyState: "complete", hidden: false, documentElement: html, body: body, _h: {},
    createElement: (t) => new El(t), createTextNode: (t) => { const n = new El("#text"); n._txt = String(t); return n; },
    getElementById: (id) => html.querySelector("#" + id), querySelector: (s) => html.querySelector(s), querySelectorAll: (s) => html.querySelectorAll(s),
    addEventListener(ev, fn) { (this._h[ev] = this._h[ev] || []).push(fn); },
    dispatchEvent(e) { (this._h[e.type] || []).slice().forEach((f) => f(e)); return true; },
  };
  html.contains = (n) => !!(n && n.isConnected);
  body.parentNode = html;
  // los eventos que burbujean hasta <html> llegan a `document`
  html.dispatchEvent = function (e) { (html._h[e.type] || []).slice().forEach((f) => f(e)); document.dispatchEvent(e); return true; };
  return { document, body, h, El };
}

// ── uPlot falso: guarda opciones y datos, lleva la escala x como el real ────
function mkUplot(reg) {
  function rangoX(d) { const x = (d && d[0]) || []; return x.length ? { min: x[0], max: x[x.length - 1] } : { min: null, max: null }; }
  function Fake(opts, data, el) {
    this.opts = opts; this.data = data; this.series = opts.series.map((s) => Object.assign({ show: true }, s));
    this.scales = { x: rangoX(data), y: {} }; this.cursor = {}; this.bbox = { left: 0, top: 0, width: 800, height: 400 };
    this.sets = 0; this.repintados = 1; this.resets = []; this.escalas = []; this.destruido = false; this.box = el;
    this.ctx = { canvas: {} };
    if (el && el.appendChild && el.ownerDocumentFake) { this.root = el.ownerDocumentFake.createElement("div"); this.root.className = "uplot"; el.appendChild(this.root); }
    reg.push(this);
    avisar(this);
  }
  // Como el uPlot real: el hook setScale del autoscale llega en un MICROTASK,
  // después de que el código que creó el chart siguió de largo (así quedaba
  // prendido el flag de zoom viejo desde la creación).
  function avisar(u) {
    const hs = (u.opts.hooks && u.opts.hooks.setScale) || [];
    if (hs.length) Promise.resolve().then(() => hs.forEach((f) => { f(u, "x"); f(u, "y"); }));
  }
  Fake.prototype.valToPos = function (v, k) { return k === "x" ? v * 100 : 400 - v * 5; };
  Fake.prototype.setData = function (d, reset) {
    this.data = d; this.sets++; this.resets.push(reset);
    if (reset !== false) { this.scales.x = rangoX(d); this.repintados++; avisar(this); }   // sin reset uPlot NO repinta
  };
  Fake.prototype.setScale = function (k, v) { this.scales[k] = { min: v.min, max: v.max }; this.escalas.push([k, v.min, v.max]); this.repintados++; avisar(this); };
  Fake.prototype.setSize = function () {};
  Fake.prototype.destroy = function () { this.destruido = true; if (this.root) this.root.remove(); };
  Fake.paths = { bars: () => () => null };
  Fake.rangeNum = (a, b) => [a, b];
  Fake.tzDate = (d) => d;
  Fake.fmtDate = () => () => "01/01/2026";
  return Fake;
}

// ── mundo: DOM + reloj virtual + fetch que el caso responde a mano ──────────
function mundo() {
  const dom = mkDom(), uplots = [], pend = [], timers = [], ls = {};
  let now = 1e6, tid = 0;
  const Fake = mkUplot(uplots);
  const origCreate = dom.document.createElement;
  dom.document.createElement = (t) => { const e = origCreate(t); e.ownerDocumentFake = { createElement: origCreate }; return e; };
  const marcar = (e) => { e.ownerDocumentFake = { createElement: origCreate }; e.children.forEach(marcar); return e; };
  class AC { constructor() { this.signal = { aborted: false }; } abort() { this.signal.aborted = true; if (this.signal._rej) this.signal._rej(new Error("abort")); } }
  function fetchFake(url, opts) {
    return new Promise((resolve, reject) => {
      const p = { url: String(url), opts: opts || {}, hecho: false,
                  ok(body, status) { if (p.hecho) return; p.hecho = true; const st = status || 200;
                    resolve({ ok: st >= 200 && st < 300, status: st, json: () => (typeof body === "string" ? Promise.reject(new Error("no json")) : Promise.resolve(body)),
                              text: () => Promise.resolve(String(body)) }); },
                  falla() { if (p.hecho) return; p.hecho = true; reject(new Error("red")); } };
      if (opts && opts.signal) opts.signal._rej = (e) => { if (!p.hecho) { p.hecho = true; p.abortado = true; reject(e); } };
      pend.push(p);
    });
  }
  class VDate extends Date { static now() { return now; } }
  const win = { addEventListener() {}, requestAnimationFrame: (f) => { f(); return 0; }, location: { search: "" } };
  const ctx = {
    console, Promise, Math, JSON, Array, Object, Infinity, NaN, parseInt, parseFloat, isNaN, isFinite, String, Number, Error, RegExp,
    encodeURIComponent, decodeURIComponent, URLSearchParams, Date: VDate,
    setTimeout: (f, ms) => { timers.push({ id: ++tid, at: now + (ms || 0), f }); return tid; },
    clearTimeout: (id) => { const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); },
    setInterval: () => 0, clearInterval() {},
    uPlot: Fake, AbortController: AC, fetch: fetchFake,
    CustomEvent: function (type, init) { this.type = type; this.detail = (init && init.detail) || null; this.bubbles = !!(init && init.bubbles); },
    Event: function (type, init) { this.type = type; this.bubbles = !!(init && init.bubbles); },
    getComputedStyle: () => ({ getPropertyValue: () => "" }),
    localStorage: { getItem: (k) => (k in ls ? ls[k] : null), setItem: (k, v) => { ls[k] = String(v); }, removeItem: (k) => { delete ls[k]; } },
    navigator: {}, document: dom.document, window: win,
  };
  win.htmx = null;
  vm.createContext(ctx);
  return {
    dom, ctx, win, uplots, pend, ls, marcar,
    avanzar(ms) {
      const hasta = now + ms;
      for (;;) {
        timers.sort((a, b) => a.at - b.at);
        if (!timers.length || timers[0].at > hasta) break;
        const t = timers.shift(); now = t.at; t.f();
      }
      now = hasta;
    },
    // como htmx: el evento siempre trae detail.target
    evento(type, target, detail) { const t = target || dom.body, e = { type, bubbles: true, detail: detail || { target: t } }; t.dispatchEvent(e); return e; },
    vivos() { return uplots.filter((u) => !u.destruido); },
    abiertos(pref) { return pend.filter((p) => !p.hecho && p.url.indexOf(pref) === 0); },
  };
}
const P = (ars, extra) => Object.assign({ n: 3, xs: [1, 2, 3], ars: ars, usd: [null, null, null], bid: [null, null, null], off: [null, null, null],
                                          nss: [10.5, 11.5, 12.5], codes: ["A", "B", "C"], meta: {}, ylabel: "TIREA", metric: "tirea" }, extra || {});

async function main() {
  // ═══ 1 · 4 · 8 · 9: el gráfico grande de Gráficos ════════════════════════
  {
    const m = mundo(), { h } = m.dom;
    const curve = h("select", { name: "curve", value: "lecap" }), metric = h("select", { name: "metric", value: "tirea" });
    const box = m.marcar(h("div", { id: "grafico-uplot" }, [h("div", { class: "skel" })]));
    m.dom.body.appendChild(h("form", { id: "graf-controls" }, [curve, metric]));
    m.dom.body.appendChild(box);
    m.dom.body.appendChild(h("textarea", { id: "graf-emis" }));
    m.ls.graf_emis = "X1; 15; 1,5; nota <img src=x onerror=alert(1)>";
    vm.runInContext(chartsJs, m.ctx);
    out.g_pide_al_cargar = eq(m.pend.map((p) => p.url), ["/graficos/data?curve=lecap&metric=tirea&curve2="]);
    m.pend[0].ok(P([10, 11, 12])); await flushN();
    const u = m.uplots[0];
    out.g_crea_un_chart = eq([m.uplots.length, u && u.data[1]], [1, [10, null, 11, 12]]);
    out.g_skeleton_fuera = eq(box.querySelectorAll(".skel").length, 0);
    // (9) ejes es-AR: coma decimal aunque el navegador esté en inglés
    out.eje_y_coma = t(() => eq(u.opts.axes[1].values(u, [7, 7.25, 7.5, null]), ["7%", "7,25%", "7,5%", ""]));
    out.eje_x_coma = t(() => eq(u.opts.axes[0].values(u, [0.5, 1, 1.25]), ["0,5", "1", "1,25"]));
    out.eje_miles = t(() => eq([m.ctx.yvEje.num(1234.5), m.ctx.yvEje.pct(-0.75), m.ctx.yvEje.num(1e21), m.ctx.yvEje.num(NaN)], ["1.234,5", "-0,75%", "1e+21", ""]));
    out.g_sin_hook_de_zoom = eq(u.opts.hooks.setScale === undefined, true);
    // (8) tooltip de la ★: el texto que pegó el usuario va escapado
    const tip = box.children.filter((c) => c.tagName === "DIV" && !c._cls.has("uplot"))[0];
    u.cursor = { idx: 1, top: u.valToPos(15, "y"), left: u.valToPos(1.5, "x") };
    u.opts.hooks.setCursor[0](u);
    out.tip_estrella_escapado = (tip.innerHTML.indexOf("<b>X1</b> · licitación · nota &lt;img src=x onerror=alert(1)&gt;") === 0 && tip.innerHTML.indexOf("<img") < 0)
      ? true : { got: tip.innerHTML };
    // (1) tick sin zoom: MISMO chart, datos nuevos, re-escala (repinta)
    m.avanzar(2500); m.evento("md-update");
    out.g_tick_pide = eq(m.abiertos("/graficos/data").length, 1);
    m.abiertos("/graficos/data")[0].ok(P([11, 12, 13])); await flushN();
    out.g_tick_sin_zoom_repinta = eq([m.uplots.length, u.data[1], u.resets, u.repintados, u.escalas], [1, [11, null, 12, 13], [undefined], 2, []]);
    // con zoom del usuario (escala x adentro de los datos): conserva SU ventana y repinta igual
    u.scales.x = { min: 1.4, max: 2.6 };
    m.avanzar(2500); m.evento("md-update");
    m.abiertos("/graficos/data")[0].ok(P([12, 13, 14])); await flushN();
    out.g_tick_con_zoom_conserva_y_repinta = eq([u.data[1], u.resets[1], u.escalas, u.repintados, u.scales.x], [[12, null, 13, 14], false, [["x", 1.4, 2.6]], 3, { min: 1.4, max: 2.6 }]);
    // doble click de uPlot = escala completa otra vez → vuelve a seguir los datos
    u.scales.x = { min: 1, max: 3 };
    m.avanzar(2500); m.evento("md-update");
    m.abiertos("/graficos/data")[0].ok(P([13, 14, 15])); await flushN();
    out.g_tras_doble_click_sigue = eq([u.resets[2], u.escalas.length, u.repintados], [undefined, 1, 4]);
    // corregir la ★ (sin pedido): se redibuja con el dato nuevo
    const emis = m.dom.document.getElementById("graf-emis");
    emis.value = "X1; 18; 1,5"; emis.dispatchEvent({ type: "input" }); m.avanzar(400);
    out.g_estrella_corregida_se_dibuja = eq([u.data[u.data.length - 1], u.repintados], [[null, 18, null, null], 5]);
    // (4) cambio de métrica PISADO por un refresh en vivo: la respuesta que llega recrea igual
    metric.value = "tem";
    m.avanzar(2500);
    metric.dispatchEvent({ type: "change" });                       // load(true)
    const p1 = m.abiertos("/graficos/data")[0];
    m.evento("md-update");                                          // el cambio recién salió: el tick no lo pisa
    out.g_tick_no_pisa_el_cambio = eq(m.abiertos("/graficos/data").length, 1);
    m.avanzar(2500); m.evento("md-update");                         // respuesta lenta: ahora sí entra un refresh
    const vivos = m.abiertos("/graficos/data");
    out.g_refresh_aborta_el_anterior = eq([p1.abortado, vivos.length, vivos[0] && vivos[0].url], [true, 1, "/graficos/data?curve=lecap&metric=tem&curve2="]);
    vivos[0].ok(P([60, 61, 62], { ylabel: "TEM", metric: "tem" })); await flushN();
    const u2 = m.uplots[m.uplots.length - 1];
    out.g_recrea_con_el_eje_nuevo = eq([m.uplots.length, u.destruido, u2.opts.axes[1].label, u2.data[1]], [2, true, "TEM (%)", [60, null, 61, 62]]);
    // …y el pegajoso se consume: el tick siguiente es setData, no otro chart
    m.avanzar(2500); m.evento("md-update");
    m.abiertos("/graficos/data")[0].ok(P([61, 62, 63], { ylabel: "TEM", metric: "tem" })); await flushN();
    out.g_despues_no_recrea = eq([m.uplots.length, u2.sets], [2, 1]);
  }

  // ═══ 10/12 · Gráficos: la curva NSS llega "cuando está" ══════════════════
  // El server ya no ajusta la regresión en el pedido: la primera vez de una
  // selección responde los puntos con `nss_pend` y sin curva. El gráfico se
  // dibuja igual, avisa "Ajustando la curva…" y vuelve a pedir (300 ms, después
  // cada 700), a lo sumo 8 veces seguidas por selección. Casos `gn_*`
  // (tests/test_graficos_nss_fondo.py).
  {
    const m = mundo(), { h } = m.dom;
    const curve = h("select", { name: "curve", value: "globales" }), metric = h("select", { name: "metric", value: "tirea" });
    const box = m.marcar(h("div", { id: "grafico-uplot" }, [h("div", { class: "skel" })]));
    m.dom.body.appendChild(h("form", { id: "graf-controls" }, [curve, metric]));
    m.dom.body.appendChild(box);
    m.dom.body.appendChild(h("textarea", { id: "graf-emis" }));
    m.ls.graf_emis = "X1; 15; 1,5";
    vm.runInContext(chartsJs, m.ctx);
    const PEND = (ars, extra) => P(ars, Object.assign({ nss: [], nss_pend: true }, extra || {}));
    const abiertos = () => m.abiertos("/graficos/data");
    const URL0 = "/graficos/data?curve=globales&metric=tirea&curve2=";
    m.pend[0].ok(PEND([10, 11, 12])); await flushN();
    const u = m.uplots[0], nota = box.querySelector(".graf-nss-pend");
    // serie 5 = la línea NSS; la ★ (duration 1,5) mete su x en el eje
    out.gn_sin_curva_dibuja_los_puntos = t(() => eq([m.uplots.length, u.data[0], u.data[1], u.data[5], box.querySelectorAll(".skel").length],
                                                      [1, [1, 1.5, 2, 3], [10, null, 11, 12], [null, null, null, null], 0]));
    out.gn_cartel_ajustando = t(() => eq([nota.textContent, nota.style.display], ["Ajustando la curva…", "block"]));
    // la ★ sin curva: no inventa un premio contra la NSS (queda la distancia al bono más cercano)
    const tip = box.children.filter((c) => c.tagName === "DIV" && !c._cls.has("uplot") && !c._cls.has("graf-nss-pend"))[0];
    u.cursor = { idx: 1, top: u.valToPos(15, "y"), left: u.valToPos(1.5, "x") };
    u.opts.hooks.setCursor[0](u);
    out.gn_estrella_sin_premio_contra_la_curva = (tip.innerHTML.indexOf("<b>X1</b>") === 0 && tip.innerHTML.indexOf("vs curva NSS") < 0 && tip.innerHTML.indexOf("vs A ") > 0)
      ? true : { got: tip.innerHTML };
    // vuelve a pedir solo: a los 300 ms y, si sigue sin curva, cada 700
    m.avanzar(299); const a0 = abiertos().length; m.avanzar(2);
    out.gn_reintenta_a_los_300 = eq([a0, abiertos().map((p) => p.url)], [0, [URL0]]);
    abiertos()[0].ok(PEND([10, 11, 12])); await flushN();
    m.avanzar(699); const a1 = abiertos().length; m.avanzar(2);
    out.gn_despues_cada_700 = eq([a1, abiertos().length], [0, 1]);
    // llega la curva: MISMO chart (setData), la línea con valores (interpolada en la ★), sin cartel ni más pedidos
    abiertos()[0].ok(P([10, 11, 12])); await flushN();
    out.gn_llega_la_curva = t(() => eq([m.uplots.length, u.data[5], nota.style.display], [1, [10.5, 11, 11.5, 12.5], "none"]));
    u.opts.hooks.setCursor[0](u);
    out.gn_estrella_con_premio_contra_la_curva = (tip.innerHTML.indexOf("vs curva NSS 11,00% → +4,00 pp") > 0) ? true : { got: tip.innerHTML };
    const n1 = m.pend.length; m.avanzar(6000);
    out.gn_con_curva_no_insiste = eq(m.pend.length, n1);
    // tope: una selección que no termina de ajustar se pide 1 + 8 veces y para (sin loop)
    curve.value = "tamar"; curve.dispatchEvent({ type: "change" });
    let pedidos = 0;
    for (let i = 0; i < 14; i++) {
      const ab = abiertos();
      if (!ab.length) break;
      pedidos++; ab[0].ok(PEND([20, 21, 22])); await flushN(); m.avanzar(800);
    }
    out.gn_tope_de_reintentos = eq([pedidos, abiertos().length], [9, 0]);
    // el refresh en vivo sigue (y la trae cuando esté), pero no vuelve a insistir por su cuenta
    m.avanzar(2500); m.evento("md-update");
    const vivo = abiertos().length;
    abiertos()[0].ok(PEND([20, 21, 22])); await flushN();
    const n2 = m.pend.length; m.avanzar(6000);
    out.gn_tick_pendiente_no_reinsiste = eq([vivo, m.pend.length - n2], [1, 0]);
    m.evento("md-update");
    abiertos()[0].ok(P([20, 21, 22])); await flushN();
    const u2 = m.uplots[m.uplots.length - 1];
    out.gn_tick_trae_la_curva = t(() => eq([u2.data[5], nota.style.display, m.vivos().length], [[10.5, 11, 11.5, 12.5], "none", 1]));
    // con la curva el contador vuelve a cero: otra selección insiste de nuevo
    m.avanzar(2500); curve.value = "lecap"; curve.dispatchEvent({ type: "change" });
    abiertos()[0].ok(PEND([30, 31, 32])); await flushN();
    m.avanzar(301);
    out.gn_otra_seleccion_insiste_de_nuevo = eq(abiertos().length, 1);
    // un cambio de selección antes de que venza el reintento lo cancela (no sale un pedido de más)
    abiertos()[0].ok(PEND([30, 31, 32])); await flushN();              // agenda el de 700 ms
    m.avanzar(100); metric.value = "tem"; metric.dispatchEvent({ type: "change" });
    const n3 = m.pend.length; m.avanzar(900);
    out.gn_cambio_cancela_el_reintento = eq([abiertos().length, m.pend.length - n3], [1, 0]);
    // con la pestaña oculta no pide
    abiertos()[0].ok(PEND([60, 61, 62], { ylabel: "TEM", metric: "tem" })); await flushN();
    m.dom.document.hidden = true;
    const n4 = m.pend.length; m.avanzar(900);
    out.gn_oculta_no_pide = eq(m.pend.length, n4);
    m.dom.document.hidden = false;
    // sin puntos no hay nada que esperar (ni cartel ni reintento)
    m.avanzar(2500); m.evento("md-update");
    abiertos()[0].ok({ n: 0, xs: [], ars: [], usd: [], nss: [], codes: [], bid: [], off: [], cmps: [], meta: {}, nss_pend: true }); await flushN();
    const n5 = m.pend.length; m.avanzar(900);
    out.gn_sin_puntos_no_reintenta = eq([m.pend.length - n5, nota.style.display], [0, "none"]);
  }
  {
    // YAS / Comparador · ubicación en la curva: misma respuesta sin curva
    const m = mundo(), { h } = m.dom;
    const res = h("div", { id: "yas-result" });
    m.dom.body.appendChild(res);
    vm.runInContext(chartsJs, m.ctx);
    const pts = JSON.stringify([{ c: "S9", d: 0.8, t: 32.5 }]);
    const caja = m.marcar(h("div", { "data-locate": "", "data-curve": "lecap", "data-plazo": "24hs", "data-pts": pts }));
    caja.dataset = { curve: "lecap", plazo: "24hs", pts: pts };
    res.appendChild(caja);
    m.evento("htmx:afterSwap", res, { target: res });
    await flushN(3);
    const base = { n: 3, xs: [0.5, 1.0, 1.5], ars: [30, null, 31], usd: [null, 8, null], codes: ["S1", "AL30C", "T1"], ylabel: "TIREA" };
    const ab = () => m.abiertos("/graficos/data");
    const series = () => m.vivos()[0].opts.series.map((s) => s.label);
    ab()[0].ok(Object.assign({ nss: [], nss_pend: true }, base)); await flushN();
    out.gn_locate_sin_curva_dibuja = t(() => eq([m.vivos().length, series()], [1, ["Dur", "ARS", "USD", "S9"]]));
    // la respuesta pendiente NO queda en el cache de 4 s del widget: se vuelve a pedir a los 300 ms
    m.avanzar(299); const b0 = ab().length; m.avanzar(2);
    out.gn_locate_vuelve_a_pedir = eq([b0, ab().length], [0, 1]);
    ab()[0].ok(Object.assign({ nss: [29.5, 30.2, 30.9] }, base)); await flushN();
    out.gn_locate_con_curva = t(() => eq([m.vivos().length, series(), caja.children[0].textContent.indexOf("S9 32,50% vs curva NSS (TIREA)") === 0],
                                         [1, ["Dur", "ARS", "USD", "NSS", "S9"], true]));
    const k0 = m.pend.length; m.avanzar(4000);
    out.gn_locate_con_curva_no_insiste = eq(m.pend.length, k0);
    // tope por caja: 1 + 4 pedidos si la curva no llega
    const caja2 = m.marcar(h("div", { "data-locate": "", "data-curve": "tamar", "data-plazo": "24hs", "data-pts": pts }));
    caja2.dataset = { curve: "tamar", plazo: "24hs", pts: pts };
    res.children.slice().forEach((c) => res.removeChild(c));
    res.appendChild(caja2);
    m.evento("htmx:afterSwap", res, { target: res });
    await flushN(3);
    let veces = 0;
    for (let i = 0; i < 9; i++) {
      if (!ab().length) break;
      veces++; ab()[0].ok(Object.assign({ nss: [], nss_pend: true }, base)); await flushN(); m.avanzar(800);
    }
    out.gn_locate_tope = eq([veces, ab().length], [5, 0]);
    // una caja que htmx ya reemplazó no se vuelve a dibujar
    const caja3 = m.marcar(h("div", { "data-locate": "", "data-curve": "cer", "data-plazo": "24hs", "data-pts": pts }));
    caja3.dataset = { curve: "cer", plazo: "24hs", pts: pts };
    res.children.slice().forEach((c) => res.removeChild(c));
    res.appendChild(caja3);
    m.evento("htmx:afterSwap", res, { target: res });
    await flushN(3);
    ab()[0].ok(Object.assign({ nss: [], nss_pend: true }, base)); await flushN();
    res.removeChild(caja3);
    const k1 = m.pend.length; m.avanzar(900);
    out.gn_locate_caja_reemplazada_no_pide = eq(m.pend.length, k1);
  }

  // ═══ 6 · 7a: cuadro de todas las curvas ══════════════════════════════════
  {
    const m = mundo(), { h } = m.dom;
    const dmin = h("input", { name: "dmin", value: "99" });
    const grid = m.marcar(h("div", { "data-graf-multi": "" }));
    m.dom.body.appendChild(h("form", { id: "graf-controls" }, [dmin, h("input", { name: "plazo", value: "24hs" })]));
    m.dom.body.appendChild(h("div", { id: "graf-multi-card" }, [
      h("button", { id: "graf-multi-toggle" }, [h("span", { class: "graf-emis-caret" })]),
      h("span", { id: "graf-multi-n" }), h("div", { id: "graf-multi-body" }, [grid])]));
    vm.runInContext(chartsJs, m.ctx);
    const cv = (k) => ({ k: k, l: "Curva " + k, n: 5, x: [1, 2, 3, 4, 5], y: [10, 11, 12, 13, 14], c: ["A", "B", "C", "D", "E"], u: [0, 0, 0, 0, 0], gx: [], gy: [] });
    const hijos = () => grid.children.map((n) => (n._cls.has("gm-vacio") ? "CARTEL" : (n._cls.has("gm-cell") ? "celda:" + n.querySelector("a").textContent : "?:" + n.textContent)));
    m.abiertos("/graficos/multi")[0].ok({ ylabel: "TIREA", curvas: [] }); await flushN();
    out.multi_vacio_cartel = t(() => eq([hijos(), grid.querySelector(".gm-vacio").textContent, grid._txt], [["CARTEL"], "Sin curvas con cotización.", ""]));
    dmin.value = ""; dmin.dispatchEvent({ type: "change" }); m.avanzar(300);
    m.abiertos("/graficos/multi")[0].ok({ ylabel: "TIREA", curvas: [cv("cer"), cv("lecap")] }); await flushN();
    out.multi_vuelven_las_curvas_sin_cartel = eq([hijos(), m.vivos().length], [["celda:Curva cer", "celda:Curva lecap"], 2]);
    out.multi_eje_es_ar = t(() => eq(m.uplots[0].opts.axes[1].values(null, [29.5, 30]), ["29,5%", "30%"]));
    // una curva que deja de venir: su celda se va Y su uPlot se destruye
    m.avanzar(6000); m.evento("md-update");
    m.abiertos("/graficos/multi")[0].ok({ ylabel: "TIREA", curvas: [cv("lecap")] }); await flushN();
    out.multi_celda_que_se_va_destruye_su_chart = eq([hijos(), m.vivos().length, m.uplots.filter((u) => u.destruido).length], [["celda:Curva lecap"], 1, 1]);
    m.avanzar(6000); m.evento("md-update");
    m.abiertos("/graficos/multi")[0].ok({ ylabel: "TIREA", curvas: [] }); await flushN();
    out.multi_vuelve_el_cartel_una_vez = eq([hijos(), m.vivos().length], [["CARTEL"], 0]);
  }

  // ═══ 6: charts adentro de contenido que htmx reemplaza ═══════════════════
  {
    const m = mundo(), { h } = m.dom;
    const det = h("div", { id: "fondos-detalle" });
    m.dom.body.appendChild(det);
    vm.runInContext(chartsJs, m.ctx);
    const chart = JSON.stringify({ x: [1700000000, 1700086400, 1700172800], series: [{ label: "Fondo", y: [100, 101, 102], color: "acc" }], ref: 100 });
    function panel() {
      const cajas = [0, 1, 2].map(() => m.marcar(h("div", { "data-fondos-chart": "" }, [h("script", { type: "application/json", text: chart })])));
      det.children.slice().forEach((c) => det.removeChild(c));
      cajas.forEach((c) => det.appendChild(c));
      m.evento("htmx:afterSwap", det);
    }
    for (let i = 0; i < 10; i++) panel();
    out.fondos_10_paneles_3_vivos = t(() => eq([m.uplots.length, m.vivos().length, m.ctx.yvCharts.n()], [30, 3, 3]));
    // un swap que NO toca el panel (otro contenedor) no destruye lo que sigue en pantalla
    const otro = h("div", { id: "otro" }); m.dom.body.appendChild(otro); m.evento("htmx:afterSwap", otro);
    out.fondos_swap_ajeno_no_destruye = eq(m.vivos().length, 3);
    det.children.slice().forEach((c) => det.removeChild(c)); m.evento("htmx:afterSwap", det);
    out.fondos_panel_cerrado_destruye = t(() => eq([m.vivos().length, m.ctx.yvCharts.n()], [0, 0]));
  }
  {
    // YAS · ubicación en la curva: una caja [data-locate] nueva por recompute
    const m = mundo(), { h } = m.dom;
    const res = h("div", { id: "yas-result" });
    m.dom.body.appendChild(res);
    vm.runInContext(chartsJs, m.ctx);
    const curva = { n: 3, xs: [0.5, 1.0, 1.5], ars: [30, null, 31], usd: [null, 8, null], nss: [29.5, 30.2, 30.9], codes: ["S1", "AL30C", "T1"], ylabel: "TIREA" };
    for (let i = 0; i < 8; i++) {
      res.children.slice().forEach((c) => res.removeChild(c));
      res.appendChild(m.marcar(h("div", { "data-locate": "", "data-curve": "lecap", "data-plazo": "24hs", "data-pts": JSON.stringify([{ c: "S9", d: 0.8, t: 32.5 }]) })));
      res.children[0].dataset = { curve: "lecap", plazo: "24hs", pts: JSON.stringify([{ c: "S9", d: 0.8, t: 32.5 }]) };
      m.evento("htmx:afterSwap", res, { target: res });
      await flushN(3);
      m.abiertos("/graficos/data").forEach((p) => p.ok(curva));
      await flushN();
    }
    out.yas_8_recomputes_1_vivo = eq([m.uplots.length, m.vivos().length], [8, 1]);
    const ul = m.vivos()[0];
    out.locate_leyenda_y_eje = t(() => eq([ul.opts.series[0].label, ul.opts.series[0].value(ul, 0.8), ul.opts.axes[0].values(ul, [0.5, 1])], ["Dur", "0,80", ["0,5", "1"]]));
  }

  // ═══ 7b: Históricos · Macro — un pedido que falla deja error + Reintentar ══
  {
    const m = mundo(), { h } = m.dom;
    const box = m.marcar(h("div", { id: "hist-macro-uplot" }, [h("div", { class: "skel", text: "Cargando gráfico…" })]));
    m.dom.body.appendChild(h("div", { id: "hm-ctrls" }, [h("select", { name: "serie", value: "cer" })]));
    m.dom.body.appendChild(box);
    vm.runInContext(chartsJs, m.ctx);
    m.abiertos("/historicos/data")[0].ok("<html>Error interno</html>", 500); await flushN();
    const btn = box.querySelector("button");
    out.macro_error_con_reintento = t(() => eq([box.textContent, box.querySelectorAll(".skel").length, !!btn, box.querySelector(".alert")._cls.has("alert-error")],
                                               ["No se pudo cargar el gráfico. Reintentar", 0, true, true]));
    if (btn) btn.click(); else m.dom.document.querySelector("[name=serie]").dispatchEvent({ type: "change" });
    out.macro_reintenta = eq(m.abiertos("/historicos/data").length, 1);
    m.abiertos("/historicos/data")[0].ok({ n: 2, x: [1700000000, 1700086400], y: [1, 2], label: "CER" }); await flushN();
    const um = m.vivos()[0];
    out.macro_dibuja_y_saca_el_error = eq([m.vivos().length, box.querySelectorAll(".alert").length], [1, 0]);
    out.macro_leyenda_fecha_y_eje = t(() => eq([um.opts.series[0].label, um.opts.axes[1].values(um, [1234.5, 2])], ["Fecha", ["1.234,5", "2"]]));
    // un corte de red también (rechazo del fetch) y sólo cuenta el pedido vigente
    const sel = m.dom.document.querySelector("[name=serie]");
    sel.dispatchEvent({ type: "change" });
    m.abiertos("/historicos/data")[0].falla(); await flushN();
    out.macro_corte_de_red = eq([box.textContent, m.vivos().length], ["No se pudo cargar el gráfico. Reintentar", 0]);
  }

  // ═══ 3: orden por columna y flashes (funciones puras de app.js) ══════════
  {
    const c = {};
    vm.createContext(c);
    vm.runInContext(corte(appJs, "  var SUF = { k: 1e3", "  function applySort(table)", "parseAr") + "\nthis.parseAr = parseAr;", c);
    vm.runInContext(corte(appJs, "  var SUF_HUM = {", "  // key por (índice de tabla", "num de los flashes") + "\nthis.num = num;", c);
    const orden = (xs) => xs.slice().sort((a, b) => c.parseAr(a) - c.parseAr(b));
    out.sort_volumen_con_sufijos = eq(orden(["950,0k", "800", "12,5M", "2,3MM", "1,2M", "1,5B"]), ["800", "950,0k", "1,2M", "12,5M", "2,3MM", "1,5B"]);
    out.sort_fechas = eq(orden(["09/11/2026", "15/01/2027", "30/04/2027", "30/06/2028", "31/03/2027", "01/12/26"]),
                         ["09/11/2026", "01/12/26", "15/01/2027", "31/03/2027", "30/04/2027", "30/06/2028"]);
    out.sort_iso_y_horas = eq([orden(["2026-11-09", "2025-12-31", "2026-02-01"]), orden(["15:32:10", "09:05", "15:31:59"])],
                              [["2025-12-31", "2026-02-01", "2026-11-09"], ["09:05", "15:31:59", "15:32:10"]]);
    out.sort_numeros_de_siempre = eq(["1.234,56", "12,5%", "▲ 0,33", "-3,10", "−3,10", "739000", "—", "", "GD30", "S16F7M", "·"].map(c.parseAr),
                                     [1234.56, 12.5, 0.33, -3.1, -3.1, 739000, null, null, null, null, null]);
    out.flash_num = eq(["950,0k", "1,0M", "2,3MM", "1.234,56", "7,23%", "▲ 0,33", "—", "", "AL30"].map(c.num),
                       [950000, 1000000, 2300000000, 1234.56, 7.23, 0.33, null, null, null]);
    out.flash_volumen_que_sube_es_verde = eq(c.num("1,0M") > c.num("950,0k"), true);
  }

  // ═══ 2: el delta por filas conserva el filtro de la tabla ════════════════
  {
    const handlers = {}, eventos = [];
    const fila = (code, last, sz) => {
      const celdas = [code, last, sz].map((t) => ({ textContent: t, querySelector: () => null }));
      const r = { code, cells: celdas, style: { display: "" }, classList: { contains: () => false },
                  getAttribute: (k) => (k === "data-code" ? code : null),
                  get textContent() { return celdas.map((x) => x.textContent).join(" "); } };
      r.replaceWith = (nu) => { rows[rows.indexOf(r)] = nu; };
      return r;
    };
    const rows = [fila("AL30", "80,10", "2,0M"), fila("GD30", "82,50", "500"), fila("TX26", "747,10", "3,5M")];
    const tabla = { tBodies: [{ get rows() { return rows; } }],
                    querySelector: (sel) => { const mm = /data-code="([^"]+)"/.exec(sel); return rows.find((r) => r.code === mm[1]) || null; },
                    querySelectorAll: () => [] };
    const bar = { getAttribute: () => "#mercado-tbl", querySelector: () => null, closest: () => bar };
    let nuevas = [];
    const doc = { readyState: "complete",
                  body: { addEventListener: (k, f) => { (handlers[k] = handlers[k] || []).push(f); },
                          dispatchEvent: (e) => { eventos.push(e.type); (handlers[e.type] || []).forEach((f) => f(e)); return true; } },
                  querySelector: (s) => (s === "#mercado-tbl" ? tabla : null),
                  querySelectorAll: (s) => (s === "[data-table-filters]" ? [bar] : []),
                  createElement: () => ({ set innerHTML(v) {}, content: { querySelectorAll: () => nuevas } }),
                  addEventListener() {} };
    const c = { document: doc, window: {}, console, CustomEvent: function (t, i) { this.type = t; this.detail = i && i.detail; } };
    vm.createContext(c);
    // filtros (IIFE entero) + deltaApply con sus dependencias reales (num) y flashes mudos
    const filtros = corte(appJs, "// Filtros de tabla client-side", "// ── Posiciones: Last editable", "filtros de tabla");
    vm.runInContext(filtros.slice(filtros.indexOf("(function () {")), c);
    vm.runInContext("var MAX_CELLS = 1500; function flash() {} function flashFlush() {}\n" +
                    corte(appJs, "  var SUF_HUM = {", "  // key por (índice de tabla", "num") +
                    corte(appJs, "  function deltaApply(tbl, html) {", "  // Plazo total del delta", "deltaApply") + "\nthis.deltaApply = deltaApply;", c);
    const visibles = () => rows.filter((r) => r.style.display !== "none").map((r) => r.code);
    const fire = (k, e) => (handlers[k] || []).forEach((f) => f(e));
    fire("input", { target: { hasAttribute: (a) => a === "data-f-text", value: "al30", closest: () => bar } });
    out.filtro_texto = eq(visibles(), ["AL30"]);
    nuevas = [fila("GD30", "82,60", "500")];
    out.delta_aplica = eq(c.deltaApply(tabla, "<tr>…</tr>"), true);
    out.delta_no_deshace_el_filtro = eq([visibles(), rows[1].cells[1].textContent, eventos], [["AL30"], "82,60", ["tables:delta"]]);
    nuevas = [fila("TX26", "747,30", "3,5M")]; c.deltaApply(tabla, "x");
    out.delta_otro_tick_sigue_filtrado = eq(visibles(), ["AL30"]);
    // regla numérica: la fila nueva se evalúa con SUS valores (entra y sale del filtro)
    fire("input", { target: { hasAttribute: (a) => a === "data-f-text", value: "", closest: () => bar } });
    const barR = { getAttribute: () => "#mercado-tbl", closest: () => barR,
                   querySelector: (s) => (s === "[data-f-col]" ? { value: "2", options: [{ text: "Bid sz" }], selectedIndex: 0 }
                     : s === "[data-f-op]" ? { value: ">=" } : s === "[data-f-val]" ? { value: "1M" } : null) };
    fire("click", { target: { closest: (s) => (s === "[data-f-add]" ? { closest: () => barR } : null) } });
    out.filtro_regla = eq(visibles(), ["AL30", "TX26"]);
    nuevas = [fila("AL30", "80,20", "1.000")]; c.deltaApply(tabla, "x");
    out.delta_fila_que_deja_de_cumplir_se_oculta = eq(visibles(), ["TX26"]);
    nuevas = [fila("GD30", "82,70", "1,2M")]; c.deltaApply(tabla, "x");
    out.delta_fila_que_pasa_a_cumplir_aparece = eq(visibles(), ["GD30", "TX26"]);
    nuevas = [fila("NUEVO", "1", "1")];
    out.delta_fila_desconocida_pide_swap_completo = eq(c.deltaApply(tabla, "x"), false);
  }

  // ═══ 7c: Ctrl+K — /market/codes caído se vuelve a pedir ══════════════════
  {
    const pend = [];
    const c = { console, Error, fetch: (u) => new Promise((res, rej) => pend.push({ u, res, rej })) };
    vm.createContext(c);
    vm.runInContext("var codes = null, codesBusy = false, sel = 0, renders = 0, box = { style: {} }, inp = { value: 'x', focus: function () {} };\n" +
                    "function ensureBox() {} function render() { renders++; }\n" +
                    corte(appJs, "  function open() {\n    ensureBox();", "  function close() {", "open de Ctrl+K") +
                    "\nthis.ck = { open: open, codes: function () { return codes; }, busy: function () { return codesBusy; } };", c);
    c.ck.open(); c.ck.open();
    out.ck_un_pedido_en_vuelo = eq(pend.length, 1);
    pend[0].res({ ok: false, status: 503, json: () => Promise.resolve({}) }); await flushN();
    out.ck_503_no_queda_como_bajado = eq([c.ck.codes(), c.ck.busy()], [null, false]);
    c.ck.open();
    out.ck_reintenta_al_reabrir = eq(pend.length, 2);
    pend[1].rej(new Error("red")); await flushN();
    c.ck.open();
    pend[2].res({ ok: true, json: () => Promise.resolve({ items: [{ c: "AL30", v: "09/07/2030" }] }) }); await flushN();
    c.ck.open();
    out.ck_con_respuesta_no_vuelve_a_pedir = eq([pend.length, c.ck.codes()], [3, [{ c: "AL30", v: "09/07/2030" }]]);
  }

  // ═══ prefs: una clave que este navegador ya tenía y el server no ═════════
  {
    const prefsSrc = (() => { const b = corte(appJs, "// ── Prefs por usuario en el server", "// ── Campana de alertas", "prefs"); return b.slice(b.indexOf("(function () {")); })();
    async function caso(local, remoto, getOk) {
      const posts = [], ls = Object.assign({}, local);
      const c = { console, JSON, Object, setInterval: () => 0, Blob: function () {},
                  localStorage: { getItem: (k) => (k in ls ? ls[k] : null), setItem: (k, v) => { ls[k] = String(v); } },
                  document: { body: {}, hidden: false, addEventListener() {}, documentElement: { setAttribute() {} } },
                  navigator: {}, window: { addEventListener() {} } };
      c.fetch = (u, o) => {
        if (o && o.method === "POST") { posts.push(JSON.parse(o.body)); return Promise.resolve({ ok: true }); }
        return getOk === false ? Promise.reject(new Error("red")) : Promise.resolve({ ok: true, json: () => Promise.resolve({ prefs: remoto }) });
      };
      vm.createContext(c);
      vm.runInContext(prefsSrc, c);
      await flushN();
      c.window.yvPrefsPush(); await flushN();                    // la vuelta de los 30 s
      return { posts, ls };
    }
    const a = await caso({ curvas_combos: "[1]", yas_theme: "dark" }, { yas_theme: "dark" });
    out.prefs_sube_la_que_el_server_no_tiene = eq(a.posts, [{ curvas_combos: "[1]" }]);
    const b = await caso({ curvas_combos: "[1]" }, { curvas_combos: "[1]", fx_rail: "0" });
    out.prefs_nada_nuevo_sin_post = eq([b.posts, b.ls.fx_rail], [[], "0"]);
    const d = await caso({ curvas_combos: "[1]" }, {}, false);
    out.prefs_get_caido_no_pisa_el_server = eq(d.posts, []);
    const e = await caso({ graf_emis: new Array(4002).join("x") }, {});
    out.prefs_valor_que_el_server_no_guarda_no_insiste = eq(e.posts, []);
    const f = await caso({ book_y: "tem", "book-y": "tem" }, { "book-y": "tirea" });
    out.prefs_local_distinta_no_se_pisa = eq([f.posts, f.ls["book-y"]], [[], "tem"]);
  }
}

main().then(() => { process.stdout.write(JSON.stringify(out)); }, (e) => { out._error = String(e && e.stack || e); process.stdout.write(JSON.stringify(out)); process.exit(1); });
