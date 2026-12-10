"""La suite no depende de la red del BCRA ni de cuán viejo esté el backup (10/12).

`indices.main()` arma `rentafija.inputs` con `bcra_data_backup.json` + lo que
el BCRA le devuelva hasta hoy. Sin red quedaba sólo el backup versionado: en
cuanto tenía más de ~2 semanas, todo bono CER tiraba `KeyError:
datetime.date(…)` (necesita el CER OBSERVADO de la liquidación − 10 ruedas) y
la suite quedaba con 23 tests rojos que en el CI pasaban sólo porque el runner
llegaba a api.bcra.gob.ar.

`tests/conftest.py` deja el entorno de test como una app con el BCRA al día
(`completar_series_observadas` sobre lo que devuelve `indices.main()`) y sin
salir a la red: ni por el BCRA, ni por la curva del Tesoro, ni por httpx (el
login al broker de /conexion). `TESTS_CON_RED=1` deja pasar los pedidos. Acá:
el entorno, el completado con un backup cortado a propósito, que no haga nada
cuando las series ya llegan a hoy y que el resultado sea coherente con cómo
las arma el proyecto.
"""
from __future__ import annotations

import json
import math
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from tests.conftest import _TESTS_CON_RED, completar_series_observadas

ROOT = Path(__file__).resolve().parents[1]

# Cuánto más viejo que hoy se deja el backup: bastante más que el lag de un
# CER (10 ruedas ≈ 16-18 días corridos con feriados) y que el de un UVA (5).
DIAS_VIEJO = 45
DIARIAS = ("CER", "UVA", "a3500", "tamar", "badlar")


def _iguales(a, b) -> bool:
    """Mismo frame bit a bit (fechas y valores)."""
    return (a.shape == b.shape and list(a.index) == list(b.index)
            and (a.to_numpy(dtype=float) == b.to_numpy(dtype=float)).all())


class _Inputs:
    """`rentafija.inputs` con otro juego de series mientras dura el `with`
    (lo que tendría cargado con ese backup); al salir repone los MISMOS
    objetos y vacía la huella de índices de pricing (TTL 2 s)."""

    def __init__(self, data: dict) -> None:
        self.data = data

    def __enter__(self):
        import rentafija
        from backend.services import pricing
        self.previo = {k: dict.get(rentafija.inputs, k) for k in self.data}
        self.estaban = {k for k in self.data if dict.__contains__(rentafija.inputs, k)}
        for k, v in self.data.items():
            rentafija.inputs[k] = v
        pricing._index_val_cache.clear()
        return self

    def __exit__(self, *exc) -> None:
        import rentafija
        from backend.services import pricing
        for k in self.data:
            if k in self.estaban:
                rentafija.inputs[k] = self.previo[k]
            else:
                dict.pop(rentafija.inputs, k, None)
        pricing._index_val_cache.clear()


def _un_bono(ajuste: str, emitido_antes_de: date) -> str:
    """El bono vivo de vencimiento más lejano con ese ajuste, emitido antes
    del corte del backup (su índice base está en la serie cortada)."""
    from backend.services import bond_universe
    hoy = datetime.now().date()
    cands = []
    for code in bond_universe.all_codes():
        o = bond_universe.get(code)
        if (getattr(o, "ajuste_sobre_capital", None) == ajuste
                and o.emision < emitido_antes_de - timedelta(days=30)
                and o.vencimiento > hoy + timedelta(days=90)):
            cands.append((o.vencimiento, code))
    assert cands, f"no hay un bono {ajuste} vivo en el universo"
    return max(cands)[1]


