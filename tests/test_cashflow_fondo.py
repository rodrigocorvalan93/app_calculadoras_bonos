"""Posiciones · Cashflow combinado (experimental, 11/12).

Pedido del desk: el fondo como si fuera UN bono. La tenencia de cada papel ×
lo que paga cada cupón y cada amortización, sumado por fecha de pago, sin
proyectar (a índices de hoy) y proyectado, por moneda (ARS / USB / USD) y
consolidado a un tipo de cambio; la TIR y la duration salen de ese flujo. Y
qué parte del fondo cubre y qué calcs faltan.

Acá queda fijado:
- la TIR / duration / MD / convexidad / average life del flujo de UN bono son
  las de rentafija (la cuenta agregada usa los mismos tiempos y flujos);
- el flujo proyectado = flujo a índices de hoy × índice proyectado a la fecha
  ÷ índice usado hoy (contra una cuenta aparte con pandas), plano después del
  final de la proyección, y avisado;
- por moneda y consolidado contra una cuenta independiente (raíz con scipy);
- la cobertura y los faltantes, y que respeta los fondos visibles del usuario.

Los bonos se eligen de las curvas en el momento (un ticker fijo vence).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, List

import numpy as np
import pytest
from httpx import ASGITransport, AsyncClient
from scipy.optimize import brentq

from backend.services import auth, bond_universe, curves, positions, pricing
from backend.services import cashflow_fondo as cff
from backend.services import marketdata_store as mds
from backend.services import symbols as syms


def _settle():
    s = pricing.settlement_date_str("24hs")
    return s, datetime.strptime(s, "%d/%m/%Y").date()


def _muestra(curva: str, n: int = 3, min_pagos: int = 1) -> List[str]:
    """Bonos de la curva con flujos pendientes hoy (sin las patas j / v)."""
    bond_universe.ensure_loaded()
    s, _ = _settle()
    out = []
    for c in curves.build_curve_codes().get(curva) or []:
        if c.endswith(("j", "v")):
            continue
        fl = cff.flujos_ficha(c, s)
        if not fl["error"] and len(fl["pago"]) >= min_pagos:
            out.append(c)
        if len(out) >= n:
            break
    return out


def _item(code: str, cantidad: float, tir: Any, valor_cartera: Any = None, settle: str = "") -> Dict[str, Any]:
    return {"code": code, "ficha": code, "nombre": code, "cantidad": cantidad, "valor_cartera": valor_cartera,
            "tir": tir, "fl": cff.flujos_ficha(code, settle or _settle()[0]), "h": {"cod_delta": code}, "cat": ""}


# ── las fórmulas ─────────────────────────────────────────────────────────────
def test_tir_y_medidas_de_un_flujo_conocido() -> None:
    # cupón cero a 2 años: 100 hoy, 121 al final
    m = cff.medidas(np.array([2.0]), np.array([0.0]), np.array([121.0]), 100.0)
    assert m["tir"] == pytest.approx(0.10, abs=1e-9)
    assert m["dur"] == pytest.approx(2.0) and m["md"] == pytest.approx(2.0 / 1.1)
    assert m["conv"] == pytest.approx(2 * 3 / 1.21) and m["al"] == pytest.approx(2.0)
    assert m["total"] == 121.0 and m["renta"] == 0.0 and m["amort"] == 121.0
    # un bono con cupones: la raíz contra scipy, y las medidas contra la definición
    t = np.array([0.5, 1.0, 1.5, 2.0])
    renta, amort = np.array([4.0, 4.0, 4.0, 4.0]), np.array([0.0, 0.0, 50.0, 50.0])
    cf = renta + amort
    y = brentq(lambda r: float(np.sum(cf * (1 + r) ** -t)) - 97.0, -0.9, 5.0, xtol=1e-14)
    m = cff.medidas(t, renta, amort, 97.0)
    pv = cf * (1 + y) ** -t
    assert m["tir"] == pytest.approx(y, abs=1e-9)
    assert m["dur"] == pytest.approx(float(np.sum(t * pv) / np.sum(pv)), rel=1e-9)
    assert m["md"] == pytest.approx(m["dur"] / (1 + y), rel=1e-12)
    assert m["conv"] == pytest.approx(float(np.sum(t * (t + 1) * pv) / (np.sum(pv) * (1 + y) ** 2)), rel=1e-9)
    assert m["al"] == pytest.approx((1.5 * 50 + 2.0 * 50) / 100)
    # sin valor, o un flujo que no alcanza el valor ni a tasa −99 %: no hay TIR (no se inventa)
    assert cff.medidas(t, renta, amort, None)["tir"] is None and cff.medidas(t, renta, amort, 0.0)["tir"] is None
    assert cff.tir(np.array([0.0]), np.array([50.0]), 100.0) is None
    assert cff.tir(np.array([]), np.array([]), 100.0) is None
    # el average life no necesita precio
    assert cff.medidas(t, renta, amort, None)["al"] == pytest.approx(1.75)


def test_tabla_fx_y_tasas() -> None:
    fx = cff.tabla_fx(1400.0, 1500.0)
    assert cff.tasa("USD", "ARS", fx) == 1400.0 and cff.tasa("USB", "ARS", fx) == 1500.0
    assert cff.tasa("ARS", "USD", fx) == pytest.approx(1 / 1400.0)
    assert cff.tasa("USB", "USD", fx) == pytest.approx(1500.0 / 1400.0) and cff.tasa("ARS", "ARS", fx) == 1.0
    assert fx["nota"] == ""
    solo = cff.tabla_fx(1400.0, None)                 # un solo dólar: vale para los dos, y lo dice
    assert solo["USB"] == 1400.0 and "MEP" in solo["nota"] and cff.tasa("USB", "USD", solo) == 1.0
    nada = cff.tabla_fx(None, "x")
    assert cff.tasa("USD", "ARS", nada) is None and cff.tasa("ARS", "USB", nada) is None
    assert cff.tasa("USD", "USB", nada) == 1.0 and "no se puede consolidar" in nada["nota"]
    assert cff.mon("usb") == "USB" and cff.mon("USD") == "USD" and cff.mon("DLK") == "ARS" and cff.mon(None) == "ARS"


# ── un bono solo: el flujo agregado ES el bono ───────────────────────────────
def test_un_bono_solo_da_la_tirea_y_la_duration_de_rentafija() -> None:
    s, sd = _settle()
    casos = [(c, y) for curva, y in (("lecap", 0.31), ("cer", 0.09), ("tamar", 0.33), ("corp_dlk", 0.07),
                                     ("corp_uva", 0.085), ("bonares", 0.11), ("globales", 0.105),
                                     ("corp_hdmep", 0.08))
             for c in _muestra(curva, 2)]
    assert len(casos) >= 10
    for code, y in casos:
        m = pricing.compute_metrics(code, "tir", y, s, include_cashflows=False, sens=True)
        assert not m.get("error"), (code, m.get("error"))
        it = _item(code, 1_000_000.0, y, settle=s)
        mon = it["fl"]["moneda"]
        res = cff.combinar([it], sd, mon, cff.tabla_fx(None, None))
        assert res["unica"] and [v["key"] for v in res["vistas"]] == ["cons"], code
        v = res["vistas"][0]
        assert v["moneda"] == mon and v["n"] == 1 and v["pct_mercado"] == pytest.approx(1.0)
        b = v["base"]
        assert b["tir"] == pytest.approx(y, abs=1e-8), code
        assert b["dur"] == pytest.approx(m["duration"], rel=1e-6), code
        assert b["md"] == pytest.approx(m["mduration"], rel=1e-6), code
        assert b["conv"] == pytest.approx(m["convexity"], rel=1e-5), code
        # Average life: rentafija pondera la amortización de la ficha (sin el
        # ajuste) y el flujo del fondo la PLATA que amortiza (con el ajuste).
        # Son iguales mientras todos los pagos pendientes llevan el mismo
        # ajuste; en las ~10 ruedas antes de un pago de un CER / UVA / dólar
        # linked ese cupón ya tiene su índice publicado y los demás van al de
        # la liquidación (DICP el 16/12/2026, a dos semanas del pago del
        # 31/12: 3,5389 contra 3,5414). Ahí se compara contra la cuenta en
        # plata, y la de rentafija queda cerca.
        fl_ = it["fl"]
        aj = np.array([r["ajuste"] for r in pricing.cashflow_table(code, s, "pendientes")["rows"]], dtype=float)
        if np.allclose(aj, aj[0], rtol=1e-12, atol=0.0):
            assert b["al"] == pytest.approx(m["average_life"], rel=1e-6), code
        else:
            t_ = (fl_["pago"] - sd.toordinal()) / 365.0
            assert b["al"] == pytest.approx(float((t_ * fl_["ab"]).sum() / fl_["ab"].sum()), rel=1e-9), code
            assert b["al"] == pytest.approx(m["average_life"], rel=5e-3), code
        assert v["tir_pp"] == pytest.approx(y)
        # el valor es VN × el precio sucio que da esa TIR: Σ flujo · (1 + y)^(−t)
        fl = it["fl"]
        t = (fl["pago"] - sd.toordinal()) / 365.0
        assert v["valor"] == pytest.approx(1e6 * float(np.sum((fl["rb"] + fl["ab"]) * (1 + y) ** -t)), rel=1e-12)
        assert len(v["filas"]) == len(fl["pago"]) and sum(f["tb"] for f in v["filas"]) == pytest.approx(b["total"])
        d = res["detalle"][0]
        assert d["fuente"] == "mercado" and d["pct"] == pytest.approx(1.0) and d["n"] == len(fl["pago"])


# ── proyectado = flujo de hoy × índice proyectado ÷ índice usado ─────────────
def test_sin_indice_el_proyectado_es_el_mismo_flujo() -> None:
    s, _ = _settle()
    for curva in ("lecap", "tamar", "bonares", "globales"):
        for c in _muestra(curva, 2):
            fl = cff.flujos_ficha(c, s)
            assert fl["kind"] not in ("cer", "uva", "a3500") or fl["kind"] == "", (c, fl["kind"])
            assert np.array_equal(fl["rp"], fl["rb"]) and np.array_equal(fl["ap"], fl["ab"]), c
            assert not fl["fuera"].any() and fl["fin"] is None
            assert fl["moneda"] == ("USB" if curva == "bonares" else "USD" if curva == "globales" else "ARS")


def test_proyectado_cer_y_dlk_contra_una_cuenta_aparte() -> None:
    import rentafija

    s, sd = _settle()
    probados = 0
    for curva, clave, col, obs in (("cer", "cer_proyectado", "CER", "CER"),
                                   ("corp_dlk", "a3500_proyectado", "tca3500", "a3500")):
        proy, observado = rentafija.inputs[clave], rentafija.inputs[obs]
        fin, obs_fin = proy.index[-1], observado.index[-1]
        for c in _muestra(curva, 4, min_pagos=2):
            fl = cff.flujos_ficha(c, s)
            obj = bond_universe.get(c)
            lag = int(getattr(obj, "dias_lag_ajuste", 0) or 0)
            tabla = pricing.cashflow_table(c, s, "pendientes")["rows"]
            assert fl["kind"] == ("cer" if curva == "cer" else "a3500") and fl["fin"] == fin and fl["moneda"] == "ARS"
            for k, r in enumerate(tabla):
                adj = rentafija.n_dias_laborales(r["fecha_cpn"], lag)
                if adj <= obs_fin:
                    esperado = 1.0                          # el índice ya está publicado: no cambia
                else:
                    arriba = float(proy.loc[min(adj, fin), col]) if min(adj, fin) in proy.index \
                        else float(proy[proy.index <= adj].iloc[-1][col])
                    if curva == "cer":
                        abajo = float(proy.loc[rentafija.n_dias_laborales(sd, lag), col])
                    else:
                        abajo = r["ajuste"] / float(getattr(obj, "factor_capitalizacion", 1.0) or 1.0)
                    esperado = arriba / abajo
                assert fl["rp"][k] + fl["ap"][k] == pytest.approx(r["total"] * esperado, rel=1e-10), (c, k)
                assert fl["rb"][k] + fl["ab"][k] == pytest.approx(r["total"], rel=1e-12)
                assert bool(fl["fuera"][k]) == (adj > fin), (c, k)
                probados += 1
            assert float(np.sum(fl["rp"] + fl["ap"])) > float(np.sum(fl["rb"] + fl["ab"]))   # proyecciones al alza
    assert probados >= 20


def test_proyectado_cerca_de_la_ficha_hermana_j() -> None:
    """No se usa la ficha «j» (está cargada aparte y difiere en algo más que
    el índice), pero el flujo proyectado tiene que quedar cerca: < 0,5 % por
    cupón en los CER, dentro del horizonte de la proyección."""
    s, _ = _settle()
    vistos = 0
    for c in curves.build_curve_codes().get("cer") or []:
        if c.endswith(("j", "v")) or bond_universe.get(c + "j") is None:
            continue
        fl, tj = cff.flujos_ficha(c, s), pricing.cashflow_table(c + "j", s, "pendientes")
        if fl["error"] or tj["error"] or len(tj["rows"]) != len(fl["pago"]):
            continue
        tot_j = np.array([r["total"] for r in tj["rows"]])
        dentro = ~fl["fuera"]
        if dentro.any():
            assert np.max(np.abs((fl["rp"] + fl["ap"])[dentro] / tot_j[dentro] - 1.0)) < 5e-3, c
            vistos += 1
    assert vistos >= 3


def test_despues_del_final_de_la_proyeccion_el_indice_queda_plano_y_se_avisa(monkeypatch) -> None:
    import rentafija

    s, sd = _settle()
    largo = next(c for c in _muestra("cer", 12, min_pagos=3)
                 if date.fromordinal(int(cff.flujos_ficha(c, s)["pago"][-1])) > sd + timedelta(days=500))
    corte = sd + timedelta(days=300)
    proy = rentafija.inputs["cer_proyectado"]
    corta = proy[proy.index <= corte]
    monkeypatch.setitem(rentafija.inputs, "cer_proyectado", corta)      # otra serie: otra huella, otro memo
    fl = cff.flujos_ficha(largo, s)
    assert fl["fin"] == corta.index[-1] and fl["fuera"].any() and not fl["fuera"].all()
    lag = int(getattr(bond_universe.get(largo), "dias_lag_ajuste", 0) or 0)
    plano = float(corta.iloc[-1]["CER"]) / float(corta.loc[rentafija.n_dias_laborales(sd, lag), "CER"])
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = (fl["rp"] + fl["ap"]) / (fl["rb"] + fl["ab"])
    assert np.allclose(ratio[fl["fuera"]], plano, rtol=1e-10)           # el último valor, no el de la liquidación
    assert plano > 1.0 and np.all(ratio[~fl["fuera"]] <= plano + 1e-12)
    res = cff.combinar([_item(largo, 1e6, 0.09, settle=s)], sd, "ARS", cff.tabla_fx(None, None))
    nota = next(n for n in res["notas"] if n["tipo"] == "indice")
    assert nota["indice"] == "CER" and nota["fin"] == corta.index[-1] and 0 < nota["pct"] < 1
    assert nota["monto"] == pytest.approx(1e6 * float(np.sum((fl["rp"] + fl["ap"])[fl["fuera"]])), rel=1e-9)


# ── por moneda y consolidado, contra una cuenta independiente ────────────────
def _fl(mon: str, dias: List[int], renta: List[float], amort: List[float], sd: date, proy: float = 1.0) -> Dict[str, Any]:
    pago = np.array([sd.toordinal() + d for d in dias], dtype=np.int64)
    rb, ab = np.array(renta, dtype=float), np.array(amort, dtype=float)
    return {"error": None, "moneda": mon, "kind": "", "fin": None, "indice": "", "pago": pago, "cupon": pago,
            "rb": rb, "ab": ab, "rp": rb * proy, "ap": ab * proy, "fuera": np.zeros(len(dias), dtype=bool)}


def _sintetico(sd: date) -> List[Dict[str, Any]]:
    return [
        {"code": "PESO", "ficha": "PESO", "nombre": "", "cantidad": 2e9, "valor_cartera": 2.0e9, "tir": 0.30,
         "fl": _fl("ARS", [180, 365, 730], [0.10, 0.10, 0.10], [0.0, 0.5, 0.5], sd, proy=1.25)},
        {"code": "CABLE", "ficha": "CABLE", "nombre": "", "cantidad": 3e6, "valor_cartera": 3.5e9, "tir": 0.10,
         "fl": _fl("USD", [180, 365, 1460], [0.04, 0.04, 0.04], [0.0, 0.0, 1.0], sd)},
        {"code": "MEP", "ficha": "MEP", "nombre": "", "cantidad": 1e6, "valor_cartera": 1.2e9, "tir": 0.12,
         "fl": _fl("USB", [365, 730], [0.05, 0.05], [0.5, 0.5], sd)},
    ]


def _crecimiento(tasa_diaria: float, fin: date):
    def f(ordinales, settle_ord):
        o = np.asarray(ordinales, dtype=float)
        return 1.0 + tasa_diaria * (o - settle_ord), fin
    return f


def test_por_moneda_y_consolidado_contra_una_cuenta_independiente(monkeypatch) -> None:
    sd = date(2027, 1, 4)
    fx = cff.tabla_fx(1400.0, 1500.0)
    monkeypatch.setattr(cff, "crecimiento_fx", _crecimiento(0.0005, sd + timedelta(days=4000)))
    items = _sintetico(sd)
    res = cff.combinar(items, sd, "ARS", fx)
    assert [v["key"] for v in res["vistas"]] == ["cons", "ARS", "USB", "USD"] and not res["unica"]
    assert res["monedas"] == ["ARS", "USB", "USD"] and res["usa_fx"] and res["usa_fx_proy"]
    por = {v["key"]: v for v in res["vistas"]}
    a_ars = {"ARS": 1.0, "USD": 1400.0, "USB": 1500.0}

    # cuenta independiente: valor y flujos por moneda y consolidados, raíz con scipy
    valores, base, proy = {}, {}, {}
    cons_b: Dict[int, float] = {}
    cons_p: Dict[int, float] = {}
    v_cons = 0.0
    for it in items:
        fl, m = it["fl"], it["fl"]["moneda"]
        dias = (fl["pago"] - sd.toordinal()).tolist()
        tot = (fl["rb"] + fl["ab"]).tolist()
        totp = (fl["rp"] + fl["ap"]).tolist()
        val = it["cantidad"] * sum(x * (1 + it["tir"]) ** (-d / 365.0) for x, d in zip(tot, dias))
        valores[m] = valores.get(m, 0.0) + val
        v_cons += val * a_ars[m]
        for d, x, xp in zip(dias, tot, totp):
            base.setdefault(m, {})[d] = base.get(m, {}).get(d, 0.0) + x * it["cantidad"]
            proy.setdefault(m, {})[d] = proy.get(m, {}).get(d, 0.0) + xp * it["cantidad"]
            g = 1.0 if m == "ARS" else 1.0 + 0.0005 * d       # el dólar sigue al A3500 proyectado
            cons_b[d] = cons_b.get(d, 0.0) + x * it["cantidad"] * a_ars[m]
            cons_p[d] = cons_p.get(d, 0.0) + xp * it["cantidad"] * a_ars[m] * g

    def raiz(flujo: Dict[int, float], valor: float) -> float:
        return brentq(lambda r: sum(x * (1 + r) ** (-d / 365.0) for d, x in flujo.items()) - valor, -0.9, 10.0, xtol=1e-14)

    def dur(flujo: Dict[int, float], y: float) -> float:
        pv = {d: x * (1 + y) ** (-d / 365.0) for d, x in flujo.items()}
        return sum(d / 365.0 * p for d, p in pv.items()) / sum(pv.values())

    for m in ("ARS", "USB", "USD"):
        v = por[m]
        assert v["valor"] == pytest.approx(valores[m], rel=1e-12) and v["moneda"] == m
        yb, yp = raiz(base[m], valores[m]), raiz(proy[m], valores[m])
        assert v["base"]["tir"] == pytest.approx(yb, abs=1e-9) and v["proy"]["tir"] == pytest.approx(yp, abs=1e-9)
        assert v["base"]["dur"] == pytest.approx(dur(base[m], yb), rel=1e-9)
        assert v["proy"]["dur"] == pytest.approx(dur(proy[m], yp), rel=1e-9)
        assert v["base"]["total"] == pytest.approx(sum(base[m].values())) and len(v["filas"]) == len(base[m])
        assert v["pct"] == pytest.approx(valores[m] * a_ars[m] / v_cons, rel=1e-12)
    # un bono solo en su moneda: su TIR; y en dólares la proyección no cambia nada
    assert por["USD"]["base"]["tir"] == pytest.approx(0.10, abs=1e-9) and por["USB"]["proy"]["tir"] == pytest.approx(0.12, abs=1e-9)
    assert por["ARS"]["proy"]["tir"] > por["ARS"]["base"]["tir"] == pytest.approx(0.30, abs=1e-9)

    c = por["cons"]
    assert c["valor"] == pytest.approx(v_cons, rel=1e-12) and c["moneda"] == "ARS" and c["n"] == 3 and c["pct"] == 1.0
    yb, yp = raiz(cons_b, v_cons), raiz(cons_p, v_cons)
    assert c["base"]["tir"] == pytest.approx(yb, abs=1e-9) and c["proy"]["tir"] == pytest.approx(yp, abs=1e-9)
    assert c["base"]["dur"] == pytest.approx(dur(cons_b, yb), rel=1e-9) and c["proy"]["dur"] == pytest.approx(dur(cons_p, yp), rel=1e-9)
    assert c["base"]["total"] == pytest.approx(sum(cons_b.values())) and c["proy"]["total"] == pytest.approx(sum(cons_p.values()))
    assert [f["fecha"] for f in c["filas"]] == [sd + timedelta(days=d) for d in sorted(cons_b)]
    assert sum(por[m]["pct"] for m in ("ARS", "USB", "USD")) == pytest.approx(1.0)
    # el promedio ponderado de las TIR de cada papel es OTRA cosa que la TIR del flujo
    pp = sum(it["tir"] * it["cantidad"] * sum(x * (1 + it["tir"]) ** (-d / 365.0)
             for x, d in zip((it["fl"]["rb"] + it["fl"]["ab"]).tolist(), (it["fl"]["pago"] - sd.toordinal()).tolist()))
             * a_ars[it["fl"]["moneda"]] for it in items) / v_cons
    assert c["tir_pp"] == pytest.approx(pp, rel=1e-12) and abs(c["tir_pp"] - c["base"]["tir"]) > 1e-4
    # cada fecha dice QUIÉN paga, del que más paga al que menos, con el monto de cada uno
    f365 = next(f for f in c["filas"] if f["fecha"] == sd + timedelta(days=365))
    esperado = sorted(((it["code"],
                        sum(x for x, d in zip((it["fl"]["rb"] + it["fl"]["ab"]).tolist(),
                                              (it["fl"]["pago"] - sd.toordinal()).tolist()) if d == 365)
                        * it["cantidad"] * a_ars[it["fl"]["moneda"]]) for it in items),
                      key=lambda p: (-p[1], p[0]))
    assert f365["n"] == 3 and {p[0] for p in f365["pagan"]} == {"CABLE", "MEP", "PESO"}
    assert [p[0] for p in f365["pagan"]] == [p[0] for p in esperado]
    assert f365["codes"] == ", ".join(p[0] for p in esperado)
    for (cod, b, _p), (cod_e, b_e) in zip(f365["pagan"], esperado):
        assert cod == cod_e and b == pytest.approx(b_e, rel=1e-12)
    assert sum(p[1] for p in f365["pagan"]) == pytest.approx(f365["tb"], rel=1e-12)
    assert sum(p[2] for p in f365["pagan"]) == pytest.approx(f365["tp"], rel=1e-12)
    # barras por trimestre / año: suman el total
    assert sum(b["ars"] for b in c["base"]["bars"]) == pytest.approx(c["base"]["total"])
    assert max(b["alto"] for b in c["proy"]["bars"]) == pytest.approx(100.0)


def test_consolidado_en_un_fondo_en_dolares(monkeypatch) -> None:
    sd = date(2027, 1, 4)
    monkeypatch.setattr(cff, "crecimiento_fx", _crecimiento(0.0005, sd + timedelta(days=200)))
    items = _sintetico(sd)
    res = cff.combinar(items, sd, "USD", cff.tabla_fx(1400.0, 1500.0))
    c = res["vistas"][0]
    assert c["key"] == "cons" and c["moneda"] == "USD"
    peso = items[0]
    dias = (peso["fl"]["pago"] - sd.toordinal()).astype(float)
    # los pesos pasan a dólares al CCL de hoy; proyectados, se dividen por el camino del dólar
    base_pesos = float(np.sum((peso["fl"]["rb"] + peso["fl"]["ab"]) * peso["cantidad"])) / 1400.0
    proy_pesos = float(np.sum((peso["fl"]["rp"] + peso["fl"]["ap"]) * peso["cantidad"] / (1.0 + 0.0005 * dias))) / 1400.0
    usd = float(np.sum((items[1]["fl"]["rb"] + items[1]["fl"]["ab"]) * items[1]["cantidad"]))
    mep = float(np.sum((items[2]["fl"]["rb"] + items[2]["fl"]["ab"]) * items[2]["cantidad"])) * 1500.0 / 1400.0
    assert c["base"]["total"] == pytest.approx(base_pesos + usd + mep, rel=1e-12)
    assert c["proy"]["total"] == pytest.approx(proy_pesos + usd + mep, rel=1e-12)
    # el dólar proyectado termina antes que los flujos en pesos: se avisa cuánto cae después
    nota = next(n for n in res["notas"] if n["tipo"] == "fx")
    assert nota["fin"] == sd + timedelta(days=200) and 0 < nota["pct"] < 1


def test_sin_tipo_de_cambio_sin_precio_y_una_sola_moneda() -> None:
    sd = date(2027, 1, 4)
    items = _sintetico(sd)
    # sin CCL ni MEP: los dólares quedan en su flujo, no entran al consolidado en pesos
    res = cff.combinar(items, sd, "ARS", cff.tabla_fx(None, None))
    assert [v["key"] for v in res["vistas"]] == ["cons", "ARS", "USB", "USD"]
    assert res["vistas"][0]["n"] == 1 and {it["code"] for it in res["sin_fx"]} == {"CABLE", "MEP"} and not res["unica"]
    assert res["vistas"][0]["base"]["tir"] == pytest.approx(0.30, abs=1e-9)
    # sin TIR de mercado: vale lo que dice la cartera (pasado a la moneda del bono), y se marca
    items[1] = dict(items[1], tir=None)
    res = cff.combinar(items, sd, "ARS", cff.tabla_fx(1400.0, 1500.0))
    d = next(x for x in res["detalle"] if x["code"] == "CABLE")
    assert d["fuente"] == "cartera" and d["tir"] is None and d["valor"] == pytest.approx(3.5e9 / 1400.0)
    assert d["desvio"] == pytest.approx(0.0, abs=1e-12)
    usd = next(v for v in res["vistas"] if v["key"] == "USD")
    assert usd["pct_mercado"] == 0.0 and usd["tir_pp"] is None and usd["base"]["tir"] is not None
    # ni TIR ni valor: no se puede valuar, queda afuera (y se devuelve para listarlo)
    items[2] = dict(items[2], tir=float("nan"), valor_cartera=None)
    res = cff.combinar(items, sd, "ARS", cff.tabla_fx(1400.0, 1500.0))
    assert [it["code"] for it in res["sin_valor"]] == ["MEP"] and "USB" not in [v["key"] for v in res["vistas"]]
    # todo en la moneda del fondo: una sola vista, sin duplicar
    res = cff.combinar(items[:1], sd, "ARS", cff.tabla_fx(None, None))
    assert res["unica"] and [v["key"] for v in res["vistas"]] == ["cons"] and not res["usa_fx"]
    assert cff.combinar([], sd, "ARS", cff.tabla_fx(None, None))["vistas"] == []


# ── la sub-pestaña: cobertura, faltantes, HTTP y fondos visibles ─────────────
_PN = 5.0e10
_TIRS = {"lecap": 0.31, "cer": 0.09, "corp_dlk": 0.07, "bonares": 0.11}


@pytest.fixture()
def cartera(monkeypatch):
    """Fondo 77 en pesos con un bono de cada tipo (elegidos de las curvas de
    hoy), una ON sin ficha, una acción, caja y un bono ya vencido; precios
    sembrados en el store para que cada papel tenga su TIR de mercado."""
    bond_universe.ensure_loaded()
    s, _ = _settle()
    elegidos = {curva: _muestra(curva, 1)[0] for curva in _TIRS}
    vencido = next((c for c in bond_universe._objs
                    if "venció" in str(cff.flujos_ficha(c, s).get("error") or "") and bond_universe.get(c + "j") is None), None)
    holdings = [
        {"cod_fondo": 77, "cod_delta": elegidos["lecap"], "especie": "LETRA", "cantidad": 8.0e9, "valor": 9.0e9, "clase": "Títulos Públicos"},
        {"cod_fondo": 77, "cod_delta": elegidos["cer"], "especie": "BONCER", "cantidad": 1.0e9, "valor": 1.2e10, "clase": "Títulos Públicos"},
        {"cod_fondo": 77, "cod_delta": elegidos["corp_dlk"], "especie": "ON DLK", "cantidad": 4.0e6, "valor": 6.0e9, "clase": "Renta Fija"},
        {"cod_fondo": 77, "cod_delta": elegidos["bonares"], "especie": "BONAR", "cantidad": 6.0e6, "valor": 5.0e9, "clase": "Títulos Públicos"},
        {"cod_fondo": 77, "cod_delta": "ZZZZ9", "especie": "ON DESCONOCIDA 2031", "cantidad": 5.0e6, "valor": 4.0e9, "clase": "Renta Fija"},
        {"cod_fondo": 77, "cod_delta": "GGAL", "especie": "GRUPO GALICIA", "cantidad": 2.0e5, "valor": 2.0e9, "clase": "Acciones"},
        {"cod_fondo": 77, "cod_delta": "$", "especie": "PESOS", "cantidad": 1.0e9, "valor": 1.0e9, "clase": "Liquidez"},
        {"cod_fondo": 88, "cod_delta": elegidos["lecap"], "especie": "LETRA", "cantidad": 1.0e9, "valor": 1.1e9, "clase": "Títulos Públicos"},
    ]
    if vencido:
        holdings.insert(5, {"cod_fondo": 77, "cod_delta": vencido, "especie": "BONO VENCIDO", "cantidad": 1.0e8,
                            "valor": 5.0e8, "clase": "Títulos Públicos"})
    cache = {"loaded": True, "error": None, "holdings": holdings, "pn": {77: _PN, 88: 1.2e9},
             "fondos": {77: "Renta Mixta", 88: "Solo Letras"}, "monedas": {77: "ARS", 88: "ARS"},
             "paths": {}, "asof": "11/12/2026 10:00", "by_code": {}}
    monkeypatch.setattr(positions, "_cache", cache)
    store = mds.get_store()
    antes = set(store._data)
    for curva, code in elegidos.items():
        m = pricing.compute_metrics(code, "tir", _TIRS[curva], s, include_cashflows=False)
        assert not m.get("error"), (code, m.get("error"))
        px = float(m["precio_mercado_pct"])
        store.update_from_md(syms.md_symbol(code, "24hs"), {"LA": {"price": px, "size": 1000, "date": "1"},
                                                           "CL": {"price": px, "date": "0"}})
    yield {"elegidos": elegidos, "vencido": vencido}
    with store._lock:                              # no dejarle precios a los tests que siguen
        for k in set(store._data) - antes:
            store._data.pop(k, None)


def test_cobertura_faltantes_y_tir_del_fondo(cartera) -> None:
    from backend.routes import posiciones as rp

    el = cartera["elegidos"]
    ctx = rp._cashflow_ctx(77, "24hs", None, ccl=1400.0, mep=1450.0)
    assert ctx["mon_fondo"] == "ARS" and ctx["mon_informada"] and ctx["nombre"].endswith("Renta Mixta")
    det = {d["code"]: d for d in ctx["detalle"]}
    assert set(det) == set(el.values())
    # cada papel entra con SU TIR de mercado: la misma de la fila de Tenencias (el precio
    # sembrado pasa por el store, que lo redondea: en una letra corta son un par de bps)
    s, _ = _settle()
    tir_fila = {code: rp._row_for_code(code, "24hs", settle=s)["tirea"] for code in el.values()}
    for curva, code in el.items():
        assert det[code]["fuente"] == "mercado" and det[code]["tir"] == tir_fila[code], code
        assert tir_fila[code] == pytest.approx(_TIRS[curva], abs=2e-3), code
    assert det[el["bonares"]]["moneda"] == "USB" and det[el["cer"]]["moneda"] == "ARS"
    assert [v["key"] for v in ctx["vistas"]] == ["cons", "ARS", "USB"]
    por = {v["key"]: v for v in ctx["vistas"]}
    assert por["USB"]["base"]["tir"] == pytest.approx(tir_fila[el["bonares"]], abs=1e-8)   # un bono solo en esa moneda
    assert por["USB"]["proy"]["tir"] == pytest.approx(tir_fila[el["bonares"]], abs=1e-8)
    assert min(tir_fila.values()) < por["cons"]["base"]["tir"] < max(tir_fila.values())
    assert por["ARS"]["proy"]["total"] > por["ARS"]["base"]["total"]            # CER y dollar linked proyectados
    assert por["ARS"]["proy"]["tir"] > por["ARS"]["base"]["tir"]
    assert por["cons"]["valor"] == pytest.approx(por["ARS"]["valor"] + por["USB"]["valor"] * 1450.0, rel=1e-12)
    assert ctx["fx"]["ccl"] == 1400.0 and ctx["fx"]["mep"] == 1450.0 and ctx["fx"]["ccl_manual"]

    cob = ctx["cob"]
    cubierto = 9.0e9 + 1.2e10 + 6.0e9 + 5.0e9
    assert cob["sobre_pn"] and cob["cubierto"] == pytest.approx(cubierto) and cob["pct"] == pytest.approx(cubierto / _PN)
    assert cob["n_cubiertas"] == 4 and cob["n_tenencias"] == (8 if cartera["vencido"] else 7)
    assert cob["calcs"] == ["ZZZZ9"] and cob["pct_calcs"] == pytest.approx(4.0e9 / _PN)
    grupos = {g["key"]: g for g in ctx["grupos"]}
    assert [f["code"] for f in grupos["ficha"]["filas"]] == ["ZZZZ9"] and grupos["ficha"]["pct"] == pytest.approx(0.08)
    assert {f["code"] for f in grupos["sin_flujos"]["filas"]} == {"GGAL", "$"}
    assert grupos["sin_flujos"]["valor"] == pytest.approx(3.0e9)
    if cartera["vencido"]:
        f = grupos["error"]["filas"][0]
        assert f["code"] == cartera["vencido"] and "venció" in f["motivo"] and "Sin flujos remanentes" in f["crudo"]
    total = sum(h["valor"] for h in positions.holdings(77))
    assert cob["total_valor"] == pytest.approx(total) and cob["resto"] == pytest.approx(_PN - total)
    assert cob["cubierto"] + cob["falta"] == pytest.approx(total)

    # un fondo con un solo bono: la TIR del fondo ES la del bono, y no hay vistas duplicadas
    solo = rp._cashflow_ctx(88, "24hs")
    assert [v["key"] for v in solo["vistas"]] == ["cons"] and solo["unica"]
    assert solo["vistas"][0]["base"]["tir"] == pytest.approx(tir_fila[el["lecap"]], abs=1e-8)
    assert solo["cob"]["calcs"] == [] and solo["cob"]["n_cubiertas"] == 1
    # las filas por fecha se arman sólo de la vista pedida; las medidas, de todas
    assert [bool(v["filas"]) for v in ctx["vistas"]] == [True, False, False] and ctx["ver"] == "cons"
    usb = rp._cashflow_ctx(77, "24hs", None, ccl=1400.0, mep=1450.0, ver="USB")
    assert [bool(v["filas"]) for v in usb["vistas"]] == [False, False, True] and usb["ver"] == "USB"
    assert [v["base"]["tir"] for v in usb["vistas"]] == [v["base"]["tir"] for v in ctx["vistas"]]
    assert usb["vistas"][2]["n_fechas"] == len(usb["vistas"][2]["filas"]) and usb["vistas"][0]["n_fechas"] > 0
    assert rp._cashflow_ctx(77, "24hs", None, 1400.0, 1450.0, ver="USD")["ver"] == "cons"      # no hay cable en el fondo
    assert all(v["filas"] for v in rp._cashflow_ctx(77, "24hs", None, 1400.0, 1450.0, ver=None)["vistas"])


def test_respeta_los_fondos_visibles_del_usuario(cartera) -> None:
    from backend.routes import posiciones as rp

    oculto = rp._cashflow_ctx(77, "24hs", frozenset({88}))
    assert oculto["cob"] is None and oculto["vistas"] == [] and oculto["faltantes"] == []
    visible = rp._cashflow_ctx(88, "24hs", frozenset({88}))
    assert visible["cob"]["n_cubiertas"] == 1
    assert rp._cashflow_ctx(None, "24hs")["cob"] is None


def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


@pytest.mark.asyncio
async def test_http_cashflow_combinado(cartera, monkeypatch) -> None:
    el = cartera["elegidos"]
    async with _client() as ac:
        r = await ac.get("/posiciones/cashflow", params={"fondo": "77", "plazo": "24hs", "ccl": "1.400", "mep": "1.450,50"})
        assert r.status_code == 200
        h = r.text
        assert 'class="cf-wrap" data-ver="cons" data-modo="base"' in h and "Cashflow combinado · 77 — Renta Mixta" in h
        assert ">Pagan</th>" in r.text and ">Bonos</th>" not in r.text and 'class="cf-pagan"' in r.text
        for frag in ("Consolidado en ARS", "ARS · pesos", "USB · dólar MEP", 'id="cf-tbl"', 'data-v="cons"',
                     "Sin proyectar · a índices de hoy", "Proyectado", "Cobertura del cashflow",
                     "Calcs faltantes", "<code>ZZZZ9</code>", "Renta fija sin ficha (falta el calc)",
                     "Sin flujos contractuales (acciones, FCI, liquidez)", "64,0%", "Tenencias que entran al cashflow · 4",
                     'data-csv-of="#cf-tbl"', "dólar sigue al A3500 proyectado",
                     'name="ver" value="cons"', 'name="modo" value="base"',
                     'hx-get="/posiciones/cashflow?ver=ARS"', 'hx-get="/posiciones/cashflow?ver=USB"'):
            assert frag in h, frag
        assert "USD · dólar cable" not in h and "ver=USD" not in h               # esa moneda no está en el fondo
        n_cons = h.count("<tr><td class=\"u-left\">")                            # filas del flujo consolidado
        # el flujo por fecha se arma de UNA vista: cambiarla es otro pedido (y conserva la lectura del gráfico)
        r = await ac.get("/posiciones/cashflow", params={"fondo": "77", "ver": "USB", "modo": "proy", "ccl": "1.400", "mep": "1.450,50"})
        hu = r.text
        assert 'data-ver="USB" data-modo="proy"' in hu and '<table id="cf-tbl" class="cashflows cf-tbl" data-sortable data-v="USB">' in hu
        assert 'name="ver" value="USB"' in hu and 'name="modo" value="proy"' in hu and "montos en USB" in hu
        assert 0 < hu.count("<tr><td class=\"u-left\">") < n_cons
        r = await ac.get("/posiciones/cashflow", params={"fondo": "77", "ver": "USD", "modo": "x"})   # vista que no existe
        assert 'data-ver="cons" data-modo="base"' in r.text
        r = await ac.get("/posiciones/cashflow", params={"fondo": "77", "ver": "<script>"})
        assert r.status_code == 200 and "<script>\"" not in r.text and 'data-ver="cons"' in r.text
        for code in el.values():
            assert f"<b>{code}</b>" in h
        # el tipo de cambio tipeado (es-AR) vuelve en el formulario, marcado como manual
        assert 'name="ccl"' in h and 'value="1.400,00"' in h and 'value="1.450,50"' in h and "cf-manual" in h
        assert "volver a los implícitos" in h
        # un valor que no es un número no rompe: cae al implícito
        assert (await ac.get("/posiciones/cashflow", params={"fondo": "77", "ccl": "abc", "plazo": "xx"})).status_code == 200
        # una sola moneda: una sola fila, sin «consolidado»
        r = await ac.get("/posiciones/cashflow", params={"fondo": "88"})
        assert "Todo el flujo · ARS" in r.text and "Consolidado en" not in r.text and "No falta la ficha" in r.text
        # sin fondo / fondo que no existe: estado vacío, nunca un error
        r = await ac.get("/posiciones/cashflow")
        assert r.status_code == 200 and "Elegí un fondo" in r.text
        r = await ac.get("/posiciones/cashflow", params={"fondo": "999"})
        assert r.status_code == 200 and "Sin tenencias para este fondo" in r.text
        assert (await ac.get("/posiciones/cashflow", params={"fondo": ""})).status_code == 200
        # la página: sub-pestañas; el panel no pide nada hasta que se abre, salvo con ?tab=cf
        r = await ac.get("/posiciones", params={"fondo": "77"})
        assert r.status_code == 200 and 'id="pos-cf"' in r.text and "Cashflow combinado" in r.text
        assert "window.posCfActiva = false" in r.text and 'hx-get="/posiciones/cashflow"' in r.text
        assert "load[window.posCfActiva], reveal" in r.text
        r = await ac.get("/posiciones", params={"fondo": "77", "tab": "cf"})
        assert "window.posCfActiva = true" in r.text and "tab: 'cf'" in r.text
        # un usuario que sólo ve el fondo 88 no recibe nada del 77, ni pidiéndolo a mano
        monkeypatch.setattr(auth, "visible_fondos_for", lambda request: frozenset({88}))
        r = await ac.get("/posiciones/cashflow", params={"fondo": "77"})
        assert r.status_code == 200 and "Sin tenencias para este fondo" in r.text
        assert "ZZZZ9" not in r.text and el["cer"] not in r.text and "Renta Mixta" not in r.text


def test_la_tabla_dice_quien_paga_cada_dia() -> None:
    """Pedido del desk (13/12): en vez de CUÁNTOS bonos pagan ese día, cuáles.
    Van del que más paga al que menos y el tooltip trae el monto de cada uno
    (y el proyectado, si es distinto)."""
    import re

    from backend.routes import posiciones as rp

    sd = date(2027, 1, 4)
    items = [
        {"code": "CHICO", "ficha": "CHICO", "nombre": "", "cantidad": 1e6, "valor_cartera": 1e6, "tir": 0.1,
         "fl": _fl("ARS", [90, 180], [0.1, 0.1], [0.0, 1.0], sd)},
        {"code": "GRANDE", "ficha": "GRANDE", "nombre": "", "cantidad": 5e6, "valor_cartera": 5e6, "tir": 0.1,
         "fl": _fl("ARS", [90], [0.3], [0.0], sd, proy=1.5)},
    ]
    res = cff.combinar(items, sd, "ARS", cff.tabla_fx(None, None))
    v = res["vistas"][0]
    f90, f180 = v["filas"]
    assert f90["codes"] == "GRANDE, CHICO" and f90["n"] == 2
    assert f90["pagan"] == [("GRANDE", pytest.approx(1.5e6), pytest.approx(2.25e6)),
                            ("CHICO", pytest.approx(1e5), pytest.approx(1e5))]
    assert f180["codes"] == "CHICO" and f180["pagan"][0][1] == pytest.approx(1.1e6)
    filas = rp._cf_filas_html(v)
    celdas = re.findall(r'<td class="cf-pagan" title="([^"]*)">([^<]*)</td>', filas)
    assert [c[1] for c in celdas] == ["GRANDE, CHICO", "CHICO"]
    # el tooltip: un renglón por bono, el proyectado sólo cuando cambia
    assert celdas[0][0] == "GRANDE · 1.500.000 · proyectado 2.250.000&#10;CHICO · 100.000"
    assert celdas[1][0] == "CHICO · 1.100.000"
    # ya no hay una columna con la cuenta
    assert not re.search(r"<td[^>]*>2</td></tr>", filas)


def test_el_monto_rapido_da_el_mismo_texto_que_locale_ar() -> None:
    """`_cf_plata` arma el monto en una pasada (el flujo por fecha de una
    cartera grande son miles de montos por pedido): tiene que dar el MISMO
    texto que los filtros de siempre, y un guion para lo que no es un número."""
    import random

    from backend import locale_ar
    from backend.routes import posiciones as rp

    rnd = random.Random(7)
    casos = [0.0, 0.5, 1.5, 2.5, -0.5, 999.995, 1e15 + 0.5, -1234567.891]
    casos += [rnd.uniform(-1e12, 1e12) for _ in range(2000)] + [rnd.uniform(-2, 2) for _ in range(2000)]
    for x in casos:
        assert rp._cf_plata(x, "ARS") == locale_ar.fmt_int(round(x)), x
        assert rp._cf_plata(x, "USD") == locale_ar.fmt_num(x, 2) == rp._cf_plata(x, "USB"), x
    for raro in (None, float("nan"), float("inf"), "abc"):
        assert rp._cf_plata(raro, "ARS") == "—", raro
    assert rp._cf_plata(None, "USD") == "—" and rp._cf_plata(float("nan"), "USD") == "—"
    # la TIR con punto de partida: la misma raíz, desde cualquier lado
    t, cf = np.array([0.5, 1.0, 2.0]), np.array([0.1, 0.1, 1.1])
    y = cff.tir(t, cf, 0.9)
    for y0 in (None, -0.5, 0.0, y, 3.0, float("nan")):
        assert cff.tir(t, cf, 0.9, y0) == pytest.approx(y, abs=1e-12), y0


def test_los_codigos_de_la_cartera_van_escapados() -> None:
    from backend.routes import posiciones as rp

    sd = date(2027, 1, 4)
    it = {"code": '<img src=x onerror=1>', "ficha": 'A"B', "nombre": "<b>x</b>", "cantidad": 1e6, "valor_cartera": 1e6,
          "tir": 0.1, "fl": _fl("ARS", [100], [0.1], [1.0], sd)}
    res = cff.combinar([it], sd, "ARS", cff.tabla_fx(None, None))
    filas = rp._cf_filas_html(res["vistas"][0])
    det = rp._cf_detalle_html(res["detalle"], "ARS")
    assert "<img" not in filas and "&lt;img" in filas
    # la celda «Pagan» y su tooltip: el código de la cartera escapado en los dos lugares
    assert 'title="&lt;img src=x onerror=1&gt; · ' in filas and ">&lt;img src=x onerror=1&gt;</td></tr>" in filas
    assert "<img" not in det and "&lt;img src=x onerror=1&gt;" in det and "<b>x</b>" not in det and "A%22B" in det


# ── la TIR en cada dólar: el canje sobre el valor de hoy (23/12) ─────────────
def _raiz(dias: List[float], montos: List[float], valor: float) -> float:
    return brentq(lambda r: sum(x * (1 + r) ** (-d / 365.0) for d, x in zip(dias, montos)) - valor, -0.9, 50.0, xtol=1e-14)


def test_la_tir_en_cada_dolar_el_ejemplo_del_desk() -> None:
    """Un fondo mitad MEP, mitad cable, a un año: el MEP rinde 1 % en MEP y 6 %
    en cable (se le aplica el descuento del canje), el cable 6 % en cable y 1 %
    en MEP. Todo en cable queda al 6 % y todo en MEP al 1 %. El consolidado de
    siempre (canje constante) da el promedio, y es el mismo en los dos dólares."""
    sd = date(2027, 1, 4)
    mep = 1000.0
    ccl = mep * 1.06 / 1.01                                   # el canje que lleva 1 % en MEP a 6 % en cable
    items = [
        {"code": "MEP1", "ficha": "MEP1", "nombre": "", "cantidad": 1.01e6, "valor_cartera": None, "tir": 0.01,
         "fl": _fl("USB", [365], [0.0], [1.0], sd)},
        {"code": "CAB1", "ficha": "CAB1", "nombre": "", "cantidad": 1.06e6, "valor_cartera": None, "tir": 0.06,
         "fl": _fl("USD", [365], [0.0], [1.0], sd)},
    ]
    fx = cff.tabla_fx(ccl, mep)
    assert fx["canje"] == pytest.approx(1.06 / 1.01 - 1.0, rel=1e-12)
    for mf in ("USD", "USB", "ARS"):
        res = cff.combinar(items, sd, mf, fx, dolares=True)
        d = res["dolares"]
        assert d["canje"] == pytest.approx(fx["canje"]) and d["dos"] and not d["con_pesos"] and not d["proy_distinta"]
        assert d["usb_en_usd"] == pytest.approx(mep / ccl) and d["usd_en_usb"] == pytest.approx(ccl / mep)
        f = {x["key"]: x for x in d["filas"]}
        assert list(f) == ["USB", "USD", "dol"] and all(x["proy_igual"] and x["proy"] is x["base"] for x in d["filas"])
        # lo que paga en MEP: 1 % en MEP, 6 % en cable; vale 1 M en MEP y menos en cable
        b = f["USB"]["base"]
        assert b["USB"]["tir"] == pytest.approx(0.01, abs=1e-10) and b["USD"]["tir"] == pytest.approx(0.06, abs=1e-10)
        assert b["propia"] is b["USB"] and b["dif"] == pytest.approx(0.05, abs=1e-10)
        assert f["USB"]["valor"]["USB"] == pytest.approx(1e6) and f["USB"]["valor"]["USD"] == pytest.approx(1e6 * mep / ccl)
        # lo que paga en cable: 6 % en cable, 1 % en MEP
        b = f["USD"]["base"]
        assert b["USD"]["tir"] == pytest.approx(0.06, abs=1e-10) and b["USB"]["tir"] == pytest.approx(0.01, abs=1e-10)
        assert b["propia"] is b["USD"] and f["USD"]["valor"]["USB"] == pytest.approx(1e6 * ccl / mep)
        # los dos juntos: TODO al 1 % en MEP y TODO al 6 % en cable
        b = f["dol"]["base"]
        assert b["USB"]["tir"] == pytest.approx(0.01, abs=1e-10) and b["USD"]["tir"] == pytest.approx(0.06, abs=1e-10)
        assert b["USB"]["dur"] == pytest.approx(1.0) and b["USD"]["dur"] == pytest.approx(1.0) and f["dol"]["n"] == 2
        # sin pasar nada (canje constante): el consolidado de siempre, entre los dos
        cons = res["vistas"][0]
        assert cons["key"] == "cons" and b["propia"]["tir"] == pytest.approx(cons["base"]["tir"], abs=1e-10)
        assert 0.01 < b["propia"]["tir"] < 0.06
        # por tenencia: su TIR en cada dólar
        det = {x["code"]: x for x in res["detalle"]}
        assert det["MEP1"]["tir_usb"] == pytest.approx(0.01, abs=1e-12) and det["MEP1"]["tir_usd"] == pytest.approx(0.06, abs=1e-10)
        assert det["CAB1"]["tir_usd"] == pytest.approx(0.06, abs=1e-12) and det["CAB1"]["tir_usb"] == pytest.approx(0.01, abs=1e-10)


def test_la_tir_en_cada_dolar_contra_una_cuenta_independiente(monkeypatch) -> None:
    """Las tres lecturas de cada fila, sin proyectar y proyectadas, contra una
    cuenta aparte (raíz con scipy): el canje se aplica al VALOR de lo que paga
    en el otro dólar y su flujo queda igual; los pesos van al tipo de cambio de
    hoy y, proyectados, se dividen por el camino del dólar."""
    sd = date(2027, 1, 4)
    ccl, mep, td = 1400.0, 1500.0, 0.0005                       # canje negativo a propósito: no se asume el signo
    monkeypatch.setattr(cff, "crecimiento_fx", _crecimiento(td, sd + timedelta(days=4000)))
    items = _sintetico(sd)
    fx = cff.tabla_fx(ccl, mep)
    assert fx["canje"] == pytest.approx(ccl / mep - 1.0) and fx["canje"] < 0
    k = {"USB": {"USB": 1.0, "USD": mep / ccl}, "USD": {"USB": ccl / mep, "USD": 1.0}, "ARS": {"USB": 1 / mep, "USD": 1 / ccl}}

    def cuenta(mons: List[str], x: str, modo: str, fijo: bool) -> float:
        """TIR de las tenencias de `mons` vistas en el dólar `x`."""
        dias, montos, valor = [], [], 0.0
        for it in items:
            fl, m = it["fl"], it["fl"]["moneda"]
            if m not in mons:
                continue
            dd = (fl["pago"] - sd.toordinal()).tolist()
            tot = (fl["rb"] + fl["ab"]) if modo == "base" else (fl["rp"] + fl["ap"])
            valor += it["cantidad"] * sum(c * (1 + it["tir"]) ** (-d / 365.0)
                                          for c, d in zip((fl["rb"] + fl["ab"]).tolist(), dd)) * k[m][x]
            for d, c in zip(dd, tot.tolist()):
                if m == "ARS":
                    esc = k["ARS"][x] / ((1.0 + td * d) if modo == "proy" else 1.0)
                else:
                    esc = k[m][x] if (fijo and m != x) else 1.0
                dias.append(d)
                montos.append(c * it["cantidad"] * esc)
        return _raiz(dias, montos, valor)

    por_fondo = {}
    for mf in ("USD", "USB", "ARS"):
        res = cff.combinar(items, sd, mf, fx, dolares=True)
        d = res["dolares"]
        por_fondo[mf] = d
        f = {x["key"]: x for x in d["filas"]}
        assert f["dol"]["n"] == 2 and f["dol"]["proy_igual"] and d["dos"]
        filas_esp = [("USB", ["USB"]), ("USD", ["USD"]), ("dol", ["USB", "USD"])]
        if mf == "ARS":
            # fondo en pesos: el cuadro es sólo de su parte en dólares (sin la fila de todo el flujo)
            assert list(f) == ["USB", "USD", "dol"] and not d["con_pesos"] and not d["proy_distinta"]
        else:
            assert list(f) == ["USB", "USD", "dol", "todo"] and d["con_pesos"] and d["proy_distinta"]
            assert f["todo"]["n"] == 3 and not f["todo"]["proy_igual"]
            filas_esp.append(("todo", ["ARS", "USB", "USD"]))
        for key, mons in filas_esp:
            for modo in ("base", "proy"):
                L = f[key][modo]
                for x in ("USB", "USD"):
                    assert L[x]["tir"] == pytest.approx(cuenta(mons, x, modo, False), abs=1e-9), (mf, key, modo, x)
                # canje constante: da lo mismo en qué dólar se mire
                assert L["propia"]["tir"] == pytest.approx(cuenta(mons, "USD", modo, True), abs=1e-9), (mf, key, modo)
                assert L["propia"]["tir"] == pytest.approx(cuenta(mons, "USB", modo, True), abs=1e-9), (mf, key, modo)
                assert L["dif"] == pytest.approx(L["USD"]["tir"] - L["USB"]["tir"], abs=1e-15)
        # un bono solo: su TIR en su dólar; en el otro, MEP > cable porque acá el canje es negativo
        assert f["USB"]["base"]["USB"]["tir"] == pytest.approx(0.12, abs=1e-9) and f["USD"]["base"]["USD"]["tir"] == pytest.approx(0.10, abs=1e-9)
        assert f["USB"]["base"]["USD"]["tir"] < 0.12 and f["USD"]["base"]["USB"]["tir"] > 0.10 and f["dol"]["base"]["dif"] < 0
        # el valor en cada dólar: de uno al otro va el canje
        for x in d["filas"]:
            if "ARS" not in x["monedas"]:
                assert f["USB"]["valor"]["USD"] == pytest.approx(f["USB"]["valor"]["USB"] * mep / ccl, rel=1e-12)
        if "todo" in f:
            assert f["todo"]["valor"]["USD"] == pytest.approx(f["todo"]["valor"]["USB"] * mep / ccl, rel=1e-12)
        # la duration es la del flujo a esa TIR
        L = f["dol"]["base"]["USD"]
        dias, montos = [], []
        for it in items[1:]:
            dias += (it["fl"]["pago"] - sd.toordinal()).tolist()
            montos += ((it["fl"]["rb"] + it["fl"]["ab"]) * it["cantidad"]).tolist()
        pv = [c * (1 + L["tir"]) ** (-x / 365.0) for c, x in zip(montos, dias)]
        assert L["dur"] == pytest.approx(sum(x / 365.0 * p for x, p in zip(dias, pv)) / sum(pv), rel=1e-9)
        assert L["md"] == pytest.approx(L["dur"] / (1 + L["tir"]), rel=1e-12)
    # el cuadro no depende de la moneda del fondo
    for mf in ("USB", "ARS"):
        for a, b in zip(por_fondo["USD"]["filas"], por_fondo[mf]["filas"]):
            for modo in ("base", "proy"):
                for x in ("propia", "USB", "USD"):
                    assert a[modo][x]["tir"] == pytest.approx(b[modo][x]["tir"], abs=1e-12)
    # en un fondo en dólares, «cada uno en su dólar» de todo el flujo ES el consolidado (las dos lecturas)
    for mf in ("USD", "USB"):
        res = cff.combinar(items, sd, mf, fx, dolares=True)
        todo = next(x for x in res["dolares"]["filas"] if x["key"] == "todo")
        cons = res["vistas"][0]
        assert todo["base"]["propia"]["tir"] == pytest.approx(cons["base"]["tir"], abs=1e-10)
        assert todo["proy"]["propia"]["tir"] == pytest.approx(cons["proy"]["tir"], abs=1e-10)
    # y el flag no cambia nada de lo de siempre
    con, sin = cff.combinar(items, sd, "USD", fx, dolares=True), cff.combinar(items, sd, "USD", fx)
    assert sin["dolares"] is None and all(x["tir_usb"] is None and x["tir_usd"] is None for x in sin["detalle"])
    for a, b in zip(con["vistas"], sin["vistas"]):
        assert a["valor"] == b["valor"] and a["base"]["tir"] == b["base"]["tir"] and a["proy"]["tir"] == b["proy"]["tir"]
        assert [x["tb"] for x in a["filas"]] == [x["tb"] for x in b["filas"]]
    det = {x["code"]: x for x in con["detalle"]}
    assert det["PESO"]["tir_usb"] is None and det["PESO"]["tir_usd"] is None           # los pesos no tienen pata
    assert det["MEP"]["tir_usb"] == pytest.approx(0.12, abs=1e-12) and det["CABLE"]["tir_usd"] == pytest.approx(0.10, abs=1e-12)
    assert det["MEP"]["tir_usd"] == pytest.approx(cuenta(["USB"], "USD", "base", False), abs=1e-9)
    assert det["CABLE"]["tir_usb"] == pytest.approx(cuenta(["USD"], "USB", "base", False), abs=1e-9)


def test_la_tir_en_el_otro_dolar_es_la_de_rentafija_al_precio_con_canje() -> None:
    """Con bonos de verdad: la TIR «en el otro dólar» es la que da la
    calculadora para la MISMA ficha al precio sucio multiplicado por el canje.
    Y no es sumarle el canje: en un bono corto pesa mucho más que en uno largo."""
    s, sd = _settle()
    ccl, mep = 1500.0, 1455.0
    fx = cff.tabla_fx(ccl, mep)
    casos = [(c, y) for curva, y in (("bonares", 0.11), ("globales", 0.105), ("corp_hdmep", 0.08), ("corp_hd", 0.085))
             for c in _muestra(curva, 4)]
    casos = [(c, y) for c, y in casos if cff.flujos_ficha(c, s)["moneda"] in cff.DOLARES]
    assert len(casos) >= 8
    saltos = []
    for code, y in casos:
        it = _item(code, 1_000_000.0, y, settle=s)
        fl = it["fl"]
        m, otro = fl["moneda"], ("USD" if fl["moneda"] == "USB" else "USB")
        res = cff.combinar([it], sd, m, fx, dolares=True)
        f = res["dolares"]["filas"]
        assert [x["key"] for x in f] == [m] and f[0]["base"][m]["tir"] == pytest.approx(y, abs=1e-9), code
        t = (fl["pago"] - sd.toordinal()) / 365.0
        sucio = 100.0 * float(np.sum((fl["rb"] + fl["ab"]) * (1 + y) ** -t))        # por 100 VN, en su dólar
        k = cff.tasa(m, otro, fx)
        ref = pricing.compute_metrics(code, "dirty", sucio * k, s, include_cashflows=False, sens=True)
        assert not ref.get("error"), (code, ref.get("error"))
        L = f[0]["base"][otro]
        assert L["tir"] == pytest.approx(ref["tirea"], abs=5e-7), code
        assert L["dur"] == pytest.approx(ref["duration"], rel=1e-5) and L["md"] == pytest.approx(ref["mduration"], rel=1e-5), code
        d = res["detalle"][0]
        assert d["tir_" + m.lower()] == pytest.approx(y, abs=1e-12) and d["tir_" + otro.lower()] == pytest.approx(L["tir"], abs=1e-10)
        # con CCL > MEP lo que paga en MEP rinde más en cable, y lo que paga en cable rinde menos en MEP
        assert (L["tir"] > y) == (m == "USB"), code
        assert f[0]["base"]["dif"] > 0
        saltos.append((f[0]["base"][m]["dur"], f[0]["base"]["dif"]))
    # ≈ canje ÷ duration: el más corto de la muestra se mueve más que el más largo
    saltos.sort()
    assert saltos[0][1] > saltos[-1][1] and saltos[0][0] < saltos[-1][0]


def test_sin_canje_o_sin_dolares_no_hay_cuadro() -> None:
    sd = date(2027, 1, 4)
    items = _sintetico(sd)
    # el canje existe sólo con los DOS tipos de cambio como dato
    assert cff.tabla_fx(1400.0, None)["canje"] is None and cff.tabla_fx(None, 1500.0)["canje"] is None
    assert cff.tabla_fx(None, None)["canje"] is None and cff.tabla_fx(1500.0, 1500.0)["canje"] == 0.0
    for fx in (cff.tabla_fx(1400.0, None), cff.tabla_fx(None, None)):
        res = cff.combinar(items, sd, "USD", fx, dolares=True)
        assert res["dolares"] == {"sin_canje": True, "filas": []}                  # hay dólares, falta el canje: se dice
        assert all(x["tir_usb"] is None and x["tir_usd"] is None for x in res["detalle"])
    # sin flujos en dólares no hay nada que mostrar
    assert cff.combinar(items[:1], sd, "ARS", cff.tabla_fx(1400.0, 1500.0), dolares=True)["dolares"] is None
    assert cff.combinar([], sd, "ARS", cff.tabla_fx(1400.0, 1500.0), dolares=True)["dolares"] is None
    # CCL = MEP: canje cero, las tres lecturas dan lo mismo
    res = cff.combinar(items[1:], sd, "USD", cff.tabla_fx(1500.0, 1500.0), dolares=True)
    for f in res["dolares"]["filas"]:
        b = f["base"]
        assert b["USB"]["tir"] == pytest.approx(b["USD"]["tir"], abs=1e-12) == pytest.approx(b["propia"]["tir"], abs=1e-12)
        assert b["dif"] == pytest.approx(0.0, abs=1e-12) and f["valor"]["USB"] == pytest.approx(f["valor"]["USD"])
    # un solo dólar en el fondo: una fila (sin «los dos juntos»); con pesos, la del total sólo si el fondo es en dólares
    res = cff.combinar(items[:2], sd, "USD", cff.tabla_fx(1400.0, 1500.0), dolares=True)
    assert [f["key"] for f in res["dolares"]["filas"]] == ["USD", "todo"] and not res["dolares"]["dos"]
    res = cff.combinar(items[:2], sd, "ARS", cff.tabla_fx(1400.0, 1500.0), dolares=True)
    assert [f["key"] for f in res["dolares"]["filas"]] == ["USD"] and not res["dolares"]["con_pesos"]
    # valuado a la cartera (sin TIR de mercado): la TIR en cada dólar sale de ese valor
    sin_tir = [dict(items[2], tir=None, valor_cartera=1.0e6)]                     # 1 M de dólares cable por 1 M de VN
    res = cff.combinar(sin_tir, sd, "USD", cff.tabla_fx(1400.0, 1500.0), dolares=True)
    d = res["detalle"][0]
    fl = sin_tir[0]["fl"]
    dias, montos = (fl["pago"] - sd.toordinal()).tolist(), ((fl["rb"] + fl["ab"]) * 1e6).tolist()
    assert d["fuente"] == "cartera" and d["tir"] is None
    assert d["tir_usd"] == pytest.approx(_raiz(dias, montos, 1.0e6), abs=1e-9)                      # contra su valor en cable
    assert d["tir_usb"] == pytest.approx(_raiz(dias, montos, 1.0e6 * 1400.0 / 1500.0), abs=1e-9)    # y en MEP


def test_la_raiz_rapida_es_la_misma_que_tir() -> None:
    """`_tir_desde` (Newton desde una semilla cercana) es un atajo de `tir`:
    misma raíz, y lo que no cierra lo decide `tir`."""
    rnd = np.random.default_rng(23)
    n = 0
    for i in range(1500):
        m = int(rnd.integers(1, 40))
        t = np.sort(rnd.uniform(0.003, float(rnd.choice([0.05, 0.5, 3.0, 12.0, 30.0])), m))
        cf = rnd.uniform(0.0, 1.0, m) * float(rnd.choice([1e-6, 1.0, 1e9]))
        cf[-1] += cf.sum() * rnd.uniform(0.0, 5.0)
        y = float(rnd.uniform(-0.5, 3.0))
        v = float(np.sum(cf * (1 + y) ** -t))
        k = float(rnd.choice([0.5, 0.9, 0.97, 1.0, 1.03, 1.2, 2.5]))
        dur = float(np.sum(t * cf * (1 + y) ** -t) / v)
        y0 = cff._semilla(y, dur, k) if i % 3 else y + float(rnd.uniform(-0.6, 5.0))    # semilla buena, o mala
        a, b = cff._tir_desde(t, cf, v * k, y0), cff.tir(t, cf, v * k, y0)
        if b is None:
            assert a is None
            continue
        n += 1
        # la misma raíz; si el flujo es tan plano que la raíz no está definida, las dos reproducen el valor
        resid = abs(float(np.sum(cf * (1 + a) ** -t)) / (v * k) - 1.0)
        assert abs(a - b) <= 1e-9 * (1 + abs(b)) or resid < 1e-13, (i, a, b)
        assert resid < 1e-9, (i, a, resid)
    assert n > 1300
    t, cf = np.array([0.5, 1.0]), np.array([5.0, 105.0])
    assert cff._tir_desde(t, cf, 100.0, None) == cff.tir(t, cf, 100.0)                 # sin semilla decide tir
    assert cff._tir_desde(t, cf, None, 0.1) is None and cff._tir_desde(t, cf, 0.0, 0.1) is None
    assert cff._tir_desde(np.array([]), np.array([]), 100.0, 0.1) is None
    assert cff._tir_desde(t, cf, 1e9, 0.1) is None                                     # el flujo no alcanza el valor
    assert cff._tir_desde(t, cf, 100.0, float("nan")) == pytest.approx(cff.tir(t, cf, 100.0), abs=1e-12)
    assert cff._tir_desde(t, cf, 100.0, 5e7) == pytest.approx(cff.tir(t, cf, 100.0), abs=1e-12)   # semilla absurda
    # un bono de un pago: la semilla ya es la raíz
    assert cff._semilla(0.01, 1.0, 1.01 / 1.06) == pytest.approx(0.06, abs=1e-12)
    assert cff._semilla(None, 1.0, 0.9) is None and cff._semilla(0.05, None, 0.9) == 0.05


def test_el_camino_del_dolar_se_guarda_por_ficha_y_no_queda_viejo(monkeypatch) -> None:
    sd = date(2027, 1, 4)
    llamadas = []

    def crec(tasa_diaria: float):
        def f(ordinales, settle_ord):
            llamadas.append(tasa_diaria)
            o = np.asarray(ordinales, dtype=float)
            return 1.0 + tasa_diaria * (o - settle_ord), sd + timedelta(days=4000)
        return f

    monkeypatch.setattr(cff, "crecimiento_fx", crec(0.0005))
    items = _sintetico(sd)
    fx = cff.tabla_fx(1400.0, 1500.0)
    a = cff.combinar(items, sd, "ARS", fx)
    n1 = len(llamadas)
    assert n1 == 2                                                 # los dos bonos en dólares
    b = cff.combinar(items, sd, "ARS", fx)
    assert len(llamadas) == n1 and b["vistas"][0]["proy"]["tir"] == a["vistas"][0]["proy"]["tir"]   # del dict de la ficha
    # otra liquidación u otra función (otro camino): se vuelve a calcular, nunca el guardado
    cff.combinar(items, sd + timedelta(days=1), "ARS", fx)
    assert len(llamadas) == n1 + 2
    monkeypatch.setattr(cff, "crecimiento_fx", crec(0.002))
    c = cff.combinar(items, sd, "ARS", fx)
    assert llamadas[-2:] == [0.002, 0.002] and c["vistas"][0]["proy"]["tir"] > a["vistas"][0]["proy"]["tir"]


def test_cuadro_de_dolares_en_la_pantalla(cartera, monkeypatch) -> None:
    from backend.routes import posiciones as rp

    el = cartera["elegidos"]
    # fondo en pesos: el cuadro es de su parte en dólares (acá, un bonar)
    ctx = rp._cashflow_ctx(77, "24hs", None, ccl=1500.0, mep=1455.0)
    d = ctx["dolares"]
    assert [f["key"] for f in d["filas"]] == ["USB"] and d["canje"] == pytest.approx(1500.0 / 1455.0 - 1.0)
    assert d["filas_html"].count("<tr") == 1 and ' cf-dol-f"' not in d["filas_html"]     # ninguno es «su» dólar
    # el mismo fondo llevado en dólares cable: además, todo el flujo con los pesos (las dos lecturas)
    monkeypatch.setitem(positions._cache["monedas"], 77, "USD")
    ctx = rp._cashflow_ctx(77, "24hs", None, ccl=1500.0, mep=1455.0)
    d = ctx["dolares"]
    assert ctx["mon_fondo"] == "USD" and [f["key"] for f in d["filas"]] == ["USB", "todo"]
    usb = d["filas"][0]
    det = {x["code"]: x for x in ctx["detalle"]}[el["bonares"]]
    assert usb["base"]["USB"]["tir"] == pytest.approx(det["tir"], abs=1e-8) and det["tir_usb"] == det["tir"]
    assert usb["base"]["USD"]["tir"] == pytest.approx(det["tir_usd"], abs=1e-10) and det["tir_usd"] > det["tir"]
    todo, cons = d["filas"][1], ctx["vistas"][0]
    assert todo["base"]["propia"]["tir"] == pytest.approx(cons["base"]["tir"], abs=1e-10)       # el consolidado
    assert todo["proy"]["propia"]["tir"] == pytest.approx(cons["proy"]["tir"], abs=1e-10)
    assert todo["base"]["USD"]["tir"] > todo["base"]["propia"]["tir"] > todo["base"]["USB"]["tir"] - 1e-12
    h = d["filas_html"]
    assert h.count("<tr") == 3 and 'data-k="USB"' in h and 'data-k="todo"' in h and 'data-k="todo-proy"' in h
    assert "USB · dólar MEP" in h and "Todo el flujo, con los pesos" in h and "· proyectado" in h and " pp</td>" in h
    assert h.count(' cf-dol-f"') == 3                             # la columna del dólar del fondo, resaltada
    # la diferencia en pp con signo, y la TIR en es-AR
    from backend import locale_ar
    assert f'+{locale_ar.fmt_num(usb["base"]["dif"] * 100, 2)} pp' in h and locale_ar.fmt_pct(usb["base"]["USD"]["tir"], 2) in h
    assert rp._cf_dolares_html(d, "USB").count(' cf-dol-f"') == 3 and ' cf-dol-f"' not in rp._cf_dolares_html(d, "ARS")
    assert rp._cf_dolares_html(None, "USD") == "" and rp._cf_dolares_html({"sin_canje": True, "filas": []}, "USD") == ""
    # las columnas por tenencia van sólo cuando hay cuadro
    assert ctx["detalle_html"].count('class="cf-d') == 2 * len(ctx["detalle"])
    assert ctx["detalle_html"].count("cf-d-p") == 1                # la TIR propia del único bono en dólares, tenue
    sin = rp._cashflow_ctx(77, "24hs")                             # sin CCL / MEP en el store: no hay canje
    assert sin["dolares"] == {"sin_canje": True, "filas": []} and 'class="cf-d' not in sin["detalle_html"]
    assert rp._cashflow_ctx(88, "24hs", None, ccl=1500.0, mep=1455.0)["dolares"] is None   # sólo letras


@pytest.mark.asyncio
async def test_http_cuadro_de_la_tir_en_cada_dolar(cartera) -> None:
    async with _client() as ac:
        r = await ac.get("/posiciones/cashflow", params={"fondo": "77", "ccl": "1.500", "mep": "1.455"})
        assert r.status_code == 200
        h = r.text
        for frag in ('id="cf-dol"', "La TIR en cada dólar · MEP y cable", "canje de hoy <b>3,09 %</b>", "CCL 1.500,00 ÷ MEP 1.455,00",
                     "Cada uno<br>en su dólar", "Todo en MEP", "Todo en cable", "Cable − MEP", "USB · dólar MEP",
                     "canje ÷ duration", "Un dólar MEP vale hoy 0,9700 dólares cable",
                     "cuesta menos en cable y rinde más", ">TIR MEP</th>", ">TIR cable</th>"):
            assert frag in h, frag
        # fondo en pesos: sólo su parte en dólares, sin la fila de todo el flujo ni columna resaltada
        assert "el dólar del fondo" not in h and "hacen falta el CCL y el MEP" not in h
        assert "Todo el flujo, con los pesos" not in h and "Los flujos en pesos pasan a cada dólar" not in h
        assert h.index('id="cf-resumen"') < h.index('id="cf-dol"') < h.index("Cobertura del cashflow")
        # el mismo fondo llevado en dólares cable: la fila de todo el flujo y el aviso en el consolidado
        positions._cache["monedas"][77] = "USD"
        try:
            r = await ac.get("/posiciones/cashflow", params={"fondo": "77", "ccl": "1.500", "mep": "1.455"})
        finally:
            positions._cache["monedas"][77] = "ARS"
        for frag in ("Todo en cable · el dólar del fondo", "Todo el flujo, con los pesos", "· proyectado",
                     "Los flujos en pesos pasan a cada dólar como en el consolidado", ' cf-dol-f"',
                     "con el canje sólo sobre el valor de hoy, la TIR es la del cuadro"):
            assert frag in r.text, frag
        # canje negativo: el texto no asume el signo
        r = await ac.get("/posiciones/cashflow", params={"fondo": "77", "ccl": "1.400", "mep": "1.450"})
        assert "cuesta más en cable y rinde menos" in r.text and "canje de hoy <b>-3,45 %</b>" in r.text
        # sin CCL y MEP no hay canje: no hay cuadro, y se dice cómo verlo
        r = await ac.get("/posiciones/cashflow", params={"fondo": "77"})
        assert r.status_code == 200 and 'id="cf-dol"' not in r.text and ">TIR MEP</th>" not in r.text
        assert "hacen falta el CCL y el MEP" in r.text
        r = await ac.get("/posiciones/cashflow", params={"fondo": "77", "ccl": "1.500"})    # uno solo tampoco alcanza
        assert 'id="cf-dol"' not in r.text and "hacen falta el CCL y el MEP" in r.text
        # un fondo sin nada en dólares: ni cuadro ni aviso
        r = await ac.get("/posiciones/cashflow", params={"fondo": "88", "ccl": "1.500", "mep": "1.455"})
        assert r.status_code == 200 and 'id="cf-dol"' not in r.text and "hacen falta el CCL" not in r.text
