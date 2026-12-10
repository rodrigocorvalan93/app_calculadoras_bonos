// Harness de los gráficos nuevos de static/js/charts.js (19/11): corre el
// bloque REAL "Curvas en vivo" en un VM de Node con un uPlot falso. Lo invoca
// tests/test_curvas_whatif_graficos.py; imprime JSON {caso: true | detalle}.
//   - cvChartCfg: bid / último / offer + what-if (rojo). Un bullet no cambia de
//     duration con el precio → el what-if comparte la x de su bono; el hover lo
//     alcanza y muestra precio, TIR y Δ bps contra el último.
//   - gmCfg (cuadro de todas las curvas): puntos + tendencia en un eje x estrictamente
//     creciente (dos bonos con la misma duration no se pisan) y rango de y
//     robusto a outliers.
//   - Regresión NSS de Curvas (09/12): la curva NO entra a los datos (sin
//     grilla: el hover de los bonos queda igual), se dibuja debajo de los
//     puntos evaluando la fórmula; el tooltip suma "vs curva"; `_nss` son
//     valores de la fórmula en JS que el test compara con `nss.model` (Python).
//   - `mk`: sin zoom re-escala; con zoom del usuario conserva la ventana x y
//     REPINTA (antes `setData(data, false)` a secas dejaba el gráfico clavado).
"use strict";
const fs = require("fs"), vm = require("vm"), path = require("path");
const js = fs.readFileSync(path.join(__dirname, "..", "backend", "static", "js", "charts.js"), "utf8");
const a = js.indexOf("// ── Curvas en vivo (19/11)");
if (a < 0) throw new Error("No encuentro el bloque 'Curvas en vivo' en charts.js");

let inst = null;
function Fake(opts, data, el) { this.opts = opts; this.data = data; this.series = opts.series.map((s) => Object.assign({ show: true }, s));
  this.cursor = {}; this.bbox = { left: 0, width: 1000 }; inst = this; }
Fake.prototype.valToPos = function (v, scale) { return scale === "x" ? v * 100 : 300 - v * 5; };
Fake.prototype.destroy = function () {};
Fake.prototype.setData = function (d, reset) { this.data = d; this.sets = (this.sets || 0) + 1; this.reset = reset; };
Fake.prototype.setScale = function (k, v) { this.escala = [k, v.min, v.max]; };
Fake.prototype.setSize = function () {};
function el(tag) {
  return { tagName: tag, style: { setProperty() {} }, dataset: {}, children: [], innerHTML: "", textContent: "", className: "",
           clientWidth: 600, clientHeight: 320, offsetWidth: 90, offsetHeight: 30,
           classList: { add() {}, toggle() {} }, appendChild(c) { this.children.push(c); }, addEventListener() {},
           querySelectorAll() { return []; }, querySelector() { return null; }, hasAttribute() { return false; } };
}
const win = {};
const ctx = {
  console, Promise, Date, Math, JSON, Array, Object, Infinity, parseInt, setTimeout, clearTimeout, setInterval() { return 0; },
  encodeURIComponent, URLSearchParams,
  uPlot: Fake,
  getComputedStyle: () => ({ getPropertyValue: () => "" }),
  fetch: () => new Promise(() => {}),
  document: { readyState: "complete", hidden: false, documentElement: {}, body: { addEventListener() {} },
              createElement: el, querySelector: () => null, querySelectorAll: () => [], getElementById: () => null, addEventListener() {} },
  window: win,
};
vm.createContext(ctx);
// Cabecera compartida del archivo (yvEje: ejes es-AR · yvCharts: registro de
// charts que htmx reemplaza): va antes del bloque, como en el navegador.
vm.runInContext(js.slice(0, js.indexOf("\n(function () {")), ctx);
vm.runInContext(js.slice(a), ctx);

const eq = (x, y) => (JSON.stringify(x) === JSON.stringify(y) ? true : { got: x, want: y });
const out = {};

