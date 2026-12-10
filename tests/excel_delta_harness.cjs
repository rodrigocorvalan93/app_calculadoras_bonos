// Harness del snapshot POR DIFERENCIAS del add-in de Excel (v29): corre el
// functions.js REAL en un VM de Node con Office / fetch / reloj simulados
// (mismo patrón que excel_poller_harness.cjs) contra un server falso que
// responde como routes/excel.py: completo sin `since`, delta contra una base
// (seq, ts) conocida, completo si la base no le sirve. Lo invoca
// tests/test_excel_delta.py; imprime JSON con un objeto {ok} por caso.
//   1) primer sondeo completo; los siguientes piden ?since=<seq>&ts=<ts>
//   2) fusión: sólo cambia la fila que viajó; el resto queda como estaba
//   3) la fila del delta reemplaza a la anterior ENTERA (no se mezclan campos)
//   4) secciones chicas: se reemplazan las que viajan, `drop` saca las que no
//      están más, y el estado del feed se lee del snapshot fusionado
//   5) el server responde completo a un pedido con `since` → se reemplaza todo
//   6) un delta con otra base no se aplica y el próximo pedido va completo
//   7) completo periódico de seguridad (cada 5 min) aunque los deltas anden
//   8) celdas en streaming (QUOTE / FX / MACRO) se actualizan con un delta
//   9) seq quieta: no baja nada hasta los 30 s, y ahí pide un delta
//  10) un pedido que falla no pierde la base: reintenta con el mismo `since`
//  11) propiedad: N tandas de ticks al azar → lo fusionado = el completo
//  12) rescate one-shot en el medio de un delta en vuelo: el delta viejo se
//      descarta sin forzar un completo
//  13) server viejo (snapshot sin `ts`): nunca manda `since`
//  14) hoja cruda / OMS.TABLA leen el snapshot fusionado; token nuevo = completo
//  15) fusión pura: no toca `base` ni el prototipo con claves raras
//  16) el snapshot anterior queda intacto cuando llega un delta
//  17) hoja cruda (taskpane.js real con Excel.run de mentira): OMS_DATA sale
//      del snapshot fusionado y no pierde un delta que llega mientras escribe
"use strict";
const fs = require("fs"), vm = require("vm"), path = require("path");
const excelDir = path.join(__dirname, "..", "backend", "static", "excel");
const source = fs.readFileSync(path.join(excelDir, "functions.js"), "utf8").replace(/\r\n/g, "\n");
const panelSrc = fs.readFileSync(path.join(excelDir, "taskpane.js"), "utf8").replace(/\r\n/g, "\n");

// ── server falso: la misma regla que routes/excel.py ────────────────────────
class Server {
  constructor() {
    this.seq = 100; this.ts = 1765400000.1234567; this.rev = 0;
    this.rows = {};       // "especie|plazo" → {row, seq}
    this.extras = {};     // símbolo → {row, seq}
    this.secs = {};       // sección → {val, rev}
    this.idas = {};       // sección que ya no está → rev
    this.bases = [];      // generaciones entregadas: {seq, ts, rev}
    this.sinTs = false;   // server viejo: el snapshot no trae `ts`
    this.forzar = null;   // función (url) → respuesta, para un pedido puntual
  }
  put(code, plazo, row) { this.seq += 1; this.rows[code + "|" + plazo] = { row: row, seq: this.seq }; }
  putExtra(sym, row) { this.seq += 1; this.extras[sym] = { row: row, seq: this.seq }; }
  sec(nombre, val) { this.secs[nombre] = { val: val, rev: this.rev + 1 }; delete this.idas[nombre]; }
  dropSec(nombre) { delete this.secs[nombre]; this.idas[nombre] = this.rev + 1; }
  _gen() {
    this.rev += 1; this.ts += 1.0000013;
    const g = { seq: this.seq, ts: this.ts, rev: this.rev };
    this.bases.push(g);
    return g;
  }
  _full(g) {
    const out = { seq: g.seq, ts: g.ts, quotes: {}, extras: {} };
    if (this.sinTs) { delete out.ts; }
    for (const k of Object.keys(this.rows)) {
      const [code, plazo] = k.split("|");
      (out.quotes[code] = out.quotes[code] || {})[plazo] = this.rows[k].row;
    }
    for (const k of Object.keys(this.extras)) { out.extras[k] = this.extras[k].row; }
    for (const k of Object.keys(this.secs)) { out[k] = this.secs[k].val; }
    return out;
  }
  completo() { return this._full({ seq: this.seq, ts: this.ts }); }      // sin generar (para comparar)
  responder(url) {
    if (this.forzar) { const f = this.forzar; this.forzar = null; return f(url); }
    const g = this._gen();
    const m = /[?&]since=([^&]*)&ts=([^&]*)/.exec(url);
    const base = m && this.bases.find((b) => b.seq === Number(m[1]) && b.ts === Number(decodeURIComponent(m[2])));
    if (!base) { return this._full(g); }
    const d = { seq: g.seq, ts: g.ts, delta: true, base: base.seq, base_ts: base.ts, quotes: {}, extras: {} };
    for (const k of Object.keys(this.rows)) {
      if (this.rows[k].seq <= base.seq) { continue; }
      const [code, plazo] = k.split("|");
      (d.quotes[code] = d.quotes[code] || {})[plazo] = this.rows[k].row;
    }
    for (const k of Object.keys(this.extras)) { if (this.extras[k].seq > base.seq) { d.extras[k] = this.extras[k].row; } }
    for (const k of Object.keys(this.secs)) { if (this.secs[k].rev > base.rev) { d[k] = this.secs[k].val; } }
    const drop = Object.keys(this.idas).filter((k) => this.idas[k] > base.rev);
    if (drop.length) { d.drop = drop; }
    return d;
  }
}

