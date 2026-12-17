"""API del add-in de Excel — snapshot, gating por token por usuario y manifest.

El store de mercado se puebla a mano (update_from_md) así el test no depende
del feed. El auth store va a un tmp por test, igual que en test_alertas.
"""
from __future__ import annotations

import re
import json
from datetime import datetime

import pytest
from httpx import ASGITransport, AsyncClient

from backend.config import settings
from backend.routes import excel as excel_route
from backend.services import auth, marketdata_store as mds


@pytest.fixture()
def store_con_datos():
    st = mds.get_store()
    st.update_from_md("MERV - XMEV - GD30 - 24hs", {
        "BI": [{"price": 1000.0, "size": 5000}],
        "OF": [{"price": 1002.0, "size": 3000}],
        "LA": {"price": 1001.0, "size": 100, "date": "2026-07-22T14:00:00"},
        "CL": {"price": 990.0, "date": "2026-07-21"},
        "EV": 123456789.0, "NV": 120000.0, "TV": 42,
    })
    st.update_from_md("MERV - XMEV - GD30 - CI", {"LA": {"price": 999.5}})
    st.update_from_md("MERV - XMEV - PESOS - 7D", {"LA": {"price": 35.5}, "CL": 34.0})
    st.update_from_md("DLR/DEC26M", {"LA": {"price": 1600.0}, "CL": 1590.0})
    excel_route._cache.clear()          # los tests no comparten builds viejos
    yield st
    excel_route._cache.clear()


@pytest.fixture()
def auth_on(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "app_users_path", str(tmp_path / "store.json"))
    auth.refresh()
    assert auth.ensure_bootstrapped()["created"]
    yield
    auth.refresh()


def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


# ── Servicio: tokens por usuario ─────────────────────────────────────────────
def test_excel_access_lifecycle(auth_on):
    auth.create_user("mesa1", "clave123", "basico")
    assert auth.excel_info("mesa1") == {"enabled": False, "token": None}
    tok = auth.set_excel_access("mesa1", True)
    assert tok and auth.user_for_excel_token(tok) == "mesa1"
    # cortar invalida al instante pero conserva el token
    auth.set_excel_access("mesa1", False)
    assert auth.user_for_excel_token(tok) is None
    assert auth.excel_info("mesa1")["token"] == tok
    # re-habilitar: mismo token vuelve a valer
    assert auth.set_excel_access("mesa1", True) == tok
    assert auth.user_for_excel_token(tok) == "mesa1"
    # regenerar rota; el viejo muere
    nuevo = auth.regen_excel_token("mesa1")
    assert nuevo != tok
    assert auth.user_for_excel_token(tok) is None
    assert auth.user_for_excel_token(nuevo) == "mesa1"
    # reset de contraseña NO corta el acceso
    auth.set_password("mesa1", "otraclave9")
    assert auth.user_for_excel_token(nuevo) == "mesa1"
    # borrar al usuario mata el token
    auth.delete_user("mesa1")
    assert auth.user_for_excel_token(nuevo) is None


# ── HTTP: gating + shape ─────────────────────────────────────────────────────
async def test_snapshot_requiere_token(auth_on, store_con_datos):
    async with _client() as ac:
        assert (await ac.get("/excel/v1/snapshot")).status_code == 401
        assert (await ac.get("/excel/v1/seq")).status_code == 401
        r = await ac.get("/excel/v1/snapshot", headers={"X-OMS-Token": "trucho"})
        assert r.status_code == 401