// ── Curvas ──
const j = { n: 3, xs: [0.44, 0.9, 1.5], ars: [29.7, 31.0, null], usd: [null, null, 8.5],
            bid: [29.9, null, 8.7], off: [29.5, 30.8, null], codes: ["M30A7", "TML27", "AL30D"], ylabel: "TIREA",
            meta: { M30A7: { p: 100.68, src: "últ", mon: "ARS", bp: 100.6, op: 100.75 }, TML27: { p: 104.5, src: "cierre", mon: "ARS", op: 104.6 },
                    AL30D: { p: 70.1, src: "últ", mon: "USB", bp: 70.0 } } };
const sinWi = win.cvChartCfg(j, []);
out.sin_whatif_solo_puntas_y_ultimo = eq(sinWi.pts.map((p) => p.label), ["Últ. ARS", "Últ. USD", "Bid", "Offer"]);
out.sin_lineas = eq(sinWi.lines.length, 0);
// what-if de un bullet: MISMA duration que su bono → comparte el índice
const wi = [{ c: "M30A7", d: 0.44, t: 34.77, px: "99,00", tm: 29.7 }, { c: "TML27", d: 0.95, t: 33.0, px: "103,00", tm: 31.0 }];
const con = win.cvChartCfg(j, wi);
out.con_whatif_serie_roja = eq(con.pts.map((p) => [p.label, p.color])[4], ["What-if", "#ef4444"]);
out.x_del_bullet_compartida = eq(con.xs, [0.44, 0.9, 0.95, 1.5]);
const W = con.pts[4];
out.whatif_vals = eq(W.vals, [34.77, null, 33.0, null]);
out.whatif_codes = eq(W.codes, ["M30A7", null, "TML27", null]);
out.mercado_intacto = eq([con.pts[0].vals, con.pts[0].codes], [[29.7, 31.0, null, null], ["M30A7", "TML27", null, "AL30D"]]);
out.payload_no_se_muta = eq(j.xs, [0.44, 0.9, 1.5]);
// dos what-if a la misma duration: cada uno su x
const dos = win.cvChartCfg(j, [{ c: "A", d: 2.0, t: 10, px: "1" }, { c: "B", d: 2.0, t: 11, px: "2" }]);
out.dos_whatif_misma_duration = (dos.xs.length === 5 && dos.xs[3] < dos.xs[4]) ? true : { got: dos.xs };
// tooltips
out.tip_whatif = eq(con.tip("M30A7", "wi", 34.77, 0.44), "<b>M30A7</b> · what-if<br>precio 99,00 → TIR 34,77% · Dur 0,44<br>vs últ. 29,70% → +507 bps");
out.tip_bid = eq(con.tip("M30A7", "bid", 29.9, 0.44), "<b>M30A7</b> · ARS<br>bid 100,60 · TIR 29,90%");
out.tip_ultimo = eq(con.tip("TML27", "last", 31.0, 0.9), "<b>TML27</b> · ARS<br>104,50 cierre<br>TIR 31,00% · Dur 0,90");

// ── Cuadro de todas las curvas ──
const cv = { k: "tamar", l: "TAMAR", n: 6, x: [0.44, 0.44, 0.9, 1.2, 1.5, 1.8], y: [29.7, 30.4, 31.0, 31.5, 32.0, 900.0],
             c: ["M30A7", "T30A7", "TML27", "TMG27", "TMF28", "RARO"], u: [0, 0, 0, 0, 1, 0], gx: [0.44, 1.0, 1.8], gy: [29.9, 31.2, 32.1] };
