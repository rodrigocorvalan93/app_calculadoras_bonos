// Harness del bloque "Encabezado en una línea + tablas densas" de
// static/js/app.js (10/12): corre el bloque REAL en un VM de Node con un DOM
// mínimo falso (sin jsdom: el CI no lo tiene). Regresión de lo que el server no
// puede decidir por fila:
//   1. Esc cierra la ayuda «? Cómo se usa» y devuelve el foco al botón.
//   2. Compacta / Cómoda: atributo de <html>, localStorage, aviso a /prefs y
//      re-medida de los anchos congelados SÓLO cuando cambia.
//   3. La preferencia que llega después (otra PC vía /prefs) se aplica sola.
//   4. Tooltip con la convención de la TNA al pasar el mouse (sin pisar otro).
//   5. Columna oculta por vacía que recibe dato (delta de Mercado / what-if de
//      Curvas): vuelve con `ver-N` en el PADRE, el pie se actualiza y la tabla
//      se re-congela.
//   6. yvColsOcultas: qué columnas no copia el ⧉.
// Lo invoca tests/test_ui_pages_1012.py; imprime JSON.
"use strict";
const fs = require("fs"), vm = require("vm"), path = require("path");
const js = fs.readFileSync(path.join(__dirname, "..", "backend", "static", "js", "app.js"), "utf8").replace(/\r\n/g, "\n");
const a = js.indexOf("// ── Encabezado en una línea + tablas densas");
if (a < 0) { throw new Error("No encuentro el bloque de tablas densas en app.js"); }
const bloque = js.slice(a);

const fallos = [];
function chk(cond, msg) { if (!cond) fallos.push(msg); }

// ── DOM falso ───────────────────────────────────────────────────────────────
function clases(ini) {
  const s = new Set(ini || []);
  return { contains: (c) => s.has(c), add: (c) => { s.add(c); }, remove: (c) => { s.delete(c); }, lista: () => Array.from(s).sort() };
}
function nodo(attrs) {
  const at = Object.assign({}, attrs || {});
  return {
    getAttribute: (k) => (Object.prototype.hasOwnProperty.call(at, k) ? at[k] : null),
    setAttribute: (k, v) => { at[k] = String(v); },
    removeAttribute: (k) => { delete at[k]; },
    _at: at,
  };
}
function mundo(guardado) {
  const ls = Object.assign({}, guardado || {});
  const oyentes = { doc: {}, body: {} };
  const timers = [];
  const root = nodo();
  const botones = ["compacta", "comoda"].map((v) => nodo({ "data-dens-set": v }));
  const porId = {};
  const anchos = { _memo: { "curve-tbl|x": [1, 2], "mercado-tbl|y": [3] }, todas: 0, congeladas: [] };
  const win = {
    __anchosCol: { _memo: anchos._memo, todas: () => { anchos.todas++; }, congelar: (t) => { anchos.congeladas.push(t); } },
    prefsPush: 0,
    getComputedStyle: (c) => ({ display: c._display || "table-cell" }),
  };
  win.yvPrefsPush = () => { win.prefsPush++; };
  const doc = {
    documentElement: root, hidden: false,
    body: { addEventListener: (ev, fn) => { (oyentes.body[ev] = oyentes.body[ev] || []).push(fn); } },
    addEventListener: (ev, fn) => { (oyentes.doc[ev] = oyentes.doc[ev] || []).push(fn); },
    querySelectorAll: (sel) => (sel === "[data-dens-set]" ? botones : []),
    getElementById: (id) => porId[id] || null,
  };
  const ctx = {
    window: win, document: doc,
    localStorage: { getItem: (k) => (Object.prototype.hasOwnProperty.call(ls, k) ? ls[k] : null), setItem: (k, v) => { ls[k] = String(v); } },
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
  };
  vm.createContext(ctx);
  vm.runInContext(bloque, ctx);
  const emitir = (dónde, ev, e) => { (oyentes[dónde][ev] || []).forEach((fn) => fn(e)); };
  return { ctx, win, doc, root, botones, ls, timers, anchos, porId, emitir, oyentes };
}
const pres = (m) => m.botones.map((b) => b.getAttribute("aria-pressed")).join("/");

