"""Curvas · la curva de la regresión en el gráfico (09/12).

Pedido del desk: ver en el gráfico de la pestaña Curvas la curva de la
regresión, que hasta ahora sólo estaba en Gráficos.

  - Es la MISMA regresión NSS de Gráficos (mismos puntos, mismo ajuste).
  - El ajuste es scipy (2 ms en una curva grande, hasta 250 ms en una de 6
    bonos): NO entra al pedido por tick del gráfico (`/graficos/data` con
    nss=0 queda igual). Va aparte (`/curves/regresion`) y NINGÚN pedido lo
    espera: sale la última regresión (o `pendiente` la primera vez) y se
    ajusta de fondo, cediendo el GIL a los paneles en vivo (`pausado`, mismo
    resultado bit a bit). Con tope: a lo sumo un ajuste cada `_REG_TTL_S` por
    curva, compartido por todas las pestañas, nunca más de 1/`_REG_CARGA` del
    tiempo ajustando ni más de `_REG_SIMULT` curvas a la vez.
  - El payload son los 6 parámetros: el cliente dibuja la curva evaluando la
    fórmula (el harness compara la fórmula en JS con `nss.model`).
  - De paso: el gráfico de Curvas se pintaba UNA vez y no seguía los ticks
    (`setData(data, false)` no repinta en uPlot y el flag de zoom quedaba
    prendido desde la creación), y el eje de duration no mostraba valores.
"""
from __future__ import annotations

import asyncio
import json
import math
import shutil
import subprocess
import threading
from pathlib import Path

import numpy as np
import pytest
from httpx import ASGITransport, AsyncClient

from backend.routes import curves as cr
from backend.services import nss

ROOT = Path(__file__).resolve().parent.parent


def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def _fila(code: str, dur: float, tirea: float, mon: str = "ARS") -> dict:
    return {"code": code, "duration": dur, "tirea": tirea, "tna": tirea, "tem": tirea / 12, "moneda": mon,
            "px_calc": 100.0, "price_source": "LA", "price_date": None, "bid": 99.9, "offer": 100.1,
            "tirea_bid": tirea + 0.002, "tirea_offer": tirea - 0.002, "margen_tna": 0.02}


def _curva(n: int = 9, corrimiento: float = 0.0) -> list[dict]:
    """Curva con forma (TIR que baja con la duration) y un poco de ruido fijo."""
    rnd = np.random.default_rng(5)
    out = []
    for i in range(n):
        d = 0.15 + 0.3 * i
        t = 0.27 + 0.07 * math.exp(-d / 0.6) + float(rnd.normal(0, 0.002)) + corrimiento
        out.append(_fila(f"B{i:02d}", d, t))
    return out


@pytest.fixture(autouse=True)
def _memo_limpio():
    cr._REG_MEMO.clear()
    cr._REG_FONDO.clear()
    yield
    cr._REG_MEMO.clear()
    cr._REG_FONDO.clear()


async def _fondo_listo() -> None:
    """Espera los ajustes de fondo en curso."""
    while cr._REG_FONDO:
        await asyncio.gather(*list(cr._REG_FONDO.values()))
        await asyncio.sleep(0)


async def _regresion(ac: AsyncClient, **params) -> dict:
    """La regresión ya ajustada: el primer pedido de una curva contesta
    `pendiente` (nadie espera a scipy) y el siguiente la trae."""
    r = await ac.get("/curves/regresion", params=params)
    assert r.status_code == 200
    if r.json().get("pendiente"):
        await _fondo_listo()
        r = await ac.get("/curves/regresion", params=params)
    return r.json()


def _filas_falsas(monkeypatch, estado: dict) -> None:
    async def fake(curve_key, plazo="24hs", only_quoting=True, leg="native", book=False, fuente="byma"):
        estado["pedidos"] = estado.get("pedidos", 0) + 1
        estado["ultimo"] = (curve_key, plazo, only_quoting, leg, book)
        return [dict(r) for r in estado["filas"]], {}

    monkeypatch.setattr(cr, "_rows_for", fake)