const g = win.gmCfg(cv, "TIREA");
out.gm_x_estrictamente_creciente = g.xs.every((x, i) => i === 0 || x > g.xs[i - 1]) ? true : { got: g.xs };
out.gm_todos_los_bonos = eq(g.pts[0].codes.filter(Boolean).sort(), ["M30A7", "RARO", "T30A7", "TMF28", "TMG27", "TML27"]);
out.gm_series = eq([g.pts.map((p) => p.label), g.lines.map((l) => l.label), g.compact, g.legend], [["ARS", "USD"], ["Tendencia"], true, false]);
out.gm_usd_separado = eq(g.pts[1].vals.filter((v) => v != null), [32.0]);
out.gm_nss_alineada = eq(g.lines[0].vals.filter((v) => v != null), [29.9, 31.2, 32.1]);
out.gm_outlier_fuera_de_escala = (g.fuera === 1 && g.yr && g.yr[1] < 100 && g.yr[0] < 29.7) ? true : { got: [g.fuera, g.yr] };
const sano = win.gmCfg({ k: "x", l: "X", n: 5, x: [1, 2, 3, 4, 5], y: [10, 11, 12, 13, 14], c: ["a", "b", "c", "d", "e"], u: [0, 0, 0, 0, 0], gx: [], gy: [] }, "TIREA");
out.gm_sin_outliers_rango_libre = eq([sano.yr, sano.fuera, sano.lines.length, sano.pts.length], [null, 0, 0, 1]);

// ── Regresión NSS en el gráfico de Curvas ──
const reg = { ok: true, n: 3, modelo: "nss", p: [30.0, 2.0, -1.5, 0.8, 0.7, 2.1], x0: 0.44, x1: 1.5 };
const yEn = (x) => win.cvNssY(reg.p, x);
const cr = win.cvChartCfg(j, [], reg);
out.reg_no_entra_a_los_datos = eq([cr.xs, cr.lines.length, cr.pts.map((p) => p.label)], [[0.44, 0.9, 1.5], 0, ["Últ. ARS", "Últ. USD", "Bid", "Offer"]]);
out.reg_se_dibuja_debajo = (typeof cr.before === "function" && cr.reg === reg && sinWi.before == null && sinWi.reg == null) ? true : { got: [typeof cr.before, sinWi.before] };
out.reg_invalida_se_ignora = eq([{ ok: false, n: 2 }, { ok: true, p: [1, 2], x0: 0, x1: 1 }, { ok: true, p: reg.p, x0: 1, x1: 1 }, null]
  .map((r) => win.cvChartCfg(j, [], r).reg), [null, null, null, null]);
const bpsTxt = (y, x) => { const d = (y - yEn(x)) * 100; return "<br>vs curva " + yEn(x).toFixed(2).replace(".", ",") + "% → " + (d >= 0 ? "+" : "−") + Math.abs(d).toFixed(0) + " bps"; };
out.tip_ultimo_vs_curva = eq(cr.tip("TML27", "last", 31.0, 0.9), "<b>TML27</b> · ARS<br>104,50 cierre<br>TIR 31,00% · Dur 0,90" + bpsTxt(31.0, 0.9));
out.tip_bid_vs_curva = eq(cr.tip("M30A7", "bid", 29.9, 0.44), "<b>M30A7</b> · ARS<br>bid 100,60 · TIR 29,90%" + bpsTxt(29.9, 0.44));
const crw = win.cvChartCfg(j, wi, reg);
out.tip_whatif_vs_curva = eq(crw.tip("TML27", "wi", 33.0, 0.95), "<b>TML27</b> · what-if<br>precio 103,00 → TIR 33,00% · Dur 0,95<br>vs últ. 31,00% → +200 bps" + bpsTxt(33.0, 0.95));
out.tip_fuera_del_rango_sin_curva = eq(cr.tip("X", "last", 31.0, 3.0), "<b>X</b><br>TIR 31,00% · Dur 3,00");
// rango: no se extrapola; el margen chico es sólo para el tooltip
out.reg_en_rango = eq([win.cvRegEn(reg, 0.43), win.cvRegEn(reg, 1.51), win.cvRegEn(reg, 0.44) === yEn(0.44), win.cvRegEn(reg, 0.43, true) === yEn(0.43),
                       win.cvRegEn(reg, 0.30, true), win.cvRegEn(null, 1), win.cvRegEn({ ok: true, p: [NaN, 0, 0, 0, 1, 1], x0: 0, x1: 2 }, 1)],
                      [null, null, true, true, null, null, null]);
