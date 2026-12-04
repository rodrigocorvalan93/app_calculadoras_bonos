"""Duration de Macaulay, duration modificada, convexidad y average life (04/12).

Pedido del desk: distinguir Macaulay (Dur) de la modificada (MD), sumar la
average life y la convexidad en YAS, en el Comparador y en los tickets de
rentafija, verificado contra la aproximación de la variación de precio

    ΔP/P ≈ −MD·Δy + ½·Conv·Δy²        (y = TIREA, Δy en fracción)

Con P(y) = Σ CF_i · (1+y)^(−t_i):

    D   = Σ t_i·PV_i / P                       Macaulay (años)
    MD  = −(1/P)·dP/dy   = D / (1+y)           modificada
    C   =  (1/P)·d²P/dy² = Σ t_i·(t_i+1)·PV_i / (P·(1+y)²)
    AL  = Σ t_i·K_i / Σ K_i                    (K = amortización)

`rentafija.calcula_convexity` existía con otra fórmula (t² en vez de t·(t+1) y
dividida dos veces por (1+y)²; su comentario decía "parece falso") y nadie la
usaba. Acá se prueba que MD y C son las derivadas del precio EXACTO de
rentafija y cuánto erra la aproximación a ±50 / ±100 / ±200 bps.

Eficiencia: la convexidad y la average life se calculan sólo con `sens=True`
(YAS, Comparador, ticket). Las filas de Curvas / Mercado piden una métrica por
precio y por tick: ahí sólo se suma la MD, que es una división.
"""
from __future__ import annotations

import math
import re
from datetime import date

import numpy as np
import pandas as pd
import pytest
from httpx import ASGITransport, AsyncClient

import rentafija
from backend.services import bond_universe, curves, pricing

H = 1e-4          # paso de la derivada numérica


def _cf(settle: date, filas):
    """filas = [(años, total, amortización)] → frame con las columnas de rentafija."""
    fechas = [date.fromordinal(settle.toordinal() + round(t * 365)) for t, _tot, _k in filas]
    return pd.DataFrame({"Fechas": fechas, "FechaPago": fechas,
                         "Total": [tot for _t, tot, _k in filas],
                         "Amortización": [k for _t, _tot, k in filas]})


# ── fórmulas cerradas ────────────────────────────────────────────────────────
def test_bullet_formulas_cerradas():
    s = date(2026, 12, 4)
    for t, y in ((1.0, 0.30), (2.0, 0.08), (10.0, 0.05), (0.25, 0.45)):
        d, md, cx, al = rentafija.sensibilidades_de_flujos(_cf(s, [(t, 130.0, 100.0)]), s, y)
        t_ex = round(t * 365) / 365.0
        assert d == pytest.approx(t_ex, rel=1e-12) and al == pytest.approx(t_ex, rel=1e-12)
        assert md == pytest.approx(t_ex / (1 + y), rel=1e-12)
        assert cx == pytest.approx(t_ex * (t_ex + 1) / (1 + y) ** 2, rel=1e-12)
    # el bullet a 1 año al 30 %: 1·2 / 1,3² = 1,183 (la fórmula vieja daba 1 / 1,3⁵ = 0,27)
    _d, _md, cx, _al = rentafija.sensibilidades_de_flujos(_cf(s, [(1.0, 130.0, 100.0)]), s, 0.30)
    assert cx == pytest.approx(2 / 1.69, rel=1e-12) and cx > 1.0


