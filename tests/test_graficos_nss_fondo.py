"""Gráficos · la regresión NSS en segundo plano (10/12).

`/graficos/data` ajustaba la curva NSS con scipy DENTRO del pedido (cache de
2 s): 4-15 ms cuando converge y 50-280 ms de CPU cuando no — y no depende de
cuántos bonos sean (medido: globales de 6 bonos 210 ms, TAMAR de 6 bonos 6 ms,
corporativos MEP de 158 bonos 10 ms o 280 ms según el ruido del día). Con esa
curva abierta, cada tick tomaba el GIL y frenaba a las demás pantallas
(medido, un tick antes de cada pedido, ms avg · p50 · p95 · p99):

    /graficos/data globales     135,6 · 120,6 · 304,9 · 330,4  →  11,1 ·  9,4 · 24,0 · 28,2
    /graficos/data TAMAR         67,2 ·  28,5 · 220,5 · 420,0  →   5,9 ·  4,3 · 13,2 · 22,6
    /graficos/data LECAP         76,8 ·  62,6 · 227,7 · 360,9  →   7,9 ·  7,0 · 17,6 · 21,5
    /curves/table LECAP con Gráficos abierto en globales
                                 35,1 ·  34,9 ·  72,8 ·  80,3  →   3,0 ·  2,3 ·  6,7 · 10,3

Mismo criterio que la pestaña Curvas desde el 09/12, con la misma maquinaria
(`_REG_MEMO`, `_regresion_de_fondo`, `nss.fit(pausado=True)`):

  - NINGÚN pedido de Gráficos espera a scipy: `/graficos/data`, la tarjeta
    «Curva NSS ajustada», «Estimar @ Duration» y el SVG leen el último ajuste
    del memo y evalúan la fórmula. Vencida la ventana, sale el que hay y se
    re-ajusta de fondo (un ajuste por ventana, tope de carga y de simultáneos).
  - La primera vez de una selección responde sin curva (`nss_pend`) y el
    cliente la vuelve a pedir; esa respuesta no queda en el cache por seq.
  - Con los mismos datos es la MISMA curva que el ajuste directo, bit a bit; y
    lo que se calcula contra la curva (premio de las ★, estimación, tarjeta)
    usa la que se muestra.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
import pytest
from httpx import ASGITransport, AsyncClient

from backend.locale_ar import fmt_num, fmt_pct
from backend.routes import curves as cr
from backend.services import marketdata_store as mds, nss

ROOT = Path(__file__).resolve().parent.parent
LECAP = ("lecap", "24hs", True, "native")          # la clave de la selección de siempre (la de Curvas)


def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def _fila(code: str, dur: float, tirea: float, mon: str = "ARS") -> dict:
    return {"code": code, "duration": dur, "tirea": tirea, "tna": tirea, "tem": tirea / 12, "moneda": mon,
            "px_calc": 100.0, "price_source": "LA", "price_date": None, "bid": 99.9, "offer": 100.1,
            "tirea_bid": tirea + 0.002, "tirea_offer": tirea - 0.002, "margen_tna": 0.02 + dur / 100}


def _curva(n: int = 9, corrimiento: float = 0.0, pref: str = "B") -> list[dict]:
    """Curva con forma (TIR que baja con la duration) y un poco de ruido fijo."""
    rnd = np.random.default_rng(5)
    out = []
    for i in range(n):
        d = 0.15 + 0.3 * i
        t = 0.27 + 0.07 * math.exp(-d / 0.6) + float(rnd.normal(0, 0.002)) + corrimiento
        out.append(_fila(f"{pref}{i:02d}", d, t))
    return out


def _xy(filas: list[dict]) -> tuple[list, list]:
    return [r["duration"] for r in filas], [r["tirea"] * 100.0 for r in filas]


def _directo(filas: list[dict]):
    """El ajuste "de antes": scipy directo sobre los puntos, sin pausas ni cache."""
    return nss._fit_raw(*_xy(filas), 3.0)


@pytest.fixture(autouse=True)
def _memo_limpio():
    cr._REG_MEMO.clear()
    cr._REG_FONDO.clear()
    nss._cache.clear()
    yield
    cr._REG_MEMO.clear()
    cr._REG_FONDO.clear()
    nss._cache.clear()


def _filas_falsas(monkeypatch, estado: dict) -> None:
    """`_rows_for` de mentira: `estado["filas"]` para toda curva, o
    `estado["por_curva"][clave]`. Cuenta los armados."""
    # La app entera se importa ANTES de poner la función de mentira: varios
    # módulos hacen `from backend.routes.curves import _rows_for` y, si se
    # importaran por primera vez con el parche puesto, se quedarían con la de
    # mentira para el resto de la corrida (monkeypatch repone `cr._rows_for`,
    # no esas copias). Pasaba cuando este archivo era el primero en pedirle
    # algo a la app: Total Return de la curva CER devolvía los bonos "B00…".
    import backend.main  # noqa: F401

    async def fake(curve_key, plazo="24hs", only_quoting=True, leg="native", book=False, fuente="byma"):
        estado["pedidos"] = estado.get("pedidos", 0) + 1
        filas = (estado.get("por_curva") or {}).get(curve_key, estado.get("filas") or [])
        return [dict(r) for r in filas], {}

    monkeypatch.setattr(cr, "_rows_for", fake)


def _ajustes_contados(monkeypatch) -> tuple[dict, threading.Event]:
    """`nss.fit` contado y con compuerta: con `soltar` apagado el ajuste queda
    TRABADO en su hilo — un pedido que lo esperara no volvería."""
    cuenta = {"n": 0, "pausado": []}
    soltar = threading.Event()
    soltar.set()
    real = nss.fit

    def contado(xs, ys, *a, **k):
        cuenta["n"] += 1
        cuenta["pausado"].append(k.get("pausado"))
        assert soltar.wait(30)
        return real(xs, ys, *a, **k)

    monkeypatch.setattr(nss, "fit", contado)
    return cuenta, soltar


_TICK = {"n": 0}


def _tick() -> None:
    """Un tick del feed: avanza la seq del store (el cache por seq de
    `/graficos/data` vuelve a armar la respuesta)."""
    _TICK["n"] += 1
    mds.get_store().update_from_md("MERV - XMEV - ZZNSSFONDO - 24hs", {"NV": 1000 + _TICK["n"]})


async def _datos(ac: AsyncClient, **params) -> dict:
    """`/graficos/data` con plazo: si el pedido esperara un ajuste trabado, el
    test falla acá en vez de colgarse."""
    r = await asyncio.wait_for(ac.get("/graficos/data", params=params), 20)
    assert r.status_code == 200, r.text
    return r.json()


async def _con_curva(ac: AsyncClient, **params) -> dict:
    """La respuesta con la regresión ya ajustada (la primera de una selección
    viene sin curva: nadie espera a scipy)."""
    j = await _datos(ac, **params)
    for _ in range(6):
        if not j.get("nss_pend"):
            break
        await cr.regresiones_en_curso()
        j = await _datos(ac, **params)
    assert "nss_pend" not in j
    return j


def _vencer(key: tuple, hace: float = 1.0) -> None:
    hit = cr._REG_MEMO[key]
    cr._REG_MEMO[key] = (time.monotonic() - hace,) + tuple(hit[1:])


# ── las funciones `*_de`: lo mismo que las de siempre, sin ajustar ───────────
def test_nss_de_un_ajuste_ya_hecho_da_lo_mismo_que_ajustando() -> None:
    xs = [0.3, 0.6, 1.0, 1.5, 2.0, 2.8, 3.5, 4.2]
    ys = [40, 38, 36, 34, 33, 32, 31.5, 31]
    f = nss.fit(xs, ys)
    grilla = [0.1, 0.3, 1.234, 4.2, 9.0]
    assert nss.eval_de(f, grilla) == nss.eval_at(xs, ys, grilla)
    assert nss.eval_de(f, grilla)[0] is None and nss.eval_de(f, grilla)[-1] is None     # no extrapola
    assert nss.eval_de(f, []) == []
    assert nss.estimate_de(f, 1.5) == nss.estimate(1.5, xs, ys)
    assert nss.estimate_de(f, 20.0, metric="tem") == nss.estimate(20.0, xs, ys, metric="tem")
    assert nss.eval_clamped_de(f, 99.0) == nss.eval_clamped(99.0, xs, ys)
    assert nss.params_de(f, len(xs)) == nss.params(xs, ys)
    assert nss.sample_de(f) == nss.sample(xs, ys)
    assert nss.level_slope_convex_de(f, 2.0) == nss.level_slope_convex(xs, ys, 2.0)
    # un ajuste desbocado no mete inf / nan en el JSON
    loco = (np.array([1e308, 1e308, 0.0, 0.0, 1.0, 2.0]), 0.5, 2.0)
    assert all(v is None or math.isfinite(v) for v in nss.eval_de(loco, [0.1, 1.0, 1.5]))


def test_clave_del_ajuste_lo_que_cambia_los_puntos() -> None:
    base = cr._reg_clave("lecap", "24hs", True, "native")
    assert base == LECAP                                             # la de /curves/regresion
    assert cr._reg_clave("lecap", "24HS", True, "native", "tirea", None, None, set(), "BYMA") == base
    assert cr._reg_clave("lecap", "ci", True, "native")[1] == "CI"
    otras = [cr._reg_clave("lecap", "24hs", True, "native", **kw) for kw in (
        {"metric": "tem"}, {"metric": "margen"}, {"dmin": 0.5}, {"dmax": 2.0}, {"excl": {"B03"}}, {"fuente": "cafci"})]
    otras += [cr._reg_clave("lecap", "CI", True, "native"), cr._reg_clave("lecap", "24hs", False, "native"),
              cr._reg_clave("lecap", "24hs", True, "ARS"), cr._reg_clave("tamar", "24hs", True, "native")]
    assert len({base, *otras}) == 11
    # los excluidos no dependen del orden en que se tipearon
    assert cr._reg_clave("x", "24hs", True, "native", excl={"A", "B"}) == cr._reg_clave("x", "24hs", True, "native", excl=["B", "A"])
    hash(otras[4])                                                   # sirve de key de dict


def test_regresion_leida_del_cuerpo_ida_y_vuelta_exacta() -> None:
    filas = _curva()
    cuerpo = cr._regresion_cuerpo(*_xy(filas))
    f, n = cr._regresion_leida(cuerpo)
    d = _directo(filas)
    assert n == 9 and f[0] == tuple(float(v) for v in d[0]) and f[1:] == (d[1], d[2])
    assert cr._regresion_leida(b'{"ok":false,"n":3}') == (None, 3)
    assert cr._regresion_leida(b"no es json") == (None, 0)
    assert cr._regresion_leida(b'{"ok":true,"n":5}') == (None, 0)    # cuerpo roto: sin ajuste, no una excepción


# ── /graficos/data: nadie espera a scipy ─────────────────────────────────────
@pytest.mark.asyncio
async def test_graficos_data_nunca_espera_el_ajuste_y_es_la_misma_curva(monkeypatch) -> None:
    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    cuenta, soltar = _ajustes_contados(monkeypatch)
    async with _client() as ac:
        # 1) primera vez, con el ajuste TRABADO: el pedido contesta igual — los puntos, sin curva
        soltar.clear()
        j = await _datos(ac, curve="lecap")
        assert j["nss_pend"] is True and j["nss"] == [] and j["n"] == 9
        assert len(j["xs"]) == 9 and sorted(c for c in j["codes"] if c) == [f"B{i:02d}" for i in range(9)]
        assert j["bid"].count(None) == 0 and set(j["meta"]) == set(j["codes"])        # puntas y tabla, completas
        assert list(cr._REG_FONDO) == [LECAP]                        # el ajuste quedó corriendo de fondo
        # el reintento del cliente: tampoco espera, no lanza otro y no le sirven la respuesta guardada
        j = await _datos(ac, curve="lecap")
        assert j["nss_pend"] is True and len(cr._REG_FONDO) == 1
        soltar.set()
        await cr.regresiones_en_curso()
        j = await _datos(ac, curve="lecap")
        assert "nss_pend" not in j and len(j["nss"]) == len(j["xs"]) > 9             # curva + grilla fina
        assert cuenta == {"n": 1, "pausado": [True]}                 # UN ajuste, cediendo el GIL
        # 2) la MISMA curva que el ajuste directo de antes (scipy sobre esos puntos), bit a bit
        f1 = _directo(est["filas"])
        assert j["nss"] == nss.eval_de(f1, j["xs"])
        assert cr._REG_MEMO[LECAP][2][0] == tuple(float(v) for v in f1[0])
        # 3) vencida la ventana, con el re-ajuste TRABADO: sale la curva que hay, sobre los puntos de ahora
        _vencer(LECAP)
        soltar.clear()
        est["filas"] = _curva(corrimiento=0.01)
        _tick()
        j = await _datos(ac, curve="lecap")
        assert "nss_pend" not in j and j["nss"] == nss.eval_de(f1, j["xs"])
        nuevos = sorted(r["tirea"] * 100 for r in est["filas"])
        assert sorted(v for v in j["ars"] if v is not None) == pytest.approx(nuevos)  # los puntos sí son los nuevos
        assert list(cr._REG_FONDO) == [LECAP]
        for _ in range(3):                                           # más ticks mientras ajusta: ni esperan ni lanzan otro
            _tick()
            assert (await _datos(ac, curve="lecap"))["nss"] == nss.eval_de(f1, j["xs"])
        assert len(cr._REG_FONDO) == 1
        soltar.set()
        await cr.regresiones_en_curso()
        assert cuenta["n"] == 2                                      # uno solo por la ventana vencida
        _tick()
        j = await _datos(ac, curve="lecap")
        f2 = _directo(est["filas"])
        assert j["nss"] == nss.eval_de(f2, j["xs"]) and not np.array_equal(f1[0], f2[0])
        assert cuenta["n"] == 2                                      # el pedido siguiente ya la encontró lista


@pytest.mark.asyncio
async def test_un_ajuste_por_ventana_los_ticks_no_ajustan(monkeypatch) -> None:
    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    cuenta, _soltar = _ajustes_contados(monkeypatch)
    monkeypatch.setattr(cr, "_REG_CARGA", 0.0)                       # ventana fija: manda el reloj del test
    reloj = {"t": 1000.0}
    monkeypatch.setattr(cr.time, "monotonic", lambda: reloj["t"])
    async with _client() as ac:
        a = await _con_curva(ac, curve="lecap")
        f1 = cr._REG_MEMO[LECAP][2]
        assert cuenta["n"] == 1
        # el mercado se mueve cada segundo: dentro de la ventana la curva es la del ajuste vigente
        for k in range(1, 8):
            reloj["t"] += 1.0
            est["filas"] = _curva(corrimiento=0.001 * k)
            _tick()
            j = await _datos(ac, curve="lecap")
            assert j["nss"] == nss.eval_de(f1, j["xs"]) and j["ars"] != a["ars"]
        await cr.regresiones_en_curso()
        assert cuenta["n"] == 1 and not cr._REG_FONDO
        # vencida: el pedido que la encuentra vencida lleva la vieja y lanza UN re-ajuste
        reloj["t"] += cr._REG_TTL_S
        _tick()
        j = await _datos(ac, curve="lecap")
        assert j["nss"] == nss.eval_de(f1, j["xs"])
        await cr.regresiones_en_curso()
        assert cuenta["n"] == 2
        _tick()
        j = await _datos(ac, curve="lecap")
        f2 = cr._REG_MEMO[LECAP][2]
        assert f2 != f1 and j["nss"] == nss.eval_de(f2, j["xs"]) and cuenta["n"] == 2
        # un ajuste caro se repite menos: nunca más de 1/_REG_CARGA del tiempo ajustando
        monkeypatch.setattr(cr, "_REG_CARGA", 100.0)
        monkeypatch.setattr(cr, "_regresion_medida", lambda xs, ys: (cr._regresion_cuerpo(xs, ys), 0.25))
        reloj["t"] += cr._REG_TTL_S
        _tick()
        await _datos(ac, curve="lecap")
        await cr.regresiones_en_curso()
        assert cr._REG_MEMO[LECAP][0] == pytest.approx(reloj["t"] + 25.0)
    assert cr._REG_TTL_S >= 5.0 and cr._REG_CARGA >= 50.0           # el ajuste no puede ir por tick


def test_la_ventana_se_mide_en_cpu_del_ajuste_no_en_reloj(monkeypatch) -> None:
    """El ajuste pausado duerme 2 ms por cada 1 de cálculo: con el reloj, la
    ventana de un ajuste caro salía el triple de larga que la carga real."""
    def dormilon(xs, ys):
        time.sleep(0.15)
        return b'{"ok":false,"n":0}'

    monkeypatch.setattr(cr, "_regresion_cuerpo", dormilon)
    cuerpo, dt = cr._regresion_medida([], [])
    assert cuerpo == b'{"ok":false,"n":0}'
    if hasattr(time, "thread_time"):
        assert dt < 0.1                                              # dormir no es carga


@pytest.mark.asyncio
async def test_la_clave_separa_filtros_y_comparte_con_curvas(monkeypatch) -> None:
    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    cuenta, _soltar = _ajustes_contados(monkeypatch)
    # Acá se cuenta UN ajuste por selección: la ventana no puede vencer a mitad del test. Con la
    # real (10 s) y nueve ajustes pausados, un runner lento tardaba más que la ventana, la primera
    # selección se re-ajustaba y la cuenta daba 10 (CI de macOS, 13/12). La ventana tiene su test.
    monkeypatch.setattr(cr, "_REG_TTL_S", 3600.0)
    async with _client() as ac:
        a = await _con_curva(ac, curve="lecap")
        # la pestaña Curvas, misma curva: usa ESE ajuste (no hay otro) y da la misma línea
        r = (await ac.get("/curves/regresion", params={"curve": "lecap"})).json()
        assert r["ok"] and cuenta["n"] == 1
        assert a["nss"] == nss.eval_de((tuple(r["p"]), r["x0"], r["x1"]), a["xs"])
        # cada filtro que cambia los puntos es otra regresión
        for extra in ({"metric": "tem"}, {"metric": "margen"}, {"dmin": "0,5"}, {"dmax": "2"}, {"exclude": "B03"},
                      {"plazo": "CI"}, {"leg": "ARS"}, {"only_quoting": "false"}):
            j = await _con_curva(ac, curve="lecap", **extra)
            assert len(j["nss"]) == len(j["xs"])
        assert cuenta["n"] == 9 and len(cr._REG_MEMO) == 9
        tem = cr._REG_MEMO[cr._reg_clave("lecap", "24hs", True, "native", "tem")][2]
        assert tem[0] != cr._REG_MEMO[LECAP][2][0]                   # ajustada en SU métrica
        corta = cr._REG_MEMO[cr._reg_clave("lecap", "24hs", True, "native", dmax=2.0)]
        assert corta[3] == 7 and corta[2][2] <= 2.0                  # sólo los bonos del tramo
        # lo mismo escrito distinto no ajusta de nuevo
        await _datos(ac, curve="lecap", exclude=" b03 ")
        await _datos(ac, curve="lecap", plazo="24hs", metric="TIREA", fuente="byma")
        await cr.regresiones_en_curso()
        assert cuenta["n"] == 9


@pytest.mark.asyncio
async def test_comparaciones_cada_curva_su_ajuste_con_tope_de_simultaneos(monkeypatch) -> None:
    curvas = {"lecap": _curva(9), "tamar": _curva(7, 0.01, "T"), "cer": _curva(8, -0.02, "C"), "bonares": _curva(6, 0.03, "A")}
    est = {"por_curva": curvas}
    _filas_falsas(monkeypatch, est)
    cuenta, soltar = _ajustes_contados(monkeypatch)
    q = {"curve": "lecap", "curve2": "tamar,cer,bonares"}
    async with _client() as ac:
        soltar.clear()
        j = await _datos(ac, **q)
        assert j["nss_pend"] is True and j["nss"] == [] and [c["nss"] for c in j["cmps"]] == [[], [], []]
        assert [c["codes"].count(None) < len(c["codes"]) for c in j["cmps"]] == [True, True, True]   # los puntos, todos
        assert len(cr._REG_FONDO) == cr._REG_SIMULT == 2             # las otras dos esperan su turno
        soltar.set()
        await cr.regresiones_en_curso()
        j = await _datos(ac, **q)                                    # el reintento: las dos primeras ya están
        assert j["nss_pend"] is True and len(j["nss"]) == len(j["xs"])
        assert [len(c["nss"]) == len(j["xs"]) for c in j["cmps"]] == [True, False, False]
        await cr.regresiones_en_curso()
        j = await _datos(ac, **q)
        assert "nss_pend" not in j and cuenta["n"] == 4
        assert j["nss"] == nss.eval_de(_directo(curvas["lecap"]), j["xs"])
        for c, k in zip(j["cmps"], ("tamar", "cer", "bonares")):     # cada una con SU regresión, recortada a su rango
            assert c["nss"] == nss.eval_de(_directo(curvas[k]), j["xs"])
            assert c["nss"].count(None) > 0 and len(c["vals"]) == len(j["xs"])


@pytest.mark.asyncio
async def test_pocos_bonos_no_tienen_regresion_ni_quedan_pendientes(monkeypatch) -> None:
    est = {"por_curva": {"lecap": _curva(3), "tamar": _curva(9, 0.01, "T")}}
    _filas_falsas(monkeypatch, est)
    cuenta, _soltar = _ajustes_contados(monkeypatch)
    async with _client() as ac:
        j = await _datos(ac, curve="lecap")
        assert j["n"] == 3 and j["nss"] == [] and "nss_pend" not in j and not cr._REG_FONDO and cuenta["n"] == 0
        j = await _con_curva(ac, curve="lecap", curve2="tamar")      # la comparación sí tiene con qué
        assert j["nss"] == [] and len(j["cmps"][0]["nss"]) == len(j["xs"]) and cuenta["n"] == 1
        j = await _datos(ac, curve="no_existe")
        assert j["n"] == 0 and j["nss"] == [] and "nss_pend" not in j
        # nss=0 (el gráfico de Curvas): ni regresión ni memo
        cr._REG_MEMO.clear()
        j = await _datos(ac, curve="tamar", nss="0")
        assert j["nss"] == [] and "nss_pend" not in j and len(j["xs"]) == 9 and not cr._REG_MEMO and not cr._REG_FONDO


@pytest.mark.asyncio
async def test_un_ajuste_que_no_converge_no_es_pendiente(monkeypatch) -> None:
    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    monkeypatch.setattr(nss, "fit", lambda *a, **k: None)
    async with _client() as ac:
        j = await _datos(ac, curve="lecap")
        assert j["nss_pend"] is True
        await cr.regresiones_en_curso()
        j = await _datos(ac, curve="lecap")
        assert "nss_pend" not in j and j["nss"] == [] and len(j["xs"]) == 9          # sin curva y sin insistir
        assert cr._REG_MEMO[LECAP][2] is None and cr._REG_MEMO[LECAP][3] == 9


@pytest.mark.asyncio
async def test_un_ajuste_muy_viejo_es_como_la_primera_vez(monkeypatch) -> None:
    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    cuenta, soltar = _ajustes_contados(monkeypatch)
    async with _client() as ac:
        a = await _con_curva(ac, curve="lecap")
        # vencida hace un rato (alguien lo está mirando, con el respaldo de 30 s): sale la que hay
        _vencer(LECAP, cr._REG_VIEJA_S - 10)
        _tick()
        j = await _datos(ac, curve="lecap")
        assert j["nss"] == a["nss"]
        await cr.regresiones_en_curso()
        # vencida hace MUCHO (nadie lo miraba): no se dibuja una curva de hace rato sobre los puntos de ahora
        _vencer(LECAP, cr._REG_VIEJA_S + 10)
        soltar.clear()                                               # el re-ajuste queda trabado: nadie lo espera
        _tick()
        j = await _datos(ac, curve="lecap")
        assert j["nss_pend"] is True and j["nss"] == [] and len(cr._REG_FONDO) == 1
        r = await asyncio.wait_for(ac.get("/graficos/nss", params={"curve": "lecap"}), 20)
        assert "data-nss-pend" in r.text and "β0" not in r.text
        e = await asyncio.wait_for(ac.get("/graficos/estimate", params={"curve": "lecap", "duration": "1"}), 20)
        assert "data-nss-pend" in e.text and "TIR (TIREA)" not in e.text
        soltar.set()
        await cr.regresiones_en_curso()
        assert "nss_pend" not in await _datos(ac, curve="lecap") and cuenta["n"] == 3
    assert 30.0 < cr._REG_VIEJA_S                                    # más que el respaldo de 30 s del cliente


@pytest.mark.asyncio
async def test_la_respuesta_sin_curva_no_queda_en_el_cache_por_seq(monkeypatch) -> None:
    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    async with _client() as ac:
        r1 = await ac.get("/graficos/data", params={"curve": "lecap"})
        assert r1.json()["nss_pend"] is True
        await cr.regresiones_en_curso()
        # misma URL, misma seq, sin esperar los 2 s del cache: la respuesta se arma de nuevo, con la curva
        r2 = await ac.get("/graficos/data", params={"curve": "lecap"})
        assert "nss_pend" not in r2.json() and len(r2.json()["nss"]) > 9
        armados = est["pedidos"]
        r3 = await ac.get("/graficos/data", params={"curve": "lecap"})
        assert r3.content == r2.content and est["pedidos"] == armados                # ésta sí se comparte
        assert r3.headers.get("x-seq-cache") == "hit" and r2.headers.get("etag") == r3.headers.get("etag")
        r4 = await ac.get("/graficos/data", params={"curve": "lecap"}, headers={"If-None-Match": r3.headers["etag"]})
        assert r4.status_code == 304


def test_seq_cached_respeta_la_marca_de_respuesta_provisoria() -> None:
    """`sin_cache_seq` en la respuesta: sale tal cual y no se guarda."""
    from types import SimpleNamespace

    from fastapi.responses import JSONResponse

    from backend.cache_seq import seq_cached

    llamadas = {"n": 0}

    @seq_cached(ttl=60.0)
    async def handler(request):
        llamadas["n"] += 1
        resp = JSONResponse({"n": llamadas["n"]})
        if llamadas["n"] <= 2:
            resp.sin_cache_seq = True
        return resp

    req = SimpleNamespace(scope={"path": "/x-prov"}, query_params="", headers={}, url=SimpleNamespace(path="/x-prov"),
                          state=SimpleNamespace())

    async def correr():
        cuerpos = [json.loads((await handler(req)).body)["n"] for _ in range(5)]
        return cuerpos

    assert asyncio.run(correr()) == [1, 2, 3, 3, 3]                  # las provisorias se re-arman; la definitiva se cachea


# ── tarjetas: «Curva NSS ajustada» y «Estimar @ Duration» ────────────────────
@pytest.mark.asyncio
async def test_tarjetas_leen_el_ajuste_del_memo_y_se_repiden_solas(monkeypatch) -> None:
    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    cuenta, soltar = _ajustes_contados(monkeypatch)
    async with _client() as ac:
        # sin ajuste todavía (trabado): las dos tarjetas contestan "ajustando" y se vuelven a pedir solas
        soltar.clear()
        r = await asyncio.wait_for(ac.get("/graficos/nss", params={"curve": "lecap"}), 20)
        assert r.status_code == 200 and "Ajustando la curva…" in r.text and "β0" not in r.text
        assert 'hx-get="/graficos/nss?curve=lecap&amp;intento=1"' in r.text
        assert 'hx-trigger="load delay:300ms"' in r.text and 'hx-target="#grafico-nss"' in r.text
        e = await asyncio.wait_for(ac.get("/graficos/estimate", params={"curve": "lecap", "duration": "1,5"}), 20)
        assert "Ajustando la curva para estimar…" in e.text and "TIR (TIREA)" not in e.text
        assert 'hx-get="/graficos/estimate?curve=lecap&amp;duration=1%2C5&amp;intento=1"' in e.text
        assert 'hx-target="#grafico-estimate"' in e.text and len(cr._REG_FONDO) == 1
        # los reintentos siguientes esperan más y, al octavo, queda el cartel con Reintentar (sin loop)
        r = await ac.get("/graficos/nss", params={"curve": "lecap", "intento": "1"})
        assert "intento=2" in r.text and 'load delay:700ms' in r.text
        r = await ac.get("/graficos/nss", params={"curve": "lecap", "intento": "8"})
        assert "hx-trigger" not in r.text and "Reintentar" in r.text and 'hx-get="/graficos/nss?curve=lecap"' in r.text
        e = await ac.get("/graficos/estimate", params={"curve": "lecap", "duration": "1,5", "intento": "8"})
        assert "hx-trigger" not in e.text and "Reintentar" in e.text
        # lo que tipea el usuario vuelve codificado en la URL del reintento, nunca como HTML
        x = await ac.get("/graficos/nss", params={"curve": "lecap", "exclude": '"><script>alert(1)</script>'})
        assert "<script>" not in x.text and "%3Cscript%3E" in x.text
        # el form manda "sólo con cotización" dos veces (oculto + tilde): el reintento las conserva en orden
        y = await ac.get("/graficos/nss", params=[("curve", "tamar"), ("only_quoting", "false"), ("only_quoting", "true")])
        assert 'hx-get="/graficos/nss?curve=tamar&amp;only_quoting=false&amp;only_quoting=true&amp;intento=1"' in y.text
        assert len(cr._REG_FONDO) == cr._REG_SIMULT                  # con el tope lleno, la de TAMAR espera su turno
        soltar.set()
        await cr.regresiones_en_curso()
        armados, ajustes = est["pedidos"], cuenta["n"]
        # con el ajuste: los números de la curva que muestra el gráfico (los del ajuste directo)
        p = nss.params_de(_directo(est["filas"]), 9)
        r = await ac.get("/graficos/nss", params={"curve": "lecap"})
        assert "Curva NSS ajustada" in r.text and "9 bonos" in r.text and "data-nss-pend" not in r.text
        for v in (p["b0"], p["b1"], p["t1"], p["t2"]):
            assert f"<b>{fmt_num(v, 3)}</b>" in r.text
        esperado = nss.estimate_de(_directo(est["filas"]), 1.5)
        e = await ac.get("/graficos/estimate", params={"curve": "lecap", "duration": "1,5"})
        assert "Estimación NSS @ Duration 1,50" in e.text and fmt_pct(esperado["tirea"], 2) in e.text
        assert fmt_pct(esperado["tnas"]["90"], 2) in e.text
        assert est["pedidos"] == armados and cuenta["n"] == ajustes  # ni arman filas ni ajustan
        # coherencia: los puntos se mueven dentro de la ventana → la estimación sigue contra la curva que se ve
        est["filas"] = _curva(corrimiento=0.05)
        e2 = await ac.get("/graficos/estimate", params={"curve": "lecap", "duration": "1,5"})
        assert e2.text == e.text and cuenta["n"] == ajustes
        # en margen no es un yield: sólo el valor de la curva
        m0 = await ac.get("/graficos/estimate", params={"curve": "lecap", "duration": "1,0", "metric": "margen"})
        assert "data-nss-pend" in m0.text
        await cr.regresiones_en_curso()
        m1 = await ac.get("/graficos/estimate", params={"curve": "lecap", "duration": "1,0", "metric": "margen"})
        assert "Margen NSS @ Duration 1,00" in m1.text and "Margen TNA estimado" in m1.text
        # sin duration no hay nada que estimar (ni se lanza un ajuste)
        vacio = await ac.get("/graficos/estimate", params={"curve": "tamar", "duration": ""})
        assert vacio.text.strip() == "" and cr._reg_clave("tamar", "24hs", True, "native") not in cr._REG_MEMO


@pytest.mark.asyncio
async def test_tarjetas_con_pocos_bonos_o_sin_convergencia(monkeypatch) -> None:
    est = {"filas": _curva(3)}
    _filas_falsas(monkeypatch, est)
    async with _client() as ac:
        await ac.get("/graficos/nss", params={"curve": "lecap"})
        await cr.regresiones_en_curso()
        r = await ac.get("/graficos/nss", params={"curve": "lecap"})
        assert "Hacen falta ≥4 bonos" in r.text and "(3 disponibles)" in r.text
        e = await ac.get("/graficos/estimate", params={"curve": "lecap", "duration": "1"})
        assert "No se pudo estimar (hacen falta ≥4 bonos" in e.text
        est["filas"] = _curva(9)
        monkeypatch.setattr(nss, "fit", lambda *a, **k: None)
        await ac.get("/graficos/estimate", params={"curve": "tamar", "duration": "1"})
        await cr.regresiones_en_curso()
        e = await ac.get("/graficos/estimate", params={"curve": "tamar", "duration": "1"})
        assert "no convergió para esta nube de 9 puntos" in e.text


@pytest.mark.asyncio
async def test_svg_usa_el_ajuste_del_memo(monkeypatch) -> None:
    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    cuenta, _soltar = _ajustes_contados(monkeypatch)
    async with _client() as ac:
        r = await ac.get("/graficos/svg", params={"curve": "lecap"})
        assert r.status_code == 200 and "9 bonos" in r.text and "regresión NSS" not in r.text
        await cr.regresiones_en_curso()
        r = await ac.get("/graficos/svg", params={"curve": "lecap"})
        assert "regresión NSS" in r.text and re.search(r'<path d="M [\d.]+,[\d.]+ L ', r.text)
        assert cuenta["n"] == 1 and list(cr._REG_MEMO) == [LECAP]    # el mismo ajuste que Curvas y Gráficos


# ── la maquinaria: memo acotado, tareas de otro loop, fallos ─────────────────
@pytest.mark.asyncio
async def test_memo_acotado_con_filtros_tipeados(monkeypatch) -> None:
    est = {"filas": _curva(4)}                                       # 4 bonos: ajuste NS, barato
    _filas_falsas(monkeypatch, est)
    monkeypatch.setattr(cr, "_REG_MAX", 8)
    async with _client() as ac:
        for i in range(30):
            await _datos(ac, curve="lecap", exclude=f"ZZ{i}")
            await cr.regresiones_en_curso()
    assert 0 < len(cr._REG_MEMO) <= 8


@pytest.mark.asyncio
async def test_tareas_de_otro_event_loop_no_ocupan_el_tope(monkeypatch) -> None:
    """La suite arma un loop por test: una tarea que quedó de un loop anterior
    no puede dejar el tope de simultáneos lleno para siempre."""
    class Huerfana:
        def done(self) -> bool:
            return False

        def get_loop(self):
            return object()

    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    cr._REG_FONDO[("x",)] = Huerfana()
    cr._REG_FONDO[("y",)] = Huerfana()
    async with _client() as ac:
        j = await _con_curva(ac, curve="lecap")
        assert len(j["nss"]) == len(j["xs"]) and not cr._REG_FONDO


@pytest.mark.asyncio
async def test_un_re_ajuste_que_falla_deja_la_curva_anterior(monkeypatch) -> None:
    est = {"filas": _curva()}
    _filas_falsas(monkeypatch, est)
    async with _client() as ac:
        a = await _con_curva(ac, curve="lecap")
        _vencer(LECAP)

        def revienta(xs, ys):
            raise RuntimeError("scipy")

        monkeypatch.setattr(cr, "_regresion_medida", revienta)
        _tick()
        assert (await _datos(ac, curve="lecap"))["nss"] == a["nss"]
        await cr.regresiones_en_curso()                              # la tarea termina sin excepción suelta
        _tick()
        assert (await _datos(ac, curve="lecap"))["nss"] == a["nss"]
        await cr.regresiones_en_curso()


# ── con el store de verdad: los puntos del pedido son los del ajuste ─────────
@pytest.mark.asyncio
async def test_http_con_precios_sembrados_misma_curva_que_el_ajuste_directo(monkeypatch) -> None:
    from backend.services import bond_universe, curves, pricing, symbols as syms

    bond_universe.ensure_loaded()
    pricing._curve_metrics_err_cache.clear()
    codes = curves.build_curve_codes().get("lecap") or []
    for i, c in enumerate(codes):                                    # precios a una TIR con forma (32 % → 27 %)
        try:
            m = pricing.compute_metrics(c, "tir", 0.32 - 0.05 * i / max(1, len(codes) - 1), include_cashflows=False)
            px = m.get("precio_mercado_pct")
        except Exception:  # noqa: BLE001 — una ficha que no valúa queda sin precio
            px = None
        if px is not None and px == px and px > 0:
            mds.get_store().update_from_md(syms.md_symbol(c, "24hs"), {"LA": {"price": round(float(px), 4)}, "NV": 2e5})
    ajustados: list = []
    real = cr._regresion_medida

    def espia(xs, ys):
        ajustados.append((list(xs), list(ys)))
        return real(xs, ys)

    monkeypatch.setattr(cr, "_regresion_medida", espia)
    q = {"curve": "lecap"}
    async with _client() as ac:
        j = await _datos(ac, **q)
        if j["n"] < 4:
            pytest.skip("LECAP sin bonos suficientes")
        assert j["nss_pend"] is True
        j = await _con_curva(ac, **q)
        # el ajuste se hizo con los puntos que armó el pedido (los que se ven) …
        xs, ys = ajustados[0]
        puntos = sorted((x, a if a is not None else u) for x, c, a, u in zip(j["xs"], j["codes"], j["ars"], j["usd"]) if c)
        assert sorted(zip(xs, ys)) == puntos and len(ajustados) == 1
        # … y la curva del payload es la del ajuste directo de antes sobre esos puntos, bit a bit
        f = nss._fit_raw(xs, ys, 3.0)
        assert f is not None and j["nss"] == nss.eval_de(f, j["xs"])
        assert any(v is not None for v in j["nss"])
        # la pestaña Curvas arma los mismos puntos por su lado (filas sin puntas): misma regresión
        de_graficos = cr._REG_MEMO[LECAP][1]
        cr._REG_MEMO.clear()
        nss._cache.clear()
        assert (await ac.get("/curves/regresion", params=q)).json()["pendiente"] is True
        await cr.regresiones_en_curso()
        assert cr._REG_MEMO[LECAP][1] == de_graficos and len(ajustados) == 2 and ajustados[1] == ajustados[0]


# ── la página y el JS ────────────────────────────────────────────────────────
def test_charts_js_maneja_la_curva_pendiente_sin_loop() -> None:
    js = (ROOT / "backend" / "static" / "js" / "charts.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    g = js[js.index("function initGraficos()"):js.index("function errorCarga(")]
    assert "NSS_PEND_MAX = 8" in g and "NSS_PEND_MS = [300, 700]" in g
    assert "if (nssPendN >= NSS_PEND_MAX) return;" in g             # tope: no hay loop
    assert "if (recreate) { recrearPend = true; nssPendN = 0; }" in g   # otra selección: la cuenta arranca de cero
    assert "if (nssPendT) { clearTimeout(nssPendT); nssPendT = null; }" in g
    assert "document.hidden" in g[g.index("function nssPendiente("):g.index("function load(")]
    loc = js[js.index("function getData(curve, plazo, fuente)"):js.index("function scan(root)")]
    assert "if (d && d.nss_pend) delete cache[key];" in loc and "(intento || 0) < 4" in loc


@pytest.fixture(scope="module")
def casos_js() -> dict:
    if shutil.which("node") is None:
        pytest.skip("node no disponible")
    r = subprocess.run([shutil.which("node"), str(ROOT / "tests" / "auditoria_0912_front_harness.cjs")],
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    return json.loads(r.stdout)


@pytest.mark.parametrize("caso", [
    # el gráfico grande sin curva todavía: dibuja, avisa, vuelve a pedir y para
    "gn_sin_curva_dibuja_los_puntos", "gn_cartel_ajustando", "gn_estrella_sin_premio_contra_la_curva",
    "gn_reintenta_a_los_300", "gn_despues_cada_700", "gn_llega_la_curva", "gn_estrella_con_premio_contra_la_curva",
    "gn_con_curva_no_insiste", "gn_tope_de_reintentos", "gn_tick_pendiente_no_reinsiste", "gn_tick_trae_la_curva",
    "gn_otra_seleccion_insiste_de_nuevo", "gn_cambio_cancela_el_reintento", "gn_oculta_no_pide",
    "gn_sin_puntos_no_reintenta",
    # ubicación en la curva (YAS / Comparador)
    "gn_locate_sin_curva_dibuja", "gn_locate_vuelve_a_pedir", "gn_locate_con_curva", "gn_locate_con_curva_no_insiste",
    "gn_locate_tope", "gn_locate_caja_reemplazada_no_pide",
])
def test_cliente_con_la_curva_pendiente(casos_js, caso) -> None:
    assert casos_js.get(caso) is True, casos_js.get(caso)