async def test_snapshot_shape_y_token_ok(auth_on, store_con_datos):
    auth.create_user("mesa2", "clave123", "basico")
    tok = auth.set_excel_access("mesa2", True)
    async with _client() as ac:
        r = await ac.get("/excel/v1/snapshot", headers={"X-OMS-Token": tok})
        assert r.status_code == 200
        data = r.json()
        q = data["quotes"]["GD30"]["24hs"]
        assert q["last"] == 1001.0 and q["bid"] == 1000.0 and q["ask"] == 1002.0
        assert q["close"] == 990.0 and q["close_date"] == "2026-07-21"
        assert q["var"] == pytest.approx(1001.0 / 990.0 - 1.0)
        assert data["quotes"]["GD30"]["CI"]["last"] == 999.5
        # cauciones y futuros van en secciones propias, no en quotes
        assert "PESOS" not in data["quotes"]
        assert not any(k.startswith("DLR/") for k in data["quotes"])
        assert {"fx", "mayorista", "futuros", "cauciones", "seq"} <= set(data)
        # ?token= en query también vale (el webview a veces no puede meter headers)
        r2 = await ac.get(f"/excel/v1/seq?token={tok}")
        assert r2.status_code == 200 and r2.text.isdigit()
        # ping identifica al usuario
        r3 = await ac.get("/excel/v1/ping", headers={"X-OMS-Token": tok})
        assert r3.json()["user"] == "mesa2"
        # cortar el acceso desde el servicio → 401 inmediato
        auth.set_excel_access("mesa2", False)
        excel_route._cache.clear()
        assert (await ac.get("/excel/v1/snapshot", headers={"X-OMS-Token": tok})).status_code == 401


async def test_snapshot_cache_comparte_bytes(auth_on, store_con_datos):
    auth.create_user("mesa3", "clave123", "basico")
    tok = auth.set_excel_access("mesa3", True)
    async with _client() as ac:
        r1 = await ac.get("/excel/v1/snapshot", headers={"X-OMS-Token": tok})
        r2 = await ac.get("/excel/v1/snapshot", headers={"X-OMS-Token": tok})
        # mismo build dentro de la ventana de 1 s (bytes idénticos, mismo ts)
        assert r1.content == r2.content
        # filtro por especie
        r3 = await ac.get("/excel/v1/snapshot?codes=gd30", headers={"X-OMS-Token": tok})
        d3 = r3.json()
        assert set(d3["quotes"]) == {"GD30"} and d3["extras"] == {}


async def test_manifest_publico_y_hist(auth_on):
    async with _client() as ac:
        r = await ac.get("/excel/manifest.xml")
        assert r.status_code == 200 and "OfficeApp" in r.text
        # El Host del request ("t") es un NOMBRE, no una IP: ya no puede
        # fijar la base del manifest (re-apuntable por DNS = robo de token);
        # la base cae a una IP (LAN o loopback).
        assert "http://t/" not in r.text
        assert re.search(r"http://(\d{1,3}(?:\.\d{1,3}){3}|localhost)(:\d+)?/static/excel/taskpane\.html", r.text)
        # hist requiere token
        assert (await ac.get("/excel/v1/hist/a3500")).status_code == 401


async def test_manifest_runtime_compartido(auth_on):
    """Las funciones corren en el MISMO webview que el taskpane (shared
    runtime): sin runtime headless aparte, que en máquinas corporativas con
    TLS estricto moría con 'Network request failed', y el token del panel les
    llega directo. Page/FunctionFile tienen que apuntar a la página del panel."""
    async with _client() as ac:
        xml = (await ac.get("/excel/manifest.xml")).text
    assert '<bt:Set Name="SharedRuntime" MinVersion="1.1"/>' in xml
    assert '<Runtime resid="OMS.Page.Url" lifetime="long"/>' in xml
    assert '<FunctionFile resid="OMS.Page.Url"/>' in xml
    # el ExtensionPoint de funciones carga la página compartida, no functions.html
    assert xml.count('<SourceLocation resid="OMS.Page.Url"/>') >= 2
    assert "OMS.Functions.Page.Url" not in xml


async def test_crl_publica_sin_token(auth_on, tmp_path, monkeypatch):
    """/excel/crl es el punto de distribución que llevan los certs del puente:
    schannel la baja SIN cookies ni token (por eso es pública) para poder
    verificar revocación — sin ella el handshake muere con
    CRYPT_E_NO_REVOCATION_CHECK y las celdas dan 'Network request failed'."""
    from cryptography import x509

    from backend.tools import https_local

    monkeypatch.setattr(settings, "tls_cert_dir", str(tmp_path))
    excel_route._crl_cache.clear()
    try:
        async with _client() as ac:
            # sin CA generada → 404 claro, no un 500
            assert (await ac.get("/excel/crl")).status_code == 404
            https_local.generate(tmp_path, ["localhost", "127.0.0.1"])
            r = await ac.get("/excel/crl")
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("application/pkix-crl")
            crl = x509.load_der_x509_crl(r.content)
            ca = x509.load_pem_x509_certificate((tmp_path / https_local.CA_CERT).read_bytes())
            assert crl.is_signature_valid(ca.public_key())
            # segunda bajada: cacheada (mismos bytes)
            assert (await ac.get("/excel/crl")).content == r.content
    finally:
        excel_route._crl_cache.clear()


