"""Fuentes externas que dejan de responder (log del desk, 15/12).

Con `api.mae.com.ar` rechazando la conexión (TLS unrecognized_name) la app
seguía andando, pero:

  · cada pedido fallido dejaba un warning: 4 cada 20 s, 720 por hora. El ring
    de /admin (120 entradas) se llenaba en 10 minutos con el mismo renglón;
  · `/salud` decía "MAE ok · 0 renta fija · snapshot fresco": el sello del
    snapshot se pisaba también cuando MAE no contestaba;
  · un pedido fallido vaciaba al instante cauciones / renta fija MAE;
  · el recuadro de arranque decía "también en la red: 0.0.0.0" con uvicorn
    escuchando sólo en 127.0.0.1 (el .bat de Windows no lee APP_HOST).

Antes / después, medido con este mismo test sobre 60 ciclos de MAE caído:
warnings 240 → 2 (uno de MAE, uno de SIOPEL).
"""
from __future__ import annotations

import logging
from pathlib import Path

import pytest

from backend import consola
from backend.services import dolares, mae, salud
from backend.services import fuente_externa as fe

ROOT = Path(__file__).resolve().parents[1]

# El texto que deja `requests` en la PC del desk (15/12), tal cual.
ERR_TLS = ("HTTPSConnectionPool(host='api.mae.com.ar', port=443): Max retries exceeded with url: "
           "/MarketData/v1/mercado/cotizaciones/rentafija?pageNumber=1 (Caused by SSLError(SSLError(1, "
           "'[SSL: TLSV1_UNRECOGNIZED_NAME] tlsv1 unrecognized name (_ssl.c:1081)')))")


class _Resp:
    def __init__(self, data, status=200, pages=1):
        self._data, self.status_code, self.ok = data, status, 200 <= status < 300
        self.headers = {"x-pagination": '{"TotalPages": %d}' % pages}

    def json(self):
        return self._data


@pytest.fixture
def limpio(monkeypatch):
    """MAE habilitado, sin snapshot ni estado de corridas anteriores."""
    monkeypatch.setenv("MAE_API_KEY", "clave-de-test")
    with mae._lock:
        mae._snap.update({"rentafija": [], "cauciones": [], "repo": [], "by_ticker": {}, "ts": 0.0})
    mae._ok_ts.clear()
    monkeypatch.setattr(mae, "_ok_total", 0.0)
    monkeypatch.setattr(mae, "_caidos", ())
    mae._fuente.reset()
    dolares._siopel.reset()
    yield
    with mae._lock:
        mae._snap.update({"rentafija": [], "cauciones": [], "repo": [], "by_ticker": {}, "ts": 0.0})
    mae._ok_ts.clear()
    mae._fuente.reset()
    dolares._siopel.reset()


def _mae_responde(monkeypatch, plan):
    """`plan[endpoint]` = lista de filas, un int (HTTP status) o una excepción."""
    import requests

    def get(url, headers=None, params=None, timeout=None):
        clave = url.rsplit("/", 1)[1]
        r = plan[clave]
        if isinstance(r, BaseException):
            raise r
        if isinstance(r, int):
            return _Resp([], status=r)
        return _Resp(r)

    monkeypatch.setattr(requests, "get", get)


def _avisos(caplog, nivel=logging.WARNING):
    return [r.getMessage() for r in caplog.records if r.levelno >= nivel]


# ── Fuente: una línea al caer, una al volver ────────────────────────────────