# ── el cuerpo: parámetros o "sin regresión", nunca una excepción ─────────────
def test_cuerpo_de_la_regresion_parametros_y_rango() -> None:
    filas = _curva()
    xs, ys = [r["duration"] for r in filas], [r["tirea"] * 100 for r in filas]
    j = json.loads(cr._regresion_cuerpo(xs, ys))
    assert j["ok"] is True and j["n"] == 9 and j["modelo"] == "nss"
    assert len(j["p"]) == 6 and all(math.isfinite(v) for v in j["p"])
    assert j["x0"] == pytest.approx(min(xs)) and j["x1"] == pytest.approx(max(xs))
    # la curva pasa cerca de los puntos (ruido de 20 bps)
    y = nss.model(np.array(xs), *j["p"])
    assert float(np.max(np.abs(y - np.array(ys)))) < 1.0


def test_cuerpo_sin_regresion_no_tira(monkeypatch) -> None:
    assert json.loads(cr._regresion_cuerpo([0.5, 1.0, 1.5], [30.0, 29.0, 28.0])) == {"ok": False, "n": 3}
    assert json.loads(cr._regresion_cuerpo([], [])) == {"ok": False, "n": 0}
    xs, ys = [0.5, 1.0, 1.5, 2.0, 2.5], [30.0, 29.0, 28.5, 28.2, 28.0]
    # el ajuste no converge
    monkeypatch.setattr(nss, "fit", lambda *a, **k: None)
    assert json.loads(cr._regresion_cuerpo(xs, ys)) == {"ok": False, "n": 5}
    # parámetros no finitos (JSON no los admite y el cliente no los puede dibujar)
    monkeypatch.setattr(nss, "fit", lambda *a, **k: (np.array([1.0, float("nan"), 0, 0, 1, 1]), 0.5, 2.5))
    assert json.loads(cr._regresion_cuerpo(xs, ys)) == {"ok": False, "n": 5}
    monkeypatch.setattr(nss, "fit", lambda *a, **k: (np.array([1.0, float("inf"), 0, 0, 1, 1]), 0.5, 2.5))
    assert json.loads(cr._regresion_cuerpo(xs, ys))["ok"] is False
    # una sola duration
    monkeypatch.setattr(nss, "fit", lambda *a, **k: (np.array([1.0, 0, 0, 0, 1, 1]), 1.0, 1.0))
    assert json.loads(cr._regresion_cuerpo(xs, ys))["ok"] is False

    def revienta(*a, **k):
        raise RuntimeError("scipy")

    monkeypatch.setattr(nss, "fit", revienta)
    assert json.loads(cr._regresion_cuerpo(xs, ys)) == {"ok": False, "n": 5}


# ── HTTP: la misma curva que Gráficos ────────────────────────────────────────
@pytest.mark.asyncio
async def test_regresion_de_curvas_es_la_misma_nss_de_graficos(monkeypatch) -> None:
    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    async with _client() as ac:
        r = await ac.get("/curves/regresion", params={"curve": "lecap"})
        assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
        assert r.json() == {"ok": False, "pendiente": True, "n": 0}   # la primera vez no espera el ajuste
        await _fondo_listo()
        r = await ac.get("/curves/regresion", params={"curve": "lecap"})
        j = r.json()
        assert j["ok"] is True and j["n"] == 9 and len(j["p"]) == 6
        assert len(r.content) < 400                                   # 6 parámetros, no una grilla
        assert est["ultimo"] == ("lecap", "24hs", True, "native", False)   # las filas de la tabla (sin puntas)
        g = (await ac.get("/graficos/data", params={"curve": "lecap"})).json()
        assert len(g["nss"]) == len(g["xs"]) > 9
        esperado = nss.model(np.array(g["xs"]), *j["p"])
        for x, a, b in zip(g["xs"], g["nss"], esperado):
            assert a is not None and j["x0"] <= x <= j["x1"]
            assert a == pytest.approx(float(b), abs=1e-9)
        # el pedido por tick del gráfico de Curvas sigue sin ajuste ni grilla
        g0 = (await ac.get("/graficos/data", params={"curve": "lecap", "nss": "0"})).json()
        assert g0["nss"] == [] and len(g0["xs"]) == 9