def test_snapshot_json_compacto(store_con_datos):
    body = excel_route._snapshot_bytes("")
    data = json.loads(body)
    # sin None: los campos ausentes no viajan
    q = data["quotes"]["GD30"]["CI"]
    assert "bid" not in q and q["last"] == 999.5


async def test_manifest_base_override(auth_on):
    """`?base=` fija el host del manifest (la tarjeta de /admin lo usa para el
    manifest universal con localhost — cada notebook corre su propia app). Una
    base que no es http(s) se ignora; el fallback ya NO usa el Host del
    request cuando es un nombre (re-apuntable por DNS) — cae a una IP."""
    async with _client() as ac:
        r = await ac.get("/excel/manifest.xml",
                         params={"base": "http://localhost:8000/"})
        assert r.status_code == 200
        assert "http://localhost:8000/static/excel/functions.js" in r.text
        assert "http://t/" not in r.text
        # base inválida (no-http) → fallback SEGURO (IP/localhost), sin colarse
        r2 = await ac.get("/excel/manifest.xml", params={"base": "javascript:alert(1)"})
        assert r2.status_code == 200
        assert "javascript:" not in r2.text
        assert "http://t/" not in r2.text
        assert re.search(r"http://(\d{1,3}(?:\.\d{1,3}){3}|localhost)(:\d+)?/static/excel/taskpane\.html", r2.text)
        # un base= con nombre de dominio arbitrario tampoco entra (aunque el
        # DNS de ese nombre apunte hoy a este server): sólo IP/localhost/
        # app_base_url
        r3 = await ac.get("/excel/manifest.xml", params={"base": "http://evil.example:8000"})
        assert r3.status_code == 200
        assert "evil.example" not in r3.text


async def test_admin_tarjeta_instalacion_excel(auth_on):
    """/admin muestra la guía de instalación multi-máquina con el link al
    manifest universal (localhost)."""
    async with _client() as ac:
        await ac.post("/login", data={"username": "su_test", "password": "clave-de-test-2026!",
                                      "next": "/yas"})
        r = await ac.get("/admin")
    assert r.status_code == 200
    assert "instalar en otra máquina" in r.text
    assert "manifest universal" in r.text
    # urlencode de Jinja deja las barras sin escapar: http%3A//localhost…
    assert "/excel/manifest.xml?base=http%3A//localhost" in r.text


