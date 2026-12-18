// YAS · celdas editables (16/12): la lógica del formulario (`yasForm()`, el
// script inline de yas.html YA renderizado) corrida en Node con un DOM de
// mentira. Lo llama tests/test_yas_celdas.py:
//   node yas_celdas_harness.cjs <script.js> <payloads.json>
// payloads.json = respuestas reales de /yas/recompute (el JSON de #yas-cells).
// Imprime un JSON con lo que pasó en cada caso; las aserciones van en Python.
'use strict';
const fs = require('fs');
const vm = require('vm');

const src = fs.readFileSync(process.argv[2], 'utf8');
const P = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));

function mundo(opts) {
  opts = opts || {};
  const pedidos = [];            // cada htmx.trigger(form, 'yas-calc')
  const esperas = [];            // ms de cada setTimeout
  const campos = {};             // selector → input de mentira
  const campo = (sel) => (campos[sel] = campos[sel] || { sel });
  const form = { querySelector: (sel) => campo(sel) };
  const doc = {
    activeElement: null,
    body: { addEventListener() {} },
    getElementById() { return null; },
  };
  const ctx = {
    document: doc,
    htmx: { trigger(el, ev) { pedidos.push(ev); } },
    setTimeout(fn, ms) { esperas.push(ms); fn(); return 1; },
    clearTimeout() {},
    isFinite, Number, String, Object, JSON, encodeURIComponent,
    fetch: opts.fetch || (async () => ({ ok: true, json: async () => (opts.snapshot || {}) })),
  };
  vm.createContext(ctx);
  vm.runInContext(src + '\nthis.__f = yasForm;', ctx);
  const f = ctx.__f();
  f.$refs = { form };
  f.$nextTick = (fn) => fn();
  f.$watch = () => {};
  f.init();
  return { f, pedidos, esperas, doc, campo };
}

const copia = (o) => JSON.parse(JSON.stringify(o));
const out = {};

// 1 · estado inicial y volcado de una respuesta: la celda que manda no se toca
{
  const { f } = mundo();
  out.inicio = { drv: f.drv, c: copia(f.c), valueRaw: f.valueRaw };
  f.aplicar(P.ok_dirty);
  out.aplicar = { c: copia(f.c), importe: f.importe, sim: copia(f.sim), val: copia(f.val), info: copia(f.info) };
}

// 2 · escribir en otra celda: pasa a mandar, se olvida el crudo y pide el cálculo
{
  const { f, pedidos, esperas } = mundo();
  f.aplicar(P.ok_dirty);
  f.c.tir = '30';
  f.edit('tir');
  out.edit = { drv: f.drv, valueRaw: f.valueRaw, pedidos: pedidos.slice(), esperas: esperas.slice() };
  // la respuesta llena las demás y deja la TIREA como la tipeó
  f.aplicar(P.ok_tir);
  out.edit_resp = { c: copia(f.c) };
}

// 3 · eco: lo tipeado se emprolija sólo fuera de foco y si no cambió
{
  const { f, doc, campo } = mundo();
  f.drv = 'dirty'; f.c.dirty = '82500'; f.valueRaw = '';
  const j = copia(P.ok_dirty); j.eco = { value: ['82500', '82.500'] };
  doc.activeElement = campo('[data-cell="dirty"]');     // escribiendo ahí
  f.aplicar(j);
  const conFoco = f.c.dirty;
  doc.activeElement = null;                              // salió de la celda
  f.prolijar();
  const sinFoco = f.c.dirty;
  f.c.dirty = '825';                                     // siguió tipeando otra cosa
  f.eco = { value: ['82500', '82.500'] };
  f.prolijar();
  out.eco = { conFoco, sinFoco, cambio: f.c.dirty };
  // simulación: nominales e importe
  f.simDrv = 'nominales'; f.nominales = '2500000'; f.eco = { nominales: ['2500000', '2.500.000'] };
  f.prolijar();
  f.simDrv = 'importe'; f.importe = '1000000'; f.eco = { importe: ['1000000', '1.000.000,00'] };
  f.prolijar();
  out.eco_sim = { nominales: f.nominales, importe: f.importe };
}

// 4 · valor de valuación a mano: viaja sólo si el usuario escribió encima
{
  const { f } = mundo();
  f.aplicar(P.ok_dirty);
  const antes = [f.ov('fx'), f.ov('idx'), f.ov('bench')];
  f.val.txt = '1622'; f.val.custom = true;
  const p = f.val.param;
  const despues = { fx: f.ov('fx'), idx: f.ov('idx'), bench: f.ov('bench') };
  // la respuesta trae el valor "custom" del server: se conserva lo tipeado
  const j = copia(P.ok_dirty); j.val = Object.assign({}, j.val, { custom: true, txt: '1.622,0000', sub: 'la app usaría X' });
  f.aplicar(j);
  const conservado = { txt: f.val.txt, custom: f.val.custom, sub: f.val.sub };
  // cambia de bono: el override no se arrastra
  f.cambioDeBono();
  out.val = { antes, param: p, despues, conservado, trasCambio: { custom: f.val.custom, ov: f.ov(p) } };
}

// 5 · simulación: manda el importe → los nominales salen de la respuesta
{
  const { f } = mundo();
  f.simDrv = 'importe'; f.importe = '1000000';
  f.aplicar(P.ok_importe);
  out.sim_importe = { nominales: f.nominales, importe: f.importe, nota: f.sim.nota };
  f.simDrv = 'nominales'; f.nominales = '500';
  f.aplicar(P.ok_dirty);
  out.sim_nominales = { nominales: f.nominales, importe: f.importe };
}