@pytest.mark.asyncio
async def test_regresion_pocos_bonos_y_curva_inexistente(monkeypatch) -> None:
    est = {"filas": _curva(3)}
    _filas_falsas(monkeypatch, est)
    async with _client() as ac:
        assert await _regresion(ac, curve="dualfija") == {"ok": False, "n": 3}
        est["filas"] = []
        assert await _regresion(ac, curve="no_existe") == {"ok": False, "n": 0}


# ── el tope: un ajuste por ventana y ningún pedido esperando a scipy ─────────
@pytest.mark.asyncio
async def test_regresion_un_ajuste_por_ventana_y_siempre_de_fondo(monkeypatch) -> None:
    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    ajustes = {"n": 0, "pausado": []}
    fit_real = nss.fit
    soltar = threading.Event()
    soltar.set()

    def contado(xs, ys, *a, **k):
        ajustes["n"] += 1
        ajustes["pausado"].append(k.get("pausado"))
        soltar.wait(10)
        return fit_real(xs, ys, *a, **k)

    monkeypatch.setattr(nss, "fit", contado)
    monkeypatch.setattr(cr, "_REG_CARGA", 0.0)                      # ventana fija: el reloj del test manda
    reloj = {"t": 1000.0}
    monkeypatch.setattr(cr.time, "monotonic", lambda: reloj["t"])
    async with _client() as ac:
        # primera vez: `pendiente` al instante, con el ajuste en vuelo; pedir de nuevo no lanza otro
        soltar.clear()
        for _ in range(3):
            assert (await ac.get("/curves/regresion", params={"curve": "lecap"})).json()["pendiente"] is True
        assert len(cr._REG_FONDO) == 1
        soltar.set()
        await _fondo_listo()
        a = (await ac.get("/curves/regresion", params={"curve": "lecap"})).json()
        assert a["ok"] and ajustes["n"] == 1 and est["pedidos"] == 1
        assert ajustes["pausado"] == [True]                         # cede el GIL a los paneles en vivo
        # el mercado se mueve (cada tick cambia los puntos): dentro de la ventana NO se re-ajusta
        for k in range(1, 8):
            reloj["t"] += 1.0
            est["filas"] = _curva(corrimiento=0.001 * k)
            assert (await ac.get("/curves/regresion", params={"curve": "lecap"})).json() == a
        await _fondo_listo()
        assert ajustes["n"] == 1 and est["pedidos"] == 1            # ni ajuste ni armado de filas
        # otra selección = otra regresión (plazo, pata, sólo con cotización)
        await _regresion(ac, curve="lecap", plazo="CI")
        await _regresion(ac, curve="lecap", leg="ARS")
        await _regresion(ac, curve="lecap", only_quoting="false")
        assert ajustes["n"] == 4 and len(cr._REG_MEMO) == 4
        # vencida la ventana: sale la que hay y se re-ajusta de fondo (UN ajuste, no uno por pedido)
        reloj["t"] += cr._REG_TTL_S
        soltar.clear()
        viejos = [(await ac.get("/curves/regresion", params={"curve": "lecap"})).json() for _ in range(3)]
        assert viejos == [a, a, a] and len(cr._REG_FONDO) == 1
        soltar.set()
        await _fondo_listo()
        assert ajustes["n"] == 5
        c = (await ac.get("/curves/regresion", params={"curve": "lecap"})).json()
        assert c["ok"] and c["p"] != a["p"] and ajustes["n"] == 5   # el siguiente ya trae la nueva
    assert cr._REG_TTL_S >= 5.0                                     # el ajuste no puede ir por tick