const tr = win.cvRegTramo(reg, 0.0, 1.0, 4);
out.reg_tramo_recortado = eq([tr.length, tr[0][0], tr[4][0], tr.every((q, i) => i === 0 || q[0] > tr[i - 1][0]), tr[2][1] === yEn(tr[2][0])], [5, 0.44, 1.0, true, true]);
out.reg_tramo_sin_cruce = eq([win.cvRegTramo(reg, 2.0, 3.0, 4), win.cvRegTramo(null, 0, 1, 4)], [[], []]);
// el dibujo: recorta al área del gráfico, trazo violeta, y deja el contexto como estaba
const log = [];
const fctx = { save() { log.push("save"); }, restore() { log.push("restore"); }, beginPath() {}, rect() { log.push("rect"); }, clip() { log.push("clip"); },
               setLineDash() {}, moveTo() { log.push("M"); }, lineTo() { log.push("L"); }, stroke() { log.push("stroke:" + this.strokeStyle); } };
const m = win.cvMk(el("div"));
m.set(cr);
const u1 = inst;
u1.opts.hooks.drawAxes[0]({ ctx: fctx, scales: { x: { min: 0.44, max: 1.5 } }, bbox: { left: 10, top: 5, width: 300, height: 200 }, valToPos: Fake.prototype.valToPos });
out.reg_trazo = eq([log[0], log[1], log[2], log.filter((s) => s === "M").length, log.filter((s) => s === "L").length, log[log.length - 2], log[log.length - 1]],
                   ["save", "rect", "clip", 1, 100, "stroke:#a78bfa", "restore"]);
out.reg_sin_hook_de_zoom = (u1.opts.hooks.drawAxes.length === 1 && u1.opts.hooks.setScale === undefined) ? true : { got: Object.keys(u1.opts.hooks) };
// sin regresión: el hook no dibuja nada
const log2 = []; m.set(sinWi);
u1.opts.hooks.drawAxes[0]({ ctx: { save() { log2.push(1); }, restore() { log2.push(1); } }, scales: { x: { min: 0, max: 1 } }, bbox: { left: 0, top: 0, width: 10, height: 10 }, valToPos() { return 0; } });
out.reg_apagada_no_dibuja = eq(log2, []);
// ── mk: seguir los ticks y conservar el zoom ──
out.mk_mismas_series_no_recrea = (inst === u1 && u1.sets === 1) ? true : { got: [inst === u1, u1.sets] };
out.mk_eje_x_con_alto = eq([u1.opts.axes[0].size, u1.opts.axes[0].label, u1.opts.axes[0].labelSize], [34, "Duration (años)", 24]);
u1.scales = { x: { min: 0.44, max: 1.5 } };                    // la escala cubre los datos: sin zoom
m.set(cr);
out.mk_sin_zoom_reescala = eq([u1.sets, u1.reset === undefined, u1.escala === undefined], [2, true, true]);
u1.scales = { x: { min: 0.6, max: 1.2 } };                     // el usuario hizo zoom
m.set(cr);
out.mk_con_zoom_conserva_y_repinta = eq([u1.sets, u1.reset, u1.escala], [3, false, ["x", 0.6, 1.2]]);
const mc = win.cvMk(el("div")); mc.set(g);
out.mk_compacto_eje_chico = eq([inst.opts.axes[0].size, inst.opts.axes[0].label === undefined, inst.opts.axes[0].labelSize], [26, true, 0]);

// valores de la fórmula en JS: el test los compara con backend/services/nss.py
const PS = [reg.p, [10.98, 11.01, -13.96, -7.83, 0.4517, 0.4516], [8.0, -0.2, -2351.74, 2348.47, 0.4022, 0.4029], [26.6, 12.4, 0, 0, 1e-12, 3.0]];
const XS = [0, 0.0137, 0.1, 0.44, 1.0, 2.5, 6.09, 12.0];
out._nss = PS.map((p) => ({ p: p, x: XS, y: XS.map((x) => win.cvNssY(p, x)) }));

process.stdout.write(JSON.stringify(out));