def test_fuente_avisa_una_vez_al_caer_y_una_al_volver(caplog) -> None:
    log = logging.getLogger("test.fuente")
    f = fe.Fuente(log, "x", "La fuente")
    assert f.estado()["ok"] is None and not f.caida
    with caplog.at_level(logging.DEBUG, logger="test.fuente"):
        t0 = 1_000_000.0
        assert f.fallo("no contestó a tiempo", t0) is True
        for i in range(1, 60):                        # 20 minutos de lo mismo
            assert f.fallo("no contestó a tiempo", t0 + 20 * i) is False
        assert len(_avisos(caplog)) == 1 and "no responde: no contestó a tiempo" in _avisos(caplog)[0]
        est = f.estado(t0 + 1200)
        assert est["ok"] is False and est["fallos"] == 60 and est["caida_s"] == pytest.approx(1200)
        assert est["error"] == "no contestó a tiempo" and f.caida
        # el motivo cambia: se dice, pero no más de una vez cada REPETIR_S
        assert f.fallo("HTTP 503", t0 + 1210) is True
        assert f.fallo("no contestó a tiempo", t0 + 1220) is False       # hace 10 s que avisó
        assert f.fallo("no contestó a tiempo", t0 + 1210 + fe.REPETIR_S) is True
        assert len(_avisos(caplog)) == 3
        # vuelve: una línea (info) con cuánto estuvo caída
        assert f.ok("12 filas", t0 + 1800) is True
        assert f.ok("12 filas", t0 + 1820) is False
    vuelta = [r.getMessage() for r in caplog.records if "volvió a responder" in r.getMessage()]
    assert len(vuelta) == 1 and "30 min" in vuelta[0] and "12 filas" in vuelta[0]
    est = f.estado(t0 + 1830)
    assert est["ok"] is True and est["error"] is None and est["fallos"] == 0 and est["ultimo_ok"] == t0 + 1820


