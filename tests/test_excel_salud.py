"""Add-in de Excel: que la app DIGA cuando Excel no le está llegando (09/12).

Desk: `=OMS.TIREA("AL30D"; precio)` queda "pensando" en una PC y en otra anda;
el log del server, limpio — en 75 minutos no entró ni un pedido de cálculo.
Con el complemento actual una celda no puede quedar ocupada más de ~30 s sin
mostrar el motivo, así que ese Excel no estaba llegando a la app (o corría una
versión vieja en caché), y nada lo mostraba:

  - asyncio traga en silencio un saludo TLS que falla (un Excel que no confía
    en el certificado, o que entra con un host que el certificado no cubre):
    el puente ahora cuenta saludos intentados vs completos;
  - el server no sabía si había un Excel conectado ni con qué versión: cada
    pedido del complemento lleva `X-OMS-Build` y `/excel/v1/seq` anota el
    último contacto; `/excel/v1/calc`, el último cálculo;
  - `/salud` suma el ítem "Add-in de Excel" que lo dice en castellano.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import ssl
import time
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from backend.routes import excel as excel_routes
from backend.services import salud, tls_bridge
from backend.tools import https_local as hl

ROOT = Path(__file__).resolve().parent.parent


def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


@pytest.fixture(autouse=True)
def _limpio(monkeypatch):
    tls_bridge._SALUDOS.clear()
    tls_bridge._COMPLETOS.clear()
    monkeypatch.setattr(excel_routes, "_ACTIVIDAD", {"sondeo_ts": 0.0, "build": "", "sondeos": 0,
                                                     "calc_ts": 0.0, "calc_items": 0, "calc_ms": 0.0, "calcs": 0})
    yield
    tls_bridge._SALUDOS.clear()
    tls_bridge._COMPLETOS.clear()


# ── el puente cuenta los saludos que fallan (antes: silencio total) ──────────
@pytest.mark.asyncio
async def test_puente_cuenta_saludos_tls_completos_y_fallidos(tmp_path, monkeypatch) -> None:
    res = hl.generate(tmp_path, ["localhost", "127.0.0.1"])
    monkeypatch.setattr(tls_bridge, "_EN_CURSO_S", 0.0)

    async def destino(r, w):                                     # el "uvicorn" detrás del puente
        await r.readuntil(b"\r\n\r\n")
        w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await w.drain()
        w.close()

    srv = await asyncio.start_server(destino, "127.0.0.1", 0)
    tport = srv.sockets[0].getsockname()[1]
    puente = tls_bridge.TlsBridge(tmp_path / hl.LEAF_CERT, tmp_path / hl.LEAF_KEY, "127.0.0.1", 0, "127.0.0.1", tport)
    await puente.start()
    port = puente._server.sockets[0].getsockname()[1]

    async def pedir(ctx, host):
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port, ssl=ctx, server_hostname=host), 5)
            w.write(b"GET /excel/v1/seq HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await w.drain()
            cuerpo = await asyncio.wait_for(r.read(200), 5)
            w.close()
            return cuerpo
        except ssl.SSLError as e:
            return e
    try:
        confia = ssl.create_default_context(cafile=str(res["ca_cert"]))
        assert b"200 OK" in await pedir(confia, "localhost")                    # Excel sano
        assert isinstance(await pedir(ssl.create_default_context(), "localhost"), ssl.SSLError)   # no confía en la CA
        assert isinstance(await pedir(confia, "otra-pc"), ssl.SSLError)         # host que el certificado no cubre
        await asyncio.sleep(0.1)
        s = tls_bridge.saludos()
        assert s["intentados"] == 3 and s["completos"] == 1 and s["fallidos"] == 2
        assert s["hosts"] == ["localhost", "otra-pc"] and s["ultimo_ok"] is not None
        # fuera de la ventana no cuentan
        assert tls_bridge.saludos(ahora=time.time() + 3600)["intentados"] == 0
    finally:
        await puente.stop()
        srv.close()


def test_saludo_en_curso_no_cuenta_como_fallido() -> None:
    now = time.time()
    tls_bridge._SALUDOS.extend([(now - 30, "localhost"), (now - 1, "localhost")])
    tls_bridge._COMPLETOS.append(now - 29)
    s = tls_bridge.saludos(ahora=now)
    assert s == {"intentados": 1, "completos": 1, "fallidos": 0, "hosts": ["localhost"], "ultimo_ok": now - 29}


def test_cert_info_vencimiento_y_hosts(tmp_path, monkeypatch) -> None:
    hl.generate(tmp_path, ["localhost", "127.0.0.1"])
    monkeypatch.setattr(tls_bridge, "cert_dir", lambda: tmp_path)
    tls_bridge._cert_memo.clear()
    info = tls_bridge.cert_info()
    assert info and set(info["hosts"]) >= {"localhost", "127.0.0.1"}
    assert isinstance(info["vence"], dt.date) and 700 < info["dias"] <= 825
    monkeypatch.setattr(tls_bridge, "cert_dir", lambda: tmp_path / "no-hay")
    assert tls_bridge.cert_info() is None


# ── el server anota el último contacto y el último cálculo ───────────────────
@pytest.mark.asyncio
async def test_seq_y_calc_anotan_la_actividad_del_addin() -> None:
    async with _client() as ac:
        assert excel_routes.actividad()["sondeo_ts"] == 0.0
        r = await ac.get("/excel/v1/seq")                          # complemento viejo: sin header
        assert r.status_code == 200
        a = excel_routes.actividad()
        assert a["sondeos"] == 1 and a["build"] == "-" and time.time() - a["sondeo_ts"] < 5
        await ac.get("/excel/v1/seq", headers={"X-OMS-Build": "v28"})
        assert excel_routes.actividad()["build"] == "v28"
        await ac.get("/excel/v1/seq", headers={"X-OMS-Build": "v28\r\nX: inyectado<script>" + "a" * 80})
        b = excel_routes.actividad()["build"]
        assert len(b) <= 24 and "\n" not in b and "\r" not in b
        r = await ac.post("/excel/v1/calc", json={"items": [{"code": "GD30C", "modo": "precio", "valor": 60, "plazo": "24hs"}]})
        assert r.status_code == 200
        a = excel_routes.actividad()
        assert a["calcs"] == 1 and a["calc_items"] == 1 and a["calc_ms"] >= 0 and time.time() - a["calc_ts"] < 5


# ── /salud: el ítem en cada estado ───────────────────────────────────────────
def _con_puente(monkeypatch, port=8443, cert=None, fallidos=0, hosts=()):
    monkeypatch.setattr(tls_bridge, "active_port", lambda: port)
    monkeypatch.setattr(tls_bridge, "cert_info", lambda: cert if cert is not None else
                        {"vence": dt.date(2028, 1, 31), "dias": 400, "hosts": ["localhost", "127.0.0.1"]})
    monkeypatch.setattr(tls_bridge, "saludos", lambda *a, **k: {"intentados": fallidos, "completos": 0,
                                                              "fallidos": fallidos, "hosts": list(hosts), "ultimo_ok": None})


def test_salud_excel_puente_apagado(monkeypatch) -> None:
    monkeypatch.setattr(tls_bridge, "active_port", lambda: None)
    it = salud._excel()
    assert it["key"] == "excel" and it["estado"] == "off" and "apagado" in it["texto"]


def test_salud_excel_nadie_conectado_explica_que_hacer(monkeypatch) -> None:
    _con_puente(monkeypatch)
    it = salud._excel()
    assert it["estado"] == "off" and "Ningún Excel conectado" in it["texto"]
    assert "OMS.PING()" in it["detalle"] and "certificado hasta 31/01/2028" in it["detalle"]
    assert "ningún cálculo pedido" in it["detalle"]


def test_salud_excel_saludo_que_falla_es_error_y_dice_el_host(monkeypatch) -> None:
    """El caso que no se veía: Excel insiste y el https no se completa."""
    _con_puente(monkeypatch, fallidos=14, hosts=("mi-notebook",))
    it = salud._excel()
    assert it["estado"] == "err" and "14 intentos" in it["texto"]
    assert "pidió: mi-notebook" in it["detalle"] and "cubre: localhost, 127.0.0.1" in it["detalle"]


def test_salud_excel_conectado_version_actual_y_vieja(monkeypatch) -> None:
    _con_puente(monkeypatch, fallidos=3)                           # fallos viejos no pisan a un Excel conectado
    actual = salud._addin_version()
    assert actual.startswith("v") and actual[1:].isdigit()
    act = {"sondeo_ts": time.time() - 2, "build": actual, "sondeos": 9,
           "calc_ts": time.time() - 70, "calc_items": 3, "calc_ms": 4.2, "calcs": 5}
    monkeypatch.setattr(excel_routes, "actividad", lambda: dict(act))
    it = salud._excel()
    assert it["estado"] == "ok" and it["texto"] == f"Excel conectado · complemento {actual}"
    assert "último cálculo hace 70 s (3 celdas, 4 ms)" in it["detalle"]
    act["build"] = "-"                                             # complemento sin el header: quedó uno viejo en caché
    it = salud._excel()
    assert it["estado"] == "warn" and "versión vieja" in it["texto"] and "Cerrá TODOS los Excel" in it["detalle"]
    act["sondeo_ts"] = time.time() - 600                           # dejó de llegar
    it = salud._excel()
    assert it["estado"] == "err"                                   # con saludos fallando: error
    _con_puente(monkeypatch)
    it = salud._excel()
    assert it["estado"] == "off" and "último contacto hace 10 min" in it["texto"]


def test_salud_excel_certificado_vencido(monkeypatch) -> None:
    _con_puente(monkeypatch, cert={"vence": dt.date(2026, 1, 1), "dias": -30, "hosts": ["localhost"]})
    it = salud._excel()
    assert it["estado"] == "err" and "vencido" in it["texto"]


@pytest.mark.asyncio
async def test_pagina_de_salud_muestra_el_item_de_excel(monkeypatch) -> None:
    _con_puente(monkeypatch, fallidos=5, hosts=("localhost",))
    async with _client() as ac:
        r = await ac.get("/salud/body")
        assert r.status_code == 200
        assert "Add-in de Excel" in r.text and "Excel intenta conectarse y falla" in r.text


# ── el complemento manda su versión y PING dice a qué servidor apunta ────────
def test_functions_js_manda_la_version_en_cada_pedido() -> None:
    js = (ROOT / "backend" / "static" / "excel" / "functions.js").read_text(encoding="utf-8")
    assert 'var OMS_BUILD = "v' in js and 'var OMS_V = OMS_BUILD.split(" ")[0];' in js
    assert js.count('"X-OMS-Build": OMS_V') == 3                    # sondeo / snapshot, HIST y cálculo
    ping = js[js.index("function pingFn()"):js.index("// DIAG:")]
    assert "window.location.host" in ping and "OMS_V" in ping
    assert salud._addin_version() in js
