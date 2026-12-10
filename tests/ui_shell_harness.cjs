// Harness de la barra superior (10/12): corre el JS REAL de static/js/app.js en
// un VM de Node con reloj virtual y un DOM mínimo (sin jsdom). Lo invoca
// tests/test_ui_shell_1012.py; imprime JSON.
//   A) estado del feed EN PALABRAS (#live-meta, meta()): "En vivo · HH:MM",
//      "Mercado quieto", "Conectando…", "Feed caído", "Precios viejos", "Sin
//      conexión", "En vivo" sin hora mientras la pestaña no vio un tick propio
//      y el server dice que el feed manda datos; link a /salud o /conexion;
//      los ticks por minuto en el title; sin escrituras al DOM si no cambió.
//   B) menús desplegables ([data-dd]: el menú de usuario y el «Más» de las
//      pestañas; el DOM de prueba usa varios en una barra): click abre /
//      cierra, uno a la vez, click y toque afuera, Esc devuelve el foco,
//      Enter / ↓ / ↑ / Inicio / Fin / Tab, ← → entre vecinos, un link cierra,
//      el tema no, y el menú no se sale de la pantalla.
//   C) Ctrl+K lista las pestañas en el orden de la barra (data-ord si viene).
//   D) pestañas en fila: las que no entran pasan al menú «Más», la activa
//      queda siempre a la vista, y si entran todas «Más» no se muestra.
"use strict";
const fs = require("fs"), vm = require("vm"), path = require("path");
const appJs = fs.readFileSync(path.join(__dirname, "..", "backend", "static", "js", "app.js"), "utf8").replace(/\r\n/g, "\n");

function tramo(desde, hasta, nombre) {
  const a = appJs.indexOf(desde), b = a < 0 ? -1 : appJs.indexOf(hasta, a);
  if (a < 0 || b < 0) { throw new Error("No encuentro " + nombre + " en app.js"); }
  return appJs.slice(a, b);
}

// ── A) motor live: mismos marcadores que tests/live_engine_harness.cjs ──────
const marca = appJs.indexOf("// htmx custom");
const begin = appJs.lastIndexOf("(function () {", marca);
const end = appJs.indexOf("// ── Orden por columna", begin);
if (marca < 0 || begin < 0 || end < 0) { throw new Error("No encuentro el motor live en app.js"); }
const liveCode = appJs.slice(begin, end);