function fixture(opts) {
  let now = 1_700_000_000_000;
  class FakeDate extends Date { static now() { return now; } }
  const srv = new Server();
  const state = { tick: null, urls: [], snaps: [], statuses: [], assoc: {}, flag: "", fallar: 0, colgar: null };
  const sandbox = {
    console, Promise, Math, JSON, Number, String, Array, Object, Error, Map, Set, RegExp,
    parseInt, parseFloat, isFinite, encodeURIComponent, decodeURIComponent,
    Date: FakeDate,
    AbortController: typeof AbortController !== "undefined" ? AbortController : undefined,
    setInterval(fn) { state.tick = fn; return 1; }, clearInterval() {},
    // Los plazos largos (timeouts de red, 6 s de la celda) no corren: acá no se prueban.
    setTimeout(fn, ms) { return ms >= 1000 ? 0 : setTimeout(fn, ms); },
    clearTimeout(id) { if (id) { clearTimeout(id); } },
    window: { location: { search: "?token=SYNTHETIC" }, localStorage: { getItem() { return "SYNTHETIC"; }, setItem() {} }, OMS_BEACON() {} },
    OfficeRuntime: { storage: { getItem() { return Promise.resolve("SYNTHETIC"); }, setItem() { return Promise.resolve(); } } },
    CustomFunctions: { associate(name, fn) { state.assoc[name] = fn; }, Error: class extends Error {}, ErrorCode: { notAvailable: "#N/A" } },
    Office: { onReady(cb) { if (cb) { cb(); } return Promise.resolve({}); } },
    fetch(url) {
      if (url.indexOf("/seq") >= 0) {
        return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(String(srv.seq) + (state.flag ? " " + state.flag : "")) });
      }
      state.urls.push(url);
      if (state.fallar > 0) { state.fallar -= 1; return Promise.reject(new Error("red caída")); }
      // El cuerpo viaja como TEXTO JSON, igual que por la red (el `ts` se re-parsea).
      const texto = JSON.stringify(srv.responder(url));
      state.snaps.push(JSON.parse(texto));
      const resp = { ok: true, status: 200, json: () => Promise.resolve(JSON.parse(texto)) };
      if (state.colgar) { const c = state.colgar; state.colgar = null; return new Promise((res) => c.push(() => res(resp))); }
      return Promise.resolve(resp);
    },
  };
  // Con `panel`: el taskpane.js REAL en el mismo contexto (runtime compartido),
  // con un DOM de mentira y un Excel.run que anota lo que se escribe en OMS_DATA
  // y deja cada `ctx.sync()` pendiente hasta que el test lo suelta.
  const panel = { els: {}, escrituras: [], syncs: [] };
  if (opts && opts.panel) {
    const $ = (id) => panel.els[id] || (panel.els[id] = { style: {}, textContent: "", value: "", className: "", innerHTML: "" });
    sandbox.document = { getElementById: $, createElement() { return { style: {} }; }, addEventListener() {} };
    sandbox.window.location.origin = "https://localhost:8443";
    const hoja = { isNullObject: false,
                   getRangeByIndexes() { return { set values(v) { panel.escrituras.push(v); }, clear() {} }; } };
    sandbox.Excel = {
      ClearApplyTo: { contents: "contents" },
      run(fn) {
        const ctx = { workbook: { worksheets: { getItemOrNullObject() { return hoja; }, add() { return hoja; } } },
                      sync() { return new Promise((res) => panel.syncs.push(res)); } };
        return Promise.resolve().then(() => fn(ctx));
      },
    };
  }
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox);
  if (opts && opts.panel) { vm.runInContext(panelSrc, sandbox); }
  sandbox.OMSFeed.subscribe((_s, st) => state.statuses.push(st));
  const f = {
    sandbox, state, srv, panel,
    // suelta los `ctx.sync()` pendientes de la hoja cruda (una escritura son dos)
    async soltar() { for (let i = 0; i < 4; i++) { panel.syncs.splice(0).forEach((r) => r()); await flush(); } },
    advance(ms) { now += ms; },
    // un sondeo del poller (1 s de reloj) y a esperar que termine
    async poll(ms) { now += (ms == null ? 1000 : ms); state.tick(); await flush(); },
    snap() { return sandbox.OMSFeed.snapshot(); },
    ultima() { return state.urls[state.urls.length - 1]; },
    estado() { return state.statuses[state.statuses.length - 1]; },
  };
  return f;
}
const flush = async () => { for (let i = 0; i < 4; i++) { await new Promise((r) => setImmediate(r)); } };
const orden = (o) => (o && typeof o === "object" && !Array.isArray(o))
  ? Object.keys(o).sort().reduce((a, k) => { a[k] = orden(o[k]); return a; }, {}) : (Array.isArray(o) ? o.map(orden) : o);