def test_dos_flujos_a_mano_y_modo_rapido():
    s, y = date(2026, 12, 4), 0.10
    cf = _cf(s, [(1.0, 60.0, 50.0), (2.0, 55.0, 50.0)])
    pv1, pv2 = 60 / 1.1, 55 / 1.21
    p = pv1 + pv2
    d, md, cx, al = rentafija.sensibilidades_de_flujos(cf, s, y)
    assert d == pytest.approx((pv1 * 1 + pv2 * 2) / p, rel=1e-12)
    assert md == pytest.approx(d / 1.1, rel=1e-12)
    assert cx == pytest.approx((pv1 * 2 + pv2 * 6) / (p * 1.21), rel=1e-12)
    assert al == pytest.approx(1.5, rel=1e-12)                 # mitad del capital al año 1, mitad al 2
    # modo rápido (filas de Curvas / Mercado): sólo D y MD, idénticas bit a bit
    d2, md2, cx2, al2 = rentafija.sensibilidades_de_flujos(cf, s, y, completo=False)
    assert (d2, md2) == (d, md) and math.isnan(cx2) and math.isnan(al2)
    # sin capital por cobrar no hay average life (y no un 0/0: rentafija sube los RuntimeWarning a error)
    solo_interes = _cf(s, [(0.5, 5.0, 0.0), (1.0, 5.0, 0.0)])
    assert math.isnan(rentafija.sensibilidades_de_flujos(solo_interes, s, y)[3])
    # una tasa compleja (así sale a veces del solver) usa su parte real
    assert rentafija.sensibilidades_de_flujos(cf, s, complex(0.10, 0.0)) == (d, md, cx, al)