// opts.sse: true = EventSource simulado (abre a los 100 ms; los mensajes se
// mandan a mano con e.sse().onmessage). Sin sse = sondeo de /market/seq, que
// contesta `e.seq.v` o falla si `e.seq.caido`.
function envLive(opts) {
  opts = opts || {};
  let now = 1765377000000, id = 0;                 // un instante cualquiera (ms)
  const timers = new Map(), sses = [], handlers = {};
  const health = { feed_down: false }, seq = { v: 5, caido: false };
  const escrituras = { txt: 0, href: 0 };
  const carteles = [];
  const cls = new Set();
  const meta = {
    _t: "", get textContent() { return this._t; }, set textContent(v) { this._t = String(v); escrituras.txt++; },
    classList: { add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c) },
  };
  const link = { _h: "/salud", title: "", getAttribute() { return this._h; }, setAttribute(k, v) { this._h = v; escrituras.href++; } };
  const dot = { dataset: {}, title: "" };
  const document = {
    hidden: false, readyState: "complete",
    body: { addEventListener(n, f) { handlers[n] = f; }, appendChild(el) { carteles.push(el); } },
    createElement() { return { className: "", textContent: "", attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, addEventListener(n, f) { this["on" + n] = f; } }; },
    addEventListener(n, f) { handlers[n] = f; },
    getElementById(n) { return n === "live-dot" ? dot : (n === "live-meta" ? meta : (n === "live-link" ? link : null)); },
    querySelectorAll() { return []; },
  };
  function fetch(url) {
    if (url === "/market/health") { return Promise.resolve({ text: async () => JSON.stringify(health) }); }
    if (url === "/market/seq") {
      if (seq.caido) { return Promise.reject(new Error("sin red")); }
      return Promise.resolve({ text: async () => String(seq.v) });
    }
    return Promise.resolve({ text: async () => "", ok: true, headers: { get: () => null } });
  }
  function vSetTimeout(f, ms) { const k = ++id; timers.set(k, { f, ms, next: now + ms }); return k; }
  class EventSourceMock {
    constructor() {
      this.readyState = 0; this.closed = false; sses.push(this);
      vSetTimeout(() => { if (!this.closed) { this.readyState = 1; if (this.onopen) { this.onopen({}); } } }, 100);
    }
    close() { this.closed = true; this.readyState = 2; }
  }
  const window = { location: { href: "" },
    localStorage: { getItem: () => null }, matchMedia: () => ({ matches: false }),
    htmx: { config: {}, trigger() {}, process() {} }, requestAnimationFrame: (f) => f(),
  };
  class FechaVirtual extends Date {
    constructor(...a) { if (a.length) { super(...a); } else { super(now); } }
    static now() { return now; }
  }
  const context = {
    window, document, fetch, performance: { now: () => now }, Date: FechaVirtual,
    console, Promise, Math, parseInt, isNaN, String, Number, Error, JSON,
    AbortController: class { constructor() { this.signal = {}; } abort() {} },
    setInterval(f, ms) { const k = ++id; timers.set(k, { f, ms, next: now + ms, repeat: true }); return k; },
    setTimeout: vSetTimeout,
    clearInterval(k) { timers.delete(k); }, clearTimeout(k) { timers.delete(k); },
  };
  if (opts.sse) { window.EventSource = EventSourceMock; context.EventSource = EventSourceMock; }
  vm.runInNewContext(liveCode, context, { filename: "app.js:live-engine" });
  async function flush() { for (let i = 0; i < 12; i++) { await Promise.resolve(); } }
  async function advance(ms) {
    const target = now + ms;
    for (;;) {
      const next = [...timers].filter(([, t]) => t.next <= target).sort((a, b) => a[1].next - b[1].next)[0];
      if (!next) { break; }
      now = next[1].next;
      if (next[1].repeat) { next[1].next += next[1].ms; } else { timers.delete(next[0]); }
      next[1].f();
      await flush();
    }
    now = target;
    await flush();
  }
  const hhmm = (ms) => { const d = new Date(ms); return ("0" + d.getHours()).slice(-2) + ":" + ("0" + d.getMinutes()).slice(-2); };
  return { meta, link, dot, health, seq, escrituras, cls, handlers, document, advance, flush, hhmm, carteles, window,
           ahora: () => now, sse: () => sses[sses.length - 1],
           foto() { return { txt: meta.textContent, href: link.getAttribute("href"), title: link.title, dot: dot.dataset.state || null, alarma: cls.has("feed-down-txt") }; } };
}

