// Harness de los paneles live por TARJETAS (Inicio, static/js/app.js sección
// 5): corre el motor live REAL en un VM de Node con un DOM mínimo (parser de
// HTML incluido; sin jsdom: el CI no lo tiene), reloj virtual y un server
// simulado de /inicio/body/tarjetas. Lo invoca tests/test_inicio_por_tarjeta.py;
// imprime JSON {caso: true | detalle}.
//   A  huellas: lo que se manda es id:huella de cada tarjeta, en orden
//   B  un tick que cambia UNA tarjeta: se reemplaza sólo esa (las demás son el
//      mismo nodo), con flashes verde / rojo en sus celdas, ⧉, anchos, scroll
//   C  nada cambió (204): no se toca el DOM
//   D  dos tarjetas en un tick: una sola pasada de anchos; data-noflash
//   E  conjunto distinto (X-Full) → `refresh` (swap completo de htmx)
//   F  el cuerpo entero que trae htmx (respaldo 30 s) se aplica por tarjeta y
//      cancela el swap; conjunto distinto → el swap completo sigue
//   G  un pedido a la vez: el tick que llega en vuelo se pide al terminar; el
//      respaldo no sale con tarjetas en vuelo; con el cuerpo entero en vuelo
//      el tick espera
//   H  pestaña oculta: ni tarjetas ni respaldo
//   I  errores: red caída, plazo vencido, 5xx, tarjeta desconocida → `refresh`
//      y el panel sigue pidiendo
//   J  sin `data-cards`: el md-update pide el cuerpo entero (se aplica por tarjeta)
"use strict";
const fs = require("fs"), vm = require("vm"), path = require("path");
// En Windows el checkout deja el .js con CRLF: se normaliza al leer.
const appJs = fs.readFileSync(path.join(__dirname, "..", "backend", "static", "js", "app.js"), "utf8").replace(/\r\n/g, "\n");
const marca = appJs.indexOf("// htmx custom");
const begin = appJs.lastIndexOf("(function () {", marca);
const end = appJs.indexOf("// ── Orden por columna", begin);
if (marca < 0 || begin < 0 || end < 0) { throw new Error("No encuentro el motor live en app.js"); }
const liveCode = appJs.slice(begin, end);
const eq = (x, y) => (JSON.stringify(x) === JSON.stringify(y) ? true : { got: x, want: y });