# ── Calculadora YAS en celdas (/excel/v1/calc) ───────────────────────────────
async def test_calc_batch_requiere_token_y_calcula(auth_on):
    from backend.services import bond_universe, pricing

    bond_universe.ensure_loaded()
    auth.create_user("mesa3", "clave123", "basico")
    tok = auth.set_excel_access("mesa3", True)
    # Referencia: precio → tirea con el MISMO compute_metrics del YAS web. La
    # ida y vuelta (item 1) usa ESA tirea, no un 14 % fijo: GD30 amortiza y a
    # 78,50 la TIR corre con el calendario (en oct/2026 ya era 15,3 % y el
    # test fallaba en CI con un valor fijo).
    esperado = pricing.compute_metrics("GD30", "precio", 78.5,
                                       settle=pricing.settlement_date_str("24hs"),
                                       include_cashflows=False)
    body = {"items": [
        {"code": "GD30", "modo": "precio", "valor": 78.5},
        {"code": "GD30", "modo": "tir", "valor": esperado["tirea"]},
        {"code": "GD30", "modo": "precio", "valor": 78.5, "nominales": 1_000_000},
        {"code": "NOEXISTE", "modo": "precio", "valor": 100.0},
    ]}
    async with _client() as ac:
        assert (await ac.post("/excel/v1/calc", json=body)).status_code == 401
        r = await ac.post("/excel/v1/calc", json=body, headers={"X-OMS-Token": tok})
    assert r.status_code == 200
    res = r.json()["results"]
    # item 0: precio → tirea, igual que el YAS web (mismo compute_metrics)
    assert res[0]["tirea"] == pytest.approx(esperado["tirea"])
    assert res[0]["tna"] == pytest.approx(esperado["tna"])
    assert res[0]["tna_convention_label"] == esperado["tna_convention_label"]
    # item 1: tir → precio (ida y vuelta consistente con el item 0)
    assert res[1]["precio_clean_pct"] == pytest.approx(78.5, rel=1e-6)
    # item 2: con nominales viaja el ticket
    assert res[2]["vn_ticket"] == 1_000_000
    assert res[2]["monto_total"] == pytest.approx(1_000_000 * esperado["precio"])
    # El ticket va al centavo desde el 16/12 (principal + interés = monto exacto).
    assert res[2]["interes"] == pytest.approx(1_000_000 * esperado["intereses_corridos"], abs=0.005)
    # item 3: error POR ITEM, sin voltear el batch
    assert "error" in res[3] and "NOEXISTE" in res[3]["error"]


async def test_calc_cashflow_pendientes_todos_y_settle(auth_on):
    """tipo=cashflow (OMS.CASHFLOW): el cuadro de flujos de la ficha sin precio
    — las mismas filas que el Cashflows del YAS (compute_metrics), fecha de
    cupón y de pago hábil en ISO, `pendientes` (por cobrar) ⊂ `todos`
    (cronograma completo), settle custom, alias de alcance y errores por item."""
    from backend.services import bond_universe, pricing

    bond_universe.ensure_loaded()
    auth.create_user("mesa_cf", "clave123", "basico")
    tok = auth.set_excel_access("mesa_cf", True)
    settle = pricing.settlement_date_str("24hs")
    yas = pricing.compute_metrics("TX28", "precio", 100.0, settle=settle)
    body = {"items": [
        {"tipo": "cashflow", "code": "TX28"},
        {"tipo": "cashflow", "code": "TX28", "alcance": "todos"},
        {"tipo": "cashflow", "code": "gd30", "alcance": "por pagar", "settle": "15/01/2027", "plazo": "CI"},
        {"tipo": "cashflow", "code": "TX28", "alcance": "banana"},
        {"tipo": "cashflow", "code": "NOEXISTE"},
        {"tipo": "cashflow", "code": "TX28", "settle": "32/13/2026"},
        {"tipo": "cashflow", "code": "GD30"},
    ]}
    async with _client() as ac:
        r = await ac.post("/excel/v1/calc", json=body, headers={"X-OMS-Token": tok})
    assert r.status_code == 200
    res = r.json()["results"]
    pend, todos, custom, gd30 = res[0], res[1], res[2], res[6]
    # pendientes = exactamente las filas del Cashflows del YAS a la misma liquidación
    assert pend["codigo"] == "TX28" and pend["alcance"] == "pendientes"
    assert pend["settle"] == datetime.strptime(settle, "%d/%m/%Y").date().isoformat()
    assert pend["n"] == len(pend["filas"]) == len(yas["cashflows"])
    for fila, cf in zip(pend["filas"], yas["cashflows"]):
        assert fila[0] == cf["fecha_cpn"].isoformat() and fila[1] == cf["fecha_pmt"].isoformat()
        assert fila[2] == pytest.approx(cf["intereses"]) and fila[3] == pytest.approx(cf["amortizacion"])
        assert fila[4] == pytest.approx(cf["ajuste"]) and fila[5] == pytest.approx(cf["total"])
    assert all(f[0] > pend["settle"] for f in pend["filas"])           # por cobrar: cupón > liquidación
    # todos = el cronograma completo: los pendientes son su cola
    assert todos["alcance"] == "todos" and todos["n"] > pend["n"]
    assert todos["filas"][-pend["n"]:] == pend["filas"]
    assert any(f[0] <= pend["settle"] for f in todos["filas"])          # incluye pagados
    # settle custom (gana al plazo), alias "por pagar", código en minúscula: el
    # cupón del 09/01/2027 de GD30 ya no está pendiente al 15/01/2027
    assert custom["codigo"] == "GD30" and custom["settle"] == "2027-01-15" and custom["alcance"] == "pendientes"
    assert gd30["filas"][0][0] == "2027-01-09" and custom["n"] == gd30["n"] - 1
    assert custom["filas"] == gd30["filas"][1:] and all(f[0] > "2027-01-15" for f in custom["filas"])
    # errores por item, sin voltear el batch
    assert "Alcance inválido" in res[3]["error"]
    assert "NOEXISTE" in res[4]["error"]
    assert "liquidación inválida" in res[5]["error"]
    # el servicio directo: mismas filas, y un bono sin ajuste lleva ajuste 1
    t = pricing.cashflow_table("GD30", settle=settle)
    assert t["error"] is None and t["rows"] and all(r["ajuste"] == 1.0 for r in t["rows"])
    assert t["rows"][0]["fecha_pmt"] >= t["rows"][0]["fecha_cpn"]        # pago hábil ≥ cupón


