"""Auditoría 09/12 — camino live del backend (feed, store, libro, filas).

Cada test es la regresión de un hallazgo reproducido en la revisión:

1. `PrimaryWS.login()` cerraba y reemplazaba el cliente REST ANTES de saber si
   el login andaba: un re-login que fallaba (corte corto de red) dejaba las
   órdenes sin sesión con el feed verde. Ahora el login corre sobre un cliente
   candidato; un rechazo del broker no se reintenta solo.
3. El libro esperaba un REST al broker (`instruments.detail`) en CADA render
   cuando ese REST fallaba: fallo con vencimiento, un pedido compartido y tope
   de espera.
4. (a) `ref_5d_version()` devolvía la key del último mapa armado: las filas
   pedidas antes de cargar la base quedaban sin 5D hasta el tick de cada bono.
   (b) Una fila cuyo cálculo falló quedaba memoizada hasta el tick de ESE bono.
5. Los rechazados vencidos (7 días) se perdían en la pasada de medianoche y no
   se volvían a pedir con el proceso arriba.
6. `restore()` reponía la `seq` por símbolo del proceso anterior y el delta de
   Mercado reenviaba esas filas en cada tick.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from backend.services import bond_universe, curves, marketdata_store, symbols as syms

_TZ = ZoneInfo("America/Argentina/Buenos_Aires")


# ── 1. login con cliente candidato ────────────────────────────────────────────
class _Broker:
    """Broker de mentira sobre MockTransport: login con cookie, REST que exige
    la cookie (sin sesión devuelve el HTML de login, como Spring), red que se
    puede cortar y credenciales que se pueden rechazar."""

    def __init__(self) -> None:
        self.red = True
        self.rechaza = False
        self.logins = 0
        self.clientes: list = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        if not self.red:
            raise httpx.ConnectError("red caída", request=req)
        if req.url.path.endswith("j_spring_security_check"):
            self.logins += 1
            if self.rechaza:
                return httpx.Response(302, headers={"location": "/login?error"})
            return httpx.Response(200, headers={"set-cookie": f"JSESSIONID=s{self.logins}; Path=/"}, text="ok")
        if req.url.path.endswith("/login"):
            return httpx.Response(200, text="<html>login</html>")
        if "JSESSIONID=" in (req.headers.get("cookie") or ""):
            return httpx.Response(200, json={"status": "OK", "accounts": [{"name": "123"}]})
        return httpx.Response(200, text="<html>login.html</html>")

    def instalar(self, monkeypatch) -> None:
        from backend.services import primary_ws as pw
        real = httpx.AsyncClient
        broker = self

        class Fake(real):
            def __init__(self, *a, **kw):
                kw["transport"] = httpx.MockTransport(broker.handler)
                super().__init__(*a, **kw)
                broker.clientes.append(self)

        monkeypatch.setattr(pw.httpx, "AsyncClient", Fake)


@pytest.mark.asyncio
async def test_relogin_fallido_no_deja_el_rest_sin_sesion(monkeypatch) -> None:
    from backend.services import primary_ws as pw

    b = _Broker()
    b.instalar(monkeypatch)
    monkeypatch.setattr(pw, "_CIERRE_HTTP_VIEJO_S", 0.01)
    c = pw.PrimaryWS("https://broker.example/")
    assert await c.login("user", "pass") and c.authenticated
    http1 = c._http
    assert dict(http1.cookies) == {"JSESSIONID": "s1"}
    assert (await c.get_json_checked("rest/accounts"))["status"] == "OK"

    # corte de red: el re-login falla → NADA cambia (antes: cliente nuevo sin cookies)
    b.red = False
    assert await c.login("user", "pass") is False
    assert c._http is http1 and not http1.is_closed and c.authenticated
    assert dict(c._cookies) == {"JSESSIONID": "s1"} and c._cookies is http1.cookies
    assert b.clientes[-1] is not http1 and b.clientes[-1].is_closed      # el candidato se cerró
    assert "login:" in c.stats()["last_error"] and not c.stats()["login_rechazado"]
    b.red = True                                                          # vuelve la red: el REST sigue con sesión
    assert (await c.get_json_checked("rest/accounts"))["status"] == "OK"
    assert (await c.get_json("rest/accounts")) is not None

    # re-login OK: se publica el cliente nuevo y el viejo se cierra tras la gracia
    assert await c.login("user", "pass")
    http2 = c._http
    assert http2 is not http1 and dict(c._cookies) == {"JSESSIONID": "s2"}   # el intento sin red no llegó al broker
    assert not http1.is_closed                       # lo que estuviera en vuelo sobre él termina
    for _ in range(100):
        if http1.is_closed:
            break
        await asyncio.sleep(0.01)
    assert http1.is_closed and not c._cierres_http
    assert (await c.get_json_checked("rest/accounts"))["status"] == "OK"
    await c.stop()


@pytest.mark.asyncio
async def test_login_rechazado_conserva_la_sesion_y_no_se_reintenta_solo(monkeypatch) -> None:
    from backend.services import primary_ws as pw

    b = _Broker()
    b.instalar(monkeypatch)
    monkeypatch.setattr(pw, "BACKOFF_INITIAL", 0.01)
    monkeypatch.setattr(pw, "BACKOFF_MAX", 0.02)
    # sin sesión previa: rechazado = sin sesión (como siempre)
    c0 = pw.PrimaryWS("https://broker.example/")
    b.rechaza = True
    assert await c0.login("user", "mala") is False
    assert not c0.authenticated and c0._http is None and c0.stats()["login_rechazado"]
    assert b.clientes[-1].is_closed

    # con sesión: el re-login rechazado conserva lo que había y queda a la vista
    b.rechaza = False
    c = pw.PrimaryWS("https://broker.example/")
    assert await c.login("user", "pass")
    http1, n0 = c._http, b.logins
    b.rechaza = True

    intentos = {"n": 0}

    async def cae_rapido() -> None:                       # el socket se cae enseguida, una y otra vez
        intentos["n"] += 1
        raise OSError("sesión inválida")

    monkeypatch.setattr(c, "_connect_and_read", cae_rapido)
    await c.start()
    for _ in range(200):
        if intentos["n"] >= 6:
            break
        await asyncio.sleep(0.01)
    assert intentos["n"] >= 6
    assert b.logins == n0 + 1, "un login rechazado no se repite en cada caída (bloqueo de la cuenta)"
    assert c._http is http1 and c.authenticated and dict(c._cookies) == {"JSESSIONID": "s2"}
    st = c.stats()
    assert st["login_rechazado"] and not st["connected"]
    # authenticated + sin socket = "feed caído" para el watchdog y /salud
    assert c.authenticated and not c.feed_alive
    # un login OK (el desk reconecta) limpia la marca
    b.rechaza = False
    assert await c.login("user", "pass")
    assert not c.stats()["login_rechazado"] and c._login_rechazado is False
    await c.stop()


# ── 5. rechazados vencidos ────────────────────────────────────────────────────
class _FakeWS:
    def __init__(self) -> None:
        self.sent: list = []

    async def send(self, payload) -> None:
        self.sent.append([p["symbol"] for p in json.loads(payload)["products"]])


@pytest.mark.asyncio
async def test_rechazados_vencidos_quedan_pendientes_hasta_la_ventana() -> None:
    from backend.services import primary_ws as pw

    c = pw.PrimaryWS("https://broker.example/")
    ws = _FakeWS()
    c._ws, c._connected = ws, True
    sym = "MERV - XMEV - NUEVA1 - 24hs"
    c._subscriptions = {sym, "MERV - XMEV - AL30 - 24hs"}
    hoy = date(2026, 12, 9)
    c._dia_diario = hoy
    c._rejected = {sym}
    c._rejected_fecha = {sym: (hoy - timedelta(days=pw.REJECTED_TTL_DAYS)).isoformat()}   # vence mañana

    def a(d: int, h: int, m: int = 1):
        return lambda: datetime(2026, 12, d, h, m, tzinfo=_TZ)

    assert await c.reprobar_pendientes(a(9, 23, 59)) == [] and c._rejected == {sym}
    # primera pasada del día siguiente = 00:00, FUERA de la ventana 7–18 h: vence
    # pero no se puede pedir todavía → queda pendiente (antes se perdía acá)
    assert await c.reprobar_pendientes(a(10, 0, 0)) == []
    assert c._rejected == set() and c._vencidos_pendiente == {sym} and ws.sent == []
    # sin conexión tampoco se pierde
    c._connected = False
    assert await c.reprobar_pendientes(a(10, 7)) == [] and c._vencidos_pendiente == {sym}
    c._connected = True
    assert await c.reprobar_pendientes(a(10, 7, 2)) == [sym]
    assert ws.sent == [[sym]] and c._vencidos_pendiente == set()
    assert await c.reprobar_pendientes(a(10, 10)) == [] and ws.sent == [[sym]]           # una sola vez


# ── 6. restore() y la seq por símbolo ─────────────────────────────────────────
def test_restore_no_repone_la_seq_del_proceso_anterior() -> None:
    st = marketdata_store.MarketDataStore()
    n = st.restore({"A": {"symbol": "A", "last": 10.0, "updated_at": 5.0, "seq": 800001},
                    "B": {"symbol": "B", "close": 9.0, "updated_at": 6.0, "seq": 800002}})
    assert n == 2 and st.seq() == 0
    assert st.get("A").seq == 0 and st.get("B").seq == 0
    assert st.get("A").updated_at == 5.0                      # la edad honesta se conserva
    s = st.update_from_md("A", {"LA": {"price": 11.0}})
    assert s.seq == 1 == st.seq() and st.get("B").seq == 0


def _seed_lecap(k: float = 1.0) -> list:
    bond_universe.ensure_loaded()
    codes = list(curves.build_curve_codes().get("lecap") or [])
    assert len(codes) >= 3
    store = marketdata_store.get_store()
    ts = str(int(datetime.now(_TZ).timestamp() * 1000))
    for i, c in enumerate(codes):
        px = (100.0 + i) * k
        store.update_from_md(syms.md_symbol(c, "24hs"), {
            "LA": {"price": px, "size": 1000, "date": ts}, "CL": {"price": px * 0.995},
            "BI": [{"price": px * 0.999, "size": 5000}], "OF": [{"price": px * 1.001, "size": 7000}],
            "EV": 2e7, "NV": 2e5})
    return codes


def _limpiar_memos_de_filas() -> None:
    from backend.routes import curves as rc
    for m in (rc._ROW_MEMO, rc._ROWS_CACHE, rc._ROWS_IDX, rc._CROW_MEMO, rc._MROW_MEMO):
        m.clear()


@pytest.mark.asyncio
async def test_http_delta_no_reenvia_las_filas_restauradas() -> None:
    from backend.main import app

    codes = _seed_lecap()
    store = marketdata_store.get_store()
    # el snapshot persistido del proceso anterior: seq enorme, datos "más nuevos"
    futuro = time.time() + 5.0
    persistido = {}
    for i, c in enumerate(codes):
        sym = syms.md_symbol(c, "24hs")
        persistido[sym] = {"symbol": sym, "last": 100.0 + i, "close": 99.0 + i, "bid": 99.5 + i,
                           "offer": 100.5 + i, "updated_at": futuro, "seq": 800001 + i}
    assert store.restore(persistido) == len(codes)
    assert all(store.get(s).seq == 0 for s in persistido)
    _limpiar_memos_de_filas()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        q = {"curve": "lecap", "plazo": "24hs", "only_quoting": "false"}
        t = await ac.get("/mercado/table", params=q)
        assert t.status_code == 200
        seq = int(re.search(r'data-seq="(\d+)"', t.text).group(1))
        order = re.search(r'data-order="([0-9a-f]+)"', t.text).group(1)
        assert len(re.findall(r'<tr data-code="', t.text)) >= len(codes)
        # tickea UN bono: el delta trae sólo esa fila (antes, todas las restauradas en cada tick)
        store.update_from_md(syms.md_symbol(codes[0], "24hs"), {"LA": {"price": 101.25, "size": 5}})
        r = await ac.get("/mercado/rows", params={**q, "since": seq, "order": order})
        assert r.status_code == 200 and "x-full" not in r.headers
        assert r.headers["x-rows"] == "1" and re.findall(r'<tr data-code="([^"]+)"', r.text) == [codes[0]]
    _limpiar_memos_de_filas()


# ── 3. instruments.detail: fallo con vencimiento, pedido compartido y tope ────
class _ClienteRest:
    base_url = "https://broker-inst.invalid/"
    authenticated = True

    def __init__(self, respuesta=None, demora: float = 0.0) -> None:
        self.respuesta, self.demora, self.n = respuesta, demora, 0

    async def get_json(self, path, params=None):
        self.n += 1
        if self.demora:
            await asyncio.sleep(self.demora)
        return self.respuesta


def _reset_instruments() -> None:
    from backend.services import instruments
    with instruments._lock:
        instruments._cache.clear()
        instruments._fallos.clear()
    instruments._vuelo.clear()
    instruments._cache_ctx = None


@pytest.mark.asyncio
async def test_instruments_detail_fallo_no_se_reintenta_en_cada_render(monkeypatch) -> None:
    from backend.services import instruments, primary_ws

    _reset_instruments()
    sym = "MERV - XMEV - ZZFALLO - 24hs"
    roto = _ClienteRest(respuesta=None)                       # transporte / sesión: get_json da None
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: roto)
    for _ in range(10):
        assert await instruments.detail(sym) is None
    assert roto.n == 1, "un fallo del REST no se reintenta en cada render del libro"
    assert sym not in instruments._cache and sym in instruments._fallos     # no es un negativo permanente
    # vencido el lapso se vuelve a probar; y cuando anda, queda en el cache
    instruments._fallos[sym] = time.monotonic() - 1.0
    roto.respuesta = {"instrument": {"minTradeVol": 1, "tickSize": 0.01}}
    assert (await instruments.detail(sym))["lamina"] == 1.0 and roto.n == 2
    assert (await instruments.detail(sym))["tick"] == 0.01 and roto.n == 2
    assert sym not in instruments._fallos
    # el broker RESPONDIÓ sin `instrument` → negativo permanente de la sesión (como siempre)
    roto.respuesta = {"status": "ERROR"}
    otro = "MERV - XMEV - ZZNOROFX - 24hs"
    assert await instruments.detail(otro) is None and await instruments.detail(otro) is None
    assert roto.n == 3 and otro in instruments._cache
    # un hot-swap de broker (sube la versión de contexto) olvida fallos y cache
    roto.respuesta = None
    assert await instruments.detail("MERV - XMEV - ZZF2 - 24hs") is None
    monkeypatch.setattr(primary_ws, "_context_version", primary_ws.context_version() + 1)
    n = roto.n
    assert await instruments.detail("MERV - XMEV - ZZF2 - 24hs") is None and roto.n == n + 1
    # sin sesión no se pregunta (ni queda un fallo que demore el primer render tras el login)
    sin = _ClienteRest(respuesta=None)
    sin.authenticated = False
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: sin)
    assert await instruments.detail(sym) is None and sin.n == 0 and sym not in instruments._fallos
    _reset_instruments()


@pytest.mark.asyncio
async def test_instruments_detail_no_espera_un_rest_lento_y_comparte_el_pedido(monkeypatch) -> None:
    from backend.services import instruments, primary_ws

    _reset_instruments()
    sym = "MERV - XMEV - ZZLENTO - 24hs"
    lento = _ClienteRest(respuesta={"instrument": {"minTradeVol": 100, "tickSize": 0.5}}, demora=0.25)
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: lento)
    t0 = time.perf_counter()
    r = await asyncio.gather(*[instruments.detail(sym, espera=0.03) for _ in range(8)])
    dt = time.perf_counter() - t0
    assert r == [None] * 8 and dt < 0.2, dt                 # el render no espera al broker
    assert lento.n == 1                                     # 8 renders simultáneos = UN pedido
    assert await instruments.detail(sym, espera=0.0) is None and lento.n == 1   # sigue en vuelo: no se duplica
    await asyncio.sleep(0.3)                                # el pedido terminó de fondo y llenó el cache
    assert (await instruments.detail(sym, espera=0.0)) == {
        "lamina": 100.0, "tick": 0.5, "low_limit": None, "high_limit": None, "currency": None}
    assert lento.n == 1 and not instruments._vuelo
    # espera=None: hasta que termine (para quien necesite el dato sí o sí)
    otro = "MERV - XMEV - ZZLENTO2 - 24hs"
    assert (await instruments.detail(otro, espera=None))["lamina"] == 100.0 and lento.n == 2
    _reset_instruments()


@pytest.mark.asyncio
async def test_http_libro_con_el_rest_del_broker_roto(monkeypatch) -> None:
    """10 renders del libro con el REST devolviendo el HTML de login (sesión
    perdida) y tardando 300 ms: antes 10 GET al broker y 300 ms por render."""
    from backend.main import app
    from backend.services import primary_ws

    codes = _seed_lecap()
    _reset_instruments()
    hits = {"n": 0}

    async def handler(req: httpx.Request) -> httpx.Response:
        hits["n"] += 1
        await asyncio.sleep(0.3)
        return httpx.Response(200, text="<html>login.html</html>")

    c = primary_ws.get_ws_client()
    roto = httpx.AsyncClient(base_url="https://broker.example/", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(c, "_http", roto)
    monkeypatch.setattr(c, "_cookies", httpx.Cookies({"JSESSIONID": "x"}))
    monkeypatch.setattr(instruments_mod(), "_ESPERA_S", 0.05)
    store = marketdata_store.get_store()
    tiempos = []
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
            for k in range(10):
                store.update_from_md(syms.md_symbol(codes[0], "24hs"),
                                     {"LA": {"price": 100.0 + k / 100, "size": 5}})          # un tick por render
                t0 = time.perf_counter()
                r = await ac.get(f"/mercado/book/{codes[0]}?plazo=24hs")
                tiempos.append(time.perf_counter() - t0)
                assert r.status_code == 200 and codes[0] in r.text
            await asyncio.sleep(0.35)                        # el pedido de fondo termina (y falla)
            store.update_from_md(syms.md_symbol(codes[0], "24hs"), {"LA": {"price": 99.0, "size": 5}})
            r = await ac.get(f"/mercado/book/{codes[0]}?plazo=24hs")
            assert r.status_code == 200
    finally:
        await roto.aclose()
        _reset_instruments()
    assert hits["n"] == 1, hits
    tiempos.sort()
    assert tiempos[-2] < 0.25, tiempos                       # ningún render esperó los 300 ms del broker


def instruments_mod():
    from backend.services import instruments
    return instruments


# ── 4a. versión del 5D ────────────────────────────────────────────────────────
def _base_5d(codes) -> dict:
    from backend.locale_ar import hoy_ba
    from backend.services import historico_byma as hb
    hoy = hoy_ba()
    fechas = [(hoy - timedelta(days=d)).isoformat() for d in range(25, 0, -1)]
    return {"loaded": True, "error": None, "ver": next(hb._load_ver),
            "by_code": {c: {"dates": fechas, "vals": {"Last Price": [95.0] * len(fechas)}, "base": c}
                        for c in codes}}


@pytest.mark.asyncio
async def test_5d_aparece_cuando_carga_la_base_sin_esperar_un_tick(monkeypatch) -> None:
    from backend.routes import curves as rc
    from backend.services import historico_byma as hb

    codes = _seed_lecap()
    _limpiar_memos_de_filas()
    # arranque: la base todavía no está en memoria
    monkeypatch.setattr(hb, "_cache", {"loaded": False, "by_code": {}, "error": None})
    monkeypatch.setattr(hb, "_ref5d_cache", None)
    assert hb.ref_5d_version() is None
    args = ("lecap", "24hs", False, "native", "byma", "", 0)
    seq1, rows1, _m, oh1 = await rc._rows_en_seq(*args)
    assert len(rows1) >= len(codes) and all(r.get("ret_5d") is None for r in rows1)
    # el warmup termina de cargarla; NO llega ningún tick
    monkeypatch.setattr(hb, "_cache", _base_5d(codes))
    v = hb.ref_5d_version()
    assert v is not None and v[2] == 5, "la versión es la ACTUAL aunque nadie haya armado el mapa"
    seq2, rows2, _m, oh2 = await rc._rows_en_seq(*args)
    assert seq2 == seq1, "sin ticks en el medio"
    assert all(r.get("ret_5d") is not None for r in rows2 if r["code"] in codes)
    assert oh2 != oh1, "el delta de Mercado recibe X-Full (las filas cambiaron sin tick)"
    # la versión coincide con la key del mapa armado y pedirla no lo re-arma
    assert hb._ref5d_cache[0] == hb.ref_5d_version()
    mapa = hb._ref5d_cache[1]
    seq3, rows3, _m, oh3 = await rc._rows_en_seq(*args)
    assert hb._ref5d_cache[1] is mapa and oh3 == oh2 and rows3 is rows2
    _limpiar_memos_de_filas()


def test_ref_5d_version_es_barata_y_sigue_al_dia(monkeypatch) -> None:
    from backend.services import historico_byma as hb

    monkeypatch.setattr(hb, "_cache", _base_5d(["ZZ1"]))
    monkeypatch.setattr(hb, "_ref5d_cache", None)
    v1 = hb.ref_5d_version()
    t0 = time.perf_counter()
    for _ in range(2000):
        hb.ref_5d_version()
    por_llamada = (time.perf_counter() - t0) / 2000
    assert por_llamada < 100e-6, por_llamada                 # µs: se pide en cada request
    assert hb._ref5d_cache is None                           # no arma el mapa
    # cambia el día (BA) → cambia el ancla → cambia la versión, sin que nadie llame a ref_5d()
    from backend.services.historico_writer import _es_habil
    d = date(2026, 12, 9)
    while not _es_habil(d):
        d -= timedelta(days=1)
    otro = d - timedelta(days=1)
    while not _es_habil(otro):
        otro -= timedelta(days=1)
    monkeypatch.setattr("backend.locale_ar.hoy_ba", lambda: d)
    va = hb.ref_5d_version()
    monkeypatch.setattr("backend.locale_ar.hoy_ba", lambda: otro)
    vb = hb.ref_5d_version()
    assert va[1] == d.isoformat() and vb[1] == otro.isoformat() and va != vb and v1[0] == va[0]
    # sábado → ancla = el hábil anterior
    sab = date(2026, 12, 12)
    monkeypatch.setattr("backend.locale_ar.hoy_ba", lambda: sab)
    assert hb.ref_5d_version()[1] < sab.isoformat()


# ── 4b. fila sin métricas ─────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_fila_sin_metricas_se_rearma_sin_esperar_el_tick_del_bono(monkeypatch) -> None:
    from backend.main import app
    from backend.routes import curves as rc
    from backend.services import pricing

    codes = _seed_lecap()
    victima, otro = codes[0], codes[1]
    store = marketdata_store.get_store()
    # precio propio de este test: la métrica no está en ningún cache
    px = 87.0 + (time.time() % 1000) / 1000.0
    store.update_from_md(syms.md_symbol(victima, "24hs"), {"LA": {"price": px, "size": 10}, "CL": {"price": px}})
    _limpiar_memos_de_filas()
    real = pricing.compute_metrics
    estado = {"roto": True, "n": 0}

    def compute(*a, **kw):
        if kw.get("code") == victima:
            estado["n"] += 1
            if estado["roto"]:
                raise KeyError("fallo transitorio (índices a mitad de un refresh)")
        return real(*a, **kw)

    monkeypatch.setattr(pricing, "compute_metrics", compute)

    async def filas():
        rows, _meta = await rc._rows_for("lecap", "24hs", False, "native", book=False)
        return {r["code"]: r for r in rows}

    f1 = await filas()
    assert f1[victima]["tirea"] is None and f1[victima]["px_calc"] is not None
    assert f1[otro]["tirea"] is not None and len(f1[otro]["_rk"]) == 2
    assert f1[victima]["_rk"][-1][0] == "sin_metricas"
    html1 = rc._curve_rows_html(app.state.templates, [f1[victima]], "24hs")[0]

    estado["roto"] = False                                   # el fallo pasó…
    pricing._curve_metrics_err_cache.clear()                 # …y venció el cache de errores (120 s)
    n = estado["n"]
    store.update_from_md(syms.md_symbol(otro, "24hs"), {"LA": {"price": 101.5, "size": 1}})   # tick AJENO
    f2 = await filas()
    # dentro del lapso la fila sigue memoizada: no se recalcula por tick
    assert f2[victima]["tirea"] is None and f2[victima]["_rk"] == f1[victima]["_rk"] and estado["n"] == n

    # vence el lapso de la fila sin métricas (sin tick del bono) → se re-arma
    for k, ent in list(rc._ROW_MEMO.items()):
        if k[0] == victima:
            assert ent[3] is not None and ent[3] > time.monotonic() + 60
            rc._ROW_MEMO[k] = ent[:3] + (time.monotonic() - 1.0,)
    f3 = await filas()
    assert f3[victima]["tirea"] is not None and estado["n"] > n
    assert len(f3[victima]["_rk"]) == 2 and f3[victima]["_rk"] != f1[victima]["_rk"]
    html3 = rc._curve_rows_html(app.state.templates, [f3[victima]], "24hs")[0]
    assert html3 != html1 and "%" in re.sub(r"<[^>]+>", " ", html3)     # el HTML memoizado no quedó pegado
    # una fila sana no lleva vencimiento
    assert all(ent[3] is None for k, ent in rc._ROW_MEMO.items() if k[0] == otro)
    _limpiar_memos_de_filas()


def test_fila_sin_metricas_solo_marca_un_calculo_que_fallo() -> None:
    from backend.routes import curves as rc

    assert not rc._fila_sin_metricas(None)
    assert not rc._fila_sin_metricas({"px_calc": None, "tirea": None})              # sin precio: nada que valuar
    assert rc._fila_sin_metricas({"px_calc": 100.0, "tirea": None})
    assert not rc._fila_sin_metricas({"px_calc": 100.0, "tirea": 0.3})
    libro = {"px_calc": 100.0, "tirea": 0.3, "bid": 99.0, "tirea_bid": None, "offer": None, "tirea_offer": None}
    assert rc._fila_sin_metricas(libro)                                             # la punta no se pudo valuar
    libro["tirea_bid"] = 0.31
    assert not rc._fila_sin_metricas(libro)