// ── DOM mínimo con parser ───────────────────────────────────────────────────
function compuesto(s) {
  const c = { tag: null, id: null, cls: [], attrs: [] };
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
  for (const k of c.cls) if (!el.classList.contains(k)) return false;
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
const VACIOS = new Set(["BR", "INPUT", "IMG", "HR", "USE", "META", "LINK"]);
const ENT = { amp: "&", lt: "<", gt: ">", quot: '"', "#39": "'", nbsp: " " };
const desent = (t) => t.replace(/&(amp|lt|gt|quot|#39|nbsp);/g, (m, k) => ENT[k]);
function mkDom() {
  const raiz = { nodeType: 9, parentNode: null };
  class El {
    constructor(tag) {
      this.nodeType = tag === "#text" ? 3 : 1; this.tagName = String(tag).toUpperCase(); this.childNodes = []; this.parentNode = null;
      this.attrs = {}; this._h = {}; this._txt = ""; this.style = {}; this.scrollLeft = 0; this.content = null;
      const self = this;
      const set = () => new Set(String(self.attrs.class || "").split(/\s+/).filter(Boolean));
      const put = (s) => { self.attrs.class = Array.from(s).join(" "); };
      this.classList = { add() { const s = set(); for (const a of arguments) s.add(a); put(s); },
                         remove() { const s = set(); for (const a of arguments) s.delete(a); put(s); },
                         contains(a) { return set().has(a); } };
    }
    get id() { return this.attrs.id || ""; }
    get children() { return this.childNodes.filter((c) => c.nodeType === 1); }
    get cells() { return this.children.filter((c) => c.tagName === "TD" || c.tagName === "TH"); }
    get isConnected() { let n = this; while (n) { if (n === raiz) return true; n = n.parentNode; } return false; }
    get offsetWidth() { return 0; }
    get textContent() { return this.nodeType === 3 ? this._txt : this.childNodes.map((c) => c.textContent).join(""); }
    set innerHTML(v) {
      const frag = parse(String(v));
      if (this.tagName === "TEMPLATE") { this.content = frag; return; }
      this.childNodes.forEach((c) => { c.parentNode = null; });
      this.childNodes = [];
      frag.childNodes.slice().forEach((c) => this.appendChild(c));
    }
    setAttribute(k, v) { this.attrs[k] = String(v); } getAttribute(k) { return (k in this.attrs) ? this.attrs[k] : null; }
    hasAttribute(k) { return k in this.attrs; } removeAttribute(k) { delete this.attrs[k]; }
    appendChild(c) { if (c.parentNode) c.remove(); c.parentNode = this; this.childNodes.push(c); return c; }
    remove() { const p = this.parentNode; if (!p) return; const i = p.childNodes.indexOf(this); if (i >= 0) p.childNodes.splice(i, 1); this.parentNode = null; }
    replaceWith(nu) {
      const p = this.parentNode; if (!p) return;
      if (nu.parentNode) nu.remove();
      const i = p.childNodes.indexOf(this);
      p.childNodes[i] = nu; nu.parentNode = p; this.parentNode = null;
    }
    addEventListener(ev, fn) { (this._h[ev] = this._h[ev] || []).push(fn); }
    dispatchEvent(e) { (this._h[e.type] || []).slice().forEach((f) => f(e)); return true; }
    matches(sel) { return casaSel(this, sel); }
    closest(sel) { let n = this; while (n && n.nodeType === 1) { if (casaSel(n, sel)) return n; n = n.parentNode; } return null; }
    querySelectorAll(sel) {
      const r = [];
      (function baja(n) { n.childNodes.forEach((c) => { if (c.nodeType === 1) { if (casaSel(c, sel)) r.push(c); baja(c); } }); })(this);
      return r;
    }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  }
  function parse(html) {
    const frag = new El("#fragment"), pila = [frag];
    const re = /<!--[\s\S]*?-->|<\/([a-zA-Z][\w-]*)\s*>|<([a-zA-Z][\w-]*)((?:\s+[^\s"'<>\/=]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?)*)\s*(\/?)>|([^<]+)/g;
    let m;
    while ((m = re.exec(html))) {
      if (m[1]) {
        const tag = m[1].toUpperCase();
        for (let i = pila.length - 1; i > 0; i--) { if (pila[i].tagName === tag) { pila.length = i; break; } }
      } else if (m[2]) {
        const el = new El(m[2]);
        const ra = /([^\s"'<>\/=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
        let a;
        while ((a = ra.exec(m[3] || ""))) el.attrs[a[1]] = desent(a[2] !== undefined ? a[2] : (a[3] !== undefined ? a[3] : (a[4] || "")));
        pila[pila.length - 1].appendChild(el);
        if (!m[4] && !VACIOS.has(el.tagName)) pila.push(el);
      } else if (m[5] !== undefined) {
        const t = new El("#text"); t._txt = desent(m[5]); pila[pila.length - 1].appendChild(t);
      }
    }
    return frag;
  }
  const html = new El("html"), body = new El("body");
  html.parentNode = raiz; html.appendChild(body);
  const document = {
    readyState: "complete", hidden: false, documentElement: html, body: body, _h: {},
    createElement: (t) => new El(t),
    getElementById: (id) => html.querySelector("#" + id), querySelector: (s) => html.querySelector(s), querySelectorAll: (s) => html.querySelectorAll(s),
    addEventListener(ev, fn) { (this._h[ev] = this._h[ev] || []).push(fn); },
  };
  return { document, body, El, parse };
}

// ── tarjetas de prueba (la misma forma que partials/inicio_body.html) ───────
let nh = 0;
const huella = () => "h" + String(++nh).padStart(4, "0");
function kpi(id, filas) {
  return { id, h: huella(), html: (h) => `<div class="card ini-card" data-card="${id}" data-h="${h}"><div class="card-title"><span><svg class="ico"><use href="#i-dollar"/></svg> ${id}</span></div>` +
    `<table class="cashflows ini-kpi"><tbody>` + filas.map((f) => `<tr><td class="ini-l">${f[0]}</td><td class="ini-v">${f[1]}</td><td class="up" colspan="2">${f[2]}</td></tr>`).join("") +
    `</tbody></table></div>` };
}
function bonos(id, filas, mas) {
  return { id, h: huella(), html: (h) => `<div class="card ini-card" data-card="${id}" data-h="${h}"><div class="card-title"><span>${id}</span></div>` +
    `<div class="table-scroll"><table class="cashflows ini-bonos" id="ini-tbl-${id}"><thead><tr><th>Bono</th><th>Último</th><th>Var %</th><th>TIR</th></tr></thead><tbody>` +
    filas.map((f) => `<tr><td><a class="ini-code" href="/yas?code=${f[0]}">${f[0]}</a></td><td style="font-weight:600">${f[1]}</td>` +
                     `<td class="var-cell">${f[2]}</td><td${f[4] ? " data-noflash" : ""}>${f[3]}</td></tr>`).join("") +
    `</tbody></table></div>` + (mas ? `<div class="ini-more muted">+${mas} más · <a href="/curves?curve=${id}">ver la curva →</a></div>` : "") + `</div>` };
}
function estadoInicial() {
  nh = 0;
  return [
    kpi("tc", [["USD MEP · AL30", "1.498,16", "▲ 0,80%"], ["USD CCL · GD30", "1.414,39", "▲ 0,66%"]]),
    kpi("tasas", [["TAMAR", "24,44%", "—"]]),
    bonos("globales", [["GD30C", "56,78", "0,13%", "8,81%"], ["GD35C", "78,35", "0,35%", "10,22%"]]),
    bonos("lecap", [["S29E7", "107,64", "0,41%", "31,63%"], ["T30J7", "135,36", "0,22%", "29,45%"]], 4),
    bonos("futuros", [["Último", "1.581,00", "1.612,50", "12", 1], ["Días", "21", "52", "82", 1]]),
  ];
}
const render = (c) => c.html(c.h);
const cuerpo = (cards) => `<div class="ini-grid">\n  ${cards.slice(0, 2).map(render).join("\n  ")}\n</div>\n<div class="ini-grid">\n  ${cards.slice(2).map(render).join("\n  ")}\n</div>`;
function cambiar(cards, id, nueva) { const i = cards.findIndex((c) => c.id === id); nueva.id = id; cards[i] = nueva; return cards; }

// ── entorno: motor live real + server simulado ──────────────────────────────
function env(opts) {
  opts = opts || {};
  let now = 100000, tid = 0;
  const timers = new Map();
  const dom = mkDom(), document = dom.document;
  const srv = { cards: estadoInicial(), modo: "ok", pend: [], pedidos: [] };
  const scope = new dom.El("div");
  scope.attrs.id = "inicio-body"; scope.attrs["data-flash-scope"] = ""; scope.attrs["data-cards-scope"] = "";
  if (!opts.sinRuta) scope.attrs["data-cards"] = "/inicio/body/tarjetas";
  scope.innerHTML = cuerpo(srv.cards);
  document.body.appendChild(scope);
  const otro = new dom.El("div"); otro.attrs.id = "tape"; otro.attrs["hx-trigger"] = "load, every 60s"; document.body.appendChild(otro);
  const ev = { htmx: [], inyectadas: [], aplicadas: [], anchos: [], procesadas: [] };
  function contestar(url) {
    const q = decodeURIComponent((url.split("h=")[1] || ""));
    const pares = q ? q.split(",").map((p) => p.split(":")) : [];
    const ids = srv.cards.map((c) => c.id);
    const hdr = {};
    let status = 200, txt = "";
    if (srv.modo === "500") { status = 500; txt = "Error interno"; }
    else if (srv.modo === "desconocida") { txt = render(kpi("fantasma", [["x", "1", "2"]])); }
    else if (pares.map((p) => p[0]).join(",") !== ids.join(",")) { hdr["X-Full"] = "1"; }
    else {
      const dist = srv.cards.filter((c, i) => c.h !== pares[i][1]);
      if (!dist.length) status = 204; else { txt = dist.map(render).join("\n"); hdr["X-Cards"] = String(dist.length); }
    }
    return { ok: status >= 200 && status < 300, status, headers: { get: (k) => (k in hdr ? hdr[k] : null) }, text: async () => txt };
  }
  function fetch(url, o) {
    if (url === "/market/seq") return Promise.resolve({ text: async () => "1" });
    if (url === "/market/health") return Promise.resolve({ text: async () => "{}" });
    srv.pedidos.push({ url, at: now, h: decodeURIComponent(url.split("h=")[1] || ""), cred: o && o.credentials });
    if (srv.modo === "caida") return Promise.reject(new Error("sin red"));
    if (srv.modo === "colgado") return new Promise(() => {});
    if (srv.modo === "manual") return new Promise((resolve) => srv.pend.push(() => resolve(contestar(url))));
    return Promise.resolve(contestar(url));
  }
  function CustomEvent(type, init) { this.type = type; this.detail = init && init.detail; }
  const window = {
    localStorage: { getItem: () => null }, matchMedia: () => ({ matches: false }),
    htmx: { config: {}, trigger: (el, name) => ev.htmx.push(name + "@" + (el && el.id)), process: (el) => ev.procesadas.push(el) },
  };
  const context = {
    window, document, fetch, CustomEvent, performance: { now: () => now },
    Date: class extends Date { static now() { return now; } }, console, Promise, Math, parseInt, parseFloat, isNaN, String, Number, Error, JSON, Object, Array, encodeURIComponent,
    AbortController: class { constructor() { this.signal = {}; } abort() {} },
    setInterval(f, ms) { const k = ++tid; timers.set(k, { f, ms, next: now + ms, repeat: true }); return k; },
    setTimeout(f, ms) { const k = ++tid; timers.set(k, { f, ms, next: now + ms }); return k; },
    clearInterval(k) { timers.delete(k); }, clearTimeout(k) { timers.delete(k); },
  };
  vm.runInNewContext(liveCode, context, { filename: "app.js:live-engine" });
  // lo que el swap de htmx le da al contenido nuevo: acá se ESPÍA (⧉ y anchos
  // viven en otros bloques de app.js, con sus propios tests)
  window.__anchosCol = { todas: (l) => ev.anchos.push(l.slice ? l.slice() : [l]) };
  document.body.addEventListener("tables:injected", (e) => ev.inyectadas.push(e.detail.root));
  document.body.addEventListener("cards:aplicadas", (e) => ev.aplicadas.push(e.detail.ids));
  async function flush() { for (let i = 0; i < 14; i++) { await Promise.resolve(); } }
  async function advance(ms) {
    const target = now + ms;
    for (;;) {
      const next = [...timers].filter(([, t]) => t.next <= target).sort((a, b) => a[1].next - b[1].next)[0];
      if (!next) break;
      now = next[1].next;
      if (next[1].repeat) next[1].next += next[1].ms; else timers.delete(next[0]);
      next[1].f();
      await flush();
    }
    now = target;
    await flush();
  }
  // htmx:<evento> como lo despacha htmx: burbuja body → document
  function htmx(tipo, detail) {
    const e = { type: tipo, detail, target: detail.elt || detail.target, prevenido: false, preventDefault() { this.prevenido = true; } };
    (document.body._h[tipo] || []).slice().forEach((f) => f(e));
    (document._h[tipo] || []).slice().forEach((f) => f(e));
    return e;
  }
  const pedir = (tipo, elt) => htmx("htmx:beforeRequest", { elt: elt || scope, requestConfig: { triggeringEvent: tipo ? { type: tipo } : undefined } });
  const tick = async () => { const e = pedir("md-update"); await flush(); return e; };
  const cards = () => scope.querySelectorAll("[data-card]");
  const porId = (id) => cards().find((c) => c.attrs["data-card"] === id);
  const celdas = (id) => porId(id).querySelectorAll("tbody tr").map((tr) => tr.cells.map((c) => (c.attrs.class || "").split(/\s+/).filter((k) => k === "tick-up" || k === "tick-down").join("")));
  return { document, window, scope, srv, ev, flush, advance, htmx, pedir, tick, cards, porId, celdas, tar: () => window.__tarjetas };
}

(async () => {
  const out = {};
  // ── A: huellas ────────────────────────────────────────────────────────────
  {
    const e = env(); await e.flush();
    out.A_huellas_en_orden = eq(e.tar().huellas(e.scope), "tc:h0001,tasas:h0002,globales:h0003,lecap:h0004,futuros:h0005");
  }
  // ── B: una tarjeta ────────────────────────────────────────────────────────
  {
    const e = env(); await e.flush();
    const antes = e.cards();
    e.porId("lecap").querySelector(".table-scroll").scrollLeft = 120;
    e.scope.__lastHtml = "el último cuerpo entero";
    cambiar(e.srv.cards, "lecap", bonos("lecap", [["S29E7", "107,90", "0,65%", "31,40%"], ["T30J7", "135,36", "0,22%", "29,45%"]], 4));
    const req = await e.tick();
    const despues = e.cards();
    out.B_md_update_no_pide_el_cuerpo_entero = eq([req.prevenido, e.srv.pedidos.length, e.srv.pedidos[0].url.split("?")[0], e.srv.pedidos[0].cred],
                                                  [true, 1, "/inicio/body/tarjetas", "same-origin"]);
    out.B_manda_las_huellas_que_tiene = eq(e.srv.pedidos[0].h, "tc:h0001,tasas:h0002,globales:h0003,lecap:h0004,futuros:h0005");
    out.B_solo_esa_tarjeta_es_un_nodo_nuevo = eq(despues.map((c, i) => c === antes[i]), [true, true, true, false, true]);
    out.B_huella_nueva = eq(e.tar().huellas(e.scope), "tc:h0001,tasas:h0002,globales:h0003,lecap:h0006,futuros:h0005");
    // S29E7: último sube (verde), var % sube (verde), TIR baja (rojo); T30J7 igual: sin flash
    out.B_flashes_en_la_tarjeta_reemplazada = eq(e.celdas("lecap"), [["", "tick-up", "tick-up", "tick-down"], ["", "", "", ""]]);
    out.B_las_demas_sin_flash = eq(e.celdas("globales").flat().join("") + e.celdas("tc").flat().join(""), "");
    out.B_boton_copiar_solo_en_esa = eq([e.ev.inyectadas.length, e.ev.inyectadas[0] === despues[3]], [1, true]);
    out.B_anchos_solo_en_esa = eq([e.ev.anchos.length, e.ev.anchos[0].length, e.ev.anchos[0][0] === despues[3]], [1, 1, true]);
    out.B_htmx_process_en_la_nueva = eq([e.ev.procesadas.length, e.ev.procesadas[0] === despues[3]], [1, true]);
    out.B_evento_con_los_ids = eq(e.ev.aplicadas, [["lecap"]]);
    out.B_scroll_horizontal_conservado = eq(despues[3].querySelector(".table-scroll").scrollLeft, 120);
    out.B_link_ver_la_curva = eq(despues[3].querySelector(".ini-more a").attrs.href, "/curves?curve=lecap");
    out.B_el_skip_de_identicos_se_resetea = eq(e.scope.__lastHtml, null);
    out.B_sin_swap_completo = eq(e.ev.htmx, []);
  }
  // ── C: nada cambió ────────────────────────────────────────────────────────
  {
    const e = env(); await e.flush();
    const antes = e.cards();
    e.scope.__lastHtml = "x";
    await e.tick();
    out.C_204_no_toca_el_dom = eq([e.srv.pedidos.length, e.cards().every((c, i) => c === antes[i]), e.ev.aplicadas.length, e.ev.inyectadas.length, e.ev.htmx.length, e.scope.__lastHtml],
                                  [1, true, 0, 0, 0, "x"]);
  }
  // ── D: dos tarjetas + data-noflash ────────────────────────────────────────
  {
    const e = env(); await e.flush();
    const antes = e.cards();
    cambiar(e.srv.cards, "tc", kpi("tc", [["USD MEP · AL30", "1.497,00", "▲ 0,72%"], ["USD CCL · GD30", "1.414,39", "▲ 0,66%"]]));
    cambiar(e.srv.cards, "futuros", bonos("futuros", [["Último", "1.582,50", "1.612,50", "13", 1], ["Días", "21", "52", "82", 1]]));
    await e.tick();
    const d = e.cards();
    out.D_dos_reemplazadas = eq(d.map((c, i) => c === antes[i]), [false, true, true, true, false]);
    out.D_flash_kpi_baja = eq(e.celdas("tc"), [["", "tick-down", "tick-down"], ["", "", ""]]);
    out.D_data_noflash_no_flashea = eq(e.celdas("futuros"), [["", "tick-up", "", ""], ["", "", "", ""]]);
    out.D_anchos_en_una_pasada = eq([e.ev.anchos.length, e.ev.anchos[0].length], [1, 2]);
    out.D_copiar_en_las_dos = eq(e.ev.inyectadas.length, 2);
    out.D_evento = eq(e.ev.aplicadas, [["tc", "futuros"]]);
  }
  // ── E: conjunto distinto → swap completo ──────────────────────────────────
  {
    const e = env(); await e.flush();
    const antes = e.cards();
    e.srv.cards.push(bonos("lideres", [["GGAL", "7.150,00", "1,20%", "—"]]));          // aparece una tarjeta
    await e.tick();
    out.E_aparece_una_tarjeta_pide_el_completo = eq([e.ev.htmx, e.cards().every((c, i) => c === antes[i]), e.ev.aplicadas.length], [["refresh@inicio-body"], true, 0]);
    const e2 = env(); await e2.flush();
    e2.srv.cards.splice(4, 1);                                                          // desaparece una
    await e2.tick();
    out.E_desaparece_una_tarjeta_pide_el_completo = eq(e2.ev.htmx, ["refresh@inicio-body"]);
    const e3 = env(); await e3.flush();
    e3.srv.cards.reverse();                                                             // mismo conjunto, otro orden
    await e3.tick();
    out.E_otro_orden_pide_el_completo = eq(e3.ev.htmx, ["refresh@inicio-body"]);
  }
  // ── F: el cuerpo entero de htmx, por tarjeta ──────────────────────────────
  {
    const swap = (e, html) => e.htmx("htmx:beforeSwap", { target: e.scope, serverResponse: html, shouldSwap: true, isError: false });
    const e = env(); await e.flush();
    const antes = e.cards();
    cambiar(e.srv.cards, "globales", bonos("globales", [["GD30C", "56,90", "0,34%", "8,77%"], ["GD35C", "78,35", "0,35%", "10,22%"]]));
    const s = swap(e, cuerpo(e.srv.cards));
    out.F_cuerpo_entero_reemplaza_solo_la_distinta = eq([s.detail.shouldSwap, e.cards().map((c, i) => c === antes[i])], [false, [true, true, false, true, true]]);
    out.F_cuerpo_entero_flashea = eq(e.celdas("globales"), [["", "tick-up", "tick-up", "tick-down"], ["", "", "", ""]]);
    out.F_cuerpo_entero_copiar_y_anchos = eq([e.ev.inyectadas.length, e.ev.anchos.length, e.ev.aplicadas], [1, 1, [["globales"]]]);
    const vivos = e.cards();
    const s2 = swap(e, cuerpo(e.srv.cards));                                            // mismas huellas: nada que hacer
    out.F_todo_igual_cancela_sin_tocar = eq([s2.detail.shouldSwap, e.cards().every((c, i) => c === vivos[i]), e.ev.aplicadas.length], [false, true, 1]);
    e.srv.cards.push(bonos("lideres", [["GGAL", "7.150,00", "1,20%", "—"]]));
    const s3 = swap(e, cuerpo(e.srv.cards));                                            // aparece una tarjeta
    out.F_conjunto_distinto_deja_el_swap_completo = eq([s3.detail.shouldSwap, e.cards().every((c, i) => c === vivos[i]), e.ev.aplicadas.length], [true, true, 1]);
    const s4 = swap(e, '<div class="alert alert-error">No se pudo armar el resumen</div>');   // sin tarjetas
    out.F_respuesta_sin_tarjetas_deja_el_swap_completo = eq(s4.detail.shouldSwap, true);
    const e8 = env(); await e8.flush();
    const a8 = e8.cards();
    const s8 = swap(e8, cuerpo(e8.srv.cards.slice(0, 4)));                              // desaparece la última
    out.F_desaparece_una_deja_el_swap_completo = eq([s8.detail.shouldSwap, e8.cards().every((c, i) => c === a8[i])], [true, true]);
    const s5 = e.htmx("htmx:beforeSwap", { target: e.scope, serverResponse: cuerpo(estadoInicial()), shouldSwap: false, isError: false });
    out.F_swap_ya_cancelado_no_se_toca = eq([s5.detail.shouldSwap, e.cards().every((c, i) => c === vivos[i])], [false, true]);
    // una tarjeta sin huella (render suelto) se reemplaza siempre
    const e6 = env(); await e6.flush();
    const a6 = e6.cards();
    const sinH = e6.srv.cards.map((c) => (c.id === "tasas" ? c.html("") : render(c)));
    const s6 = swap(e6, `<div class="ini-grid">${sinH.slice(0, 2).join("")}</div><div class="ini-grid">${sinH.slice(2).join("")}</div>`);
    out.F_sin_huella_se_reemplaza = eq([s6.detail.shouldSwap, e6.cards().map((c, i) => c === a6[i])], [false, [true, false, true, true, true]]);
    // otra armazón alrededor de las tarjetas (tres grillas en vez de dos) → swap completo
    const e7 = env(); await e7.flush();
    const c7 = e7.srv.cards.map(render);
    const s7 = swap(e7, `<div class="ini-grid">${c7.slice(0, 2).join("")}</div><div class="ini-grid">${c7.slice(2, 4).join("")}</div><div class="ini-grid">${c7[4]}</div>`);
    out.F_otra_armazon_deja_el_swap_completo = eq(s7.detail.shouldSwap, true);
  }
  // ── G: un pedido a la vez ─────────────────────────────────────────────────
  {
    const e = env(); await e.flush();
    e.srv.modo = "manual";
    cambiar(e.srv.cards, "tc", kpi("tc", [["USD MEP · AL30", "1.499,00", "▲ 0,86%"], ["USD CCL · GD30", "1.414,39", "▲ 0,66%"]]));
    await e.tick();
    const sondeoEnVuelo = e.pedir(undefined);              // el `every 30s` de htmx llega SIN evento
    await e.tick(); await e.tick();                        // dos ticks más con el pedido en vuelo
    const enVuelo = e.srv.pedidos.length;
    cambiar(e.srv.cards, "tasas", kpi("tasas", [["TAMAR", "24,50%", "—"]]));     // cambia otra mientras tanto
    e.srv.pend.shift()(); await e.flush();                 // vuelve el primero (el server contesta con su estado de AHORA)
    const trasPrimero = e.srv.pedidos.length;
    out.G_un_pedido_en_vuelo = eq([enVuelo, sondeoEnVuelo.prevenido], [1, true]);
    out.G_el_tick_pendiente_se_pide_al_terminar = eq([trasPrimero, e.srv.pedidos[1].h.split(",").slice(0, 2).join(",")], [2, "tc:h0006,tasas:h0007"]);
    e.srv.pend.shift()(); await e.flush();
    out.G_y_no_queda_pidiendo = eq([e.srv.pedidos.length, e.tar().huellas(e.scope).split(",").slice(0, 2).join(",")], [2, "tc:h0006,tasas:h0007"]);
    const sondeoLibre = e.pedir(undefined);
    out.G_el_respaldo_sale_cuando_no_hay_nada_en_vuelo = eq(sondeoLibre.prevenido, false);
    // con el cuerpo entero en vuelo (beforeSend) el tick espera a su afterRequest
    e.htmx("htmx:beforeSend", { elt: e.scope });
    await e.tick();
    const conCompleto = e.srv.pedidos.length;
    e.htmx("htmx:afterRequest", { elt: e.scope }); await e.flush();
    out.G_con_el_cuerpo_entero_en_vuelo_el_tick_espera = eq([conCompleto, e.srv.pedidos.length], [2, 3]);
    e.srv.pend.shift()(); await e.flush();
    out.G_estado_final_limpio = eq([e.tar().estado(e.scope).busy, e.tar().estado(e.scope).full, e.tar().estado(e.scope).pend], [false, 0, false]);
  }
  // ── H: pestaña oculta ─────────────────────────────────────────────────────
  {
    const e = env(); await e.flush();
    cambiar(e.srv.cards, "tc", kpi("tc", [["USD MEP · AL30", "1.499,00", "▲ 0,86%"]]));
    e.document.hidden = true;
    const t = await e.tick();
    const sondeo = e.pedir(undefined);                     // respaldo de 30 s del panel por tarjetas
    const refresco = e.pedir("refresh");                   // un `refresh` explícito no se frena
    const ajeno = e.pedir(undefined, e.document.getElementById("tape"));   // otro panel: como siempre
    out.H_oculta_no_pide_tarjetas = eq([t.prevenido, e.srv.pedidos.length], [true, 0]);
    out.H_oculta_tampoco_el_respaldo = eq(sondeo.prevenido, true);
    out.H_oculta_no_toca_lo_demas = eq([refresco.prevenido, ajeno.prevenido], [false, false]);
    e.document.hidden = false;
    await e.tick();
    out.H_al_volver_pide = eq([e.srv.pedidos.length, e.ev.aplicadas], [1, [["tc"]]]);
  }
  // ── I: errores ────────────────────────────────────────────────────────────
  {
    for (const modo of ["caida", "500", "desconocida"]) {
      const e = env(); await e.flush();
      const antes = e.cards();
      e.srv.modo = modo;
      await e.tick();
      const primera = e.ev.htmx.slice();
      e.srv.modo = "ok";
      cambiar(e.srv.cards, "tasas", kpi("tasas", [["TAMAR", "24,60%", "—"]]));
      await e.tick();
      out["I_" + modo + "_pide_el_completo_y_sigue"] = eq([primera, e.cards().filter((c, i) => c !== antes[i]).length, e.ev.aplicadas], [["refresh@inicio-body"], 1, [["tasas"]]]);
    }
    const e = env(); await e.flush();
    e.srv.modo = "colgado";
    await e.tick();
    await e.advance(7900);
    const antesDelPlazo = e.ev.htmx.length;
    await e.advance(200);
    e.srv.modo = "ok";
    await e.tick();
    out.I_plazo_vencido_pide_el_completo_y_libera = eq([antesDelPlazo, e.ev.htmx, e.srv.pedidos.length], [0, ["refresh@inicio-body"], 2]);
  }
  // ── J: sin data-cards (cuerpo entero por tick, aplicado por tarjeta) ──────
  {
    const e = env({ sinRuta: true }); await e.flush();
    const t = await e.tick();
    out.J_sin_ruta_sigue_el_pedido_de_htmx = eq([t.prevenido, e.srv.pedidos.length], [false, 0]);
    const antes = e.cards();
    cambiar(e.srv.cards, "tasas", kpi("tasas", [["TAMAR", "24,60%", "—"]]));
    const s = e.htmx("htmx:beforeSwap", { target: e.scope, serverResponse: cuerpo(e.srv.cards), shouldSwap: true, isError: false });
    out.J_y_se_aplica_por_tarjeta = eq([s.detail.shouldSwap, e.cards().map((c, i) => c === antes[i])], [false, [true, false, true, true, true]]);
  }
  out.ok = Object.keys(out).every((k) => out[k] === true);
  console.log(JSON.stringify(out, null, 1));
  process.exit(out.ok ? 0 : 1);
})().catch((e) => { console.error(e); process.exit(2); });