@pytest.mark.asyncio
async def test_regresion_un_ajuste_lento_se_repite_menos(monkeypatch) -> None:
    """Nunca más de 1/_REG_CARGA del tiempo ajustando: un ajuste de 250 ms
    (curva de 6 bonos) vuelve a correr, como mucho, cada 25 s."""
    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    reloj = {"t": 500.0}
    monkeypatch.setattr(cr.time, "monotonic", lambda: reloj["t"])
    tardo = {"s": 0.25}
    monkeypatch.setattr(cr, "_regresion_medida", lambda xs, ys: (b'{"ok":false,"n":9}', tardo["s"]))
    async with _client() as ac:
        await _regresion(ac, curve="globales")
        assert cr._REG_MEMO[("globales", "24hs", True, "native")][0] == pytest.approx(500.0 + cr._REG_CARGA * 0.25)
        tardo["s"] = 0.003                                          # uno rápido: la ventana mínima
        await _regresion(ac, curve="corp_hdmep")
        assert cr._REG_MEMO[("corp_hdmep", "24hs", True, "native")][0] == pytest.approx(500.0 + cr._REG_TTL_S)
    assert cr._REG_CARGA >= 50.0


@pytest.mark.asyncio
async def test_regresion_a_lo_sumo_dos_curvas_ajustando_a_la_vez(monkeypatch) -> None:
    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    soltar = threading.Event()
    fit_real = nss.fit

    def frenado(xs, ys, *a, **k):
        soltar.wait(10)
        return fit_real(xs, ys, *a, **k)

    monkeypatch.setattr(nss, "fit", frenado)
    async with _client() as ac:
        for k in ("lecap", "tamar", "globales", "bonares"):
            assert (await ac.get("/curves/regresion", params={"curve": k})).json()["pendiente"] is True
        assert len(cr._REG_FONDO) == cr._REG_SIMULT == 2            # las otras dos esperan su turno
        soltar.set()
        await _fondo_listo()
        assert sorted(k[0] for k in cr._REG_MEMO) == ["lecap", "tamar"]
        # el reintento del cliente las ajusta cuando hay lugar
        assert (await _regresion(ac, curve="globales"))["ok"] and (await _regresion(ac, curve="bonares"))["ok"]


@pytest.mark.asyncio
async def test_regresion_de_fondo_que_falla_deja_la_anterior(monkeypatch) -> None:
    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    monkeypatch.setattr(cr, "_REG_CARGA", 0.0)
    reloj = {"t": 10.0}
    monkeypatch.setattr(cr.time, "monotonic", lambda: reloj["t"])
    async with _client() as ac:
        a = await _regresion(ac, curve="lecap")
        assert a["ok"]
        reloj["t"] += cr._REG_TTL_S + 1

        async def roto(*a, **k):
            raise RuntimeError("sin filas")

        monkeypatch.setattr(cr, "_rows_for", roto)
        assert (await ac.get("/curves/regresion", params={"curve": "lecap"})).json() == a
        await _fondo_listo()                                        # la tarea termina sin excepción suelta
        assert (await ac.get("/curves/regresion", params={"curve": "lecap"})).json() == a
        await _fondo_listo()