def test_motivo_en_palabras() -> None:
    m = fe.motivo_de(RuntimeError(ERR_TLS))
    assert "no reconoce el nombre del sitio" in m and "HTTPSConnectionPool" not in m and len(m) < 120
    assert fe.motivo_de(TimeoutError("timed out")) == "no contestó a tiempo"
    assert "DNS" in fe.motivo_de(OSError("[Errno 11001] getaddrinfo failed"))
    assert "certificado" in fe.motivo_de(RuntimeError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"))
    largo = fe.motivo_de(RuntimeError("x" * 500))
    assert len(largo) < 140 and largo.endswith("…")
    assert "clave" in fe.motivo_http(401) and fe.motivo_http(503) == "HTTP 503"


def test_el_sondeo_se_espacia_y_vuelve_a_su_ritmo() -> None:
    e, vistos = 20.0, []
    for _ in range(5):
        e = fe.proxima_espera(e, 20.0, False, 60.0)
        vistos.append(e)
    assert vistos == [40.0, 60.0, 60.0, 60.0, 60.0]
    assert fe.proxima_espera(60.0, 20.0, True, 60.0) == 20.0
    assert fe.proxima_espera(5.0, 20.0, False, 10.0) == 20.0          # nunca menos que el ritmo normal
    assert fe.lapso(45) == "45 s" and fe.lapso(12 * 60) == "12 min" and fe.lapso(3 * 3600 + 300) == "3 h 05 min"


# ── MAE: renta fija / cauciones / repo ──────────────────────────────────────

def test_mae_caido_desde_el_arranque_un_aviso_y_salud_lo_dice(limpio, monkeypatch, caplog) -> None:
    exc = RuntimeError(ERR_TLS)
    _mae_responde(monkeypatch, {"rentafija": exc, "cauciones": exc, "repo": exc})
    with caplog.at_level(logging.INFO):
        for _ in range(60):
            assert mae.refresh() is False
    avisos = _avisos(caplog)
    assert len(avisos) == 1, avisos                                    # eran 180 (3 por ciclo)
    assert "[mae]" in avisos[0] and "no reconoce el nombre del sitio" in avisos[0]
    assert not any("snapshot:" in r.getMessage() for r in caplog.records)     # ni el "0 rentafija" de cada ciclo
    st = mae.status()
    assert st["fresh"] is False and st["ts"] == 0.0 and st["fallos"] == 60
    assert "no reconoce el nombre" in st["error"] and st["ultimo_ok"] == 0.0
    assert st["caidos"] == "rentafija, cauciones, repo"
    it = salud._mae()
    assert it["estado"] == "warn" and it["texto"] == "MAE no responde desde que arrancó la app"
    assert "no reconoce el nombre del sitio" in it["detalle"] and "cauciones, repo y renta fija" in it["detalle"]


def test_mae_un_fallo_suelto_conserva_el_ultimo_lote_y_despues_lo_vacia(limpio, monkeypatch, caplog) -> None:
    rf = [{"ticker": "AL30", "precioUltimo": 80.0}]
    ca = [{"plazo": "001", "moneda": "$", "ultimaTasa": 30.0}]
    _mae_responde(monkeypatch, {"rentafija": rf, "cauciones": ca, "repo": []})
    with caplog.at_level(logging.INFO):
        assert mae.refresh() is True
    assert any("respondiendo" in r.getMessage() and "1 rentafija" in r.getMessage() for r in caplog.records)
    st = mae.status()
    assert st["fresh"] is True and st["error"] is None and st["n_rentafija"] == 1 and st["n_cauciones"] == 1
    assert salud._mae()["estado"] == "ok"
    ts0 = mae.snapshot_ts()
    # un ciclo que falla entero: los datos de hace 20 s siguen (antes se vaciaban)
    exc = TimeoutError("timed out")
    _mae_responde(monkeypatch, {"rentafija": exc, "cauciones": exc, "repo": exc})
    assert mae.refresh() is False
    st = mae.status()
    assert st["n_rentafija"] == 1 and st["n_cauciones"] == 1 and st["error"] == "no contestó a tiempo"
    assert mae.snapshot_ts() == ts0                                   # nada cambió: los memos siguen valiendo
    assert "AL30" in mae.tickers()
    it = salud._mae()
    assert it["estado"] == "warn" and it["texto"].startswith("MAE no responde hace")
    # pasada la gracia el lote viejo se vacía y la versión del snapshot sube
    for k in list(mae._ok_ts):
        mae._ok_ts[k] -= mae._GRACIA_S + 1
    assert mae.refresh() is False
    st = mae.status()
    assert st["n_rentafija"] == 0 and st["n_cauciones"] == 0 and mae.snapshot_ts() > ts0
    assert mae.tickers() == [] and st["fresh"] is False
    # vuelve: una línea y todo sano
    _mae_responde(monkeypatch, {"rentafija": rf, "cauciones": ca, "repo": []})
    with caplog.at_level(logging.INFO):
        assert mae.refresh() is True
    assert sum("volvió a responder" in r.getMessage() for r in caplog.records) == 1
    assert mae.status()["error"] is None and salud._mae()["estado"] == "ok"
    assert len(_avisos(caplog)) == 1                                  # el de la caída; nada más


def test_mae_un_endpoint_con_error_http_no_voltea_a_los_otros(limpio, monkeypatch, caplog) -> None:
    rf = [{"ticker": "GD30", "precioUltimo": 70.0}]
    _mae_responde(monkeypatch, {"rentafija": rf, "cauciones": 500, "repo": 401})
    with caplog.at_level(logging.INFO):
        assert mae.refresh() is True                                   # algo respondió: el sondeo no se espacia
    st = mae.status()
    assert st["n_rentafija"] == 1 and st["error"].startswith("cauciones: HTTP 500 · repo: HTTP 401")
    assert "clave" in st["error"] and st["fresh"] is False and st["caidos"] == "cauciones, repo"
    assert len(_avisos(caplog)) == 1
    # /salud no dice "MAE no responde": responde a medias, y dice qué falta
    it = salud._mae()
    assert it["estado"] == "warn" and it["texto"] == "MAE responde a medias · sin cauciones ni repo"
    assert "1 renta fija" in it["detalle"] and "HTTP 500" in it["detalle"]
    # compatibilidad: _get_all sigue devolviendo sólo las filas
    assert mae._get_all("cotizaciones/rentafija") == rf and mae._get_all("cotizaciones/cauciones") == []


def test_mae_sin_clave_no_pide_ni_avisa(monkeypatch, caplog) -> None:
    monkeypatch.delenv("MAE_API_KEY", raising=False)
    mae._fuente.reset()
    with caplog.at_level(logging.DEBUG):
        assert mae.refresh() is False and mae._traer("cotizaciones/repo") == ([], None)
    assert not _avisos(caplog) and mae.status()["error"] is None
    assert salud._mae()["estado"] == "off"


# ── SIOPEL (dólar mayorista): el warning del legacy se calla y se cuenta ────

def test_siopel_caido_un_aviso_y_el_renglon_del_legacy_no_sale(limpio, monkeypatch, caplog) -> None:
    import indices

    def falla(force_refresh=False, timeout=4):
        # lo que hace el legacy ante una excepción de requests: warning + None
        logging.getLogger("indices_fx").warning(f"[MAE forex] excepción: {ERR_TLS}")
        return None

    monkeypatch.setattr(indices, "fetch_mae_forex_snapshot", falla)
    with caplog.at_level(logging.INFO):
        for _ in range(60):
            assert dolares.refresh_mae() is False
        logging.getLogger("indices_fx").info("[FX] 1629.4082 (A3500_serie)")     # lo demás del legacy pasa
    msgs = [r.getMessage() for r in caplog.records]
    assert not any(m.startswith("[MAE forex]") for m in msgs)           # eran 60
    assert any(m.startswith("[FX] 1629") for m in msgs)
    avisos = _avisos(caplog)
    assert len(avisos) == 1 and "[dolares] SIOPEL" in avisos[0] and "no reconoce el nombre del sitio" in avisos[0]
    est = dolares.siopel_estado()
    assert est["enabled"] is True and est["ok"] is False and est["fallos"] == 60
    # /salud: con MAE entero caído lo dice una vez, con el dólar mayorista adentro
    exc = RuntimeError(ERR_TLS)
    _mae_responde(monkeypatch, {"rentafija": exc, "cauciones": exc, "repo": exc})
    mae.refresh()
    assert "dólar mayorista intradía" in salud._mae()["detalle"]
    # y con MAE sano pero sin forex, el ítem avisa eso solo
    _mae_responde(monkeypatch, {"rentafija": [{"ticker": "AL30"}], "cauciones": [], "repo": []})
    mae.refresh()
    it = salud._mae()
    assert it["estado"] == "warn" and it["texto"] == "Sin dólar mayorista (SIOPEL)"
    # vuelve
    import pandas as pd
    monkeypatch.setattr(indices, "fetch_mae_forex_snapshot",
                        lambda force_refresh=False, timeout=4: pd.DataFrame([{"ticker": "UST$T"}]))
    with caplog.at_level(logging.INFO):
        assert dolares.refresh_mae() is True
    assert dolares.siopel_estado()["ok"] is True and salud._mae()["estado"] == "ok"
    with dolares._mae_lock:
        dolares._mae_snap.update({"rows": [], "ts": 0.0, "ust": None})


def test_siopel_respuesta_vacia_sin_excepcion(limpio, monkeypatch) -> None:
    import indices
    monkeypatch.setattr(indices, "fetch_mae_forex_snapshot", lambda force_refresh=False, timeout=4: None)
    assert dolares.refresh_mae() is False
    assert "no devolvió cotizaciones" in dolares.siopel_estado()["error"]


# ── El recuadro de arranque dice dónde escucha de verdad ────────────────────

def test_el_recuadro_usa_el_host_real_de_uvicorn(monkeypatch) -> None:
    monkeypatch.setenv("APP_HOST", "0.0.0.0")
    monkeypatch.setenv("PORT", "8000")
    bat = ["-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", "8000"]
    assert consola.url_app(bat) == "http://127.0.0.1:8000"            # decía "(también en la red: 0.0.0.0)"
    aviso = consola.aviso_host(bat)
    assert "APP_HOST=0.0.0.0" in aviso and "sólo para esta PC" in aviso
    mac = ["-m", "uvicorn", "backend.main:app", "--host=0.0.0.0", "--port=8001"]
    assert consola.url_app(mac) == "http://127.0.0.1:8001  (también en la red: 0.0.0.0)"
    assert consola.aviso_host(mac) == ""
    # sin --host (uvicorn.run a mano, tests): manda APP_HOST, como siempre
    assert "también en la red" in consola.url_app(["pytest"]) and consola.aviso_host(["pytest"]) == ""
    monkeypatch.setenv("APP_HOST", "127.0.0.1")
    assert consola.aviso_host(bat) == "" and consola.url_app(["pytest"]) == "http://127.0.0.1:8000"


def test_el_bat_no_imprime_carets_en_la_ayuda_del_modo() -> None:
    """Adentro de comillas cmd no consume el `^`: la línea salía
    `"run_backend ^(CORRER APP^).bat" dev` (log del 15/12)."""
    bat = (ROOT / "run_backend (CORRER APP).bat").read_text(encoding="utf-8", errors="replace")
    ecos = [ln for ln in bat.splitlines() if ln.lstrip().lower().startswith("echo ")]
    assert not [ln for ln in ecos if '"' in ln and "^(" in ln.split('"', 1)[1].rsplit('"', 1)[0]]
    modo = next(ln for ln in ecos if "estable, sin auto-reload" in ln)
    assert "dev" in modo and modo.rstrip().endswith("^)")


# ── probar_tls: el diagnóstico contra un servidor que rechaza el nombre ─────

def _servidor_tls(tmp_path, rechaza):
    """Servidor TLS local que, como el de MAE el 15/12, contesta la alerta
    `unrecognized_name` cuando le piden un nombre de `rechaza`."""
    import socket
    import ssl
    import threading

    from backend.tools import https_local as hl

    res = hl.generate(tmp_path, ["localhost", "127.0.0.1"])
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(res["leaf_cert"]), str(res["leaf_key"]))

    def cb(sock, nombre, _ctx):
        return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME if nombre in rechaza else None

    ctx.sni_callback = cb
    # "localhost" resuelve primero a ::1 en Windows: se escucha en las dos
    # familias para que el cliente no espere el rechazo de la primera.
    try:
        if not socket.has_dualstack_ipv6():
            raise OSError("sin IPv6 dual")
        srv = socket.create_server(("::", 0), family=socket.AF_INET6, dualstack_ipv6=True)
    except OSError:
        srv = socket.create_server(("127.0.0.1", 0))

    def loop():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            try:
                with ctx.wrap_socket(c, server_side=True):
                    pass
            except Exception:  # noqa: BLE001 — un saludo rechazado es el caso de la prueba
                pass

    threading.Thread(target=loop, daemon=True).start()
    return srv, srv.getsockname()[1]