async def test_calc_batch_valida_entrada(auth_on):
    auth.create_user("mesa4", "clave123", "basico")
    tok = auth.set_excel_access("mesa4", True)
    h = {"X-OMS-Token": tok}
    async with _client() as ac:
        assert (await ac.post("/excel/v1/calc", json={}, headers=h)).status_code == 400
        assert (await ac.post("/excel/v1/calc", json={"items": []}, headers=h)).status_code == 400
        demasiados = {"items": [{"code": "GD30", "modo": "precio", "valor": 70.0 + i}
                                for i in range(41)]}
        assert (await ac.post("/excel/v1/calc", json=demasiados, headers=h)).status_code == 400
        # modo inválido y valor no numérico: error por item, 200 igual
        r = await ac.post("/excel/v1/calc", headers=h, json={"items": [
            {"code": "GD30", "modo": "banana", "valor": 1},
            {"code": "GD30", "modo": "precio", "valor": "hola"},
        ]})
        assert r.status_code == 200
        res = r.json()["results"]
        assert "Modo inválido" in res[0]["error"] and "error" in res[1]


async def test_calc_settle_custom_fx_y_tr(auth_on):
    """El 3er arg acepta fecha de liquidación custom (settle del YAS), `fx`
    viaja como fx_override, y tipo=tr devuelve el total return puntual."""
    from backend.services import bond_universe, pricing

    bond_universe.ensure_loaded()
    auth.create_user("mesa5", "clave123", "basico")
    tok = auth.set_excel_access("mesa5", True)
    h = {"X-OMS-Token": tok}
    fecha = "15/09/2026"
    async with _client() as ac:
        r = await ac.post("/excel/v1/calc", headers=h, json={"items": [
            {"code": "GD30", "modo": "precio", "valor": 78.5, "settle": fecha},
            {"code": "GD30", "modo": "precio", "valor": 78.5, "fx": 1500.0},
            {"code": "GD30", "modo": "precio", "valor": 78.5, "tipo": "tr",
             "tir_salida": 0.12, "fecha_salida": "30/12/2026", "nominales": 1_000_000},
            {"code": "GD30", "modo": "precio", "valor": 78.5, "tipo": "tr",
             "fecha_salida": "01/01/2020"},          # salida anterior al settle
        ]})
    assert r.status_code == 200
    res = r.json()["results"]
    # settle custom = mismo resultado que compute_metrics con esa fecha
    esp = pricing.compute_metrics("GD30", "precio", 78.5, settle=fecha,
                                  include_cashflows=False)
    assert res[0]["settle"] == fecha
    assert res[0]["tirea"] == pytest.approx(esp["tirea"])
    # fx pasa como override (passthrough exacto contra el motor)
    esp_fx = pricing.compute_metrics("GD30", "precio", 78.5,
                                     settle=pricing.settlement_date_str("24hs"),
                                     fx_override=1500.0, include_cashflows=False)
    assert res[1]["tirea"] == pytest.approx(esp_fx["tirea"])
    # TR: mismo desglose que tr_puntual
    esp_tr = pricing.tr_puntual("GD30", "precio", 78.5,
                                settle=pricing.settlement_date_str("24hs"),
                                tir_salida=0.12, fecha_salida="30/12/2026",
                                nominales=1_000_000)
    assert res[2]["tr"] == pytest.approx(esp_tr["tr"])
    assert res[2]["tea"] == pytest.approx(esp_tr["tea"])
    assert res[2]["pnl_total_m"] == pytest.approx(esp_tr["pnl_total_m"])
    assert res[2]["fecha_salida"] == "30/12/2026" and res[2]["dias"] == esp_tr["dias"]
    # TR con fecha imposible → error por item, batch vivo
    assert "error" in res[3] and "posterior" in res[3]["error"]