// ── 1. Esc cierra la ayuda ──────────────────────────────────────────────────
{
  const m = mundo();
  let foco = 0;
  const det = { open: true, querySelector: (s) => (s === "summary" ? { focus: () => { foco++; } } : null) };
  const dentro = { closest: (s) => (s === "details.ph-help" ? det : null) };
  m.emitir("doc", "keydown", { key: "Enter", target: dentro });
  chk(det.open === true, "otra tecla no cierra la ayuda");
  m.emitir("doc", "keydown", { key: "Escape", target: dentro });
  chk(det.open === false && foco === 1, "Esc cierra la ayuda y devuelve el foco al botón");
  m.emitir("doc", "keydown", { key: "Escape", target: dentro });
  chk(foco === 1, "Esc con la ayuda cerrada no hace nada");
  m.emitir("doc", "keydown", { key: "Escape", target: { closest: () => null } });   // fuera de la ayuda: no explota
}

// ── 2. Compacta / Cómoda ────────────────────────────────────────────────────
{
  const m = mundo();
  chk(m.ctx.window.yvTablas.actual() === "compacta" && m.root.getAttribute("data-densidad") === null, "sin nada guardado: compacta (sin atributo)");
  chk(pres(m) === "true/false", "aria-pressed inicial: " + pres(m));
  chk(m.anchos.todas === 0, "al cargar en compacta no se re-mide nada");
  const click = (i) => m.emitir("doc", "click", { target: { closest: (s) => (s === "[data-dens-set]" ? m.botones[i] : null) } });
  click(1);
  chk(m.root.getAttribute("data-densidad") === "comoda", "click en Cómoda pone el atributo en <html>");
  chk(m.ls.tbl_densidad === "comoda" && m.win.prefsPush === 1, "se guarda en localStorage y se avisa a /prefs");
  chk(pres(m) === "false/true", "aria-pressed tras el click: " + pres(m));
  chk(m.anchos.todas === 1 && Object.keys(m.anchos._memo).length === 0, "los anchos congelados se olvidan y se miden de nuevo (una vez)");
  click(1);
  chk(m.anchos.todas === 1 && m.win.prefsPush === 2, "el mismo valor otra vez no re-mide");
  click(0);
  chk(m.root.getAttribute("data-densidad") === null && m.ls.tbl_densidad === "compacta" && m.anchos.todas === 2, "vuelta a Compacta: sin atributo, guardado y re-medido");
  m.emitir("doc", "click", { target: { closest: () => null } });      // un click cualquiera no toca nada
  chk(m.anchos.todas === 2, "un click fuera del control no hace nada");
  chk(m.ctx.window.yvTablas.densidad("cualquier cosa", false) === false && m.root.getAttribute("data-densidad") === null, "un valor desconocido es compacta");
}

// ── 3. Lo guardado manda: al cargar y cuando llega después ──────────────────
{
  const m = mundo({ tbl_densidad: "comoda" });          // el script del encabezado no corrió (página sin tablas)
  chk(m.root.getAttribute("data-densidad") === "comoda" && m.win.prefsPush === 0, "al cargar aplica lo guardado sin re-subirlo a /prefs");
  chk(pres(m) === "false/true", "aria-pressed con Cómoda guardada: " + pres(m));
  const n = mundo();
  chk(n.timers.length >= 2, "queda programada la re-lectura (PC nueva: /prefs completa el localStorage después)");
  n.ls.tbl_densidad = "comoda";                          // llegó del server
  n.timers.forEach((t) => t.fn());
  chk(n.root.getAttribute("data-densidad") === "comoda" && n.anchos.todas === 1 && n.win.prefsPush === 0, "la preferencia que llega después se aplica sola (una re-medida, sin re-subirla)");
  n.ls.tbl_densidad = "compacta";
  n.doc.hidden = false;
  n.emitir("doc", "visibilitychange", {});
  chk(n.root.getAttribute("data-densidad") === null, "al volver a la pestaña toma lo que cambió otra pestaña");
}