@pytest.fixture()
def backup_viejo(tmp_path, monkeypatch):
    """Un `bcra_data_backup.json` con las series diarias cortadas `DIAS_VIEJO`
    días antes de hoy, en un directorio de trabajo propio: `indices.main()`
    lo lee (y lo reescribe) por ruta relativa, así que el del repo no se toca.
    Y sin red: cualquier pedido de `requests` queda anotado y falla como un
    corte. Devuelve (fecha de corte, pedidos intentados)."""
    import requests

    from backend.services import bond_universe
    bond_universe.ensure_loaded()                      # el universo, con las series de siempre
    corte = datetime.now().date() - timedelta(days=DIAS_VIEJO)
    raw = json.loads((ROOT / "bcra_data_backup.json").read_text(encoding="utf-8"))
    viejo = {}
    for key, txt in raw.items():
        serie = json.loads(txt)
        if key in DIARIAS:
            serie = {f: v for f, v in serie.items() if f[:10] <= corte.isoformat()}
        viejo[key] = json.dumps(serie)
    (tmp_path / "bcra_data_backup.json").write_text(json.dumps(viejo), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    pedidos: list = []

    def _sin_red(self, request, **_k):
        pedidos.append(request.url)
        raise requests.exceptions.ConnectionError("sin red (test)")

    monkeypatch.setattr(requests.Session, "send", _sin_red)
    return corte, pedidos


# ── el entorno ──────────────────────────────────────────────────────────────
def test_el_entorno_de_test_tiene_cer_y_uva_observados_hasta_hoy() -> None:
    import indices
    import rentafija

    assert getattr(indices.main, "_series_al_dia", False), "conftest no envolvió indices.main()"
    assert not getattr(indices.main._original, "_series_al_dia", False)          # una sola envoltura
    assert rentafija.indices.main is indices.main
    assert sum(type(f).__name__ == "_ParcheAlImportar" for f in sys.meta_path) == 1
    hoy = datetime.now().date()
    for key in ("CER", "UVA"):
        idx = list(rentafija.inputs[key].index)
        # "hoy" de cuando se cargaron (un día de margen si la suite cruza la medianoche)
        assert idx[-1] >= hoy - timedelta(days=1), (key, idx[-1])
        assert all(type(d) is date for d in idx[-90:])
        assert [(b - a).days for a, b in zip(idx[-90:], idx[-89:])] == [1] * 89, key   # diaria, sin huecos
        assert rentafija.inputs[key].iloc[-90:, 0].map(math.isfinite).all()


def test_importar_conftest_no_importa_indices_ni_pandas() -> None:
    """Los parches se enganchan cuando el módulo se importa: correr un test
    que no toca bonos no paga los ~2 s de pandas / scipy / matplotlib ni carga
    secrets.txt antes de tiempo."""
    codigo = ("import sys; import tests.conftest as c; "
              "assert 'indices' not in sys.modules and 'pandas' not in sys.modules, sorted(sys.modules); "
              "assert any(type(f).__name__ == '_ParcheAlImportar' for f in sys.meta_path); print('ok')")
    r = subprocess.run([sys.executable, "-c", codigo], cwd=str(ROOT), capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr[-2000:]


@pytest.mark.skipif(_TESTS_CON_RED, reason="TESTS_CON_RED=1: los pedidos reales están permitidos")
def test_la_suite_no_sale_a_la_red_por_el_bcra_ni_por_el_tesoro(monkeypatch) -> None:
    import urllib.request

    import indices
    import requests

    from backend.services import ust

    pedidos: list = []

    def _anota(*a, **_k):
        pedidos.append(a)
        raise OSError("sin red (test)")

    monkeypatch.setattr(requests.Session, "send", _anota)
    monkeypatch.setattr(urllib.request, "urlopen", _anota)
    assert indices.fetch_variable_data_api_v4(30, "2026-11-01", "2026-11-30") is None    # = "error de red"
    assert ust._fetch_treasury() is None
    ust._ensure_loaded()
    assert ust.curve_info().get("fecha") is not None                   # la curva sale de ust_backup.json
    assert pedidos == []


@pytest.mark.skipif(_TESTS_CON_RED, reason="TESTS_CON_RED=1: los pedidos reales están permitidos")
async def test_httpx_no_sale_de_la_maquina(monkeypatch) -> None:
    """El login al broker de /conexion (httpx) salía de verdad en el CI con
    usuario y clave inventados. Ahora un host que no es local falla como un
    corte de red, sin resolver el nombre; lo local (el puente TLS del add-in
    se prueba contra 127.0.0.1) sigue andando."""
    import asyncio
    import socket

    import httpx

    resueltos: list = []
    real = socket.getaddrinfo

    def _getaddrinfo(host, *a, **k):
        resueltos.append(host)
        return real(host, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)
    async with httpx.AsyncClient(base_url="https://broker.example/") as c:
        with pytest.raises(httpx.ConnectError, match="no sale a la red"):
            await c.post("j_spring_security_check", data={"j_username": "u", "j_password": "p"})
    with httpx.Client() as c:
        with pytest.raises(httpx.HTTPError):               # lo que ataja primary_ws.login
            c.get("https://broker.example/")
    assert "broker.example" not in resueltos

    async def _atiende(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    srv = await asyncio.start_server(_atiende, "127.0.0.1", 0)
    try:
        port = srv.sockets[0].getsockname()[1]
        async with httpx.AsyncClient(trust_env=False) as c:
            r = await c.get(f"http://127.0.0.1:{port}/")
        assert r.status_code == 200 and r.text == "ok"
    finally:
        srv.close()
        await srv.wait_closed()


# ── el completado ───────────────────────────────────────────────────────────
def test_con_el_backup_viejo_un_cer_y_un_uva_valuan(backup_viejo) -> None:
    """El caso que dejaba la suite en rojo: backup viejo y BCRA sin responder."""
    import indices
    import rentafija

    from backend.services import pricing

    corte, pedidos = backup_viejo
    hoy = datetime.now().date()
    cer_code, uva_code = _un_bono("CER", corte), _un_bono("UVA", corte)

    # 1) lo que arma indices.py a secas con ese backup: series hasta el corte
    cruda = indices.main._original()
    assert cruda["CER"].index[-1] <= corte and cruda["UVA"].index[-1] <= corte
    with _Inputs(cruda):
        # El CER de (liquidación − 10 ruedas) no está y rentafija no cae a la
        # proyección (para el UVA sí, `uva_sin_publicar`): es lo que le pasa a
        # la app con el BCRA caído más de 10 ruedas. Si esto deja de tirar es
        # que rentafija ya lo resuelve: dar vuelta este assert (y el completado
        # del CER de conftest pasa a ser sólo una red de seguridad).
        with pytest.raises(KeyError):
            pricing._bond_obj_copy(cer_code).generate_cashflows(None)
        # el UVA que rentafija estima para una fecha sin publicar (para comparar abajo)
        estimados = {d: rentafija.uva_sin_publicar(d)
                     for d in (corte + timedelta(days=1), corte + timedelta(days=20), hoy)}

    # 2) lo que arma en la suite: lo mismo, con CER y UVA observados hasta hoy
    data = indices.main()
    if not _TESTS_CON_RED:
        assert pedidos == []                           # ni siquiera lo intentó
    for key in ("CER", "UVA"):
        idx = list(data[key].index)
        assert idx[-1] >= hoy and idx == sorted(set(idx)), key
        assert _iguales(data[key].loc[:cruda[key].index[-1]], cruda[key]), key     # lo publicado no cambia
        assert len(idx) == len(cruda[key]) + (idx[-1] - cruda[key].index[-1]).days  # un valor por día
    # CER: los valores de la proyección del proyecto; UVA: la fórmula de rentafija
    tramo = data["CER"].loc[corte + timedelta(days=1):]
    assert _iguales(tramo, data["cer_proyectado"].loc[tramo.index[0]:tramo.index[-1]])
    for d, v in estimados.items():
        assert data["UVA"].loc[d, "UVA"] == v, d
    assert (data["UVA"]["UVA"].loc[cruda["UVA"].index[-1]:].diff().dropna() >= 0).all()   # empalma sin escalón
    # nada más se toca: el resto de las series es lo que dejó indices.py
    for key in cruda:
        if key not in ("CER", "UVA"):
            assert _iguales(data[key], cruda[key]), key
    # coherente con el proyecto: volver a proyectar desde el CER completado da
    # la misma proyección bit a bit (lo que compara test_proyecciones)
    infl, deva = indices.proyecciones_vigentes()
    _, cer_p, uva_p, a3500_p = indices.armar_proyecciones(
        data["CER"], data["inflamom_observado"], data["a3500"], data["UVA"], infl, deva)
    assert _iguales(cer_p, data["cer_proyectado"]) and _iguales(uva_p, data["uva_proyectado"])
    assert _iguales(a3500_p, data["a3500_proyectado"])

    # 3) y con eso los dos bonos valúan
    with _Inputs(data):
        for code in (cer_code, uva_code):
            m = pricing.compute_metrics(code, "tir", 0.08)
            assert m.get("error") is None, (code, m.get("error"))
            assert math.isfinite(m["precio"]) and m["precio"] > 0, (code, m["precio"])
            assert math.isfinite(m["duration"]) and m["duration"] > 0, code


def test_series_que_ya_llegan_a_hoy_no_se_tocan() -> None:
    """Con el BCRA al día (CI con red, `TESTS_CON_RED=1`) el completado no
    hace nada: se prueba con los datos reales. Y completa sólo lo que falta."""
    import rentafija

    from backend.services import bond_universe

    bond_universe.ensure_loaded()
    data = {k: rentafija.inputs[k] for k in ("CER", "UVA", "cer_proyectado", "uva_proyectado",
                                             "a3500", "tamar", "badlar", "inflamom")}
    ult = max(data["CER"].index[-1], data["UVA"].index[-1])
    completar_series_observadas(data, ult)             # (si una quedó un día atrás de la otra, la empareja)
    antes = dict(data)
    assert completar_series_observadas(data, ult) == {}
    assert completar_series_observadas(data, ult - timedelta(days=30)) == {}     # "hoy" anterior: tampoco recorta
    assert all(data[k] is antes[k] for k in antes)
    # un día más: una fila por serie, el resto intacto (mismos objetos)
    manana = ult + timedelta(days=1)
    hechos = completar_series_observadas(data, manana)
    assert hechos == {"CER": (manana, manana, 1), "UVA": (manana, manana, 1)}
    assert all(data[k] is antes[k] for k in antes if k not in ("CER", "UVA"))
    for k in ("CER", "UVA"):                           # frame nuevo: el original no se mutó
        assert len(data[k]) == len(antes[k]) + 1 and antes[k].index[-1] == ult and data[k].index[-1] == manana
    # sin proyección de dónde sacar el CER no inventa nada
    solo = {"CER": antes["CER"], "UVA": antes["UVA"]}
    assert completar_series_observadas(solo, ult + timedelta(days=5)) == {} and solo["CER"] is antes["CER"]