def test_ajuste_pausado_da_el_mismo_resultado_bit_a_bit() -> None:
    """El ajuste de fondo cede el GIL cada 1 ms de cálculo (`_modelo_pausado`):
    mismos valores del modelo → mismos parámetros, también en el fallback NS
    de 4-5 bonos y en una curva de 6 que no converge."""
    rnd = np.random.default_rng(3)
    for n in (4, 5, 6, 9, 40):
        xs = sorted(float(v) for v in rnd.uniform(0.2, 6.0, n))
        ys = [10.5 - 3 * math.exp(-x / 2.5) + float(rnd.normal(0, 0.15)) for x in xs]
        a, b = nss._fit_raw(xs, ys, 3.0), nss._fit_raw(xs, ys, 3.0, pausado=True)
        assert (a is None) == (b is None)
        if a is not None:
            assert np.array_equal(a[0], b[0]) and a[1:] == b[1:], n
    # comparte el cache: lo que ajustó Gráficos sirve para Curvas y al revés
    xs = [0.3, 0.8, 1.4, 2.2, 3.1, 4.0, 5.2]
    ys = [9.1, 9.4, 9.8, 10.0, 10.2, 10.25, 10.3]
    assert nss.fit(xs, ys, pausado=True) is nss.fit(xs, ys)
    # el modelo pausado duerme de verdad cuando el cálculo se alarga
    dormidas = []
    f = nss._modelo_pausado()
    real = nss.time.sleep
    nss.time.sleep = lambda s: dormidas.append(s)
    try:
        t0 = nss.time.perf_counter()
        while nss.time.perf_counter() - t0 < 0.02:
            f(np.array([1.0, 2.0]), 10.0, 1.0, 0.0, 0.0, 1.0, 1.0)
    finally:
        nss.time.sleep = real
    assert dormidas and set(dormidas) == {nss._PAUSA_S}


@pytest.mark.asyncio
async def test_regresion_memo_acotado(monkeypatch) -> None:
    est = {"filas": _curva(3)}                                      # sin ajuste: barato
    _filas_falsas(monkeypatch, est)
    monkeypatch.setattr(cr, "_REG_MAX", 8)
    async with _client() as ac:
        for i in range(30):
            await _regresion(ac, curve=f"mix:a{i},b{i}")
    assert len(cr._REG_MEMO) <= 8


# ── la página y el JS ────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_pagina_de_curvas_trae_el_tilde_de_la_regresion() -> None:
    async with _client() as ac:
        html = (await ac.get("/curves", params={"curve": "lecap"})).text
    assert 'data-cv-reg' in html and "regresión NSS" in html
    assert html.index('id="curve-table"') < html.index('data-cv-reg') < html.index('id="curve-chart"')
    t = html[html.index('id="curve-table"'):html.index('id="curve-chart-card"')]
    assert "data-cv-reg" not in t                                   # fuera del swap de la tabla


def test_charts_js_la_regresion_va_aparte_del_pedido_por_tick() -> None:
    js = (ROOT / "backend" / "static" / "js" / "charts.js").read_text(encoding="utf-8")
    bloque = js[js.index("function initCurvaChart()"):js.index("function initGrafMulti()")]
    assert '"/graficos/data?" + s + "&nss=0"' in bloque             # el pedido por tick no ajusta nada
    assert '"/curves/regresion?" + s' in bloque and "REG_MS = 5000" in bloque
    assert "txt === regTxt" in bloque                               # misma regresión: no repinta
    assert "jr.pendiente" in bloque and "regPend++ < 8" in bloque   # primera vez: reintenta, acotado
    assert "regSel === lastSel" in bloque                           # nunca la línea de otra curva
    mk = js[js.index("function mk(el)"):js.index("// ── Curvas: bid / último / offer + what-if")]
    # el gráfico sigue los ticks: con zoom, datos + la ventana del usuario (repinta); sin flag de zoom
    assert "u.setData(data, false);" in mk and 'u.setScale("x", { min: lo, max: hi });' in mk
    assert "st.zoom" not in mk and "size: cfg.compact ? 26 : undefined" not in mk


@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_formula_nss_en_js_igual_a_la_de_python() -> None:
    r = subprocess.run([shutil.which("node"), str(ROOT / "tests" / "curvas_chart_harness.cjs")],
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert r.returncode == 0, r.stderr
    casos = json.loads(r.stdout)["_nss"]
    assert len(casos) >= 4
    for c in casos:
        esperado = nss.model(np.array(c["x"], dtype=np.float64), *c["p"])
        escala = max(1.0, max(abs(v) for v in c["p"]))
        for x, a, b in zip(c["x"], c["y"], esperado):
            # betas grandes que se cancelan amplifican el último bit de exp()
            assert a == pytest.approx(float(b), abs=1e-12 * escala), (c["p"], x)