// ── 4. Tooltip con la convención de la TNA ──────────────────────────────────
{
  const m = mundo();
  const celda = (conv, title) => {
    const td = nodo(title ? { title } : {});
    td.querySelector = (s) => (s === ".conv" && conv != null ? { textContent: conv } : null);
    return td;
  };
  const sobre = (td) => m.emitir("doc", "mouseover", { target: { closest: (s) => (s === "td.c-tna" ? td : null) } });
  const t1 = celda(" 35/365"); sobre(t1);
  chk(t1.getAttribute("title") === "Convención de la TNA: 35/365", "tooltip de la celda: " + t1.getAttribute("title"));
  const t2 = celda(" 90/365", "What-if a 101,50"); sobre(t2);
  chk(t2.getAttribute("title") === "What-if a 101,50", "no pisa el tooltip del what-if");
  const t3 = celda(null); sobre(t3);
  chk(t3.getAttribute("title") === null, "sin etiqueta en la fila no inventa tooltip");
  m.emitir("doc", "mouseover", { target: { closest: () => null } });
}

// ── 5. Columna oculta por vacía que recibe dato ─────────────────────────────
function tabla(id, spec, ocultas, nCols, filas, sufijo) {
  const padre = { classList: clases(["table-scroll"]) };
  const nota = nodo({ "data-oc-suf": sufijo });
  nota.hidden = false; nota.textContent = "(del server)";
  const t = nodo({ "data-oc": spec });
  t.id = id;
  t.classList = clases(ocultas.map((n) => "oc-" + n));
  t.parentNode = padre;
  t.tBodies = [{ rows: filas.map((f) => ({ cells: Array.from({ length: nCols }, (_, i) => ({ textContent: f[i] == null ? "—" : f[i] })) })) }];
  t.closest = (s) => (s === ".card" ? { querySelector: (q) => (q === "[data-oc-nota]" ? nota : null) } : null);
  return { t, padre, nota };
}
{
  const m = mundo(), Y = m.ctx.window.yvTablas;
  chk(JSON.stringify(Y.grupos("10:5D %;21,22,23,24:MAE")) === JSON.stringify([{ cols: [10], nombre: "5D %" }, { cols: [21, 22, 23, 24], nombre: "MAE" }]), "grupos de data-oc");
  chk(Y.grupos("").length === 0 && Y.grupos("x;:y;7").length === 0, "data-oc vacío o roto → sin grupos");
  chk(["", " ", "—", "·", "-", " — ", null, undefined].every((x) => Y.vacio(x)) && ["0", "0,00%", "1,2M", "LA"].every((x) => !Y.vacio(x)), "qué cuenta como celda sin dato");

  // Mercado: 5D % (10) y MAE (21-24) ocultas; "·" en todas
  const vacía = () => { const f = []; f[9] = "·"; f[20] = "·"; f[23] = "1,2M"; return f; };   // Vol tot (24) tiene dato: NO es la vigilada
  const M = tabla("mercado-tbl", "10:5D %;21,22,23,24:MAE", [10, 21, 22, 23, 24], 26, [vacía(), vacía(), vacía()], "ningún instrumento de esta tabla trae ese dato.");
  m.emitir("body", "tables:delta", { detail: { table: M.t } });
  chk(M.padre.classList.lista().join(" ") === "table-scroll" && M.nota.textContent === "(del server)" && m.anchos.congeladas.length === 0, "delta sin dato en las columnas vigiladas: nada cambia");
  M.t.tBodies[0].rows[1].cells[9].textContent = "1,23%";
  m.emitir("body", "tables:delta", { detail: { table: M.t } });
  chk(M.padre.classList.contains("ver-10") && !M.padre.classList.contains("ver-21"), "llega un 5D %: vuelve SÓLO esa columna (ver-10 en el padre)");
  chk(M.t.classList.contains("oc-10"), "la clase del server en la <table> no se toca (htmx la repondría al asentar)");
  chk(M.nota.textContent === "MAE oculta: ningún instrumento de esta tabla trae ese dato." && M.nota.hidden === false, "el pie queda con lo que sigue oculto: " + M.nota.textContent);
  chk(m.anchos.congeladas.length === 1 && m.anchos.congeladas[0] === M.t, "la tabla se re-congela una vez (la columna nueva entra al ratchet)");
  m.emitir("body", "tables:delta", { detail: { table: M.t } });
  chk(m.anchos.congeladas.length === 1, "el delta siguiente no repite el trabajo");
  M.t.tBodies[0].rows[2].cells[20].textContent = "101,50";
  m.emitir("body", "tables:delta", { detail: { table: M.t } });
  chk(["ver-21", "ver-22", "ver-23", "ver-24"].every((c) => M.padre.classList.contains(c)), "llega un dato de MAE: vuelve el bloque entero (21 a 24)");
  chk(M.nota.hidden === true && m.anchos.congeladas.length === 2, "sin columnas ocultas el pie desaparece");

  // Curvas: Margen (16) oculta; el what-if pinta un margen y avisa con cv-whatif
  const C = tabla("curve-tbl", "16:Margen", [16], 20, [[], []], "ningún bono de esta curva la usa.");
  m.porId["curve-tbl"] = C.t;
  m.emitir("body", "cv-whatif", { detail: { pts: [] } });
  chk(!C.padre.classList.contains("ver-16") && C.nota.hidden === false, "what-if sin margen: Margen sigue oculta");
  C.t.tBodies[0].rows[0].cells[15].textContent = "3,49%";
  m.emitir("body", "cv-whatif", { detail: { pts: [] } });
  chk(C.padre.classList.contains("ver-16") && C.nota.hidden === true, "what-if con margen: la columna vuelve y el pie se va");

  // casos borde: sin data-oc, sin tbody, tabla nula
  chk(Y.revisar(null) === false && Y.revisar(nodo()) === false, "tabla sin data-oc: nada");
  const sinCuerpo = nodo({ "data-oc": "16:Margen" }); sinCuerpo.parentNode = { classList: clases() }; sinCuerpo.tBodies = [];
  chk(Y.revisar(sinCuerpo) === false, "tabla sin cuerpo: nada");
  m.emitir("body", "tables:delta", { detail: null });
  m.porId["curve-tbl"] = null;
  m.emitir("body", "cv-whatif", {});
}

// ── 6. Columnas que no copia el ⧉ ───────────────────────────────────────────
{
  const m = mundo(), f = m.win.yvColsOcultas;
  const cab = (ds, extra) => ({ tHead: { rows: [Object.assign({ cells: ds.map((d) => ({ _display: d, colSpan: 1 })) }, extra || {})] } });
  chk(f(cab(["table-cell", "table-cell", "table-cell"])) === null, "todas a la vista → null (se copia todo, como siempre)");
  const r = f(cab(["table-cell", "none", "table-cell", "none"]));
  chk(r && r.n === 4 && r.idx[1] === true && r.idx[3] === true && !r.idx[0] && !r.idx[2], "columnas con display:none → índices a saltear");
  const agr = cab(["table-cell", "none"]); agr.tHead.rows[0].cells[0].colSpan = 2;
  chk(f(agr) === null, "cabecera con colspan: no se puede mapear → se copia todo");
  const dos = cab(["none"]); dos.tHead.rows.push({ cells: [] });
  chk(f(dos) === null, "cabecera de dos filas → se copia todo");
  chk(f(null) === null && f({}) === null, "sin cabecera → null");
}

console.log(JSON.stringify({ ok: fallos.length === 0, fallos }));