// ── B) DOM mínimo para los desplegables ────────────────────────────────────
function mini() {
  const doc = { activeElement: null, handlers: {}, documentElement: { clientWidth: 390, clientHeight: 700 } };
  function compuesto(el, sel) {
    const m = /^([a-zA-Z0-9]*)((?:[.#][\w-]+|\[[^\]]+\])*)$/.exec(sel.trim());
    if (!m) { throw new Error("selector no soportado por el harness: " + sel); }
    if (m[1] && el.tagName !== m[1].toUpperCase()) { return false; }
    const partes = m[2].match(/[.#][\w-]+|\[[^\]]+\]/g) || [];
    return partes.every((p) => {
      if (p[0] === ".") { return el._cls.has(p.slice(1)); }
      if (p[0] === "#") { return el.attrs.id === p.slice(1); }
      const a = /^\[([\w-]+)(?:(\^?=)"?([^"\]]*)"?)?\]$/.exec(p);
      if (!a) { throw new Error("atributo no soportado: " + p); }
      if (!(a[1] in el.attrs)) { return false; }
      if (!a[2]) { return true; }
      return a[2] === "=" ? el.attrs[a[1]] === a[3] : String(el.attrs[a[1]]).indexOf(a[3]) === 0;
    });
  }
  class El {
    constructor(tag, attrs, kids) {
      this.tagName = tag.toUpperCase(); this.attrs = Object.assign({}, attrs || {}); this.children = []; this.parent = null;
      this.style = {}; this.rect = { left: 0, right: 0, top: 0, bottom: 0 };
      this._cls = new Set(String(this.attrs.class || "").split(/\s+/).filter(Boolean));
      (kids || []).forEach((k) => { k.parent = this; this.children.push(k); });
      const s = this._cls;
      this.classList = { add: (c) => s.add(c), remove: (c) => s.delete(c), contains: (c) => s.has(c) };
    }
    getAttribute(n) { return n in this.attrs ? this.attrs[n] : null; }
    setAttribute(n, v) { this.attrs[n] = String(v); }
    hasAttribute(n) { return n in this.attrs; }
    matches(sel) { return sel.split(",").some((s) => compuesto(this, s)); }
    closest(sel) { let e = this; while (e) { if (e.matches(sel)) { return e; } e = e.parent; } return null; }
    contains(o) { let e = o; while (e) { if (e === this) { return true; } e = e.parent; } return false; }
    querySelectorAll(sel) { const out = []; (function walk(e) { e.children.forEach((c) => { if (c.matches(sel)) { out.push(c); } walk(c); }); })(this); return out; }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
    focus() { doc.activeElement = this; }
    getBoundingClientRect() { return this.rect; }
  }
  const h = (tag, attrs, kids) => new El(tag, attrs, kids);
  const item = (txt, href) => h("a", { class: "dd-item", role: "menuitem", href, txt });
  const grupo = (key, links) => h("div", { class: "nav-group", "data-dd": "" }, [
    h("button", { class: "tab nav-group-btn", "data-dd-btn": "", "aria-expanded": "false", txt: "grupo " + key }),
    h("div", { class: "dd-menu", id: "nav-menu-" + key, role: "menu" }, [h("div", { class: "dd-h" })].concat(links.map((l) => item(l, "/" + l)))),
  ]);
  const nav = h("nav", { class: "tabs", id: "nav-tabs" }, [
    h("a", { class: "tab", href: "/inicio", txt: "inicio" }),
    grupo("mercado", ["mercado", "curves", "tasas"]),
    grupo("analisis", ["yas", "comparador"]),
  ]);
  const tema = h("button", { role: "menuitemradio", "data-theme-opt": "light", txt: "claro" });
  const atajos = h("button", { class: "dd-item", role: "menuitem", "data-dd-close": "", txt: "atajos" });
  const usuario = h("div", { class: "user-menu", "data-dd": "" }, [
    h("button", { class: "user-btn", "data-dd-btn": "", "aria-expanded": "false", txt: "usuario" }),
    h("div", { class: "dd-menu dd-right", id: "user-menu", role: "menu" }, [
      item("salud", "/salud"), h("div", { class: "dd-row" }, [h("span", { class: "theme-switch" }, [tema])]), atajos, item("salir", "/logout"),
    ]),
  ]);
  const afuera = h("main", { class: "content" }, [h("p", {})]);
  const body = h("body", {}, [h("header", { class: "topbar" }, [nav, h("div", { class: "topbar-meta" }, [usuario])]), afuera]);
  doc.body = body;
  doc.addEventListener = (n, f) => { (doc.handlers[n] = doc.handlers[n] || []).push(f); };
  const window = { innerWidth: 390, innerHeight: 700, handlers: {}, addEventListener(n, f) { (this.handlers[n] = this.handlers[n] || []).push(f); } };
  const code = tramo("// ── Menús desplegables de la barra", "// ── Pestañas que no entran", "los menús desplegables");
  vm.runInNewContext(code, { window, document: doc, Array, Math, String }, { filename: "app.js:menus" });
  const ev = (tipo, target, extra) => {
    const e = Object.assign({ target, prevented: false, preventDefault() { this.prevented = true; } }, extra || {});
    (doc.handlers[tipo] || []).forEach((f) => f(e));
    return e;
  };
  const dds = body.querySelectorAll("[data-dd]");
  const btn = (i) => dds[i].querySelector("[data-dd-btn]");
  return { doc, window, body, nav, dds, btn, tema, atajos, afuera, usuario,
           click: (t, detail) => ev("click", t, { detail: detail === undefined ? 1 : detail }),
           toque: (t) => ev("pointerdown", t),
           tecla: (k, t) => ev("keydown", t || doc.activeElement || body, { key: k }),
           abiertos: () => dds.map((d, i) => (d.classList.contains("open") ? i : -1)).filter((i) => i >= 0),
           foco: () => (doc.activeElement ? doc.activeElement.attrs.txt : null) };
}

(async () => {
  const out = {};

  // A1) SSE sano, mercado parado al abrir: nada antes de la primera seq →
  //     "Mercado quieto" → tick: "En vivo · HH:MM" (+ ticks en el title) → 26 s
  //     sin ticks: "Mercado quieto". Sin escrituras si el texto no cambia.
  {
    const e = envLive({ sse: true });
    await e.flush();
    const antes = e.foto();                                   // todavía sin seq: no se inventa un estado
    await e.advance(100); e.sse().onmessage({ data: "5" }); await e.flush();
    const quieto = e.foto();
    e.sse().onmessage({ data: "6" }); await e.flush();
    const vivo = e.foto(), esperado = "En vivo · " + e.hhmm(e.ahora());
    const w0 = e.escrituras.txt;
    await e.advance(11000);                                   // dos renders por timer, mismo minuto, mismo texto
    const sinCambio = e.escrituras.txt - w0;
    e.sse().onmessage({ data: "7" }); await e.flush();
    const dos = e.foto();
    await e.advance(26000);
    const despues = e.foto();
    out.vivo_y_quieto = { antes, quieto, vivo, esperado, dos_title: dos.title, despues, escrituras_sin_cambio: sinCambio,
      ok: antes.txt === "" && quieto.txt === "Mercado quieto" && quieto.dot === "idle" &&
          vivo.txt === esperado && /^En vivo · \d\d:\d\d$/.test(vivo.txt) && vivo.dot === "live" && vivo.href === "/salud" &&
          /1 tick en el último minuto/.test(vivo.title) && /2 ticks en el último minuto/.test(dos.title) && !/t\/min/.test(dos.title) &&
          sinCambio === 0 && despues.txt === "Mercado quieto" && despues.dot === "idle" && !despues.alarma };
  }
  // A2) alarmas: feed caído y precios viejos mandan sobre todo, van en rojo y
  //     llevan a /conexion; al recuperarse vuelve el texto normal y /salud.
  {
    const e = envLive({ sse: true });
    await e.flush(); await e.advance(100); e.sse().onmessage({ data: "5" }); await e.flush();
    e.sse().onmessage({ data: "6" }); await e.flush();
    e.health.feed_down = true; await e.advance(15000);
    const caido = e.foto();
    e.health.feed_down = false; e.health.warn = "sin ticks BYMA hace 7 min — precios posiblemente viejos"; await e.advance(15000);
    const viejos = e.foto();
    delete e.health.warn; await e.advance(15000);
    const vuelve = e.foto();
    out.alarmas = { caido, viejos, vuelve,
      ok: caido.txt === "Feed caído" && caido.alarma && caido.href === "/conexion" && caido.dot === "down" &&
          viejos.txt === "Precios viejos" && viejos.alarma && viejos.href === "/conexion" && viejos.dot === "stale" &&
          vuelve.txt === "Mercado quieto" && !vuelve.alarma && vuelve.href === "/salud" };
  }
  // A3) conectando (sesión abierta, WS en handshake): no es caída ni quieto.
  {
    const e = envLive({ sse: true });
    e.health.feed_down = true; e.health.connecting = true;
    await e.flush(); await e.advance(100); e.sse().onmessage({ data: "5" }); await e.flush();
    await e.advance(6000);
    const conectando = e.foto();
    out.conectando = { conectando, ok: conectando.txt === "Conectando…" && !conectando.alarma && conectando.href === "/salud" && conectando.dot === "idle" };
  }
  // A4) pestaña recién abierta con el feed mandando datos (feed_alive): no se
  //     anuncia "Mercado quieto" antes del primer tick propio; si en 20 s no
  //     llega ninguno, sí.
  {
    const e = envLive({ sse: true });
    e.health.feed_alive = true;
    await e.flush(); await e.advance(100); e.sse().onmessage({ data: "5" }); await e.flush();
    const recien = e.foto();
    await e.advance(26000);
    const tarde = e.foto();
    out.recien_abierta = { recien, tarde, ok: recien.txt === "En vivo" && recien.href === "/salud" && tarde.txt === "Mercado quieto" };
  }
  // A5) este navegador no llega al server (sondeo fallando): "Sin conexión".
  {
    const e = envLive({});
    await e.flush(); await e.advance(1100);
    const antes = e.foto();
    e.seq.caido = true; await e.advance(12000);
    const caido = e.foto();
    e.seq.caido = false; e.seq.v = 6; await e.advance(31000);
    const vuelve = e.foto();
    out.sin_conexion = { antes, caido, vuelve,
      ok: antes.txt === "Mercado quieto" && caido.txt === "Sin conexión" && caido.dot === "off" && !caido.alarma && caido.href === "/salud" &&
          vuelve.txt !== "Sin conexión" && vuelve.dot !== "off" };
  }

  // A6) el server avisa que el código en disco cambió (`reiniciar`): UN cartel
  //     por pestaña que dice que hay que cerrar y volver a abrir la app, y
  //     lleva a Salud; sin el aviso, ninguno.
  {
    const e = envLive({ sse: true });
    await e.flush(); await e.advance(100); e.sse().onmessage({ data: "5" }); await e.flush();
    await e.advance(16000);
    const toasts = () => e.carteles.filter((x) => x.className === "toast show");      // (la barra de progreso también cuelga del body)
    const sinAviso = toasts().length;
    e.health.reiniciar = true; await e.advance(46000);              // tres sondeos de salud con el aviso
    const c = toasts()[0] || {};
    if (c.onclick) { c.onclick(); }
    out.reiniciar = { sinAviso, carteles: toasts().length, texto: c.textContent, destino: e.window.location && e.window.location.href,
      ok: sinAviso === 0 && toasts().length === 1 && /cerrarla y volver a abrirla/.test(c.textContent || "") &&
          e.window.location.href === "/salud" };
  }

  // B1) click: abre / cierra; uno a la vez; click y toque afuera cierran.
  {
    const m = mini();
    m.click(m.btn(0));
    const uno = m.abiertos(), exp = m.btn(0).getAttribute("aria-expanded"), focoMouse = m.foco();
    m.click(m.btn(1));
    const otro = m.abiertos(), exp0 = m.btn(0).getAttribute("aria-expanded");
    m.click(m.btn(1));
    const cerrado = m.abiertos();
    m.click(m.btn(2)); const usr = m.abiertos();
    m.click(m.afuera.children[0]); const fuera = m.abiertos();
    m.click(m.btn(0)); m.toque(m.afuera); const toque = m.abiertos();
    m.click(m.btn(0)); m.toque(m.btn(0)); const toqueAdentro = m.abiertos();       // el toque sobre su propio botón no cierra (lo hace el click)
    out.click = { uno, exp, focoMouse, otro, exp0, cerrado, usr, fuera, toque, toqueAdentro,
      ok: uno.join() === "0" && exp === "true" && focoMouse === null && otro.join() === "1" && exp0 === "false" && cerrado.length === 0 &&
          usr.join() === "2" && fuera.length === 0 && toque.length === 0 && toqueAdentro.join() === "0" };
  }
  // B2) teclado: Enter (click con detail 0) y ↓ abren con el foco en el primer
  //     item; ↑ en el último; ↓ ↑ con vuelta; Inicio / Fin; Esc cierra y
  //     devuelve el foco al botón; Tab cierra sin tocar el foco.
  {
    const m = mini();
    m.btn(0).focus(); m.click(m.btn(0), 0);
    const enter = m.foco();
    m.tecla("ArrowDown"); const baja = m.foco();
    m.tecla("ArrowDown"); m.tecla("ArrowDown"); const vuelta = m.foco();
    m.tecla("ArrowUp"); const sube = m.foco();
    m.tecla("Home"); const ini = m.foco(); m.tecla("End"); const fin = m.foco();
    const esc = m.tecla("Escape"); const trasEsc = { ab: m.abiertos().length, foco: m.foco() };
    const flecha = m.tecla("ArrowDown"); const conFlecha = { ab: m.abiertos().join(), foco: m.foco(), prev: flecha.prevented };
    m.tecla("Escape"); m.tecla("ArrowUp"); const arriba = m.foco();
    m.tecla("Tab"); const trasTab = { ab: m.abiertos().length, foco: m.foco() };
    out.teclado = { enter, baja, vuelta, sube, ini, fin, trasEsc, conFlecha, arriba, trasTab,
      ok: enter === "mercado" && baja === "curves" && vuelta === "mercado" && sube === "tasas" && ini === "mercado" && fin === "tasas" &&
          !esc.prevented && trasEsc.ab === 0 && trasEsc.foco === "grupo mercado" && conFlecha.ab === "0" && conFlecha.foco === "mercado" && conFlecha.prev &&
          arriba === "tasas" && trasTab.ab === 0 && trasTab.foco === "tasas" };
  }
  // B3) ← → en la barra: pasa al vecino (con vuelta); con un menú abierto abre
  //     el del vecino; el menú de usuario no tiene vecinos.
  {
    const m = mini();
    m.nav.children[0].focus(); m.tecla("ArrowRight"); const deInicio = m.foco();
    m.tecla("ArrowLeft"); m.tecla("ArrowLeft"); const vuelta = m.foco();
    m.btn(0).focus(); m.tecla("ArrowDown"); m.tecla("ArrowRight");
    const vecino = { ab: m.abiertos().join(), foco: m.foco() };
    m.tecla("Escape");
    m.btn(2).focus(); const u = m.tecla("ArrowRight"); const usr = { foco: m.foco(), prev: u.prevented };
    out.flechas = { deInicio, vuelta, vecino, usr,
      ok: deInicio === "grupo mercado" && vuelta === "grupo analisis" && vecino.ab === "1" && vecino.foco === "yas" && usr.foco === "usuario" && !usr.prev };
  }
  // B4) un link o un item con data-dd-close cierra al activarse; el tema no
  //     (se puede probar los tres sin reabrir el menú).
  {
    const m = mini();
    m.click(m.btn(2)); m.click(m.tema); const trasTema = m.abiertos().join();
    m.click(m.atajos); const trasAtajos = m.abiertos().length;
    m.click(m.btn(0)); m.click(m.dds[0].querySelectorAll("a")[1]); const trasLink = m.abiertos().length;
    out.cierra_al_activar = { trasTema, trasAtajos, trasLink, ok: trasTema === "2" && trasAtajos === 0 && trasLink === 0 };
  }
  // B5) el menú no se sale de la pantalla (390 px): se corre a la izquierda lo
  //     justo, o a la derecha si quedaba cortado del otro lado; alto con tope.
  {
    const m = mini();
    const menu = (i) => m.dds[i].querySelector(".dd-menu");
    menu(1).rect = { left: 300, right: 490, top: 90, bottom: 400 };
    m.click(m.btn(1)); const derecha = menu(1).style.transform;
    menu(2).rect = { left: -40, right: 196, top: 50, bottom: 900 };
    m.click(m.btn(2)); const izquierda = menu(2).style.transform, alto = menu(2).style.maxHeight;
    menu(0).rect = { left: 60, right: 250, top: 90, bottom: 300 };
    m.click(m.btn(0)); const entra = menu(0).style.transform;
    // resize de sólo ALTO (la barra de direcciones del celular al scrollear): no cierra; si cambia el ancho, sí
    m.window.innerHeight = 640; (m.window.handlers.resize || []).forEach((f) => f());
    const trasAlto = m.abiertos().length;
    m.window.innerWidth = 844; (m.window.handlers.resize || []).forEach((f) => f());
    out.en_pantalla = { derecha, izquierda, alto, entra, tras_resize_alto: trasAlto, tras_resize_ancho: m.abiertos().length,
      ok: derecha === "translateX(-108px)" && izquierda === "translateX(48px)" && alto === "642px" && entra === "" &&
          trasAlto === 1 && m.abiertos().length === 0 };
  }

  // C) Ctrl+K: las pestañas del nav agrupado, en el orden de auth.TABS.
  {
    const src = tramo("  function tabs() {", "  function setTheme(name) {", "tabs() de Ctrl+K");
    const a = (label, href, ord) => ({ textContent: " " + label + " ", getAttribute: (k) => (k === "href" ? href : (k === "data-ord" ? ord : null)) });
    // DOM en el orden de los GRUPOS: Inicio · Mercado[Mercado, Curvas, Tasas] · Análisis[YAS, Gráficos] · sin data-ord al final
    const links = [a("Inicio", "/inicio", "0"), a("Mercado", "/mercado", "1"), a("Curvas", "/curves", "2"), a("Tasas", "/tasas", "13"),
                   a("YAS", "/yas", "3"), a("Gráficos", "/graficos", "7"), a("Suelta", "/x", null), a("", "/vacio", "4")];
    const ctx = { document: { querySelectorAll: () => links }, parseInt, isNaN };
    vm.runInNewContext(src + "\nthis.r = tabs();", ctx, { filename: "app.js:ctrlk-tabs" });
    const orden = ctx.r.map((t) => t.label);
    out.ctrlk_orden = { orden, ok: orden.join() === "Inicio,Mercado,Curvas,YAS,Gráficos,Tasas,Suelta" && ctx.r[0].href === "/inicio" && ctx.r[0].kind === "tab" };
  }

  // D) pestañas en fila: priority+ con el menú «Más» (JS real, DOM mínimo).
  {
    const code = tramo("// ── Pestañas que no entran", "// ── Copiar tabla al portapapeles", "las pestañas que no entran");
    const mk = (anchos, activa) => {
      const timers = [];
      const clase = (ini) => { const set = new Set(ini); return { add: (c) => set.add(c), remove: (c) => set.delete(c), contains: (c) => set.has(c) }; };
      const links = anchos.map((w, i) => {
        const el = { w, classList: clase(["tab"].concat(i === activa ? ["active"] : [])), textContent: " P" + i + " ",
                     getAttribute: (k) => (k === "href" ? "/p" + i : null) };
        Object.defineProperty(el, "offsetWidth", { get() { return el.classList.contains("tab-overflow") ? 0 : el.w; } });   // display:none mide 0
        return el;
      });
      const nav = { clientWidth: 0, querySelectorAll: () => links,
                    querySelector: () => links.find((a) => a.classList.contains("active") && a.classList.contains("tab-overflow")) || null };
      const menu = { hijos: [], armados: 0, appendChild(c) { this.hijos.push(c); },
                     set innerHTML(v) { this.hijos = []; this.armados++; }, get innerHTML() { return ""; } };
      const more = { hidden: true };
      const handlers = {};
      const document = {
        readyState: "complete",
        getElementById: (id) => ({ "nav-tabs": nav, "nav-more": more, "nav-more-menu": menu }[id] || null),
        createElement: () => { const a = {}; return { className: "", textContent: "", setAttribute(k, v) { a[k] = v; }, getAttribute: (k) => a[k] }; },
        addEventListener() {},
      };
      const window = { addEventListener(n, f) { handlers[n] = f; }, yvMenus: { abierto: () => null, cerrar() {} } };
      const ctx = { document, window, setTimeout: (f) => { timers.push(f); return timers.length; }, clearTimeout() {}, Array };
      vm.runInNewContext(code, ctx, { filename: "app.js:pestanas" });
      const foto = () => ({ mas: !more.hidden, visibles: links.map((a, i) => (a.classList.contains("tab-overflow") ? -1 : i)).filter((i) => i >= 0),
                            menu: menu.hijos.map((c) => c.getAttribute("href")), roles: menu.hijos.every((c) => c.getAttribute("role") === "menuitem" && c.className === "dd-item"),
                            textos: menu.hijos.map((c) => c.textContent) });
      return { nav, menu, links, window, layout: () => window.yvNavTabs.layout(), foto,
               resize: () => { handlers.resize(); timers.splice(0).forEach((f) => f()); } };
    };
    const diez = [80, 80, 80, 80, 80, 80, 80, 80, 80, 80];
    // D1) entran todas → sin «Más»
    let m = mk(diez, 0); m.nav.clientWidth = 2000; m.layout();
    const todas = m.foto();
    // D2) entran 5 de 10 (cada una ocupa 80 + 4 de separación; 430 px) → las otras 5 al menú, en orden
    m = mk(diez, 0); m.nav.clientWidth = 430; m.layout();
    const cinco = m.foto(), armados = m.menu.armados;
    m.layout();                                                   // mismo corte → no se rearma el menú
    const sinRearmar = m.menu.armados === armados;
    m.nav.clientWidth = 2000; m.resize();                         // se agranda la ventana → vuelven todas
    const trasResize = m.foto();
    // D3) la activa cayó en el desborde → queda a la vista en lugar de la última que cabía
    m = mk(diez, 8); m.nav.clientWidth = 430; m.layout();
    const activa = m.foto();
    // D4) activa más ancha que las demás → se esconden las que haga falta
    const anchos = diez.slice(); anchos[8] = 200;
    m = mk(anchos, 8); m.nav.clientWidth = 430; m.layout();
    const ancha = m.foto();
    // D5) sin pestañas (página pública) → sin «Más»
    m = mk([], -1); m.nav.clientWidth = 500; m.layout();
    const vacia = m.foto();
    out.pestanas = { todas, cinco, sinRearmar, trasResize, activa, ancha, vacia,
      ok: !todas.mas && todas.visibles.length === 10 && todas.menu.length === 0 &&
          cinco.mas && cinco.visibles.join() === "0,1,2,3,4" && cinco.menu.join() === "/p5,/p6,/p7,/p8,/p9" && cinco.roles &&
          cinco.textos[0] === "P5" && sinRearmar && !trasResize.mas && trasResize.visibles.length === 10 && trasResize.menu.length === 0 &&
          activa.visibles.join() === "0,1,2,3,8" && activa.menu.join() === "/p4,/p5,/p6,/p7,/p9" &&
          ancha.visibles.join() === "0,1,8" && ancha.menu.length === 7 && !vacia.mas };
  }

  out.ok = Object.keys(out).every((k) => typeof out[k] !== "object" || out[k].ok);
  console.log(JSON.stringify(out, null, 1));
  process.exit(out.ok ? 0 : 1);
})().catch((e) => { console.error(e); process.exit(2); });