async def test_calc_sin_precio_usa_last_del_mercado(auth_on):
    """Precio omitido en modo precio → el server resuelve el last del store
    (reemplaza anidar OMS.QUOTE, que como streaming da #¡VALOR! en Office).
    Con la ficha NATIVA (GD30C: su ticker cotiza en su dólar) el último entra
    tal cual; la especie en pesos (GD30) y la pata cruzada (GD30D) se llevan a
    la ficha antes de valuar — `tests/test_patas_tickers.py`."""
    from backend.services import bond_universe, marketdata_store as mds, pricing

    bond_universe.ensure_loaded()
    mds.get_store().update_from_md("MERV - XMEV - GD30C - 24hs", {"LA": {"price": 78.5}})
    auth.create_user("mesa6", "clave123", "basico")
    tok = auth.set_excel_access("mesa6", True)
    h = {"X-OMS-Token": tok}
    async with _client() as ac:
        r = await ac.post("/excel/v1/calc", headers=h, json={"items": [
            {"code": "GD30C", "modo": "precio"},                       # sin valor → last
            {"code": "GD30C", "modo": "precio", "nominales": 500_000},  # ticket al last
            {"code": "GD30C", "modo": "tir"},                          # tir sin valor → error
            {"code": "ZZZZZ", "modo": "precio"},                      # sin especie con precio
        ]})
    assert r.status_code == 200
    res = r.json()["results"]
    esp = pricing.compute_metrics("GD30C", "precio", 78.5,
                                  settle=pricing.settlement_date_str("24hs"),
                                  include_cashflows=False)
    assert res[0]["tirea"] == pytest.approx(esp["tirea"])
    assert res[1]["vn_ticket"] == 500_000
    assert res[1]["monto_total"] == pytest.approx(500_000 * esp["precio"])
    assert "error" in res[2]                       # tir necesita valor explícito
    assert "error" in res[3] and "Sin precio de mercado" in res[3]["error"]


@pytest.mark.asyncio
async def test_manifest_token_en_url_y_saneado() -> None:
    """El token per-usuario va embebido en la URL de la página compartida
    (taskpane.html?token=…): con el runtime compartido autentica a panel y
    celdas de una, incluso sin abrir el panel. El valor se valida (alfabeto de
    token_urlsafe) para que no se pueda inyectar XML."""
    import xml.dom.minidom as MD

    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        ok = await ac.get("/excel/manifest.xml", params={"token": "AbC-123_xyzAbC123xyz"})
        bad = await ac.get("/excel/manifest.xml", params={"token": 'x"/><Evil>&'})
        none = await ac.get("/excel/manifest.xml")
    for r in (ok, bad, none):
        assert r.status_code == 200
        MD.parseString(r.text)                      # XML siempre bien formado
        assert "SharedRuntime" in r.text            # runtime compartido SIEMPRE
    assert "taskpane.html?token=AbC-123_xyzAbC123xyz" in ok.text
    assert "<Evil>" not in bad.text and "token=" not in bad.text   # inválido → se descarta
    assert "token=" not in none.text                               # sin token: compat


