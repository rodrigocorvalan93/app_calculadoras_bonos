// Anchos de columna congelados (app.js, "Anchos de columna estables") con una
// columna que estaba OCULTA cuando se midió y después se ve.
//
// Desk 10/12: "en Curvas no aparece el margen de los TAMAR ni de los duales en
// su pata TAMAR". La columna Margen se oculta sola (`oc-16` en la <table>) en
// las curvas sin tasa variable. Si primero se veía una de esas (LECAP) y
// después se pasaba a TAMAR, la columna volvía sin ancho guardado: con layout
// fijo se quedaba con el sobrante, que era CERO. Estaba, con sus valores, y
// no se veía. Dos causas que este harness reproduce con un layout de mentira:
//   1. una celda de ancho cero no "desborda" (scrollWidth = clientWidth = 0):
//      el ratchet no la volvía a medir;
//   2. htmx 2 deja en la <table id> nueva las clases de la VIEJA hasta el
//      settle (20 ms): en afterSwap la columna todavía figuraba oculta.
//
// Corre el bloque REAL de app.js. Salida: JSON con un booleano por caso.
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const src = fs.readFileSync(path.join(__dirname, "..", "backend", "static", "js", "app.js"), "utf8");
const ini = src.indexOf("// ── Anchos de columna estables");
const fin = src.indexOf("// ── Scroll horizontal de las tablas");
if (ini < 0 || fin < ini) { console.log(JSON.stringify({ ok: false, error: "no encontré el bloque de anchos en app.js" })); process.exit(1); }
const bloque = src.slice(ini, fin);

const CAB = ["Código", "Last", "TIREA", "TNA", "Margen", "Volumen"];
const NATURAL = [70, 60, 60, 60, 57, 80];      // ancho natural de cada columna
const COL_MARGEN = 5;                           // 1-based, como `oc-N`
const ANCHO_CONT = 330;                         // el contenedor: justo lo que suman las 5 sin Margen

function mundo() {
  const lecturas = { n: 0 };                    // cuántas veces se le pidió una medida al layout
  const oyentes = {};
  function mkTabla(clases) {
    const padre = {
      attrs: {}, clases: new Set(["table-scroll"]),
      setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; },
      hasAttribute(k) { return k in this.attrs; },
      classList: { add: (c) => padre.clases.add(c), contains: (c) => padre.clases.has(c) },
    };
    const tbl = { id: "curve-tbl", className: clases, parentNode: padre, natural: NATURAL.slice() };
    const oculta = (i) => new RegExp("(^|\\s)oc-" + (i + 1) + "(\\s|$)").test(tbl.className) && !padre.clases.has("ver-" + (i + 1));
    const fijo = () => padre.hasAttribute("data-cols-fijas");
    // Layout: auto = ancho natural. Fijo = el width puesto; las columnas a la
    // vista SIN width se reparten el sobrante del contenedor (puede ser cero).
    function ancho(i) {
      if (oculta(i)) return 0;
      if (!fijo()) return tbl.natural[i];
      const w = parseFloat(ths[i].style.width);
      if (w > 0) return w;
      let suma = 0, sin = 0;
      for (let j = 0; j < ths.length; j++) {
        if (oculta(j)) continue;
        const wj = parseFloat(ths[j].style.width);
        if (wj > 0) suma += wj; else sin++;
      }
      return Math.max(0, ANCHO_CONT - suma) / sin;
    }
    const ths = CAB.map((txt, i) => ({
      textContent: txt, colSpan: 1, rowSpan: 1, style: { width: "" },
      get offsetParent() { lecturas.n++; return oculta(i) ? null : tbl; },
      getClientRects() { lecturas.n++; return oculta(i) ? [] : [{}]; },
      getBoundingClientRect() { lecturas.n++; return { width: ancho(i) }; },
    }));
    const celdas = CAB.map((_, i) => ({
      get clientWidth() { lecturas.n++; return ancho(i); },
      // una celda de ancho cero NO desborda (lo que hace el navegador)
      get scrollWidth() { lecturas.n++; const w = ancho(i); return w === 0 ? 0 : Math.max(w, tbl.contenido ? tbl.contenido[i] : 0); },
    }));
    tbl.tHead = { rows: [{ cells: ths }] };
    tbl.tBodies = [{ rows: [{ cells: celdas }] }];
    Object.defineProperty(tbl, "offsetParent", { get() { lecturas.n++; return {}; } });
    tbl.getClientRects = () => [{}];
    tbl.matches = () => true;
    tbl.ths = ths; tbl.ancho = ancho; tbl.padre = padre;
    return tbl;
  }
  const estado = { tabla: null };
  const raiz = { isConnected: true, matches: () => false, querySelectorAll: () => (estado.tabla ? [estado.tabla] : []) };
  const document = {
    readyState: "complete",
    body: { addEventListener: (n, f) => { (oyentes[n] = oyentes[n] || []).push(f); } },
    addEventListener() {}, querySelectorAll: () => (estado.tabla ? [estado.tabla] : []),
  };
  const window = { addEventListener() {} };
  const ctx = { window, document, setTimeout, clearTimeout, console };
  vm.createContext(ctx);
  vm.runInContext(bloque, ctx);
  const emitir = (n) => (oyentes[n] || []).forEach((f) => f({ detail: { target: raiz }, target: raiz }));
  // Un swap de htmx: tabla NUEVA que durante afterSwap lleva las clases de la
  // vieja y recién al asentar (settle) recibe las suyas.
  function swap(clasesNuevas, opt) {
    const vieja = estado.tabla;
    const nueva = mkTabla(vieja ? vieja.className : clasesNuevas);
    if (opt && opt.natural) nueva.natural = opt.natural;
    estado.tabla = nueva;
    emitir("htmx:afterSwap");
    nueva.className = clasesNuevas;             // settle
    emitir("htmx:afterSettle");
    return nueva;
  }
  return { window, estado, mkTabla, swap, emitir, lecturas, anchos: window.__anchosCol };
}