# ── contra el precio exacto de rentafija ─────────────────────────────────────
def _muestra(por_curva: int = 4):
    """Unos bonos de CADA curva (y todos los soberanos en dólares): cubre
    bullets, amortizables, CER / UVA, DLK, floaters y duales."""
    bond_universe.ensure_loaded()
    cc = curves.build_curve_codes()
    out: list = []
    for k, cs in sorted(cc.items()):
        cs = list(cs or [])
        tomar = cs if k in ("globales", "bonares") else cs[:: max(1, len(cs) // por_curva)][:por_curva]
        out += [(k, c) for c in tomar]
    return list(dict.fromkeys(out))


def _tir_plausible(code: str) -> float:
    from backend.tools import bench_tick
    return bench_tick._tir_objetivo(code)


def _px(code: str, y: float) -> dict:
    m = pricing.compute_metrics(code, "tir", y, include_cashflows=False, sens=True)
    if m.get("error"):
        raise RuntimeError(m["error"])
    return m


def test_md_y_convexidad_son_las_derivadas_del_precio_exacto():
    verificados, familias = 0, set()
    peor = {"md": 0.0, "cx": 0.0}
    for curva, code in _muestra():
        y0 = _tir_plausible(code)
        try:
            m0 = _px(code, y0)
            p0, pu, pd_ = m0["precio"], _px(code, y0 + H)["precio"], _px(code, y0 - H)["precio"]
        except Exception:  # noqa: BLE001 — vencido, o un CER sin serie en un entorno sin BCRA
            continue
        d, md, cx, al = m0["duration"], m0["mduration"], m0["convexity"], m0["average_life"]
        if not all(map(math.isfinite, (p0, d, md, cx))) or p0 <= 0:
            continue
        assert md == pytest.approx(d / (1 + y0), rel=1e-12), code            # MD = Macaulay / (1 + TIREA)
        md_num = -(pu - pd_) / (2 * H * p0)                                   # −(1/P)·dP/dy
        cx_num = (pu - 2 * p0 + pd_) / (H * H * p0)                           #  (1/P)·d²P/dy²
        assert md == pytest.approx(md_num, rel=2e-5, abs=1e-9), (code, md, md_num)
        if cx_num > 1e-2:
            assert cx == pytest.approx(cx_num, rel=2e-3), (code, cx, cx_num)
            peor["cx"] = max(peor["cx"], abs(cx / cx_num - 1))
        peor["md"] = max(peor["md"], abs(md / md_num - 1) if md_num else 0.0)
        assert 0 < md < d and cx > 0, code
        if math.isfinite(al):
            assert al > 0, code
        verificados += 1
        familias.add(curva)
    assert verificados >= 25 and len(familias) >= 5, (verificados, sorted(familias))
    assert peor["md"] < 2e-5 and peor["cx"] < 2e-3, peor


def test_aproximacion_de_la_variacion_de_precio():
    """ΔP/P ≈ −MD·Δy + ½·Conv·Δy² contra el precio exacto: con la convexidad el
    error cae un orden de magnitud. Medido sobre los 564 bonos del universo
    (liq. 12/11/2026): a ±100 bps, 57 bps de error sólo con MD → 2,7 bps con
    convexidad en el peor caso (un CER largo); a ±200 bps, 240 → 23 bps."""
    n = 0
    for _curva, code in _muestra():
        y0 = _tir_plausible(code)
        try:
            m0 = _px(code, y0)
        except Exception:  # noqa: BLE001
            continue
        p0, md, cx = m0["precio"], m0["mduration"], m0["convexity"]
        if not all(map(math.isfinite, (p0, md, cx))) or p0 <= 0:
            continue
        for dy in (-0.02, -0.01, -0.005, 0.005, 0.01, 0.02):
            try:
                exacto = _px(code, y0 + dy)["precio"] / p0 - 1.0
            except Exception:  # noqa: BLE001
                continue
            a1 = -md * dy
            a2 = a1 + 0.5 * cx * dy * dy
            e1, e2 = abs(exacto - a1), abs(exacto - a2)
            assert e2 <= 0.15 * e1 + 2e-7, (code, dy, exacto, a1, a2)        # la convexidad corrige ≥ 85 % del error
            assert e2 <= (4e-4 if abs(dy) <= 0.01 else 3e-3), (code, dy, e2)  # ≤ 4 bps a ±100, ≤ 30 bps a ±200
            # el término de convexidad siempre suma: el precio exacto queda por encima de la recta
            assert exacto >= a1 - 2e-9, (code, dy)
        n += 1
    assert n >= 25, n


# ── pricing: lo que ya había no cambia; lo nuevo es opcional ─────────────────
def _un_hard_dollar() -> str:
    bond_universe.ensure_loaded()
    for c in ("GD30C", "AL30D", "GD35C"):
        if bond_universe.get(c) is not None:
            return c
    pytest.skip("sin soberanos en dólares en especies.py")


def test_compute_metrics_duration_igual_que_siempre_y_sens_opcional():
    code = _un_hard_dollar()
    a = pricing.compute_metrics(code, "tir", 0.10, include_cashflows=False)
    b = pricing.compute_metrics(code, "tir", 0.10, include_cashflows=False, sens=True)
    # la duration de siempre, bit a bit, con y sin el flag
    obj = pricing._bond_obj_copy(code)
    obj.calcula_precio(0.10, pricing._safe_settle(None))
    assert a["duration"] == b["duration"] == obj.calcula_duration(0.10, pricing._safe_settle(None))
    assert a["mduration"] == b["mduration"] == a["duration"] / 1.10
    assert a["precio"] == b["precio"] and a["tirea"] == b["tirea"] and a["paridad"] == b["paridad"]
    # sin el flag no se pagan la convexidad ni la average life
    assert math.isnan(a["convexity"]) and math.isnan(a["average_life"])
    assert b["convexity"] > 0 and b["average_life"] > 0
    assert b["average_life"] >= b["duration"]                  # el capital llega después que el "centro" de los flujos
    # el camino de las filas de Curvas / Mercado: MD sí (una división), el resto no
    m = pricing.metrics_for_market_price(code, 60.0)
    assert m["mduration"] == pytest.approx(m["duration"] / (1 + m["tirea"]), rel=1e-12)
    assert math.isnan(m["convexity"]) and math.isnan(m["average_life"])
    # el default de un cálculo fallido trae las claves
    assert {"mduration", "convexity", "average_life"} <= set(pricing.NAN_METRICS)


def test_sens_no_muta_los_flujos_compartidos():
    code = _un_hard_dollar()
    settle = pricing._safe_settle(None)
    obj = pricing._bond_obj_copy(code)
    obj.calcula_precio(0.10, settle)
    antes = obj.cashflow_cpn.copy(deep=True)
    pricing._sens_desde_cashflows(obj, 0.10)
    pricing._sens_desde_cashflows(obj, 0.10, completo=False)
    pd.testing.assert_frame_equal(obj.cashflow_cpn, antes)
    assert obj.duration > 0 and obj.modified_duration > 0 and obj.convexity > 0 and obj.average_life > 0


# ── rentafija: métodos sueltos y tickets (bymaapi) ───────────────────────────
def test_rentafija_metodos_y_tickets():
    code = _un_hard_dollar()
    settle = pricing._safe_settle(None)
    obj = pricing._bond_obj_copy(code)
    y = 0.10
    sens = obj.calcula_sensibilidades(y, settle)
    assert sens["duration"] == obj.calcula_duration(y, settle)                # bit a bit
    assert sens["modified_duration"] == obj.calcula_modified_duration(y, settle)
    assert sens["average_life"] == pytest.approx(obj.calcula_average_life(settle), rel=1e-12)
    assert obj.calcula_convexity(y, settle) == sens["convexity"]
    # `_flujos_generados=True` reutiliza los flujos recién generados: mismos números
    obj.calcula_precio(y, settle)
    assert obj.calcula_sensibilidades(y, settle, _flujos_generados=True) == sens
    # la convexidad corregida ES la segunda derivada del precio de rentafija
    def dirty(t):
        o = pricing._bond_obj_copy(code)
        o.calcula_precio(t, settle)
        return float(o.precio)
    p0, pu, pd_ = dirty(y), dirty(y + H), dirty(y - H)
    assert sens["convexity"] == pytest.approx((pu - 2 * p0 + pd_) / (H * H * p0), rel=2e-3)
    assert sens["modified_duration"] == pytest.approx(-(pu - pd_) / (2 * H * p0), rel=2e-5)

    # tickets: las filas de siempre, con los mismos valores, y las tres nuevas después de Duration
    for armar in (lambda o: o.genera_ticket(0.60, 1_000_000, settle),      # rentafija: precio en fracción del VN
                  lambda o: o.genera_ticket_tir(y, 1_000_000, settle),
                  lambda o: o.genera_ticket_tna(0.0976, 1_000_000, settle)):
        o = pricing._bond_obj_copy(code)
        t = armar(o)
        filas = list(t.index)
        i = filas.index("Duration")
        assert filas[i:i + 5] == ["Duration", "Modified Duration", "Convexity", "Average Life", "Valor Residual"]
        assert filas[:3] == ["Nombre", "Vencimiento:", "Fecha Liquidación"] and "Calificación" in filas
        tir = float(o.tirea)
        ref = pricing._bond_obj_copy(code)
        esperado = ref.calcula_sensibilidades(tir, settle)
        assert t.loc["Duration", "Valores"] == f"{round(esperado['duration'], 4)}"
        assert t.loc["Modified Duration", "Valores"] == f"{round(esperado['modified_duration'], 4)}"
        assert t.loc["Convexity", "Valores"] == f"{round(esperado['convexity'], 4)}"
        assert t.loc["Average Life", "Valores"] == f"{round(esperado['average_life'], 4)}"
        assert float(t.loc["Modified Duration", "Valores"]) < float(t.loc["Duration", "Valores"])


# ── HTTP: YAS y Comparador ───────────────────────────────────────────────────
def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def _num(txt: str) -> float:
    return float(txt.replace(".", "").replace(",", "."))


@pytest.mark.asyncio
async def test_http_yas_muestra_las_cuatro_medidas_y_la_variacion_de_precio():
    code = _un_hard_dollar()
    m = pricing.compute_metrics(code, "tir", 0.10, sens=True)
    async with _client() as ac:
        r = await ac.post("/yas/recompute", data={"code": code, "mode": "tir", "value": "0,10"})
    assert r.status_code == 200
    plano = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text))

    def valor(etiqueta: str) -> float:
        mm = re.search(re.escape(etiqueta) + r"\s+(-?[\d\.]+,\d+)", plano)
        assert mm, (etiqueta, plano[:300])
        return _num(mm.group(1))

    assert valor("Duration Macaulay") == pytest.approx(m["duration"], abs=6e-5)
    assert valor("Mod. Duration MD") == pytest.approx(m["mduration"], abs=6e-5)
    assert valor("Convexidad") == pytest.approx(m["convexity"], abs=6e-5)
    assert valor("Average life años") == pytest.approx(m["average_life"], abs=6e-5)
    # Δ precio con la TIREA +100 y −100 bps = −MD·Δy + ½·Conv·Δy², en ese orden
    mm = re.search(r"TIREA \+100 / −100 bps\s+(-[\d\.]+,\d+) %\s*/\s*\+([\d\.]+,\d+) %", plano)
    assert mm, plano[:600]
    baja = (-m["mduration"] * 0.01 + 0.5 * m["convexity"] * 1e-4) * 100
    sube = (m["mduration"] * 0.01 + 0.5 * m["convexity"] * 1e-4) * 100
    assert _num(mm.group(1)) == pytest.approx(baja, abs=6e-3) and _num(mm.group(2)) == pytest.approx(sube, abs=6e-3)
    assert sube > -baja > 0                                     # la convexidad juega a favor en las dos puntas
    # y esa aproximación está a pocos bps del precio exacto de rentafija
    exacto = pricing.compute_metrics(code, "tir", 0.11)["precio"] / m["precio"] - 1
    assert baja / 100 == pytest.approx(exacto, abs=4e-4)
    # el ticket las lleva también (compacto: Dur y MD; completo: las cuatro)
    assert "Mod. Duration (MD)" in r.text and "Average life" in r.text and "metrics-sens" in r.text


