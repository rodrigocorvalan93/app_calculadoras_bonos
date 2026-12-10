"""Revisión 09/12 · órdenes, sesión y archivo de usuarios.

O1 · un fallo al escribir el registro DESPUÉS de que el broker aceptó no
     esconde la orden ni corta una multiorden; el registro previo sí frena
O2 · `live_enviando` sin desenlace aparece en el blotter (SIN CONFIRMAR)
O3 · el envío termina aunque el request se cancele
O4 · reconciliación: reloj de la PC adelantado y cambio de broker no dan "NO ENTRÓ"
O5 · la pata dólar de una ON que sólo tiene la ficha "…O" cotiza en dólares
     (tope y ticket), y un ticker sin ficha toma la moneda que informa el broker
S1 · el muro de login decide con la ruta del router, no con `request.url`
S2 · el link de reset no se arma con un Host ajeno
S3 · el archivo de usuarios compartido: se relee cuando otra instancia lo cambia
     y nunca se pisa con una copia vieja
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient

from backend.config import settings
from backend.services import auth, oms

BA = ZoneInfo("America/Argentina/Buenos_Aires")
SU, SU_PWD = "su_test", "clave-de-test-2026!"
SYM = "MERV - XMEV - AL30 - 24hs"


@pytest.fixture()
def auth_on(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "app_users_path", str(tmp_path / "store.json"))
    auth.refresh()
    auth.ensure_bootstrapped()
    yield
    auth.refresh()


@pytest.fixture()
def oms_tmp(tmp_path, monkeypatch):
    from backend.services import instruments

    async def _resolve(code, symbol):
        return {"checked": False, "exists": True, "candidates": []}

    monkeypatch.setattr(oms, "_AUDIT_PATH", tmp_path / "audit.jsonl")
    monkeypatch.setattr(oms, "_tail_cache", None)
    monkeypatch.setattr(oms, "_accounts_cache", None)
    monkeypatch.setattr(oms, "_RECONCILE_DELAYS", (0.01, 0.02))
    monkeypatch.setattr(oms, "_FOLLOWUP_DELAYS", (0.01,))
    monkeypatch.setattr(oms, "_FLUSH_DELAYS", (0.02, 0.02))
    monkeypatch.setattr(instruments, "resolve", _resolve)
    oms._audit_pend.clear()
    oms._OWN.clear()
    oms._kill["on"] = False
    yield
    oms._kill["on"] = False
    oms._live_override["v"] = None
    oms._audit_pend.clear()
    oms._OWN.clear()


class _WS:
    """Broker falso: acepta toda orden y responde las listas que se le carguen."""
    authenticated = True
    base_url = "http://broker.test"

    def __init__(self, ordenes=None):
        self.enviadas = []
        self.ordenes = ordenes or []
        self.puerta = None            # asyncio.Event: el envío espera hasta que se abra

    async def get_json_checked(self, path, params=None):
        if path == "rest/order/newSingleOrder":
            if self.puerta is not None:
                await self.puerta.wait()
            self.enviadas.append(dict(params))
            return {"status": "OK", "order": {"clientId": f"B{len(self.enviadas)}", "proprietary": "api"}}
        return {"status": "OK", "orders": list(self.ordenes)}

    async def get_json(self, path, params=None):
        return {"status": "OK", "order": {"status": "NEW", "orderQty": 100, "cumQty": 0}}


def _payload(**kw):
    p = {"code": "AL30", "symbol": SYM, "side": "buy", "qty": 100.0, "price": 941.0,
         "account": "C1", "ordtype": "limit"}
    p.update(kw)
    return p


def _hora_primary(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, BA).strftime("%Y%m%d-%H:%M:%S.%f")[:-3] + "-0300"


async def _esperar_followups():
    for _ in range(5):
        vivos = list(oms._followups)
        if not vivos:
            return
        await asyncio.gather(*vivos, return_exceptions=True)


def _eventos():
    try:
        return [json.loads(ln) for ln in open(oms._AUDIT_PATH, encoding="utf-8")]
    except FileNotFoundError:
        return []


def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


# ── O1 · el registro que falla después de enviar ─────────────────────────────
async def test_o1_audit_que_falla_tras_el_ok_no_esconde_la_orden_ni_corta_la_tanda(oms_tmp, monkeypatch):
    """Antes: PermissionError en `live_respuesta` (el archivo vive en OneDrive)
    → 500 con la primera orden YA en el broker, sin fila en el blotter, sin
    seguimiento, y las otras dos de la multiorden sin mandar."""
    from backend.services import primary_ws
    ws = _WS()
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: ws)
    real = oms.audit
    roto = {"on": True}

    def flaky(event, data):
        if roto["on"] and event in ("live_respuesta", "live_estado"):
            raise PermissionError(13, "archivo en uso", str(oms._AUDIT_PATH))
        return real(event, data)

    monkeypatch.setattr(oms, "audit", flaky)
    oms._live_override["v"] = True
    batch = [_payload(account=f"C{i}", qty=100.0 * (i + 1)) for i in range(3)]
    results = [await oms.place(p) for p in batch]          # lo que hace /ordenes/multi/confirmar

    assert [r["status"] for r in results] == ["OK", "OK", "OK"]
    assert all("registro local" in (r.get("motivo") or "") for r in results)
    assert [p["account"] for p in ws.enviadas] == ["C0", "C1", "C2"]
    assert len(oms._OWN) == 3                              # el libro las resalta
    filas = oms.blotter(20)                                # el blotter las muestra desde la memoria
    assert {f["account"] for f in filas if f["status"] in ("ENVIADA", "EN MERCADO")} == {"C0", "C1", "C2"}
    assert not any(f["status"] == "SIN CONFIRMAR" for f in filas)
    # En disco: los tres registros previos; cada desenlace que no se pudo
    # escribir entra con el próximo audit que anda (el `live_enviando` de la
    # orden siguiente) y el último sigue en memoria.
    en_disco = [e["event"] for e in _eventos()]
    assert en_disco.count("live_enviando") == 3 and en_disco.count("live_respuesta") == 2
    assert [r["event"] for r in oms._audit_pend if r["event"] == "live_respuesta"] == ["live_respuesta"]

    roto["on"] = False                                     # el archivo vuelve a andar
    await _esperar_followups()                             # reintento de fondo
    assert oms._audit_pend == []
    evs = _eventos()
    assert sum(e["event"] == "live_respuesta" for e in evs) == 3
    assert all(e.get("audit_pendiente") for e in evs if e["event"] == "live_respuesta")


async def test_o1_los_pendientes_se_escriben_con_el_proximo_audit(oms_tmp, monkeypatch):
    real = oms.audit
    roto = {"on": True}
    monkeypatch.setattr(oms, "_FLUSH_DELAYS", ())          # sin reintento de fondo: sólo el próximo audit
    monkeypatch.setattr(oms, "audit", lambda e, d: (_ for _ in ()).throw(OSError("disco")) if roto["on"] else real(e, d))
    assert await oms.audit_post("live_respuesta", {"client_order_id": "calc-1", "code": "AL30"}) is False
    assert [a["event"] for a in oms.audit_tail(5)] == ["live_respuesta"]
    roto["on"] = False
    assert await oms.audit_post("live_estado", {"client_order_id": "calc-1", "estado": "NEW"}) is True
    assert [e["event"] for e in _eventos()] == ["live_respuesta", "live_estado"]     # en orden
    assert oms._audit_pend == []
    await _esperar_followups()


async def test_o1_sin_registro_previo_la_orden_no_sale(oms_tmp, monkeypatch):
    from backend.services import primary_ws
    ws = _WS()
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: ws)
    real = oms.audit

    def flaky(event, data):
        if event == "live_enviando":
            raise OSError(28, "No space left on device")
        return real(event, data)

    monkeypatch.setattr(oms, "audit", flaky)
    oms._live_override["v"] = True
    res = await oms.place(_payload())
    assert res["status"] == "ERROR" and "no se envió" in res["motivo"]
    assert ws.enviadas == []
    await _esperar_followups()


async def test_o1_error_inesperado_despues_de_enviar_es_desconocida(oms_tmp, monkeypatch):
    from backend.services import primary_ws
    ws = _WS()
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: ws)
    monkeypatch.setattr(oms, "recordar_propia", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug")))
    oms._live_override["v"] = True
    res = await oms.place(_payload())
    assert res["status"] == "DESCONOCIDA" and "PUDO" in res["motivo"]
    assert len(ws.enviadas) == 1
    await _esperar_followups()
    assert any(e["event"] == "live_desconocida" for e in _eventos())


# ── O2 · live_enviando sin desenlace ─────────────────────────────────────────
def test_o2_envio_sin_desenlace_aparece_en_el_blotter(oms_tmp):
    ahora = datetime.now(BA).replace(tzinfo=None)

    def linea(ev, cid, hace_s, **kw):
        return json.dumps({"ts": (ahora - timedelta(seconds=hace_s)).isoformat(timespec="seconds"),
                           "event": ev, "live": True, "client_order_id": cid, "code": "AL30",
                           "side": "buy", "qty": 100, "price": 941.0, "account": "C1", **kw}) + "\n"

    with open(oms._AUDIT_PATH, "w", encoding="utf-8") as f:
        f.write(linea("live_enviando", "calc-viejo", 600))               # la app se cerró en el medio
        f.write(linea("live_enviando", "calc-ok", 300))
        f.write(linea("live_respuesta", "calc-ok", 299))
        f.write(linea("live_enviando", "calc-inst", 200))
        f.write(linea("live_instrumento_inexistente", "calc-inst", 199))  # tuvo desenlace (no va al blotter)
        f.write(linea("live_enviando", "calc-vuelo", 3))                  # en vuelo ahora mismo
    filas = {f["cid"]: f for f in oms.blotter(20)}
    assert filas["calc-viejo"]["status"] == "SIN CONFIRMAR" and "PUDO" in filas["calc-viejo"]["motivo"]
    assert filas["calc-ok"]["status"] == "ENVIADA"
    assert "calc-inst" not in filas
    assert filas["calc-vuelo"]["status"] == "ENVIANDO"
    assert [f["cid"] for f in oms.blotter(20)].count("calc-ok") == 1


async def test_o2_el_blotter_pinta_sin_confirmar_en_ambar(oms_tmp):
    ahora = datetime.now(BA).replace(tzinfo=None) - timedelta(minutes=5)
    with open(oms._AUDIT_PATH, "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": ahora.isoformat(timespec="seconds"), "event": "live_enviando", "live": True,
                            "client_order_id": "calc-x", "code": "AL30", "side": "buy", "qty": 100,
                            "price": 941.0, "account": "C1"}) + "\n")
    async with _client() as ac:
        r = await ac.get("/ordenes/blotter")
    assert r.status_code == 200 and "SIN CONFIRMAR" in r.text and "#d29922" in r.text


# ── O3 · el request se cancela con el pedido en vuelo ────────────────────────
async def test_o3_el_envio_termina_aunque_se_cancele_el_request(oms_tmp, monkeypatch):
    from backend.services import primary_ws
    ws = _WS()
    ws.puerta = asyncio.Event()
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: ws)
    oms._live_override["v"] = True
    pedido = asyncio.ensure_future(oms.place(_payload()))
    for _ in range(200):                                   # hasta que el pedido esté en el broker
        await asyncio.sleep(0.005)
        if any(e["event"] == "live_enviando" for e in _eventos()):
            break
    pedido.cancel()                                        # el navegador cortó
    with pytest.raises(asyncio.CancelledError):
        await pedido
    ws.puerta.set()                                        # el broker contesta
    await _esperar_followups()
    assert len(ws.enviadas) == 1
    evs = [e["event"] for e in _eventos()]
    assert "live_respuesta" in evs                         # antes: sólo live_enviando
    assert oms.blotter(5)[0]["status"] in ("ENVIADA", "EN MERCADO")


# ── O4 · reconciliación ──────────────────────────────────────────────────────
async def test_o4_reloj_adelantado_no_da_no_entro(oms_tmp, monkeypatch):
    """PC 8 s adelantada: la orden de ESTE intento tiene alta "anterior" al
    envío. Antes: lista completa respondida + "claramente anterior" → NO ENTRÓ
    con la orden en el mercado."""
    from backend.services import primary_ws
    t0 = time.time()
    rec = {**_payload(), "client_order_id": "calc-x", "enviada_ts": t0,
           "enviada_ctx": primary_ws.context_version()}
    nuestra = {"clientId": "777", "instrumentId": {"symbol": SYM}, "side": "BUY", "orderQty": 100,
               "price": 941.0, "status": "NEW", "transactTime": _hora_primary(t0 - 8.0)}
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: _WS([nuestra]))
    await oms._reconciliar_desconocida(rec)
    ult = _eventos()[-1]
    assert ult["event"] == "live_desconocida_posible" and ult["broker_order_id"] == "777"
    assert oms.blotter(3)[0]["status"] == "DESCONOCIDA"


async def test_o4_orden_igual_de_otro_intento_de_la_app_no_bloquea_el_no_entro(oms_tmp, monkeypatch):
    """Dos tramos iguales el mismo día: el primero quedó registrado con su id
    del broker; al reconciliar el segundo, esa orden no es candidata."""
    from backend.services import primary_ws
    t0 = time.time()
    oms.audit("live_respuesta", {**_payload(), "client_order_id": "calc-tramo1",
                                 "broker": {"status": "OK", "order": {"clientId": "501"}}})
    rec = {**_payload(), "client_order_id": "calc-tramo2", "enviada_ts": t0,
           "enviada_ctx": primary_ws.context_version()}
    tramo1 = {"clientId": "501", "instrumentId": {"symbol": SYM}, "side": "BUY", "orderQty": 100,
              "price": 941.0, "status": "FILLED", "transactTime": _hora_primary(t0 - 60.0)}
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: _WS([tramo1]))
    await oms._reconciliar_desconocida(rec)
    assert _eventos()[-1]["event"] == "live_desconocida_sin_rastro"


async def test_o4_cambio_de_broker_no_es_evidencia(oms_tmp, monkeypatch):
    from backend.services import primary_ws
    rec = {**_payload(), "client_order_id": "calc-y", "enviada_ts": time.time(),
           "enviada_ctx": primary_ws.context_version()}
    monkeypatch.setattr(primary_ws, "_context_version", primary_ws.context_version() + 1)   # reconectaron a otro broker
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: _WS([]))                # que no la tiene, claro
    await oms._reconciliar_desconocida(rec)
    ult = _eventos()[-1]
    assert ult["event"] == "live_desconocida_no_verificable" and "cambió" in ult["texto"]
    assert oms.blotter(3)[0]["status"] == "DESCONOCIDA"


async def test_o4_place_guarda_el_contexto_del_envio(oms_tmp, monkeypatch):
    from backend.services import primary_ws
    ws = _WS()
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: ws)
    oms._live_override["v"] = True
    res = await oms.place(_payload())
    await _esperar_followups()
    assert res["status"] == "OK" and res["enviada_ctx"] == primary_ws.context_version()


# ── O5 · moneda de la orden ──────────────────────────────────────────────────
def test_o5_pata_dolar_de_una_on_con_ficha_solo_en_la_o():
    from backend.services import bond_universe, patas, pricing
    bond_universe.ensure_loaded()
    objs = bond_universe._objs
    casos = [c for c in sorted(objs)
             if c.endswith("O") and (pricing.bond_meta(c) or {}).get("moneda") in ("USD", "USB")
             and objs.get(c[:-1] + "D") is None and objs.get(c[:-1] + "C") is None]
    assert casos, "el universo ya no tiene ONs con ficha sólo en la O: revisar el test"
    for con_o in casos:
        base = con_o[:-1]
        for suf, mon in (("D", "USB"), ("C", "USD")):
            lg = patas.leg_de(base + suf)
            assert lg is not None and lg.basis == mon and lg.calc == con_o and not lg.propia, (base + suf, lg)
            assert patas.moneda_ticker(base + suf) == mon
        assert patas.moneda_ticker(con_o) == "ARS"          # la especie en pesos no cambia
        # y el libro pide el símbolo de la pata (raíz + D), no "…OD"
        from backend.routes import curves
        from backend.services import marketdata_store
        st = marketdata_store.get_store()
        assert curves._leg_symbol(con_o, "24hs", "USB", st)[0] == f"MERV - XMEV - {base}D - 24hs"
        assert curves._leg_symbol(con_o, "24hs", "USD", st)[0] == f"MERV - XMEV - {base}C - 24hs"
    # los que ya resolvían siguen igual, y lo desconocido sigue sin adivinarse por el sufijo
    assert patas.moneda_ticker("GD30D") == "USB" and patas.moneda_ticker("AL30C") == "USD"
    assert patas.moneda_ticker("AL30") == "ARS" and patas.leg_de("YPFD") is None
    from backend.routes import curves
    from backend.services import marketdata_store
    st = marketdata_store.get_store()
    assert curves._leg_symbol("GD30C", "24hs", "USB", st)[0] == "MERV - XMEV - GD30D - 24hs"      # lo de siempre
    assert curves._leg_symbol("CO32DC", "24hs", "USB", st)[0] == "MERV - XMEV - CO32DD - 24hs"


async def test_o5_ticket_de_la_pata_dolar_va_contra_el_tope_en_dolares(oms_tmp, monkeypatch):
    from backend.services import bond_universe, patas, pricing
    bond_universe.ensure_loaded()
    objs = bond_universe._objs
    con_o = next(c for c in sorted(objs)
                 if c.endswith("O") and (pricing.bond_meta(c) or {}).get("moneda") in ("USD", "USB")
                 and objs.get(c[:-1] + "D") is None and objs.get(c[:-1] + "C") is None)
    code = con_o[:-1] + "D"
    assert patas.moneda_ticker(code) == "USB"
    monkeypatch.setattr(settings, "oms_max_notional", 5_000_000_000.0)
    monkeypatch.setattr(settings, "oms_max_notional_usd", 5_000_000.0)
    oms._live_override["v"] = False
    async with _client() as ac:
        r = await ac.post("/ordenes/ticket", data={"code": code, "side": "buy", "ordtype": "limit",
                                                   "qty": "50.000.000", "price": "102,50", "account": "54437",
                                                   "plazo": "24hs", "confirm_no_ref": "1"})
    assert r.status_code == 200
    assert "USD" in r.text and "supera" in r.text           # antes: pasaba como 51 M de PESOS


async def test_o5_ticker_sin_ficha_toma_la_moneda_del_broker(monkeypatch):
    from backend.routes import ordenes as R
    from backend.services import instruments

    resp = {"v": {"currency": "USD"}}

    async def _detail(symbol):
        if isinstance(resp["v"], Exception):
            raise resp["v"]
        return resp["v"]

    monkeypatch.setattr(instruments, "detail", _detail)
    assert await R._moneda_orden("AAPLD", "24hs") == "USB"          # CEDEAR en dólar MEP
    assert await R._moneda_orden("AAPLC", "24hs") == "USD"
    resp["v"] = {"currency": "EXT"}
    assert await R._moneda_orden("ZZZ9X", "24hs") == "USD"
    resp["v"] = {"currency": "ARS"}
    assert await R._moneda_orden("YPFD", "24hs") == "ARS"           # acción en pesos que termina en D
    resp["v"] = None                                                # sin sesión / paper
    assert await R._moneda_orden("AAPLD", "24hs") == "ARS"
    resp["v"] = RuntimeError("sin red")
    assert await R._moneda_orden("AAPLD", "24hs") == "ARS"
    resp["v"] = {"currency": "USD"}                                 # con ficha, el broker ni se consulta
    assert await R._moneda_orden("AL30", "24hs") == "ARS" and await R._moneda_orden("GD30C", "24hs") == "USD"


# ── S1 · la ruta que decide el muro ──────────────────────────────────────────
def test_s1_ruta_es_la_del_router_no_la_de_request_url():
    from backend.main import _ruta

    class _Url:
        path = "/static//posiciones/table"            # lo que armaba Starlette ≤ 1.0.0 con Host: x/static/

    class _Req:
        scope = {"path": "/posiciones/table"}
        url = _Url()

    assert _ruta(_Req()) == "/posiciones/table"


async def test_s1_host_con_barra_no_saltea_el_login(auth_on):
    async with _client() as ac:                                    # sin login
        for host in ("x/static/", "x/login#", "x/healthz?"):
            for path in ("/posiciones/table?fondo=1", "/matriz/table", "/ordenes/blotter", "/admin"):
                r = await ac.get(path, headers={"host": host})
                assert r.status_code in (302, 400, 401, 403, 404), (host, path, r.status_code)


# ── S2 · link de reset ───────────────────────────────────────────────────────
async def test_s2_el_link_de_reset_no_usa_un_host_ajeno(auth_on, monkeypatch):
    from backend.routes import auth as R
    from backend.routes import excel
    from backend.services import mailer
    enviados = []
    monkeypatch.setattr(mailer, "is_configured", lambda: True)
    monkeypatch.setattr(mailer, "send", lambda to, subj, body: enviados.append(body) or (True, ""))
    monkeypatch.setattr(settings, "app_base_url", "")
    monkeypatch.setattr(excel, "lan_ip", lambda: "192.168.0.10")
    monkeypatch.setattr(R, "_login_fails", type(R._login_fails)(list))
    auth.set_email(SU, "su@example.test") if hasattr(auth, "set_email") else None
    if not (auth.get_user(SU) or {}).get("email"):
        auth._mutar(lambda d: d["users"][SU].__setitem__("email", "su@example.test"))

    async def pedir(host):
        enviados.clear()
        async with _client() as ac:
            r = await ac.post("/forgot", data={"identifier": SU}, headers={"host": host})
        for _ in range(100):
            if enviados:
                break
            await asyncio.sleep(0.01)
        assert r.status_code == 200 and enviados, host
        return next(ln for ln in enviados[0].splitlines() if "/reset?token=" in ln)

    link = await pedir("evil.example")
    assert "evil.example" not in link and link.startswith("http://192.168.0.10:")
    link = await pedir("10.9.9.9:8000")                    # una IP que no es la de esta máquina
    assert "10.9.9.9" not in link
    link = await pedir("192.168.0.10:8000")                # esta máquina: vale tal cual
    assert link.startswith("http://192.168.0.10:8000/reset?token=")
    link = await pedir("localhost:8000")
    assert link.startswith("http://localhost:8000/reset?token=")
    monkeypatch.setattr(settings, "app_base_url", "https://bonos.ejemplo.test/")
    link = await pedir("evil.example")
    assert link.startswith("https://bonos.ejemplo.test/reset?token=")


# ── S3 · archivo de usuarios compartido ──────────────────────────────────────
def _otra_instancia(cambio):
    """Simula otra PC escribiendo el mismo archivo (OneDrive lo trae)."""
    path = auth._store_path()
    d = json.loads(path.read_text(encoding="utf-8"))
    cambio(d)
    st = path.stat()
    path.write_text(json.dumps(d), encoding="utf-8")
    import os
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))     # otra hora de modificación


def test_s3_una_mutacion_local_no_pisa_lo_que_escribio_otra_instancia(auth_on):
    auth.create_user("ana", "clave123", "premium")

    def cambio(d):
        d["users"]["ana"]["sv"] = 7                                  # cerraron sus sesiones
        d["users"]["ana"]["fondos"] = [18]                           # le restringieron los fondos
        d["users"]["nuevo"] = dict(d["users"]["ana"], role="basico")  # y dieron de alta a otro

    _otra_instancia(cambio)
    auth.set_excel_access(SU, True)                                  # cualquier mutación local
    d = json.loads(auth._store_path().read_text(encoding="utf-8"))
    assert "nuevo" in d["users"]                                     # antes: el alta desaparecía
    assert d["users"]["ana"]["sv"] == 7 and d["users"]["ana"]["fondos"] == [18]
    assert auth.session_version("ana") == 7 and set(auth.visible_fondos("ana")) == {18}
    assert auth.get_user("nuevo") is not None


def test_s3_los_lectores_ven_el_cambio_sin_reiniciar(auth_on, monkeypatch):
    auth.create_user("ana", "clave123", "premium")
    assert auth.session_version("ana") != 7
    _otra_instancia(lambda d: d["users"]["ana"].__setitem__("sv", 7))
    monkeypatch.setattr(auth, "_VIGILAR", True)
    monkeypatch.setattr(auth, "_chk_next", 0.0)
    auth._store()                                                    # el chequeo periódico: stat + thread
    for _ in range(200):
        if auth.session_version("ana") == 7:
            break
        time.sleep(0.01)
    assert auth.session_version("ana") == 7
    assert auth._chk_next > 0                                        # el próximo stat, recién en unos segundos


def test_s3_archivo_cambiado_e_ilegible_no_se_pisa(auth_on):
    auth.create_user("ana", "clave123", "premium")
    path = auth._store_path()
    path.write_text('{"users": {"ana": ', encoding="utf-8")          # a medio sincronizar
    assert auth._recargar_si_cambio() is False                       # los lectores siguen con la memoria
    assert auth.get_user("ana") is not None
    with pytest.raises(auth.AuthError):
        auth.set_excel_access(SU, True)                              # escribir encima pisaría el cambio ajeno
    assert path.read_text(encoding="utf-8") == '{"users": {"ana": '
    path.unlink()                                                    # para el refresh() del teardown


def test_s3_sin_cambios_en_disco_no_relee(auth_on, monkeypatch):
    llamadas = []
    real = auth._load
    monkeypatch.setattr(auth, "_load", lambda: llamadas.append(1) or real())
    for _ in range(3):
        assert auth._recargar_si_cambio() is False
    auth.set_excel_access(SU, True)                                  # su propia escritura no cuenta como cambio ajeno
    assert auth._recargar_si_cambio() is False and llamadas == []


# ── Diagnóstico · mensaje crudo del broker y re-login rechazado en Salud ─────
async def test_diag_espia_el_market_data_crudo_de_un_simbolo():
    from backend.services import marketdata_store, primary_ws
    ws = primary_ws.get_ws_client()
    sym, otro = "MERV - XMEV - ZZESPIA9 - 24hs", "MERV - XMEV - ZZOTRO9 - 24hs"     # símbolos que nadie más usa
    try:
        async with _client() as ac:
            r = await ac.get("/market/diag", params={"md": "al30"})                  # por código: resuelve el símbolo
            assert r.status_code == 200 and r.json()["md_crudo"]["symbol"] == "MERV - XMEV - AL30 - 24hs"
            r = await ac.get("/market/diag", params={"md": sym})                     # o el símbolo entero
            assert r.json()["md_crudo"] == {"symbol": sym, "suscripto": False, "mensajes": []}
            for i in range(7):                                       # el broker manda; un lado vacío llega tal cual
                ws._handle_message(json.dumps({"type": "Md", "instrumentId": {"symbol": sym},
                                               "marketData": {"BI": [], "OF": [{"price": 80.0 + i, "size": 10}]}}))
            ws._handle_message(json.dumps({"type": "Md", "instrumentId": {"symbol": otro},
                                           "marketData": {"LA": {"price": 1.0}}}))
            d = (await ac.get("/market/diag", params={"md": sym})).json()["md_crudo"]
            assert len(d["mensajes"]) == 5                           # los últimos cinco, el más nuevo primero
            assert d["mensajes"][0]["marketData"] == {"BI": [], "OF": [{"price": 86.0, "size": 10}]}
            assert "md_crudo" not in (await ac.get("/market/diag")).json()
            assert (await ac.get("/market/diag", params={"md": "-"})).json()["md_crudo"]["symbol"] is None
    finally:
        ws.espiar(None)
        st = marketdata_store.get_store()
        for k in (sym, otro):
            st._data.pop(k, None)


def test_salud_avisa_el_relogin_rechazado(monkeypatch):
    from backend.services import feed_health, primary_ws, salud
    monkeypatch.setattr(feed_health, "snapshot", lambda: {"authenticated": True, "feed_alive": True, "data_age_s": 2})

    class _C:
        def __init__(self, rech):
            self._r = rech

        def stats(self):
            return {"login_rechazado": self._r}

    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: _C(None))
    assert salud._feed()["estado"] == "ok"
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: _C(time.time() - 90))
    it = salud._feed()
    assert it["estado"] == "warn" and "rechazó" in it["texto"] and it["accion"]["href"] == "/conexion"


# ── 10/12 · "Mi posición" sólo para roles con Posiciones o Matriz ────────────
async def test_tenencias_solo_para_roles_con_posiciones_o_matriz(auth_on):
    from backend.services import bond_universe, positions
    from backend.routes import posiciones as rpos
    bond_universe.ensure_loaded()
    saved = positions._cache
    positions._cache = {
        "error": None, "paths": {}, "loaded": True,
        "holdings": [{"cod_fondo": 18, "cod_delta": "AL30", "especie": "BONAR 2030", "cantidad": 123456789.0,
                      "valor": 987654321.0, "es_especie": True}],
        "fondos": {18: "FONDO DE PRUEBA"}, "pn": {18: 5e9}, "monedas": {},
        "by_code": {"AL30": {"especie": "AL30", "total_cantidad": 123456789.0, "total_valor": 987654321.0,
                             "funds": [{"cod_fondo": 18, "cantidad": 123456789.0, "valor": 987654321.0}]}},
    }
    getattr(rpos, "_MATRIZ_CACHE", {}).clear() if hasattr(getattr(rpos, "_MATRIZ_CACHE", None), "clear") else None
    try:
        auth.create_user("sinpos", "clave123", "basico")
        auth.create_user("conpos", "clave123", "premium")
        assert not auth.ve_tenencias("basico") and auth.ve_tenencias("premium") and auth.ve_tenencias("superuser")

        class _Req:
            def __init__(self, u):
                self.state = type("S", (), {"user": u})()

        assert auth.visible_fondos_for(_Req({"username": "sinpos", "role": "basico"})) == frozenset()
        assert auth.visible_fondos_for(_Req({"username": "conpos", "role": "premium"})) is None
        assert auth.visible_fondos_for(_Req({"username": SU, "role": "superuser"})) is None
        assert auth.visible_fondos_for(_Req(None)) is None                 # sin muro: todo, como siempre

        async def ve(user, pwd):
            async with _client() as ac:
                await ac.post("/login", data={"username": user, "password": pwd, "next": "/yas"})
                libro = await ac.get("/mercado/book/AL30")
                yas = await ac.post("/yas/recompute", data={"code": "AL30", "mode": "precio", "value": "80",
                                                             "plazo": "24hs"})
                assert libro.status_code == 200 and yas.status_code == 200
                return ("FONDO DE PRUEBA" in libro.text or "123.456.789" in libro.text,
                        "FONDO DE PRUEBA" in yas.text or "123.456.789" in yas.text)

        assert await ve("conpos", "clave123") == (True, True)
        assert await ve("sinpos", "clave123") == (False, False)           # antes: (True, True)
        # si /admin le tilda Matriz al rol, vuelve a verlas
        auth.set_role_tabs("basico", list(auth.allowed_tabs("basico")) + ["matriz"])
        assert auth.ve_tenencias("basico")
        # el libro se cachea por usuario y por seq del feed: el cambio de rol se
        # ve en el tick siguiente (acá, un tick de un símbolo que nadie usa)
        from backend.services import marketdata_store
        st = marketdata_store.get_store()
        st.update_from_md("MERV - XMEV - ZZROL9 - 24hs", {"LA": {"price": 1.0}})
        try:
            assert await ve("sinpos", "clave123") == (True, True)
        finally:
            st._data.pop("MERV - XMEV - ZZROL9 - 24hs", None)
    finally:
        positions._cache = saved


# ── 10/12 · reingreso rechazado: se prueba la sesión antes de enviar ─────────
class _WSRech(_WS):
    """Broker con el último reingreso automático rechazado."""
    login_rechazado = True

    def __init__(self, sesion):
        super().__init__()
        self.sesion = sesion            # "ok" | "html" | "cuelga"
        self.pruebas = 0

    async def get_json_checked(self, path, params=None):
        if path == "rest/accounts":
            self.pruebas += 1
            if self.sesion == "ok":
                return {"status": "OK", "accounts": [{"name": "C1"}]}
            if self.sesion == "cuelga":
                await asyncio.sleep(30)
            from backend.services.primary_ws import BrokerRespuestaInvalida
            raise BrokerRespuestaInvalida("rest/accounts → no devolvió JSON: <html>login</html>")
        return await super().get_json_checked(path, params)


async def test_reingreso_rechazado_con_sesion_viva_la_orden_sale(oms_tmp, monkeypatch):
    from backend.services import primary_ws
    ws = _WSRech("ok")
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: ws)
    oms._live_override["v"] = True
    res = await oms.place(_payload())
    await _esperar_followups()
    assert res["status"] == "OK" and ws.pruebas == 1 and len(ws.enviadas) == 1


@pytest.mark.parametrize("sesion", ["html", "cuelga"])
async def test_reingreso_rechazado_con_sesion_muerta_no_envia(oms_tmp, monkeypatch, sesion):
    from backend.services import primary_ws
    ws = _WSRech(sesion)
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: ws)
    monkeypatch.setattr(oms, "_SESION_PRUEBA_S", 0.05)
    oms._live_override["v"] = True
    res = await oms.place(_payload())
    await _esperar_followups()
    assert res["status"] == "RECHAZADA" and "reconectá" in res["motivo"] and "NO se envió" in res["motivo"]
    assert ws.enviadas == []                                      # antes: salía y quedaba DESCONOCIDA
    assert [e["event"] for e in _eventos()][-1] == "rechazada_sesion"
    assert oms.blotter(3)[0]["status"] == "RECHAZADA"


async def test_sin_reingreso_rechazado_no_se_prueba_nada(oms_tmp, monkeypatch):
    from backend.services import primary_ws
    ws = _WSRech("html")
    ws.login_rechazado = False
    monkeypatch.setattr(primary_ws, "get_ws_client", lambda *a, **k: ws)
    oms._live_override["v"] = True
    res = await oms.place(_payload())
    await _esperar_followups()
    assert res["status"] == "OK" and ws.pruebas == 0             # el camino normal no suma un pedido al broker


def test_primary_ws_expone_login_rechazado():
    from backend.services.primary_ws import PrimaryWS
    assert isinstance(PrimaryWS.login_rechazado, property)


# ── 10/12 · VWAP del add-in en la escala del precio ──────────────────────────
def test_vwap_del_addin_va_en_la_escala_del_precio():
    from backend.routes import excel
    from backend.services.marketdata_store import MarketSnapshot

    bono = MarketSnapshot(symbol="MERV - XMEV - AL30D - 24hs")
    bono.last, bono.volume, bono.nominal = 56.80, 567_700.0, 1_000_000.0      # efectivo / nominal = 0,5677
    assert bono.vwap() == pytest.approx(0.5677)                                # el dato crudo (cierres) no cambia
    assert excel._q(bono)["vwap"] == pytest.approx(56.77)                      # antes: 0,5677

    pesos = MarketSnapshot(symbol="MERV - XMEV - AL30 - 24hs")
    pesos.last, pesos.volume, pesos.nominal = 80_150.0, 801_000_000.0, 1_000_000.0
    assert excel._q(pesos)["vwap"] == pytest.approx(80_100.0)

    accion = MarketSnapshot(symbol="MERV - XMEV - GGAL - 24hs")
    accion.last, accion.volume, accion.nominal = 7_450.0, 74_300_000.0, 10_000.0
    assert excel._q(accion)["vwap"] == pytest.approx(7_430.0)                  # una acción ya venía en precio

    sin_ultimo = MarketSnapshot(symbol="MERV - XMEV - GD30D - 24hs")
    sin_ultimo.close, sin_ultimo.volume, sin_ultimo.nominal = 78.0, 77_900.0, 100_000.0
    assert excel._q(sin_ultimo)["vwap"] == pytest.approx(77.9)                 # sin último, decide el cierre

    sin_operar = MarketSnapshot(symbol="MERV - XMEV - GD35D - 24hs")
    sin_operar.last = 70.0
    assert "vwap" not in excel._q(sin_operar)