const out = {};
const BASE = "cashflows curve-table tbl-dens";
const iM = COL_MARGEN - 1;

// A ── LECAP (Margen oculta) → TAMAR por el selector: la columna tiene que verse
{
  const m = mundo();
  const lecap = m.swap(BASE + " oc-" + COL_MARGEN);
  const memo0 = Object.values(m.anchos._memo)[0].slice();
  const tamar = m.swap(BASE);
  const w = tamar.ancho(iM);
  out.A_lecap_mide_sin_margen = memo0[iM] === 0 && lecap.ancho(iM) === 0;
  out.A_margen_se_ve_al_pasar_a_tamar = w >= 50 && parseFloat(tamar.ths[iM].style.width) >= 50;
  out.A_todas_las_columnas_con_ancho = tamar.ths.every((_, i) => tamar.ancho(i) > 0);
  out.A_memo_actualizado = Object.values(m.anchos._memo)[0][iM] >= 50;
  // y de vuelta a LECAP y otra vez a TAMAR: ya no hace falta medir
  m.swap(BASE + " oc-" + COL_MARGEN);
  const t2 = m.swap(BASE);
  out.A_ida_y_vuelta = t2.ancho(iM) >= 50;
}

// B ── la columna vuelve por `ver-N` en el padre + congelar (lo que hace `revisar` cuando llega el dato)
{
  const m = mundo();
  const t = m.swap(BASE + " oc-" + COL_MARGEN);
  t.padre.classList.add("ver-" + COL_MARGEN);
  const antes = t.ancho(iM);                    // sin el arreglo: sobrante cero
  m.anchos.congelar(t);
  out.B_sin_ancho_antes_de_congelar = antes === 0;
  out.B_congelar_mide_la_que_vuelve = t.ancho(iM) >= 50;
}

// C ── el tick normal (mismas clases): al asentar no se le pide nada al layout
{
  const m = mundo();
  m.swap(BASE);
  const t = m.mkTabla(BASE);
  m.estado.tabla = t;
  m.emitir("htmx:afterSwap");
  const n0 = m.lecturas.n;
  m.emitir("htmx:afterSettle");
  out.C_settle_sin_cambio_no_lee_el_layout = m.lecturas.n === n0;
  // ni con Margen oculta en las dos (LECAP tick a tick)
  const m2 = mundo();
  m2.swap(BASE + " oc-" + COL_MARGEN);
  const u = m2.mkTabla(BASE + " oc-" + COL_MARGEN);
  m2.estado.tabla = u;
  m2.emitir("htmx:afterSwap");
  const n1 = m2.lecturas.n;
  m2.emitir("htmx:afterSettle");
  out.C_idem_con_la_columna_oculta = m2.lecturas.n === n1;
}

// D ── una columna que se OCULTA conserva su ancho guardado; las demás no se tocan
{
  const m = mundo();
  m.swap(BASE);
  const memo0 = Object.values(m.anchos._memo)[0].slice();
  const lecap = m.swap(BASE + " oc-" + COL_MARGEN);
  const memo1 = Object.values(m.anchos._memo)[0].slice();
  out.D_ocultar_no_borra_el_ancho = memo1[iM] === memo0[iM] && memo0[iM] >= 50;
  out.D_las_demas_iguales = memo1.every((w, i) => w === memo0[i]) && lecap.ancho(iM) === 0;
}

// E ── una columna a la vista que mide 0 de verdad no dispara una re-medida en cada swap
{
  const m = mundo();
  const nat = NATURAL.slice(); nat[1] = 0;
  m.swap(BASE, { natural: nat });
  const memo0 = Object.values(m.anchos._memo)[0].slice();
  const t = m.mkTabla(BASE); t.natural = nat; m.estado.tabla = t;
  let medidas = 0;
  t.ths.forEach((th) => { const g = th.getBoundingClientRect.bind(th); th.getBoundingClientRect = () => { medidas++; return g(); }; });
  m.emitir("htmx:afterSwap");
  m.emitir("htmx:afterSettle");
  out.E_cero_real_lleva_un_minimo = memo0[1] > 0 && memo0[1] < 1;
  out.E_no_se_remide_en_cada_swap = medidas === 0;
}

// F ── el ratchet de siempre sigue: una celda que desborda ensancha su columna una vez
{
  const m = mundo();
  const t = m.swap(BASE);
  const w0 = t.ancho(2);
  const u = m.mkTabla(BASE); u.contenido = [0, 0, 95, 0, 0, 0]; u.natural = NATURAL.slice(); u.natural[2] = 95;
  m.estado.tabla = u;
  m.emitir("htmx:afterSwap");
  out.F_ratchet_ensancha = w0 === 60 && u.ancho(2) === 95;
  out.F_las_otras_no_se_achican = u.ancho(0) === 70 && u.ancho(iM) === 57;
}

out.ok = Object.keys(out).every((k) => out[k] === true);
console.log(JSON.stringify(out, null, 1));
process.exit(out.ok ? 0 : 1);