const igual = (a, b) => JSON.stringify(orden(a)) === JSON.stringify(orden(b));
const conSince = (url) => /[?&]since=/.test(url);
const fila = (last, extra) => Object.assign({ last: last, bid: last - 1, ask: last + 1, close: last - 0.5, vwap: last, var: 0.01 }, extra || {});

function sembrar(srv) {
  srv.put("GD30", "24hs", fila(60)); srv.put("GD30", "CI", fila(59.5));
  srv.put("AL30", "24hs", fila(55)); srv.put("TX26", "24hs", fila(1200));
  srv.putExtra("I.MERVAL", { last: 2400000 });
  srv.sec("fx", { mep: 1400, ccl: 1420, canje: 0.014 });
  srv.sec("futuros", { may: [{ code: "DLR/DIC26", label: "Dic-26", last: 1500 }], min: [] });
  srv.sec("macro", { tamar: { serie: "tamar", valor: 24.4, fecha: "2026-12-09" } });
}

(async () => {
  const out = {};

  // 1) primer sondeo completo; los siguientes con la base (seq, ts) exacta
  {
    const f = fixture(); sembrar(f.srv);
    await f.poll();
    const u1 = f.ultima(), s1 = f.snap();
    f.srv.put("GD30", "24hs", fila(61));
    await f.poll();
    const u2 = f.ultima();
    const m = /\?since=(\d+)&ts=([^&]+)$/.exec(u2) || [];
    out.primer_sondeo = {
      primera: u1, segunda: u2,
      ok: u1 === "/excel/v1/snapshot" && Number(m[1]) === f.state.snaps[0].seq &&
          Number(decodeURIComponent(m[2])) === f.state.snaps[0].ts &&          // el ts vuelve EXACTO
          f.state.snaps[1].delta === true && f.snap().seq === f.srv.seq &&
          // la fusión deja un snapshot NUEVO; el anterior queda como estaba
          s1 !== f.snap() && s1.seq === f.state.snaps[0].seq && s1.quotes.GD30["24hs"].last === 60 &&
          f.snap().quotes.GD30["24hs"].last === 61,
    };
  }

  // 2) fusión: sólo cambia lo que viajó
  {
    const f = fixture(); sembrar(f.srv);
    await f.poll();
    const antes = JSON.parse(JSON.stringify(f.snap()));
    f.srv.put("GD30", "24hs", fila(61.25));
    f.srv.put("NUEVO", "CI", { last: 7 });                    // especie que no estaba
    f.srv.putExtra("I.MERVAL", { last: 2450000 });
    await f.poll();
    const d = f.state.snaps[1], s = f.snap();
    out.fusion = {
      delta: Object.keys(d.quotes),
      ok: d.delta === true && igual(Object.keys(d.quotes).sort(), ["GD30", "NUEVO"]) && !("CI" in d.quotes.GD30) &&
          s.quotes.GD30["24hs"].last === 61.25 && igual(s.quotes.GD30.CI, antes.quotes.GD30.CI) &&
          igual(s.quotes.AL30, antes.quotes.AL30) && igual(s.quotes.TX26, antes.quotes.TX26) &&
          s.quotes.NUEVO.CI.last === 7 && s.extras["I.MERVAL"].last === 2450000 &&
          igual(s.fx, antes.fx) && s.seq === d.seq && s.ts === d.ts && s.seq > antes.seq &&
          !("delta" in s) && !("base" in s) && !("base_ts" in s) && igual(s, f.srv.completo()),
    };
  }

  // 3) la fila del delta reemplaza a la anterior ENTERA
  {
    const f = fixture(); sembrar(f.srv);
    await f.poll();
    const g = f.sandbox.quoteGet;
    const bidAntes = g(f.snap(), "AL30", "bid", "24hs"), vwapAntes = g(f.snap(), "AL30", "vwap", "24hs");
    f.srv.put("AL30", "24hs", { last: 56, close: 54.5 });     // se quedó sin puntas ni VWAP
    await f.poll();
    const r = f.snap().quotes.AL30["24hs"];
    out.reemplazo_entero = {
      fila: r, bid_antes: bidAntes, vwap_antes: vwapAntes,
      ok: bidAntes === 54 && vwapAntes === 55 && igual(r, { last: 56, close: 54.5 }) &&
          g(f.snap(), "AL30", "bid", "24hs") === "" && g(f.snap(), "AL30", "vwap", "24hs") === "" &&
          g(f.snap(), "AL30", "last", "24hs") === 56,
    };
  }

  // 4) secciones: reemplazo, `drop`, y la salud leída del snapshot fusionado
  {
    const f = fixture(); sembrar(f.srv);
    f.srv.sec("health", { warn: "sin market data" });
    await f.poll();
    const e0 = f.estado();
    const futAntes = f.snap().futuros;
    f.srv.sec("fx", { mep: 1401.5, ccl: 1420, canje: 0.013 });
    f.srv.put("GD30", "24hs", fila(62));
    await f.poll();                                           // delta SIN health: sigue "stale"
    const d1 = f.state.snaps[1], e1 = f.estado(), fx1 = f.snap().fx.mep, futIgual = f.snap().futuros === futAntes;
    f.srv.dropSec("health");
    f.srv.put("GD30", "24hs", fila(63));
    await f.poll();                                           // drop → vuelve a "live"
    const d2 = f.state.snaps[2], e2 = f.estado();
    out.secciones = {
      estados: [e0, e1, e2], d1: Object.keys(d1), d2: Object.keys(d2),
      ok: e0 === "stale" && !("health" in d1) && !("futuros" in d1) && "fx" in d1 && e1 === "stale" &&
          fx1 === 1401.5 && futIgual && igual(d2.drop, ["health"]) && !("health" in f.snap()) && e2 === "live" &&
          igual(f.snap(), f.srv.completo()),
    };
  }

  // 5) el server responde COMPLETO a un pedido con `since`: se reemplaza todo
  {
    const f = fixture(); sembrar(f.srv);
    await f.poll();
    f.srv.put("GD30", "24hs", fila(61));
    await f.poll();
    // p. ej. el server se reinició: otra seq, otras especies, ninguna base conocida
    f.srv.bases = []; f.srv.rows = {}; f.srv.extras = {}; f.srv.seq = 7;
    f.srv.put("AL30", "24hs", fila(50));
    await f.poll();
    const u3 = f.ultima(), r3 = f.state.snaps[2], s = f.snap(), seq3 = f.srv.seq;
    f.srv.put("AL30", "24hs", fila(51));
    await f.poll();
    const u4 = f.ultima();
    out.caida_a_completo = {
      pedido: u3, siguiente: u4, especies: Object.keys(s.quotes),
      ok: conSince(u3) && !("delta" in r3) && igual(Object.keys(s.quotes), ["AL30"]) && igual(s.extras, {}) &&
          s.seq === seq3 && seq3 === 8 && u4.indexOf("?since=8&ts=") > 0 && f.state.snaps[3].delta === true &&
          f.snap().quotes.AL30["24hs"].last === 51,
    };
  }

  // 6) un delta con otra base no se aplica; el próximo pedido va completo
  {
    const f = fixture(); sembrar(f.srv);
    await f.poll();
    const antes = JSON.stringify(f.snap());
    f.srv.put("GD30", "24hs", fila(61));
    f.srv.forzar = () => ({ seq: 999, ts: 5.5, delta: true, base: 1, base_ts: 2.5, quotes: { GD30: { "24hs": { last: -1 } } }, extras: {} });
    await f.poll();
    const intacto = JSON.stringify(f.snap()) === antes;
    await f.poll();
    const u3 = f.ultima(), last3 = f.snap().quotes.GD30["24hs"].last;
    f.srv.put("GD30", "24hs", fila(62));
    await f.poll();
    out.delta_ajeno = {
      urls: f.state.urls,
      ok: intacto && u3 === "/excel/v1/snapshot" && last3 === 61 && conSince(f.ultima()) &&
          f.snap().quotes.GD30["24hs"].last === 62,
    };
  }

  // 7) completo periódico de seguridad
  {
    const f = fixture(); sembrar(f.srv);
    await f.poll();
    for (let i = 0; i < 5; i++) { f.srv.put("GD30", "24hs", fila(61 + i)); await f.poll(); }
    const todosDelta = f.state.urls.slice(1).every(conSince);
    f.srv.put("GD30", "24hs", fila(70));
    await f.poll(5 * 60 * 1000);                              // pasaron 5 minutos desde el último completo
    const uPer = f.ultima(), rPer = f.state.snaps[f.state.snaps.length - 1];
    f.srv.put("GD30", "24hs", fila(71));
    await f.poll();
    const completos = f.state.urls.filter((u) => !conSince(u)).length;
    out.completo_periodico = {
      completos, pedidos: f.state.urls.length,
      ok: todosDelta && uPer === "/excel/v1/snapshot" && !("delta" in rPer) && conSince(f.ultima()) && completos === 2 &&
          f.snap().quotes.GD30["24hs"].last === 71,
    };
  }

  // 8) celdas en streaming: se actualizan con un delta (y sólo si su dato cambió)
  {
    const f = fixture(); sembrar(f.srv);
    const celda = (nombre, args) => {
      const vals = [];
      f.state.assoc[nombre].apply(null, args.concat([{ setResult(v) { vals.push(v); } }]));
      return vals;
    };
    const q = celda("QUOTE", ["GD30", "last", "24hs", "byma"]);
    const qb = celda("QUOTE", ["AL30", "bid", "24hs", "byma"]);
    const fx = celda("FX", ["mep"]);
    const mac = celda("MACRO", ["tamar", false]);
    await f.poll();                                           // completo
    f.srv.put("GD30", "24hs", fila(61.5));
    await f.poll();                                           // delta: sólo GD30
    f.srv.sec("fx", { mep: 1405, ccl: 1420 });
    f.srv.sec("macro", { tamar: { serie: "tamar", valor: 24.9, fecha: "2026-12-10" } });
    f.srv.put("AL30", "24hs", { last: 56 });                  // AL30 se queda sin bid
    await f.poll();                                           // delta: AL30 + fx + macro
    out.celda_streaming = {
      quote: q, bid: qb, fx: fx, macro: mac, deltas: f.state.snaps.filter((s) => s.delta).length,
      ok: igual(q, [60, 61.5]) && igual(qb, [54, ""]) && igual(fx, [1400, 1405]) && igual(mac, [24.4, 24.9]) &&
          f.state.snaps.filter((s) => s.delta).length === 2,
    };
  }

  // 9) seq quieta: nada hasta los 30 s; ahí, un delta (vacío)
  {
    const f = fixture(); sembrar(f.srv);
    await f.poll();
    for (let i = 0; i < 28; i++) { await f.poll(); }
    const quietos = f.state.urls.length;
    for (let i = 0; i < 4; i++) { await f.poll(); }
    const d = f.state.snaps[1];
    out.seq_quieta = {
      pedidos_29s: quietos, pedidos_33s: f.state.urls.length,
      ok: quietos === 1 && f.state.urls.length === 2 && conSince(f.ultima()) && d.delta === true &&
          igual(d.quotes, {}) && f.estado() === "idle" && igual(f.snap(), f.srv.completo()),
    };
  }

  // 10) un pedido que falla no pierde la base
  {
    const f = fixture(); sembrar(f.srv);
    await f.poll();
    f.srv.put("GD30", "24hs", fila(61));
    f.state.fallar = 1;
    await f.poll();
    const eErr = f.estado(), uErr = f.ultima(), lastErr = f.snap().quotes.GD30["24hs"].last;
    f.srv.put("AL30", "24hs", fila(56));
    for (let i = 0; i < 4 && f.state.urls.length < 3; i++) { await f.poll(); }       // backoff de 1 s
    out.error_no_pierde_base = {
      urls: f.state.urls, estado_error: eErr,
      ok: eErr === "error" && lastErr === 60 && f.state.urls.length === 3 && f.ultima() === uErr &&
          f.snap().quotes.GD30["24hs"].last === 61 && f.snap().quotes.AL30["24hs"].last === 56 &&
          igual(f.snap(), f.srv.completo()),
    };
  }

  // 11) propiedad: tandas al azar → lo fusionado = el completo del server
  {
    const f = fixture(); sembrar(f.srv);
    let x = 20261210;
    const rnd = () => { x = (x * 1103515245 + 12345) % 2147483648; return x / 2147483648; };
    const codes = ["GD30", "AL30", "TX26", "S31M7"].concat(Array.from({ length: 20 }, (_v, i) => "ON" + i));
    await f.poll();
    let malas = 0, filas = 0;
    for (let r = 0; r < 80; r++) {
      const n = Math.floor(rnd() * 5);
      for (let i = 0; i < n; i++) {
        const row = { last: Math.round(rnd() * 9000) / 100 };
        if (rnd() < 0.6) { row.bid = row.last - 1; }
        if (rnd() < 0.5) { row.vwap = row.last; }
        f.srv.put(codes[Math.floor(rnd() * codes.length)], rnd() < 0.7 ? "24hs" : "CI", row);
        filas++;
      }
      if (rnd() < 0.2) { f.srv.putExtra("I.MERVAL", { last: Math.round(rnd() * 1e6) }); }
      if (rnd() < 0.2) { f.srv.sec("fx", { mep: 1300 + Math.round(rnd() * 200) }); }
      if (rnd() < 0.1) { f.srv.sec("health", { warn: "aviso " + r }); }
      else if (rnd() < 0.1 && f.srv.secs.health) { f.srv.dropSec("health"); }
      await f.poll(n === 0 ? 31000 : 1000);
      if (!igual(f.snap(), f.srv.completo())) { malas++; }
    }
    const deltas = f.state.snaps.filter((s) => s.delta).length;
    out.propiedad = { tandas: 80, filas, deltas, completos: f.state.snaps.length - deltas, distintas: malas,
                      ok: malas === 0 && deltas >= 70 && f.state.snaps.length - deltas <= 3 };
  }

  // 12) rescate one-shot con un delta en vuelo: el delta viejo se descarta
  {
    const f = fixture(); sembrar(f.srv);
    await f.poll();
    f.srv.put("GD30", "24hs", fila(61));
    const cola = []; f.state.colgar = cola;
    f.advance(1000); f.state.tick(); await flush();           // el delta queda en vuelo (base vieja)
    f.srv.put("GD30", "24hs", fila(62));
    const d1 = await f.sandbox.OMSFeed.oneshot();             // completo nuevo por el rescate
    await flush();
    const trasRescate = f.snap().quotes.GD30["24hs"].last, seqRescate = f.snap().seq;
    cola[0](); await flush();                                 // llega el delta viejo: su base ya no es la nuestra
    const trasDelta = f.snap().quotes.GD30["24hs"].last;
    f.srv.put("GD30", "24hs", fila(63));
    await f.poll();
    out.rescate_en_el_medio = {
      urls: f.state.urls,
      ok: !!d1 && trasRescate === 62 && trasDelta === 62 && f.snap().seq === f.srv.seq &&
          f.ultima().indexOf("?since=" + seqRescate + "&ts=") > 0 && f.snap().quotes.GD30["24hs"].last === 63 &&
          f.state.urls.filter((u) => !conSince(u)).length === 2,        // el primero y el rescate: ningún completo forzado
    };
  }

  // 13) server viejo: el snapshot no trae `ts` → nunca se manda `since`
  {
    const f = fixture(); sembrar(f.srv); f.srv.sinTs = true;
    await f.poll();
    for (let i = 0; i < 3; i++) { f.srv.put("GD30", "24hs", fila(61 + i)); await f.poll(); }
    out.server_viejo = { urls: f.state.urls,
                         ok: f.state.urls.length === 4 && !f.state.urls.some(conSince) && f.snap().quotes.GD30["24hs"].last === 63 };
  }

  // 14) lo que lee la hoja cruda / OMS.TABLA es el snapshot fusionado; token nuevo = completo
  {
    const f = fixture(); sembrar(f.srv);
    await f.poll();
    const seq0 = f.snap().seq;
    f.srv.put("TX26", "24hs", fila(1210));
    await f.poll();
    const tabla = f.sandbox.tablaGet(f.snap(), "quotes", "24hs");
    const tx = tabla.filter((r) => r[0] === "TX26")[0];
    f.sandbox.OMSFeed.setToken("OTRO"); await flush();
    out.cruda_y_token = {
      filas: tabla.length, tx26: tx && tx[2], ultima: f.ultima(),
      ok: f.snap().seq > seq0 && tabla.length === 1 + 3 && tx[2] === 1210 && f.ultima() === "/excel/v1/snapshot" &&
          f.state.urls.length === 3,
    };
  }

  // 15) fusión pura: claves raras no tocan el prototipo ni los campos del delta
  {
    const f = fixture();
    const base = { seq: 1, ts: 1.5, quotes: { GD30: { "24hs": { last: 1 } } }, extras: {}, fx: { mep: 1 } };
    const d = JSON.parse('{"seq":2,"ts":2.5,"delta":true,"base":1,"base_ts":1.5,' +
      '"quotes":{"__proto__":{"24hs":{"last":9}},"constructor":{"CI":{"last":3}},"GD30":{"__proto__":{"last":8},"CI":{"last":2}}},' +
      '"extras":{"__proto__":{"last":7}},"__proto__":{"x":1},"drop":["seq","quotes","noexiste"]}');
    const r = f.sandbox.snapFusionar(base, d);
    // el snapshot fusionado se arma adentro del VM: su prototipo es el Object.prototype de ESE contexto
    const protoVm = vm.runInContext("Object.getPrototypeOf({})", f.sandbox);
    const proto = (o) => Object.getPrototypeOf(o) === protoVm;
    out.fusion_pura = {
      ok: r !== base && base.seq === 1 && base.ts === 1.5 && igual(base.quotes, { GD30: { "24hs": { last: 1 } } }) &&   // `base` intacta
          r.seq === 2 && r.ts === 2.5 && ({})["24hs"] === undefined && ({}).last === undefined && ({}).x === undefined &&
          proto(r) && proto(r.quotes) && proto(r.quotes.GD30) && proto(r.extras) && r.x === undefined && r.quotes["24hs"] === undefined &&
          igual(r.quotes.GD30, { "24hs": { last: 1 }, CI: { last: 2 } }) && igual(r.quotes.constructor, { CI: { last: 3 } }) &&
          igual(r.fx, { mep: 1 }) && !("delta" in r) && !("drop" in r) && typeof r.quotes === "object",
    };
  }

  // 16) quien se quedó con un snapshot (la hoja cruda mientras escribe OMS_DATA
  //     compara `s.seq` DESPUÉS de escribir) lo sigue viendo entero: los
  //     deltas que llegan mientras tanto no lo tocan
  {
    const f = fixture(); sembrar(f.srv);
    const vistos = [];
    f.sandbox.OMSFeed.subscribe((s) => { if (s && (!vistos.length || vistos[vistos.length - 1].s !== s)) { vistos.push({ s: s, seq: s.seq, copia: JSON.stringify(s) }); } });
    await f.poll();
    for (let i = 0; i < 3; i++) { f.srv.put("GD30", "24hs", fila(61 + i)); f.srv.put("N" + i, "24hs", fila(5)); await f.poll(); }
    out.snapshot_anterior_intacto = {
      vistos: vistos.map((v) => v.seq),
      ok: vistos.length === 4 && vistos.every((v) => v.s.seq === v.seq && JSON.stringify(v.s) === v.copia) &&
          new Set(vistos.map((v) => v.seq)).size === 4 && vistos[3].s === f.snap() &&
          vistos[1].s.fx === vistos[0].s.fx && vistos[1].s.quotes.AL30 === vistos[0].s.quotes.AL30,   // lo que no cambió se comparte
    };
  }

  // 17) hoja cruda (taskpane.js real): escribe OMS_DATA desde el snapshot
  //     fusionado, y un delta que llega MIENTRAS Excel escribe no se pierde
  //     (el panel compara `s.seq` después de escribir: si la fusión tocara el
  //     snapshot que él tiene en la mano, daría la hoja por actualizada)
  {
    const f = fixture({ panel: true }); sembrar(f.srv);
    const clave = (rows, k) => (rows.filter((r) => r[0] === k)[0] || [])[1];
    await f.poll();                                           // completo
    f.panel.els.cruda.onclick();                              // «Activar»: arranca la 1ª escritura (queda pendiente)
    await flush();
    f.srv.put("GD30", "24hs", fila(61.5));
    f.srv.sec("fx", { mep: 1411, ccl: 1420, canje: 0.006 });
    await f.poll();                                           // llega el delta con Excel todavía escribiendo
    await f.soltar();                                         // termina la 1ª escritura (datos del completo)
    const n1 = f.panel.escrituras.length, gd1 = clave(f.panel.escrituras[0], "GD30|24hs");
    await f.poll();                                           // próximo aviso del feed: la hoja está atrasada → reescribe
    await f.soltar();
    const ult = f.panel.escrituras[f.panel.escrituras.length - 1];
    f.srv.put("NUEVA", "CI", fila(9));
    await f.poll(); await f.soltar();
    const fin = f.panel.escrituras[f.panel.escrituras.length - 1];
    out.hoja_cruda = {
      escrituras: f.panel.escrituras.length, gd30: [gd1, clave(ult, "GD30|24hs")], estado: f.panel.els["cruda-status"].textContent,
      ok: n1 === 1 && gd1 === 60 && clave(ult, "GD30|24hs") === 61.5 && clave(ult, "FX|MEP") === 1411 &&
          clave(ult, "AL30|24hs") === 55 && clave(ult, "MACRO|TAMAR") === 24.4 && clave(ult, "FUT|DLR/DIC26") === 1500 &&
          f.panel.escrituras.length === 3 && clave(fin, "NUEVA|CI") === 9 && fin.length === ult.length + 1 &&
          f.panel.els["cruda-status"].textContent.indexOf("seq " + f.srv.seq) > 0,
    };
  }

  // El `ts` de Python vuelve como texto de JS: tiene que dar el MISMO número.
  out.ts_texto = ["1765400000.1234567", "1765400000.0", "1765400000.9999998", "1765399999.5", "1765400000.000001"]
    .map((t) => String(JSON.parse(t)));
  out.ok = Object.keys(out).every((k) => typeof out[k] !== "object" || Array.isArray(out[k]) || out[k].ok);
  console.log(JSON.stringify(out, null, 1));
  process.exit(out.ok ? 0 : 1);
})().catch((e) => { console.error(e); process.exit(2); });