def test_probar_tls_contra_un_servidor_que_no_reconoce_el_nombre(tmp_path, capsys) -> None:
    """El error REAL de OpenSSL (no un texto copiado): el servidor manda la
    alerta, el saludo normal falla con unrecognized name, `motivo_de` lo pone
    en palabras, y sin mandar el nombre el servidor sí contesta → la prueba
    concluye que del otro lado ya no atienden ese nombre."""
    from backend.tools import probar_tls as pt

    srv, puerto = _servidor_tls(tmp_path, {"localhost"})
    try:
        anda, det = pt.saludar("localhost", puerto=puerto, timeout=5.0)
        assert anda is False and "unrecognized name" in det.lower(), det
        assert "no reconoce el nombre del sitio" in fe.motivo_de(RuntimeError(det))
        anda2, det2 = pt.saludar("localhost", pt._sin_verificar, sni=False, puerto=puerto, timeout=5.0)
        assert anda2 is True and "TLS" in det2, det2
        assert pt.main([f"localhost:{puerto}"]) == 1
        out = capsys.readouterr().out
        assert "FALLA  como lo hace la app" in out and "ok     sin mandar el nombre" in out
        assert "ya no atienden" in out and "OpenSSL" in out
    finally:
        srv.close()


def test_probar_tls_lectura_de_los_resultados_y_nombre_que_no_resuelve(capsys) -> None:
    from backend.tools import probar_tls as pt

    no, si = (False, "x"), (True, "TLSv1.3")
    todo_mal = {"defecto": no, "tls12": no, "clasica": no, "sin_sni": no}
    assert "Probar desde otra red" in pt.conclusion(todo_mal)
    assert "compatibilidad" in pt.conclusion({**todo_mal, "tls12": si})
    assert "saludo corto" in pt.conclusion({**todo_mal, "clasica": si})
    assert "ANDA" in pt.conclusion({**todo_mal, "defecto": si})
    assert pt.saludar("127.0.0.1", puerto=1, timeout=1.0)[0] is False          # nunca tira
    assert pt.main(["nombre-que-no-existe.invalid"]) == 2
    assert "no resuelve" in capsys.readouterr().out