// 6 · la celda de margen mandaba y el bono nuevo no tiene margen
{
  const { f } = mundo();
  f.drv = 'margen'; f.c.margen = '5';
  f.aplicar(P.ok_dirty);          // has_margen = false
  out.margen = { drv: f.drv };
}

// 7 · vacío / inválido: se limpian las celdas resultado, queda lo tipeado
{
  const { f } = mundo();
  f.aplicar(P.ok_dirty);
  f.drv = 'tir'; f.c.tir = 'abc';
  f.aplicar(P.invalido);
  out.invalido = { c: copia(f.c), estado: f.info.estado, importe: f.importe, val: f.val.txt };
}

// 9 · valor de valuación que el server RECHAZA (0, negativo, texto): el texto
// queda para corregirlo, sin la marca «a mano» y con el motivo
{
  const { f } = mundo();
  f.aplicar(P.ok_dirty);
  f.val.txt = '0'; f.val.custom = true;
  const p = f.val.param;
  f.aplicar(P.rechazado);
  out.rechazado = { txt: f.val.txt, custom: f.val.custom, rechazado: f.val.rechazado, sub: f.val.sub, ov: f.ov(p) };
  // corrige el valor: la respuesta siguiente ya no lo rechaza
  f.val.txt = '1622'; f.val.rechazado = false;
  const j = copia(P.ok_dirty); j.val = Object.assign({}, j.val, { custom: true });
  f.aplicar(j);
  out.rechazado_corregido = { custom: f.val.custom, rechazado: f.val.rechazado };
  // el valor de la app (sin override) nunca queda marcado como rechazado
  f.val.custom = false;
  f.aplicar(P.rechazado);
  out.rechazado_ajeno = { custom: f.val.custom, rechazado: f.val.rechazado, txt: f.val.txt };
}

// 10 · simulación sin cantidad válida: la otra punta queda vacía
{
  const { f } = mundo();
  f.simDrv = 'importe'; f.importe = '1000000';
  f.aplicar(P.ok_importe);                 // nominales que entran
  const antes = f.nominales;
  f.importe = '0';
  f.aplicar(P.importe_cero);               // importe en cero: no quedan los nominales de antes
  out.sim_importe_cero = { antes, nominales: f.nominales, importe: f.importe, principal: f.sim.principal };
  f.simDrv = 'nominales'; f.nominales = '0';
  f.aplicar(P.nominales_cero);
  out.sim_nominales_cero = { nominales: f.nominales, importe: f.importe, principal: f.sim.principal };
}

// 8 · autofill: último de mercado en la celda de la convención de la ficha
(async () => {
  {
    // cambio de bono: las celdas del anterior se vacían YA y lo que se tipea
    // mientras llega el precio NO se pisa (manda eso)
    let soltar;
    const espera = new Promise((r) => { soltar = r; });
    const { f, pedidos } = mundo({ fetch: async () => { await espera;
      return { ok: true, json: async () => ({ last_native: 96.5, quote: 'DIRTY' }) }; } });
    f.c.dirty = '50'; f.c.tir = '12'; f.valueRaw = '50';
    f.cambioDeBono();                                  // dispara el autofill (queda esperando)
    const alCambiar = { c: copia(f.c), valueRaw: f.valueRaw };
    f.c.tir = '30'; f.edit('tir');                     // el usuario tipea antes de que vuelva
    soltar();
    await new Promise((r) => setTimeout(r, 0)); await new Promise((r) => setTimeout(r, 0));
    out.autofill_carrera = { alCambiar, drv: f.drv, c: copia(f.c), valueRaw: f.valueRaw, pedidos: pedidos.length };
  }
  {
    const { f, pedidos } = mundo({ snapshot: { last_native: 96.123456, quote: 'CLEAN' } });
    f.c.tir = '30'; f.drv = 'tir';
    await f.autofillLast();
    out.autofill_clean = { drv: f.drv, c: copia(f.c), valueRaw: f.valueRaw, pedidos: pedidos.length };
  }
  {
    const { f } = mundo({ snapshot: { last_native: null, quote: 'DIRTY' } });
    f.c.dirty = '50'; f.valueRaw = '50';
    await f.autofillLast();
    out.autofill_sin_precio = { drv: f.drv, c: copia(f.c), valueRaw: f.valueRaw };
  }
  {
    // especie en pesos de un bono en dólares SIN tipo de cambio: el server
    // manda last_native vacío y el último crudo (en pesos) NO va a la celda
    const { f } = mundo({ snapshot: { last_native: null, quote: 'DIRTY', snapshot: { last: 95300 } } });
    f.c.dirty = '50'; f.valueRaw = '50';
    await f.autofillLast();
    out.autofill_sin_fx = { drv: f.drv, c: copia(f.c), valueRaw: f.valueRaw };
  }
  {
    // respuesta sin el campo (server anterior): vale el último crudo
    const { f } = mundo({ snapshot: { quote: 'DIRTY', snapshot: { last: 96.5 } } });
    await f.autofillLast();
    out.autofill_sin_campo = { c: copia(f.c), valueRaw: f.valueRaw };
  }
  {
    const { f } = mundo();
    out.fmt = [f.fmtInput(70.633307), f.fmtInput(100), f.fmtInput(0.14), f.fmtInput(82500)];
  }
  process.stdout.write(JSON.stringify(out));
})();