@pytest.mark.asyncio
async def test_addin_no_se_cachea_pero_el_front_si() -> None:
    """Los archivos del add-in los pide el MANIFEST (sin `?v=`): con cache
    inmutable Office se quedaba con la copia vieja para siempre (y podía mezclar
    metadata vieja con código nuevo → celdas en #¡OCUPADO!). Deben revalidar.
    El front web sigue inmutable: ahí el versionado va en la URL (?v=asset_v)."""
    from httpx import ASGITransport, AsyncClient

    from backend.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        for p in ("/static/excel/functions.js", "/static/excel/functions.json",
                  "/static/excel/taskpane.html", "/static/excel/functions.html"):
            r = await ac.get(p)
            assert r.status_code == 200, p
            assert "no-cache" in (r.headers.get("cache-control") or ""), p
        for p in ("/static/css/style.css", "/static/js/charts.js"):
            r = await ac.get(p)
            assert r.status_code == 200, p
            assert "immutable" in (r.headers.get("cache-control") or ""), p


# ── Beacon de diagnóstico, CA local y .well-known ────────────────────────────
async def test_beacon_publico_sanitizado_y_con_throttle(auth_on, caplog):
    """El runtime de funciones es headless: reporta su ciclo de vida a
    /excel/v1/beacon, PÚBLICO a propósito (dispara justo cuando el token
    falta/está roto). Sólo loguea: sanitizado (sin CR/LF → sin log-forging),
    acotado y con throttle por (página, estado)."""
    import logging

    excel_route._beacon_last.clear()
    caplog.set_level(logging.INFO, logger="backend.excel.addin")
    async with _client() as ac:
        r = await ac.get("/excel/v1/beacon",
                         params={"p": "functions", "st": "page-cargada",
                                 "d": "línea\r\n[uvicorn] trucha " + "x" * 500})
        assert r.status_code == 204                      # sin token, muro ON
        r2 = await ac.get("/excel/v1/beacon",
                          params={"p": "functions", "st": "page-cargada"})
        assert r2.status_code == 204                     # throttled: no loguea
    lines = [rec.getMessage() for rec in caplog.records
             if rec.name == "backend.excel.addin"]
    assert len(lines) == 1
    assert "page-cargada" in lines[0]
    assert "\r" not in lines[0] and "\n" not in lines[0]
    assert len(lines[0]) < 350


async def test_wellknown_lista_script_y_paginas(auth_on):
    """Office valida el runtime contra /.well-known/…-allowed.json: tienen que
    estar el script Y las páginas (el runtime WebView2 carga functions.html)."""
    async with _client() as ac:
        r = await ac.get("/.well-known/microsoft-officeaddins-allowed.json")
    assert r.status_code == 200
    nombres = [u.rsplit("/", 1)[1] for u in r.json()["allowed"]]
    assert nombres == ["functions.js", "functions.html", "taskpane.html"]


async def test_ca_crt_publico_404_sin_certs(auth_on, tmp_path, monkeypatch):
    """/excel/ca.crt es público (se confía ANTES de tener conexión) y da un 404
    con instrucciones si los certs no se generaron todavía."""
    monkeypatch.setattr(settings, "tls_cert_dir", str(tmp_path))
    async with _client() as ac:
        r = await ac.get("/excel/ca.crt")
    assert r.status_code == 404 and "https_local" in r.text


async def test_manifest_base_https_del_puente(auth_on):
    """Con el puente TLS activo la tarjeta de /admin apunta el manifest a la
    base https — Office exige https para el runtime de funciones custom (por
    http el taskpane anda pero las celdas quedan en #N/D)."""
    async with _client() as ac:
        r = await ac.get("/excel/manifest.xml", params={"base": "https://localhost:8443"})
    assert r.status_code == 200
    assert "https://localhost:8443/static/excel/taskpane.html" in r.text
    assert "http://t/" not in r.text