def test_la_version_del_snapshot_sube_aunque_el_reloj_no_avance(limpio, monkeypatch) -> None:
    """Windows: `time.time()` avanza de a ~15 ms y dos refrescos seguidos
    pueden leer el mismo instante (así falló el CI). La versión que keyea los
    memos del match tiene que subir igual cuando el contenido cambia."""
    import time as _time
    monkeypatch.setattr(_time, "time", lambda: 1_797_342_172.5)
    _mae_responde(monkeypatch, {"rentafija": [{"ticker": "AL30"}], "cauciones": [], "repo": []})
    assert mae.refresh() is True
    v1 = mae.snapshot_ts()
    _mae_responde(monkeypatch, {"rentafija": [{"ticker": "GD30"}], "cauciones": [], "repo": []})
    assert mae.refresh() is True
    v2 = mae.snapshot_ts()
    assert v2 > v1 and mae.tickers() == ["GD30"]


def test_la_version_del_snapshot_no_sube_si_la_renta_fija_no_cambio(limpio, monkeypatch) -> None:
    """La versión keyea las filas de Mercado / Inicio (match por ticker). Subía
    en CADA refresh que respondía, con el mismo contenido (cada 20 s, día y
    noche) y también por cauciones / repo: todas las filas se re-armaban."""
    rf = [{"ticker": "AL30", "precioUltimo": 80.0}]
    ca = [{"plazo": "001", "moneda": "$", "ultimaTasa": 30.0}]
    _mae_responde(monkeypatch, {"rentafija": rf, "cauciones": ca, "repo": []})
    assert mae.refresh() is True
    v1 = mae.snapshot_ts()
    assert v1 > 0
    for _ in range(4):                                      # mismo contenido: misma versión
        _mae_responde(monkeypatch, {"rentafija": [dict(r) for r in rf], "cauciones": [dict(c) for c in ca], "repo": []})
        assert mae.refresh() is True
        assert mae.snapshot_ts() == v1
    # cambia sólo la caución: el dato nuevo está, la versión de renta fija no se mueve
    ca2 = [{"plazo": "001", "moneda": "$", "ultimaTasa": 31.5}]
    _mae_responde(monkeypatch, {"rentafija": rf, "cauciones": ca2, "repo": [{"plazo": "001"}]})
    assert mae.refresh() is True
    assert mae.snapshot_ts() == v1 and mae.status()["n_cauciones"] == 1 and mae.status()["n_repo"] == 1
    with mae._lock:
        assert mae._snap["cauciones"] == ca2
    assert mae.status()["fresh"] is True
    # cambia un precio de renta fija: sube y el índice por ticker es el nuevo
    _mae_responde(monkeypatch, {"rentafija": [{"ticker": "AL30", "precioUltimo": 80.5}], "cauciones": ca2, "repo": []})
    assert mae.refresh() is True
    assert mae.snapshot_ts() > v1
    with mae._lock:
        assert mae._snap["by_ticker"]["AL30"][0]["precioUltimo"] == 80.5
