"""Diseño de Portafolio — cartera teórica (sólo superuser, 13/12).

Pedido del desk: armar una cartera en una tabla (bonos por código o nombre,
acciones, plazo fijo / caución / cheque / pagaré), dimensionar cada línea por
peso, VN o monto, y que la app levante el precio y devuelva valuación, TIR y
duration del flujo combinado, riesgo, cashflow y composición. Con la
posibilidad de guardar la cartera.

Acá queda fijado:
- las reglas de tamaño (peso / VN / monto, con y sin patrimonio);
- las fórmulas de las colocaciones a devengamiento;
- los shocks de tasa contra una revaluación independiente, los saltos del
  dólar y del CER, y la concentración;
- una línea sola da la TIR y la duration de la calculadora, también por la
  pata en pesos de un bono en dólares y con precio o tipo de cambio a mano;
- el valor por precio (VN × precio) coincide con el del flujo (VN × valor
  presente a la TIR);
- guardar / abrir / borrar por usuario, partir de un fondo, y que la pestaña
  y todas sus rutas son sólo del superuser.

Los bonos se eligen de las curvas en el momento (un ticker fijo vence).
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List

import numpy as np
import pytest
from httpx import ASGITransport, AsyncClient
from scipy.optimize import brentq

from backend.config import settings
from backend.services import auth, bond_universe, curves, patas, positions, pricing
from backend.services import cashflow_fondo as cff
from backend.services import marketdata_store as mds
from backend.services import portafolio as pfm
from backend.services import portafolios as store
from backend.services import symbols as syms

CCL, MEP = 1400.0, 1450.0


def _settle():
    s = pricing.settlement_date_str("24hs")
    return s, datetime.strptime(s, "%d/%m/%Y").date()


def _fl(mon: str, dias: List[int], renta: List[float], amort: List[float], sd: date) -> Dict[str, Any]:
    pago = np.array([sd.toordinal() + d for d in dias], dtype=np.int64)
    rb, ab = np.array(renta, dtype=float), np.array(amort, dtype=float)
    return {"error": None, "moneda": mon, "kind": "", "fin": None, "indice": "", "pago": pago, "cupon": pago,
            "rb": rb, "ab": ab, "rp": rb, "ap": ab, "fuera": np.zeros(len(dias), dtype=bool)}


# ── sanear lo que manda el navegador ─────────────────────────────────────────
def test_normalizar_sanea_tipos_y_limites() -> None:
    spec = pfm.normalizar({
        "nombre": "  Mi   cartera\n\t<b>x</b> ", "base": "EUR", "plazo": "ci", "pn": "10.000.000,50", "ccl": "-3", "mep": "abc",
        "lineas": [
            {"k": "m", "code": "  al30\x00 ", "u": "vn", "x": "1.000.000", "px": "82.393,93"},
            {"k": "pf", "mon": "USB", "vto": "2027-03-15", "ini": "15/01/2027", "tna": "32,5", "u": "monto", "x": 5e8},
            {"k": "raro", "u": "kilos", "x": "nan", "px": float("inf"), "mon": "BTC", "vto": "ayer", "tna": True},
            "no soy un dict", {"k": "otro", "nombre": "Caja", "cat": "Liquidez", "x": "0"},
        ]})
    assert spec["nombre"] == "Mi cartera <b>x</b>" and spec["base"] == "ARS" and spec["plazo"] == "CI"
    assert spec["pn"] == pytest.approx(10000000.5) and spec["ccl"] is None and spec["mep"] is None
    a, b, c, d, e = spec["lineas"]
    assert a["code"] == "al30" and a["u"] == "vn" and a["x"] == 1e6 and a["px"] == pytest.approx(82393.93)
    assert b["k"] == "pf" and b["mon"] == "USB" and b["vto"] == date(2027, 3, 15) and b["ini"] == date(2027, 1, 15)
    assert b["tna"] == 32.5 and b["x"] == 5e8
    # lo que no se entiende cae al default y a "sin dato": nunca un tipo raro adentro
    assert c == dict(c, k="m", u="pct", x=None, px=None, mon="ARS", vto=None, tna=None)
    assert d["k"] == "m" and pfm.linea_vacia(d) and e["cat"] == "Liquidez" and e["x"] is None
    # ida y vuelta por JSON (lo que se guarda): fechas ISO, y normalizar lo que se guardó da lo mismo
    ida = pfm.a_json(spec)
    assert json.loads(json.dumps(ida))["lineas"][1]["vto"] == "2027-03-15"
    assert pfm.normalizar(ida) == spec
    for malo in (None, [], "x", {"lineas": "no"}, {"lineas": [{}] * (pfm.MAX_LINEAS + 1)}):
        with pytest.raises(pfm.PortafolioError):
            pfm.normalizar(malo)
    assert len(pfm.normalizar({"lineas": [{}] * pfm.MAX_LINEAS})["lineas"]) == pfm.MAX_LINEAS


# ── colocaciones a devengamiento ─────────────────────────────────────────────
def test_colocaciones_formulas() -> None:
    sd = date(2027, 1, 4)                                   # lunes
    vto = date(2027, 4, 5)                                  # lunes, 91 días
    # cheque / pagaré: descuento a interés simple; se cobra 1 al vencimiento
    for k in ("chq", "pag"):
        s = pfm.sintetico(k, "ARS", vto, 38.0, sd)
        assert s["error"] is None and s["dias"] == 91 and s["pago"] == vto
        assert s["pu"] == pytest.approx(1.0 / (1.0 + 0.38 * 91 / 365.0), rel=1e-15) and s["final"] == 1.0
        assert s["tir"] == pytest.approx((1.0 + 0.38 * 91 / 365.0) ** (365.0 / 91) - 1.0, rel=1e-14)
        fl = s["fl"]
        assert fl["moneda"] == "ARS" and fl["pago"].tolist() == [vto.toordinal()] and fl["rb"][0] == 0.0 and fl["ab"][0] == 1.0
        # la TIR es la del flujo contra el precio: el motor del cashflow la reproduce
        t = (fl["pago"] - sd.toordinal()) / 365.0
        assert cff.tir(t, fl["rb"] + fl["ab"], s["pu"]) == pytest.approx(s["tir"], abs=1e-12)
    # plazo fijo / caución que arranca en la liquidación: precio 1, cobra capital + interés
    for k in ("pf", "cau"):
        s = pfm.sintetico(k, "USB", vto, 32.0, sd)
        assert s["pu"] == 1.0 and s["final"] == pytest.approx(1.0 + 0.32 * 91 / 365.0, rel=1e-15)
        assert s["fl"]["moneda"] == "USB" and s["fl"]["rb"][0] == pytest.approx(0.32 * 91 / 365.0) and s["fl"]["ab"][0] == 1.0
        assert s["tir"] == pytest.approx((1.0 + 0.32 * 91 / 365.0) ** (365.0 / 91) - 1.0, rel=1e-14)
    # uno que ya venía corriendo: el precio trae lo devengado y la TIR es la del plazo que queda
    ini = sd - timedelta(days=30)
    s = pfm.sintetico("pf", "ARS", vto, 32.0, sd, ini)
    assert s["pu"] == pytest.approx(1.0 + 0.32 * 30 / 365.0) and s["final"] == pytest.approx(1.0 + 0.32 * 121 / 365.0)
    assert s["tir"] == pytest.approx((s["final"] / s["pu"]) ** (365.0 / 91) - 1.0, rel=1e-14)
    assert pfm.sintetico("pf", "ARS", vto, 32.0, sd, sd + timedelta(days=5))["pu"] == 1.0        # un inicio futuro no devenga
    # vencimiento en sábado: se cobra el hábil siguiente; el monto es el del vencimiento
    sab = date(2027, 4, 3)
    assert sab.weekday() == 5
    s = pfm.sintetico("chq", "ARS", sab, 38.0, sd)
    assert s["pago"] > sab and s["pago"].weekday() < 5 and s["dias"] == (s["pago"] - sd).days
    assert s["pu"] == pytest.approx(1.0 / (1.0 + 0.38 * 89 / 365.0))
    assert s["tir"] == pytest.approx((1.0 / s["pu"]) ** (365.0 / s["dias"]) - 1.0, rel=1e-14)
    # tasa cero y errores con motivo
    assert pfm.sintetico("cau", "ARS", vto, 0.0, sd)["tir"] == 0.0
    assert "vencimiento" in pfm.sintetico("pf", "ARS", None, 30.0, sd)["error"]
    assert "tasa" in pfm.sintetico("pf", "ARS", vto, None, sd)["error"]
    assert "vence antes" in pfm.sintetico("pf", "ARS", sd, 30.0, sd)["error"]
    assert "rango" in pfm.sintetico("chq", "ARS", vto, 1e9, sd)["error"]
    assert pfm.sintetico("zzz", "ARS", vto, 30.0, sd)["error"]


def test_medidas_de_una_linea_son_las_del_flujo() -> None:
    sd = date(2027, 1, 4)
    fl = _fl("ARS", [180, 365, 730], [0.10, 0.10, 0.10], [0.0, 0.5, 0.5], sd)
    m = pfm.medidas_linea(fl, 0.25, sd)
    t = (fl["pago"] - sd.toordinal()) / 365.0
    ref = cff.medidas(t, fl["rb"], fl["ab"], m["pv"])
    assert ref["tir"] == pytest.approx(0.25, abs=1e-10)
    for k in ("dur", "md", "conv", "al"):
        assert m[k] == pytest.approx(ref[k], rel=1e-9), k
    assert pfm.medidas_linea(fl, None, sd)["dur"] is None and pfm.medidas_linea(fl, None, sd)["al"] == pytest.approx(ref["al"])


# ── tamaño: peso / VN / monto ────────────────────────────────────────────────
def _lin(u: str, x: Any, pu: Any = 2.0) -> Dict[str, Any]:
    return {"u": u, "x": x, "pu": pu}


def test_tamano_con_patrimonio() -> None:
    ls = [_lin("pct", 20.0), _lin("vn", 100.0, 3.0), _lin("monto", 500.0), _lin("pct", None), _lin("vn", 10.0, None)]
    d = pfm.dimensionar(ls, 10000.0)
    assert d["total"] == 10000.0 and d["con_pn"] and not d["base100"] and d["pct_sum"] == 20.0
    assert ls[0]["monto"] == 2000.0 and ls[0]["vn"] == 1000.0 and ls[0]["peso"] == 0.20
    assert ls[1]["monto"] == 300.0 and ls[1]["vn"] == 100.0 and ls[1]["peso"] == 0.03
    assert ls[2]["monto"] == 500.0 and ls[2]["vn"] == 250.0 and ls[2]["peso"] == 0.05
    assert ls[3]["monto"] is None and ls[3]["peso"] is None          # sin tamaño cargado
    assert ls[4]["monto"] is None and ls[4]["vn"] == 10.0            # VN sin precio: no hay monto
    assert d["invertido"] == 2800.0 and d["liquidez"] == 7200.0
    # pide más que el patrimonio: liquidez negativa, sin inventar nada
    ls = [_lin("pct", 80.0), _lin("monto", 4000.0)]
    d = pfm.dimensionar(ls, 10000.0)
    assert d["invertido"] == 12000.0 and d["liquidez"] == -2000.0 and ls[1]["peso"] == 0.4


def test_tamano_sin_patrimonio() -> None:
    # sólo montos / VN: el total es la suma y los pesos cierran en 100
    ls = [_lin("vn", 100.0, 3.0), _lin("monto", 700.0)]
    d = pfm.dimensionar(ls, None)
    assert d["total"] == 1000.0 and d["liquidez"] == 0.0 and not d["con_pn"] and d["pct_sum"] is None
    assert [l["peso"] for l in ls] == [0.3, 0.7]
    # pesos + montos: el total que hace cerrar las cuentas (fijos ÷ (1 − Σ pesos))
    ls = [_lin("pct", 30.0), _lin("pct", 20.0), _lin("monto", 500.0)]
    d = pfm.dimensionar(ls, None)
    assert d["total"] == pytest.approx(1000.0) and ls[0]["monto"] == pytest.approx(300.0) and ls[1]["monto"] == pytest.approx(200.0)
    assert sum(l["peso"] for l in ls) == pytest.approx(1.0) and d["liquidez"] == 0.0 and not d["base100"]
    # todo por peso: base 100 y lo que falta para 100 es liquidez
    ls = [_lin("pct", 50.0), _lin("pct", 30.0)]
    d = pfm.dimensionar(ls, None)
    assert d["base100"] and d["total"] == 100.0 and [l["monto"] for l in ls] == [50.0, 30.0] and d["liquidez"] == pytest.approx(20.0)
    # pesos que ya suman 100 y encima montos: no se puede resolver sin patrimonio, y lo dice
    ls = [_lin("pct", 100.0), _lin("monto", 500.0)]
    d = pfm.dimensionar(ls, None)
    assert d["total"] is None and "patrimonio" in d["aviso"] and ls[0]["monto"] is None and ls[1]["monto"] == 500.0
    assert pfm.dimensionar([], None)["total"] is None and pfm.dimensionar([_lin("pct", -5.0)], 100.0)["invertido"] == 0.0


# ── riesgo ───────────────────────────────────────────────────────────────────
def test_shocks_con_revaluacion_exacta() -> None:
    sd = date(2027, 1, 4)
    items = [
        {"fl": _fl("ARS", [90, 365], [0.05, 0.05], [0.0, 1.0], sd), "vn": 1e6, "tir": 0.30, "a_base": 1.0, "bucket": "ars_fija"},
        {"fl": _fl("ARS", [200, 900], [0.02, 0.02], [0.5, 0.5], sd), "vn": 5e5, "tir": 0.09, "a_base": 1.0, "bucket": "cer"},
        {"fl": _fl("USB", [180, 1800], [0.04, 0.04], [0.0, 1.0], sd), "vn": 1e3, "tir": 0.11, "a_base": 1450.0, "bucket": "usd"},
        {"fl": _fl("USD", [365], [0.0], [1.0], sd), "vn": 2e3, "tir": 0.10, "a_base": 1400.0, "bucket": "usd"},
        {"fl": _fl("ARS", [365], [0.0], [1.0], sd), "vn": 1e6, "tir": None, "a_base": 1.0, "bucket": "ars_fija"},   # sin TIR: no entra
    ]

    def valor(it: Dict[str, Any], dy: float = 0.0) -> float:
        fl = it["fl"]
        return sum(x * it["vn"] * it["a_base"] * (1 + it["tir"] + dy) ** (-(o - sd.toordinal()) / 365.0)
                   for x, o in zip((fl["rb"] + fl["ab"]).tolist(), fl["pago"].tolist()))

    denom = 5.0e6
    sh = pfm.shocks(items, sd, denom)
    assert sh["bps"] == list(pfm.SHOCKS_BPS) and [f["key"] for f in sh["filas"]] == ["ars_fija", "cer", "usd"]
    por = {f["key"]: f for f in sh["filas"]}
    grupos = {"ars_fija": items[:1], "cer": items[1:2], "usd": items[2:4]}
    for key, its in grupos.items():
        f = por[key]
        v0 = sum(valor(it) for it in its)
        assert f["valor"] == pytest.approx(v0, rel=1e-12) and f["n"] == len(its) and f["pct"] == pytest.approx(v0 / denom)
        for j, bps in enumerate(sh["bps"]):
            esperado = sum(valor(it, bps / 1e4) for it in its) - v0
            assert f["deltas"][j] == pytest.approx(esperado, rel=1e-10)
            assert f["deltas_pct"][j] == pytest.approx(esperado / denom, rel=1e-10)
            assert f["deltas_propio"][j] == pytest.approx(esperado / v0, rel=1e-10)
        # MD y DV01 = la derivada exacta (contra una diferencia central bien chica)
        h = 1e-6
        deriv = -sum(valor(it, h) - valor(it, -h) for it in its) / (2 * h)
        assert f["md"] == pytest.approx(deriv / v0, rel=1e-6) and f["dv01"] == pytest.approx(deriv * 1e-4, rel=1e-6)
    tot = sh["total"]
    assert tot["valor"] == pytest.approx(sum(f["valor"] for f in sh["filas"])) and tot["n"] == 4
    assert tot["dv01"] == pytest.approx(sum(f["dv01"] for f in sh["filas"]))
    assert tot["deltas"] == pytest.approx([sum(f["deltas"][j] for f in sh["filas"]) for j in range(len(sh["bps"]))])
    # la convexidad se ve: bajar tasas suma más de lo que resta subirlas
    assert tot["deltas"][0] > -tot["deltas"][-1] > 0
    assert pfm.shocks([], sd, denom) == {"bps": list(pfm.SHOCKS_BPS), "filas": [], "total": None}


def test_saltos_del_dolar_y_del_cer() -> None:
    ls = [{"monto": 300.0, "expo": "fin"}, {"monto": 200.0, "expo": "ofi"}, {"monto": 100.0, "expo": "cer"},
          {"monto": 250.0, "expo": "pesos"}, {"monto": 50.0, "expo": ""}, {"monto": None, "expo": "fin"}]
    fin, ofi, cer = pfm.saltos(ls, "ARS", 1000.0)
    assert fin["peso"] == pytest.approx(0.30) and fin["delta"] == pytest.approx(0.030)       # lo que paga dólares vale 10 % más en pesos
    assert ofi["peso"] == pytest.approx(0.20) and ofi["delta"] == pytest.approx(0.020)
    assert cer["peso"] == pytest.approx(0.10) and cer["delta"] == pytest.approx(0.010)
    # con base en dólares el financiero pega al revés: lo que vale pesos vale 1/1,1 en dólares
    fin, ofi, cer = pfm.saltos(ls, "USB", 1000.0)
    assert fin["peso"] == pytest.approx(0.55) and fin["delta"] == pytest.approx(0.55 * (1 / 1.1 - 1))
    assert ofi["delta"] == pytest.approx(0.020) and cer["delta"] == pytest.approx(0.010)
    assert pfm.saltos(ls, "ARS", None) == []


def test_concentracion_y_composicion() -> None:
    ls = [{"rotulo": "A", "monto": 500.0, "emisor": "Tesoro"}, {"rotulo": "B", "monto": 300.0, "emisor": "Tesoro"},
          {"rotulo": "C", "monto": 200.0, "emisor": "YPF"}, {"rotulo": "D", "monto": None, "emisor": "X"}, {"rotulo": "E", "monto": 0.0}]
    c = pfm.concentracion(ls, 2000.0)
    assert c["n"] == 3 and [t["rotulo"] for t in c["top"]] == ["A", "B", "C"] and c["top"][0]["peso"] == 0.25
    assert c["hhi"] == pytest.approx(0.25 + 0.09 + 0.04) and c["n_ef"] == pytest.approx(1 / 0.38) and c["top5"] == 0.5
    assert c["emisores"] == [{"emisor": "Tesoro", "peso": 0.4}, {"emisor": "YPF", "peso": 0.1}]
    assert pfm.concentracion([], 100.0)["n"] == 0
    comp = pfm.componer([({"Tipo": "Bono", "Vto": "1Q2028"}, 600.0), ({"Tipo": "Acción", "Vto": "Sin"}, 100.0),
                         ({"Tipo": "Bono", "Vto": "4Q2027"}, 300.0), ({"Tipo": "Nada", "Vto": "x"}, 0.0)], 2000.0,
                        {"Vto": lambda c: c})
    assert comp["Tipo"] == [{"cat": "Bono", "monto": 900.0, "pct": 0.45}, {"cat": "Acción", "monto": 100.0, "pct": 0.05}]
    assert [r["cat"] for r in comp["Vto"]] == ["1Q2028", "4Q2027", "Sin"]                       # por la clave de orden pedida
    assert pfm.componer([({"T": "a"}, 50.0)], None)["T"][0]["pct"] == 1.0                        # sin total: sobre lo que hay


# ── contra el mercado ────────────────────────────────────────────────────────
_TIRS = {"lecap": 0.31, "cer": 0.09, "bonares": 0.11, "globales": 0.105}


def _muestra(curva: str) -> str:
    """Un bono de la curva con flujos pendientes (sin las patas j / v)."""
    s, _ = _settle()
    for c in curves.build_curve_codes().get(curva) or []:
        if c[-1:].islower():
            continue
        fl = cff.flujos_ficha(c, s)
        if not fl["error"] and len(fl["pago"]) >= 2 or (curva == "lecap" and not fl["error"]):
            return c
    pytest.skip(f"sin bonos con flujos en la curva {curva}")


@pytest.fixture()
def mercado():
    """Un bono de cada tipo con su precio sembrado (el que da una TIR conocida),
    la pata en pesos del bonar, la pata MEP del global y una acción."""
    bond_universe.ensure_loaded()
    s, _ = _settle()
    el = {curva: _muestra(curva) for curva in _TIRS}
    st = mds.get_store()
    antes = set(st._data)
    px: Dict[str, float] = {}

    def poner(code: str, p: float, nominal: float = 2.0e6) -> None:
        px[code] = p
        st.update_from_md(syms.md_symbol(code, "24hs"), {"LA": {"price": p, "size": 1000, "date": "1"},
                                                        "CL": {"price": p, "date": "0"}, "NV": {"size": nominal}})

    for curva, code in el.items():
        m = pricing.compute_metrics(code, "tir", _TIRS[curva], s, include_cashflows=False)
        assert not m.get("error"), (code, m.get("error"))
        # el precio SUCIO por 100 de VN original que da esa TIR: el valor presente del flujo
        fl = cff.flujos_ficha(code, s)
        t = np.maximum((fl["pago"] - _settle()[1].toordinal()) / 365.0, 0.0)
        poner(code, round(float(np.sum((fl["rb"] + fl["ab"]) * (1 + _TIRS[curva]) ** (-t))) * 100.0, 4))
    bonar, glob = el["bonares"], el["globales"]
    pesos = bonar[:-1]                                   # AL30D → AL30: cotiza en pesos
    cruzada = glob[:-1] + "D"                            # GD30C → GD30D: cotiza en dólar MEP
    lg_p, lg_c = patas.leg_de(pesos), patas.leg_de(cruzada)
    if lg_p is None or lg_p.basis != "ARS" or lg_p.calc != bonar or lg_c is None or lg_c.basis != "USB" or lg_c.calc != glob:
        pytest.skip("la curva de hoy no tiene las patas esperadas")
    poner(pesos, round(px[bonar] * MEP, 2))
    poner(cruzada, round(px[glob] * CCL / MEP, 4))
    poner("GGAL", 7850.0, 250000.0)
    yield {"el": el, "px": px, "pesos": pesos, "cruzada": cruzada}
    with st._lock:                                       # no dejarle precios a los tests que siguen
        for k in set(st._data) - antes:
            st._data.pop(k, None)


def _spec(lineas: List[Dict[str, Any]], **kw: Any) -> Dict[str, Any]:
    return pfm.normalizar(dict({"base": "ARS", "plazo": "24hs", "ccl": CCL, "mep": MEP, "lineas": lineas}, **kw))


def test_una_linea_da_la_tir_y_la_duration_de_la_calculadora(mercado) -> None:
    from backend.routes import portafolio as rp

    s, sd = _settle()
    for curva in ("lecap", "cer", "bonares", "globales"):
        code, px = mercado["el"][curva], mercado["px"][mercado["el"][curva]]
        base = cff.mon((pricing.bond_meta(code) or {}).get("moneda"))
        out = rp.analizar(_spec([{"k": "m", "code": code.lower(), "u": "vn", "x": 1_000_000}], base=base))
        f, ctx = out["filas"][0], out["ctx"]
        d = ctx["detalle"][0]
        assert f["code"] == code and f["tipo"] == "bono" and not f["error"] and f["mon"] == base
        # la TIR de la calculadora para ESE precio (el flujo contra el precio sucio)
        assert d["tir"] == pytest.approx(_TIRS[curva], abs=2e-6), curva
        obj = pricing._bond_obj_copy(code)
        pricing.aplicar_fx_dlk(obj, code)
        ref = obj.calcula_sensibilidades(d["tir"], s)
        assert d["dur"] == pytest.approx(obj.duration, rel=1e-6) and d["md"] == pytest.approx(obj.modified_duration, rel=1e-6)
        assert d["conv"] == pytest.approx(obj.convexity, rel=1e-6), (curva, ref)
        # monto = VN × precio ÷ 100, y es todo el portafolio
        assert d["monto"] == pytest.approx(1e6 * px / 100.0, rel=1e-12) and d["peso"] == pytest.approx(1.0)
        k = ctx["kpi"]
        assert k["total"] == pytest.approx(d["monto"]) and k["liquidez"] == 0.0 and k["pct_flujos"] == pytest.approx(1.0)
        # un bono solo: el flujo combinado ES el bono
        assert k["tir"] == pytest.approx(d["tir"], abs=1e-9) and k["dur"] == pytest.approx(d["dur"], rel=1e-9)
        assert k["md_total"] == pytest.approx(d["md"], rel=1e-9) and k["tir_pp"] == pytest.approx(d["tir"])
        assert ctx["vistas"][0]["unica"] and ctx["vistas"][0]["valor"] == pytest.approx(d["monto"], rel=1e-10)
        assert ctx["shocks"]["total"]["dv01"] == pytest.approx(d["md"] * d["monto"] * 1e-4, rel=1e-9)


def test_pata_en_pesos_y_pata_cruzada_de_un_bono_en_dolares(mercado) -> None:
    from backend.routes import portafolio as rp

    bonar, glob, pesos, cruzada, px = (mercado["el"]["bonares"], mercado["el"]["globales"], mercado["pesos"],
                                       mercado["cruzada"], mercado["px"])
    out = rp.analizar(_spec([{"k": "m", "code": pesos, "u": "vn", "x": 2_000_000},
                             {"k": "m", "code": cruzada, "u": "monto", "x": "500.000.000"},
                             {"k": "m", "code": bonar, "u": "vn", "x": 1_000_000}]))
    a, b, c = out["filas"]
    det = {d["rotulo"]: d for d in out["ctx"]["detalle"]}
    # la pata en pesos: cotiza en pesos, se valúa con la ficha en dólares y paga dólar MEP
    assert a["code"] == pesos and a["ficha"] == bonar and a["mon"] == "ARS" and "MEP" in a["nota"]
    assert det[pesos]["monto"] == pytest.approx(2e6 * px[pesos] / 100.0, rel=1e-12)
    assert det[pesos]["tir"] == pytest.approx(_TIRS["bonares"], abs=2e-5)          # precio en pesos redondeado a centavos
    assert det[pesos]["riesgo"] == "Dólar" and det[pesos]["dur"] == pytest.approx(det[bonar]["dur"], rel=1e-4)
    # la pata MEP de un bono cable: cotiza en USB, se le saca el canje para la TIR
    assert b["code"] == cruzada and b["ficha"] == glob and b["mon"] == "USB" and "canje" in b["nota"]
    assert det[cruzada]["tir"] == pytest.approx(_TIRS["globales"], abs=2e-5)
    assert det[cruzada]["monto"] == pytest.approx(5e8) and det[cruzada]["vn"] == pytest.approx(5e8 / (px[cruzada] / 100.0 * MEP), rel=1e-12)
    # la nativa: su precio en dólares pasado a pesos con el MEP
    assert c["mon"] == "USB" and det[bonar]["monto"] == pytest.approx(1e6 * px[bonar] / 100.0 * MEP, rel=1e-12)
    # el valor por PRECIO de cada línea es el del FLUJO (VN × valor presente a su TIR × tipo de cambio)
    cf = {d["code"]: d for d in out["ctx"]["cf_detalle"]}
    for cod in (pesos, cruzada, bonar):
        assert cf[cod]["valor_fondo"] == pytest.approx(det[cod]["monto"], rel=1e-9), cod
        assert cf[cod]["fuente"] == "mercado"
    # tres monedas de cotización, dos de pago: un flujo por moneda de PAGO y el consolidado
    assert [v["key"] for v in out["ctx"]["vistas"]] == ["cons", "USB", "USD"]
    assert out["ctx"]["vistas"][0]["valor"] == pytest.approx(sum(d["monto"] for d in det.values()), rel=1e-9)
    assert out["ctx"]["kpi"]["por_tipo"][0]["tipo"] == "Renta fija" and out["ctx"]["saltos"][0]["peso"] == pytest.approx(1.0)


def test_precio_a_mano_y_tipo_de_cambio_a_mano(mercado) -> None:
    from backend.routes import portafolio as rp

    s, sd = _settle()
    lecap, pesos, bonar, px = mercado["el"]["lecap"], mercado["pesos"], mercado["el"]["bonares"], mercado["px"]
    p_manual = round(px[lecap] * 0.98, 2)
    out = rp.analizar(_spec([{"k": "m", "code": lecap, "u": "vn", "x": 1e6, "px": p_manual},
                             {"k": "m", "code": pesos, "u": "vn", "x": 1e6}], mep=1600.0))
    f = out["filas"][0]
    det = {d["rotulo"]: d for d in out["ctx"]["detalle"]}
    assert f["px_manual"] and f["px_mkt"] and det[lecap]["px"] == p_manual and det[lecap]["monto"] == pytest.approx(1e6 * p_manual / 100)
    # la TIR sale del precio cargado: más barato, rinde más; y es la del flujo contra ese precio
    fl = cff.flujos_ficha(lecap, s)
    t = np.maximum((fl["pago"] - sd.toordinal()) / 365.0, 0.0)
    y = brentq(lambda r: float(np.sum((fl["rb"] + fl["ab"]) * (1 + r) ** (-t))) - p_manual / 100.0, -0.5, 5.0, xtol=1e-14)
    assert det[lecap]["tir"] == pytest.approx(y, abs=1e-10) and y > _TIRS["lecap"]
    # con otro MEP el mismo precio en pesos es otro precio en dólares: la TIR cambia en el sentido esperado
    fl = cff.flujos_ficha(bonar, s)
    t = np.maximum((fl["pago"] - sd.toordinal()) / 365.0, 0.0)
    y = brentq(lambda r: float(np.sum((fl["rb"] + fl["ab"]) * (1 + r) ** (-t))) - px[pesos] / 1600.0 / 100.0, -0.5, 5.0, xtol=1e-14)
    assert det[pesos]["tir"] == pytest.approx(y, abs=1e-10) and y > _TIRS["bonares"]
    # y el monto sigue siendo VN × precio en pesos: el valor del flujo usa ese MISMO tipo de cambio
    cf = {d["code"]: d for d in out["ctx"]["cf_detalle"]}
    assert det[pesos]["monto"] == pytest.approx(1e6 * px[pesos] / 100) and cf[pesos]["valor_fondo"] == pytest.approx(det[pesos]["monto"], rel=1e-9)
    assert out["ctx"]["fx"]["manual"] and out["tot"]["mep"] == "1.600,00"


def test_cartera_mixta_tamanos_riesgo_y_composicion(mercado) -> None:
    from backend.routes import portafolio as rp

    _s, sd = _settle()
    el, px = mercado["el"], mercado["px"]
    vto = sd + timedelta(days=120)
    lineas = [
        {"k": "m", "code": el["lecap"], "u": "pct", "x": 20},
        {"k": "m", "code": el["cer"], "u": "monto", "x": "1.500.000.000"},
        {"k": "m", "code": mercado["pesos"], "u": "vn", "x": 1_000_000},
        {"k": "pf", "mon": "ARS", "vto": vto.isoformat(), "tna": "32", "u": "pct", "x": 10},
        {"k": "chq", "mon": "ARS", "vto": vto.isoformat(), "tna": "38", "u": "vn", "x": 300_000_000},
        {"k": "cau", "mon": "USB", "vto": (sd + timedelta(days=7)).isoformat(), "tna": "2,5", "u": "monto", "x": 100_000_000},
        {"k": "m", "code": "GGAL", "u": "pct", "x": 5},
        {"k": "otro", "nombre": "FCI money market", "mon": "ARS", "u": "pct", "x": 3},
        {"k": "m", "code": "ZZZZ9", "u": "pct", "x": 1},
        {"k": "m", "code": ""},
    ]
    PN = 1.0e10
    out = rp.analizar(_spec(lineas, pn=PN), None)
    fs, ctx = out["filas"], out["ctx"]
    k = ctx["kpi"]
    assert len(fs) == len(lineas) and fs[-1] == {"vacia": True} and "No encuentro" in fs[8]["error"]
    assert [f["tipo"] for f in fs[:8]] == ["bono", "bono", "bono", "pf", "chq", "cau", "rv", "otro"]
    det = {d["rotulo"]: d for d in ctx["detalle"]}
    assert len(det) == 8 and k["n"] == 8
    # tamaños: cada línea por SU medida
    assert det[el["lecap"]]["monto"] == pytest.approx(0.20 * PN) and det[el["lecap"]]["vn"] == pytest.approx(0.20 * PN / (px[el["lecap"]] / 100))
    assert det[el["cer"]]["monto"] == 1.5e9 and det[el["cer"]]["peso"] == pytest.approx(0.15)
    assert det[mercado["pesos"]]["vn"] == 1e6
    pf = next(d for d in ctx["detalle"] if d["rotulo"].startswith("Plazo fijo"))
    chq = next(d for d in ctx["detalle"] if d["rotulo"].startswith("Cheque"))
    cau = next(d for d in ctx["detalle"] if d["rotulo"].startswith("Caución"))
    assert pf["monto"] == pytest.approx(0.10 * PN) and pf["vn"] == pytest.approx(0.10 * PN) and pf["cat"] == "Plazos Fijos"
    assert chq["vn"] == 3e8 and chq["monto"] == pytest.approx(3e8 / (1 + 0.38 * 120 / 365.0)) and chq["cat"] == "Cheques"
    assert cau["monto"] == 1e8 and cau["vn"] == pytest.approx(1e8 / MEP) and cau["mon"] == "USB"
    assert det["GGAL"]["monto"] == pytest.approx(0.05 * PN) and det["GGAL"]["vn"] == pytest.approx(0.05 * PN / 7850.0)
    assert det["GGAL"]["tir"] is None and not det["GGAL"]["en_flujo"] and det["GGAL"]["vol_x"] == pytest.approx(det["GGAL"]["vn"] / 250000.0)
    assert det["FCI money market"]["cat"] == "FCI Money Markets" and not det["FCI money market"]["en_flujo"]
    # totales
    inv = sum(d["monto"] for d in ctx["detalle"])
    assert k["total"] == PN and k["invertido"] == pytest.approx(inv) and k["liquidez"] == pytest.approx(PN - inv)
    assert sum(t["pct"] for t in k["por_tipo"]) == pytest.approx(1.0)
    assert {t["tipo"] for t in k["por_tipo"]} == {"Renta fija", "Colocaciones", "Cheques y pagarés", "Renta variable", "Otros", "Liquidez"}
    con_flujo = sum(d["monto"] for d in ctx["detalle"] if d["en_flujo"])
    assert k["valor_flujos"] == pytest.approx(con_flujo) and ctx["vistas"][0]["valor"] == pytest.approx(con_flujo, rel=1e-9)
    assert sum(1 for d in ctx["detalle"] if d["en_flujo"]) == 6 == ctx["vistas"][0]["n"]
    # la TIR del flujo: contra una raíz independiente del flujo consolidado
    assert k["tir"] is not None and k["tir_proy"] is not None and k["dur"] > 0 and k["tir_pp"] is not None
    v = ctx["vistas"][0]
    filas = v["filas"]
    raiz = brentq(lambda r: sum(f["tb"] * (1 + r) ** (-f["t"]) for f in filas) - v["valor"], -0.9, 10.0, xtol=1e-14)
    assert k["tir"] == pytest.approx(raiz, abs=1e-9)
    # riesgo: tramos, total y coherencia con el flujo
    sh = ctx["shocks"]
    assert {f["key"] for f in sh["filas"]} == {"ars_fija", "cer", "usd"}
    assert sh["total"]["valor"] == pytest.approx(con_flujo, rel=1e-9) and sh["total"]["pct"] == pytest.approx(con_flujo / PN, rel=1e-9)
    assert k["dv01"] == pytest.approx(sh["total"]["dv01"]) and k["md_total"] == pytest.approx(sh["total"]["dv01"] * 1e4 / PN)
    assert all(d < 0 for d in sh["total"]["deltas"][3:]) and all(d > 0 for d in sh["total"]["deltas"][:3])
    fin, ofi, cer = ctx["saltos"]
    assert fin["peso"] == pytest.approx((det[mercado["pesos"]]["monto"] + 1e8) / PN) and ofi["peso"] == 0.0
    assert cer["peso"] == pytest.approx(0.15) and cer["delta"] == pytest.approx(0.015)
    assert ctx["conc"]["n"] == 8 and ctx["conc"]["top"][0]["rotulo"] == el["lecap"] and 0 < ctx["conc"]["hhi"] < 1
    # composición: cada dimensión cierra en el total (con la liquidez sin asignar)
    for dim, filas_c in ctx["summary"].items():
        assert sum(f["monto"] for f in filas_c) == pytest.approx(PN), dim
        assert ctx["donas"][dim] is not None
    assert {"Tipo de activo", "Categoría", "Moneda / ajuste", "Tasa", "Calificación", "Vencimiento", "Emisor"} == set(ctx["summary"])
    assert any(f["cat"] == "Liquidez sin asignar" for f in ctx["summary"]["Categoría"])
    assert {f["cat"] for f in ctx["summary"]["Moneda / ajuste"]} >= {"Pesos tasa fija", "CER / UVA", "Dólar", "Renta variable"}
    assert any("no se pudieron resolver" in a for a in ctx["avisos"])
    # lo que ve el editor: la medida que NO cargó el usuario, calculada y en es-AR
    assert fs[0]["pct"] == "20,00" and fs[0]["monto"] == "2.000.000.000" and fs[1]["pct"] == "15,00" and fs[2]["vn"] == "1.000.000"
    assert out["tot"]["total"] == "10.000.000.000" and out["tot"]["ccl"] == "1.400,00" and not out["tot"]["base100"]


def test_solo_se_arma_la_seccion_a_la_vista(mercado) -> None:
    """Con una cartera grande el flujo por fecha son cientos de filas: se arma
    sólo para la sección Cashflow. Los números no cambian con la sección."""
    from backend.routes import portafolio as rp

    el = mercado["el"]
    spec = _spec([{"k": "m", "code": el["lecap"], "u": "pct", "x": 60}, {"k": "m", "code": el["cer"], "u": "pct", "x": 40}], pn=1e9)
    todo = rp.analizar(spec, "cons")
    assert todo["ctx"]["vistas"][0]["filas"] and todo["ctx"]["donas"]
    for sec in rp.SECCIONES:
        out = rp.analizar(spec, "cons", sec)
        assert out["filas"] == todo["filas"] and out["ctx"]["kpi"] == todo["ctx"]["kpi"], sec
        assert bool(out["ctx"]["vistas"][0]["filas"]) == (sec == "cf") and bool(out["ctx"]["donas"]) == (sec == "comp"), sec
        assert out["ctx"]["vistas"][0]["base"]["bars"] and out["ctx"]["shocks"]["total"], sec


def test_sin_patrimonio_base_100_y_colocacion_sola(mercado) -> None:
    from backend.routes import portafolio as rp

    _s, sd = _settle()
    el = mercado["el"]
    out = rp.analizar(_spec([{"k": "m", "code": el["lecap"], "u": "pct", "x": 60}, {"k": "m", "code": el["cer"], "u": "pct", "x": "25"}]))
    k = out["ctx"]["kpi"]
    assert k["base100"] and k["total"] == 100.0 and k["liquidez"] == pytest.approx(15.0) and out["tot"]["base100"]
    assert [f["monto"] for f in out["filas"]] == ["60,00", "25,00"] and [f["vn"] for f in out["filas"]] == ["", ""]
    assert k["tir"] is not None and out["ctx"]["shocks"]["total"]["pct"] == pytest.approx(0.85)
    # un plazo fijo solo: la TIR de la cartera es la del plazo fijo y la duration, su plazo
    vto = sd + timedelta(days=90)
    out = rp.analizar(_spec([{"k": "pf", "mon": "ARS", "vto": vto.isoformat(), "tna": 30, "u": "monto", "x": 1e9}]))
    k, d = out["ctx"]["kpi"], out["ctx"]["detalle"][0]
    pago = pfm._habil(vto)
    dias = (pago - sd).days
    assert d["tir"] == pytest.approx((1 + 0.30 * 90 / 365.0) ** (365.0 / dias) - 1) and k["tir"] == pytest.approx(d["tir"], abs=1e-9)
    assert k["dur"] == pytest.approx(dias / 365.0) and k["total"] == 1e9 and d["vn"] == 1e9
    assert out["ctx"]["vistas"][0]["base"]["total"] == pytest.approx(1e9 * (1 + 0.30 * 90 / 365.0))
    assert out["filas"][0]["nota"].startswith("cobra 107,3973 por cada 100 el ")
    # sin vencimiento: la línea queda marcada y no entra
    out = rp.analizar(_spec([{"k": "chq", "mon": "ARS", "tna": 30, "u": "monto", "x": 1e9}]))
    assert "vencimiento" in out["filas"][0]["error"] and not out["ctx"]["detalle"]
    # nada cargado: sin error
    out = rp.analizar(_spec([{"k": "m", "code": ""}, {}]))
    assert out["filas"] == [{"vacia": True}, {"vacia": True}] and not out["ctx"]["detalle"] and out["tot"]["total"] == ""


def test_buscar_por_nombre(mercado) -> None:
    from backend.routes import portafolio as rp

    code = mercado["el"]["cer"]
    nombre = str((pricing.bond_meta(code) or {}).get("nombre") or "")
    cat = rp._catalogo()
    assert f'value="{code}"' in cat["opciones"] and not any(c[-1:].islower() for c, _, _ in cat["items"])
    kind, lg = rp._resolver_codigo(code.lower(), "24hs")
    assert kind == "bono" and lg.calc == code
    iguales = [c for n, c in cat["nombres"] if rp._plano(nombre) in n]
    kind, res = rp._resolver_codigo(nombre.upper(), "24hs")
    if len(iguales) == 1:
        assert kind == "bono" and res.calc == code                    # el nombre señala UN bono: vale
    else:
        assert kind == "nada" and "escribí el código" in res         # varios: no se adivina
    assert rp._resolver_codigo("zzzz no existe", "24hs") == ("nada", "No encuentro ese código ni ese nombre.")
    assert rp._resolver_codigo("GGAL", "24hs") == ("rv", "GGAL")
    assert rp._plano("  Ñandú ÁRBOL ") == "nandu arbol"


# ── guardar ──────────────────────────────────────────────────────────────────
def test_carteras_guardadas_por_usuario(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PORTAFOLIOS_PATH", str(tmp_path / "pf.json"))
    spec = pfm.normalizar({"base": "USB", "pn": 1e6, "lineas": [{"k": "m", "code": "AL30D", "u": "pct", "x": 50},
                                                              {"k": "pf", "vto": "2027-03-15", "tna": 30, "u": "pct", "x": 10}, {}]})
    assert store.listar("ana") == []
    a = store.guardar("ana", spec, "  Modelo  A ")
    assert a["nombre"] == "Modelo A" and len(a["id"]) == 12
    with pytest.raises(store.PortafoliosError, match="nombre"):
        store.guardar("ana", spec, "   ")
    with pytest.raises(store.PortafoliosError, match="Ya tenés"):
        store.guardar("ana", spec, "modelo a")                        # mismo nombre (sin distinguir mayúsculas), otra cartera
    b = store.guardar("ana", spec, "Modelo B")
    store.guardar("beto", spec, "Modelo A")                           # otro usuario: su propio espacio
    assert {c["nombre"] for c in store.listar("ana")} == {"Modelo A", "Modelo B"} and store.listar("ana")[0]["n"] == 2
    assert [c["nombre"] for c in store.listar("beto")] == ["Modelo A"] and store.listar("ana")[0]["base"] == "USB"
    # pisar la misma: mismo id, contenido nuevo; lo guardado vuelve igual a como se normalizó
    spec2 = pfm.normalizar({"base": "ARS", "lineas": [{"k": "m", "code": "TX28", "u": "vn", "x": 5}]})
    a2 = store.guardar("ana", spec2, "Modelo A v2", a["id"])
    assert a2["id"] == a["id"] and len(store.listar("ana")) == 2
    c = store.cargar("ana", a["id"])
    assert c["nombre"] == "Modelo A v2" and pfm.normalizar(c["spec"]) == dict(spec2, nombre="Modelo A v2")
    assert store.cargar("beto", a["id"]) is None and store.cargar("ana", "no-existe") is None
    assert store.borrar("beto", a["id"]) is False and store.borrar("ana", a["id"]) is True
    assert [c["id"] for c in store.listar("ana")] == [b["id"]]
    # un archivo roto no se pisa a ciegas: el que escribe se entera
    (tmp_path / "pf.json").write_text("{esto no es json", encoding="utf-8")
    assert store.listar("ana") == []
    store.guardar("ana", spec, "Después del roto")
    assert [c["nombre"] for c in store.listar("ana")] == ["Después del roto"]
    assert any(p.name.startswith("pf.json.corrupto") or ".corrupto" in p.name for p in tmp_path.iterdir())


# ── partir de un fondo ───────────────────────────────────────────────────────
@pytest.fixture()
def fondo(mercado, monkeypatch):
    el = mercado["el"]
    holdings = [
        {"cod_fondo": 77, "cod_delta": el["lecap"], "especie": "LETRA", "cantidad": 8.0e9, "valor": 9.0e9, "clase": "Títulos Públicos"},
        {"cod_fondo": 77, "cod_delta": mercado["pesos"], "especie": "BONAR", "cantidad": 6.0e6, "valor": 5.0e9, "clase": "Títulos Públicos"},
        {"cod_fondo": 77, "cod_delta": "GGAL", "especie": "GRUPO GALICIA", "cantidad": 2.0e5, "valor": 2.0e9, "clase": "Acciones"},
        {"cod_fondo": 77, "cod_delta": "ZZZZ9", "especie": "ON DESCONOCIDA 2031", "cantidad": 5.0e6, "valor": 4.0e9, "clase": "Renta Fija"},
        {"cod_fondo": 77, "cod_delta": None, "especie": "PLAZO FIJO BANCO X 30D", "cantidad": None, "valor": 3.0e9, "clase": "Renta Fija"},
        {"cod_fondo": 77, "cod_delta": "$", "especie": "PESOS", "cantidad": 1.0e9, "valor": 1.0e9, "clase": "Liquidez"},
        {"cod_fondo": 88, "cod_delta": el["cer"], "especie": "BONCER", "cantidad": 1.0e9, "valor": 1.1e9, "clase": "Títulos Públicos"},
    ]
    cache = {"loaded": True, "error": None, "holdings": holdings, "pn": {77: 2.5e10, 88: 1.2e9},
             "fondos": {77: "Renta Mixta", 88: "Solo CER"}, "monedas": {77: "ARS", 88: "ARS"},
             "paths": {}, "asof": "11/12/2026 10:00", "by_code": {}}
    monkeypatch.setattr(positions, "_cache", cache)
    return mercado


def test_partir_de_un_fondo(fondo) -> None:
    from backend.routes import portafolio as rp

    el = fondo["el"]
    spec = rp.desde_fondo(77, None)
    assert spec["base"] == "ARS" and spec["pn"] == 2.5e10 and spec["nombre"].startswith("Copia de ") and spec["nombre"].endswith("Renta Mixta")
    ls = spec["lineas"]
    por_code = {l["code"]: l for l in ls if l["k"] == "m"}
    assert set(por_code) == {el["lecap"], fondo["pesos"], "GGAL"}
    assert por_code[el["lecap"]]["u"] == "vn" and por_code[el["lecap"]]["x"] == 8.0e9 and por_code["GGAL"]["x"] == 2.0e5
    otros = {l["nombre"]: l for l in ls if l["k"] == "otro"}
    # lo que no tiene precio va como monto suelto, con la categoría que le da Posiciones
    assert set(otros) == {"ZZZZ9 · ON DESCONOCIDA 2031", "PLAZO FIJO BANCO X 30D", "$ · PESOS"}
    assert otros["PLAZO FIJO BANCO X 30D"]["x"] == 3.0e9 and otros["PLAZO FIJO BANCO X 30D"]["cat"] == "Plazos Fijos"
    assert otros["$ · PESOS"]["cat"] == "Liquidez" and all(l["u"] == "monto" for l in otros.values())
    assert [l.get("x") for l in ls] == sorted((l.get("x") for l in ls), reverse=True) or ls[0]["code"] == el["lecap"]
    # la copia se analiza tal cual y la categoría del monto suelto llega a la composición
    out = rp.analizar(pfm.normalizar(dict(spec, ccl=CCL, mep=MEP)))
    cats = {f["cat"] for f in out["ctx"]["summary"]["Categoría"]}
    assert {"Plazos Fijos", "Liquidez"} <= cats and out["ctx"]["kpi"]["n"] == 6 and out["ctx"]["kpi"]["total"] == 2.5e10
    # fondos visibles: uno oculto no se copia
    assert rp.desde_fondo(77, frozenset({88})) is None and rp.desde_fondo(999, None) is None
    assert rp.desde_fondo(88, frozenset({88}))["lineas"][0]["code"] == el["cer"]


# ── HTTP ─────────────────────────────────────────────────────────────────────
def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


@pytest.mark.asyncio
async def test_http_pagina_calculo_y_guardado(fondo, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PORTAFOLIOS_PATH", str(tmp_path / "pf.json"))
    el = fondo["el"]
    _s, sd = _settle()
    cuerpo = {"base": "ARS", "plazo": "24hs", "pn": "10.000.000.000", "ccl": "1.400", "mep": "1.450", "lineas": [
        {"k": "m", "code": el["lecap"], "u": "pct", "x": "20"},
        {"k": "m", "code": fondo["pesos"], "u": "vn", "x": "1.000.000"},
        {"k": "pf", "mon": "ARS", "vto": (sd + timedelta(days=90)).isoformat(), "tna": "32", "u": "pct", "x": "10"},
        {"k": "m", "code": "GGAL", "u": "pct", "x": "5"},
        {"k": "otro", "nombre": '<img src=x onerror=alert(1)>', "u": "pct", "x": "2"},
        {"k": "m", "code": '"><script>alert(1)</script>', "u": "pct", "x": "1"},
    ]}
    async with _client() as ac:
        pg = await ac.get("/portafolio")
        assert pg.status_code == 200
        for frag in ('x-data="pfDiseno()"', 'id="pf-ed"', 'id="pf-analisis"', '<datalist id="pf-codigos">', f'value="{el["cer"]}"',
                     "Diseño de Portafolio", "Copiar tenencias", "Renta Mixta", 'id="pf-datos"', "+ plazo fijo", "+ cheque",
                     'class="tab active" href="/portafolio">Diseño Portafolio<'):
            assert frag in pg.text, frag
        r = await ac.post("/portafolio/calc", json=cuerpo)
        assert r.status_code == 200
        j = r.json()
        assert j["ok"] and len(j["filas"]) == 6 and j["tot"]["total"] == "10.000.000.000" and j["tot"]["ver"] == "cons"
        assert j["filas"][0]["monto"] == "2.000.000.000" and j["filas"][1]["ficha"] == el["bonares"] and j["filas"][5]["error"]
        # el server dibuja SÓLO la sección a la vista (por default, el resumen)
        html = j["html"]
        for frag in ('data-s="resumen"', "TIR del flujo", 'data-pf-ver="USB"', "Consolidado en ARS", "USB · dólar MEP", "Qué hay en la cartera"):
            assert frag in html, frag
        assert 'data-s="riesgo"' not in html and 'id="pf-cf-tbl"' not in html and 'id="pf-det"' not in html
        secciones = {
            "riesgo": ("Si las tasas se mueven", "Si saltan el dólar o el CER", "Concentración", 'id="pf-shocks"', "+100 bps"),
            "comp": ("Composición por categoría", "Plazos Fijos", "Liquidez sin asignar", "% total", "comp-svg", "Moneda / ajuste"),
            "cf": ('id="pf-cf-tbl"', 'class="cf-pagan"', ">Pagan</th>", 'data-pf-modo="proy"', 'data-cfm="base"', "fechas de pago"),
            "det": ('id="pf-det"', "× vol. hoy", f'/yas?code={el["bonares"]}', "&lt;img src=x onerror=alert(1)&gt;"),
        }
        todo = html
        for sec, frags in secciones.items():
            js = (await ac.post("/portafolio/calc", params={"sec": sec}, json=cuerpo)).json()
            assert js["ok"] and js["filas"] == j["filas"] and js["tot"]["total"] == j["tot"]["total"], sec
            assert f'data-s="{sec}"' in js["html"] and js["html"].count('class="pf-sec"') == 1, sec
            for frag in frags:
                assert frag in js["html"], (sec, frag)
            todo += js["html"]
        # lo que tipea el usuario va escapado en todas las secciones
        assert "<img src=x" not in todo and "<script>alert(1)" not in todo
        assert "te lleva al grupo en la tabla" not in todo and "hx-get" not in todo
        # una sección rara cae al resumen
        assert 'data-s="resumen"' in (await ac.post("/portafolio/calc", params={"sec": "zzz"}, json=cuerpo)).json()["html"]
        # otra vista del flujo; un valor raro cae al consolidado
        ju = (await ac.post("/portafolio/calc", params={"ver": "USB", "sec": "cf"}, json=cuerpo)).json()
        assert ju["tot"]["ver"] == "USB" and '<table id="pf-cf-tbl" class="cashflows cf-tbl" data-sortable data-v="USB">' in ju["html"]
        assert (await ac.post("/portafolio/calc?ver=zzz", json=cuerpo)).json()["tot"]["ver"] == "cons"
        # entradas rotas: 400 con motivo, nunca un 500
        for malo in ("no es json", "[]", json.dumps({"lineas": [{}] * (pfm.MAX_LINEAS + 1)})):
            rr = await ac.post("/portafolio/calc", content=malo, headers={"Content-Type": "application/json"})
            assert rr.status_code == 400 and rr.json()["ok"] is False and rr.json()["error"]
        rr = await ac.post("/portafolio/calc", content="x" * 500_000, headers={"Content-Type": "application/json"})
        assert rr.status_code == 400 and "grande" in rr.json()["error"]
        assert (await ac.post("/portafolio/calc", json={"lineas": []})).json()["ok"]
        # guardar → listar → abrir → borrar
        g = await ac.post("/portafolio/guardar", json={"id": "", "nombre": "Modelo HTTP", "spec": cuerpo})
        assert g.status_code == 200 and g.json()["ok"] and [c["nombre"] for c in g.json()["carteras"]] == ["Modelo HTTP"]
        cid = g.json()["id"]
        assert (await ac.post("/portafolio/guardar", json={"id": "", "nombre": "Modelo HTTP", "spec": cuerpo})).status_code == 400
        assert (await ac.post("/portafolio/guardar", json={"id": "", "nombre": "", "spec": cuerpo})).status_code == 400
        assert (await ac.get("/portafolio/guardadas")).json()["carteras"][0]["n"] == 6
        c = (await ac.get("/portafolio/cargar", params={"id": cid})).json()
        assert c["ok"] and c["nombre"] == "Modelo HTTP" and c["spec"]["lineas"][2]["vto"] == (sd + timedelta(days=90)).isoformat()
        assert c["spec"]["pn"] == 1e10 and c["spec"]["lineas"][0]["x"] == 20.0
        assert (await ac.get("/portafolio/cargar", params={"id": "nada"})).status_code == 404
        assert "Modelo HTTP" in (await ac.get("/portafolio")).text
        b = await ac.post("/portafolio/borrar", json={"id": cid})
        assert b.json()["ok"] and b.json()["carteras"] == []
        # partir de un fondo
        f = (await ac.get("/portafolio/desde-fondo", params={"fondo": "77"})).json()
        assert f["ok"] and f["spec"]["pn"] == 2.5e10 and len(f["spec"]["lineas"]) == 6
        assert (await ac.get("/portafolio/desde-fondo", params={"fondo": "999"})).status_code == 404
        assert (await ac.get("/portafolio/desde-fondo")).status_code == 400


@pytest.fixture()
def auth_on(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "app_users_path", str(tmp_path / "store.json"))
    auth.refresh()
    auth.ensure_bootstrapped()
    yield
    auth.refresh()


@pytest.mark.asyncio
async def test_solo_el_superuser(auth_on, tmp_path, monkeypatch) -> None:
    """La pestaña y TODAS sus rutas son del superuser: se puede partir de las
    tenencias de un fondo. Para los demás ni aparece en la barra."""
    monkeypatch.setenv("PORTAFOLIOS_PATH", str(tmp_path / "pf.json"))
    assert "portafolio" in auth._SUPERUSER_ONLY_TABS and dict((k, p) for k, _, p in auth.TABS)["portafolio"] == "/portafolio"
    assert "portafolio" not in auth._DEFAULT_ROLE_TABS["premium"] and "portafolio" not in auth._DEFAULT_ROLE_TABS["basico"]
    async with _client() as su:
        await su.post("/login", data={"username": "su_test", "password": "clave-de-test-2026!", "next": "/yas"})
        await su.post("/admin/users", data={"username": "prem", "password": "clave123", "role": "premium"})
        await su.post("/admin/users", data={"username": "nico", "password": "clave123", "role": "basico"})
        pg = await su.get("/portafolio")
        assert pg.status_code == 200 and 'href="/portafolio">Diseño Portafolio<' in pg.text
        assert (await su.post("/portafolio/calc", json={"lineas": []})).status_code == 200
        g = await su.post("/portafolio/guardar", json={"nombre": "Del super", "spec": {"lineas": []}})
        assert g.json()["ok"]
    for user in ("prem", "nico"):
        async with _client() as ac:
            await ac.post("/login", data={"username": user, "password": "clave123", "next": "/yas"})
            assert 'href="/portafolio"' not in (await ac.get("/inicio")).text
            for path in ("/portafolio", "/portafolio/guardadas", "/portafolio/cargar?id=x", "/portafolio/desde-fondo?fondo=1"):
                assert (await ac.get(path)).status_code == 403, (user, path)
            for path in ("/portafolio/calc", "/portafolio/guardar", "/portafolio/borrar"):
                assert (await ac.post(path, json={"lineas": []})).status_code == 403, (user, path)
    # sin sesión: al login, nunca datos
    async with _client() as ac:
        r = await ac.get("/portafolio", follow_redirects=False)
        assert r.status_code in (302, 303, 307, 401)
    # lo guardado es del usuario que lo guardó
    assert [c["nombre"] for c in store.listar("su_test")] == ["Del super"] and store.listar("prem") == []


def test_la_plantilla_no_nombra_como_esta_hecha() -> None:
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "backend" / "templates" / "portafolio.html").read_text(encoding="utf-8")
    m = re.search(r'\{% call page_head\("([^"]+)", "([^"]+)"', src)
    assert m and m.group(1) == "Diseño de Portafolio" and len(m.group(2)) <= 90
    # el editor no confía en nada de lo que vuelve: el texto va por x-text, nunca x-html
    assert "x-html" not in src and "innerHTML = o.j.html" in src