def test_funciones_beacon_wiring():
    """El bootstrap de beacons vive en functions.html ANTES de office.js (caza
    hasta su falla de carga) y functions.js reporta registro/feed/celdas — si
    esto se cae, volvemos a debuggear el runtime headless a ciegas."""
    from pathlib import Path

    base = Path(excel_route.__file__).parent.parent / "static" / "excel"
    js = (base / "functions.js").read_text(encoding="utf-8")
    for marca in ("funciones-registradas", "celda-timeout", "feed-", "office-ready"):
        assert marca in js, marca
    # functions.html (runtime clásico, manifests viejos) y taskpane.html (la
    # página del runtime compartido) definen ambos el beacon ANTES de office.js
    for nombre, p in (("functions.html", "p=functions"), ("taskpane.html", "p=shared")):
        html = (base / nombre).read_text(encoding="utf-8")
        assert "OMS_BEACON" in html and "/excel/v1/beacon" in html and p in html
        assert html.index("OMS_BEACON") < html.index("appsforoffice.microsoft.com")


async def test_calc_patas_de_calculo_en_minuscula_desde_excel(auth_on):
    """15/10: el desk no podía sacar TIR ni margen de la pata TAMAR de un dual
    (`TMVE8v`, `TXMD8v`): el add-in manda el código en MAYÚSCULAS y la ficha
    termina en `v` minúscula → "Bono 'TMVE8V' no encontrado" (y, sin precio,
    "Sin precio de mercado": el strip de la v para el ticker es case-sensitive).
    Lo mismo con el CER proyectado (`…j`). El server resuelve el código del
    universo sin distinguir mayúsculas (`bond_universe.resolve`)."""
    from backend.services import bond_universe, pricing, symbols as syms

    bond_universe.ensure_loaded()
    assert bond_universe.resolve("TMVE8V") == "TMVE8v" == bond_universe.resolve("tmve8v")
    assert bond_universe.resolve("TX26J") == "TX26j" and bond_universe.resolve("al30d") == "AL30D"
    assert bond_universe.resolve("NOEXISTE") is None and bond_universe.resolve("") is None
    # un código que en mayúsculas sería ambiguo no se adivina
    up = {}
    for c in bond_universe.all_codes():
        up.setdefault(c.upper(), []).append(c)
    assert all(len(v) == 1 for v in up.values()), "hay códigos que sólo difieren en mayúsculas"

    auth.create_user("mesa_dual", "clave123", "basico")
    tok = auth.set_excel_access("mesa_dual", True)
    settle = pricing.settlement_date_str("24hs")
    # el ticker de mercado de la pata v es el del dual (TXMD8): el add-in sin precio usa ése
    mds.get_store().update_from_md(syms.md_symbol("TXMD8v"), {"LA": {"price": 105.0, "size": 1}})
    margen = pricing.compute_metrics("TMVE8v", "margen", 0.03, settle=settle, include_cashflows=False)
    por_px = pricing.compute_metrics("TXMD8v", "precio", 105.0, settle=settle, include_cashflows=False)
    body = {"items": [
        {"code": "TMVE8V", "modo": "margen", "valor": 0.03},      # como lo manda el add-in
        {"code": "TXMD8V", "modo": "tir", "valor": 0.30},
        {"code": "TXMD8V", "modo": "precio"},                      # sin precio: el de mercado de TXMD8
        {"code": "TX26J", "tipo": "meta"},
    ]}
    async with _client() as ac:
        r = await ac.post("/excel/v1/calc", json=body, headers={"X-OMS-Token": tok})
    assert r.status_code == 200
    res = r.json()["results"]
    # mismos números que el YAS web (mismo compute_metrics, mismo código de ficha)
    assert "error" not in res[0] and res[0]["codigo"] == "TMVE8v"
    assert res[0]["tirea"] == pytest.approx(margen["tirea"]) and res[0]["margen_tna"] == pytest.approx(0.03)
    assert "error" not in res[1] and res[1]["codigo"] == "TXMD8v" and res[1]["tirea"] == pytest.approx(0.30)
    assert "error" not in res[2] and res[2]["codigo"] == "TXMD8v"
    assert res[2]["precio_mercado_pct"] == pytest.approx(105.0) and res[2]["tirea"] == pytest.approx(por_px["tirea"])
    assert res[2]["margen_tna"] == pytest.approx(por_px["margen_tna"])
    assert "error" not in res[3] and res[3]["vencimiento"]