@pytest.mark.asyncio
async def test_http_comparador_filas_y_diferencias():
    bond_universe.ensure_loaded()
    par = [c for c in ("GD30C", "GD35C", "GD41C", "AL30D", "AL35D") if bond_universe.get(c) is not None][:2]
    if len(par) < 2:
        pytest.skip("sin dos soberanos en dólares")
    a, b = par
    ma = pricing.compute_metrics(a, "tir", 0.10, include_cashflows=False, sens=True)
    mb = pricing.compute_metrics(b, "tir", 0.10, include_cashflows=False, sens=True)
    async with _client() as ac:
        r = await ac.get(f"/comparador/result?a={a}&b={b}&mode=tir&val_a=0,10&val_b=0,10")
    assert r.status_code == 200
    plano = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text))
    for etiqueta, k in (("Duration Macaulay", "duration"), ("Mod. Duration MD", "mduration"),
                        ("Convexidad", "convexity"), ("Average life", "average_life")):
        mm = re.search(re.escape(etiqueta) + r"\s+(-?[\d\.]+,\d+)\s+(-?[\d\.]+,\d+)\s+(-?[\d\.]+,\d+)", plano)
        assert mm, (etiqueta, plano[:400])
        va, vb, dif = (_num(x) for x in mm.groups())
        assert va == pytest.approx(ma[k], abs=6e-3) and vb == pytest.approx(mb[k], abs=6e-3), etiqueta
        assert dif == pytest.approx(mb[k] - ma[k], abs=6e-3), etiqueta


def test_numpy_no_emite_warnings_en_el_camino_rapido():
    """rentafija sube los RuntimeWarning a error: las cuatro medidas no pueden emitir ninguno."""
    s = date(2026, 12, 4)
    with np.errstate(all="raise"):
        rentafija.sensibilidades_de_flujos(_cf(s, [(0.01, 100.0, 100.0)]), s, 0.0)
        rentafija.sensibilidades_de_flujos(_cf(s, [(30.0, 1e-9, 0.0)]), s, 0.5)
