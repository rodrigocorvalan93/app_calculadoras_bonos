"""Revisión de precisión del 18/12 — lo que no vuelve.

Cada caso se reprodujo antes de tocar el código (los números de "antes" están
en CLAUDE.md, «Revisión 18/12»):

- intereses corridos de los bonos con factor de capitalización (DICP, CUAP):
  se multiplicaban dos veces por el factor;
- la TIR de un precio muy sobre la par "convergía" en la semilla (-99,99 %);
- el autofill de YAS (harness en test_yas_celdas), el parser de números es-AR,
  el total return a vencimiento, el ticket por importe, la TNA absurda y las
  rutas que valuaban sin fecha de liquidación.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import numpy as np
import pytest

from backend.locale_ar import parse_ar_num
from backend.services import bond_universe as bu
from backend.services import pricing

from dias_habiles import days360


def _settle():
    s = pricing.settlement_date_str("24hs")
    return s, datetime.strptime(s, "%d/%m/%Y").date()


def _vivos_con_factor():
    pricing.bond_meta("AL30D")                      # carga el universo
    settle, _ = _settle()
    out = []
    for code, o in sorted(bu._objs.items()):
        f = float(getattr(o, "factor_capitalizacion", 1.0) or 1.0)
        if abs(f - 1.0) < 1e-9:
            continue
        obj = pricing._bond_obj_copy(code)
        try:
            obj.calcula_intereses_corridos(settle)
        except Exception:  # noqa: BLE001 — vencido a esta liquidación
            continue
        out.append((code, f, obj))
    return out


# ── Intereses corridos con factor de capitalización ─────────────────────────


def test_corridos_no_llevan_dos_veces_el_factor_de_capitalizacion() -> None:
    """Corridos = interés del cupón en curso × fracción devengada (la fracción
    de la convención de la ficha). Con el factor dos veces, DICP daba 20,49 por
    1 VN contra un cupón entero de 16,99: más corridos que cupón."""
    probados = 0
    for code, factor, obj in _vivos_con_factor():
        cf = obj.cashflow_cpn
        prox = cf[cf["Fechas"] > obj.fecha_settlement].iloc[0]
        cupon = float(prox["Intereses"]) * float(prox["Ajuste"]) / float(obj.valor_nominal)
        ic = float(obj.intereses_corridos)
        assert ic <= cupon * (1 + 1e-9), (code, ic, cupon)
        if cupon <= 0:
            assert ic == 0.0, code                   # LECAP / BONCAP: todo va en el factor
            continue
        conv = obj.convencion_devengamiento
        if conv == "Actual":
            frac = (obj.fecha_settlement - obj.ultimo_cupon).days / (obj.proximo_cupon - obj.ultimo_cupon).days
        else:
            modo = "EU" if conv == "ISMA-30" else "US_NASD"
            frac = (days360(obj.ultimo_cupon, obj.fecha_settlement, modo)
                    / days360(obj.ultimo_cupon, obj.proximo_cupon, modo))
        assert ic == pytest.approx(cupon * frac, rel=1e-12), (code, factor)
        # el valor técnico es residual ajustado + corridos, sin compensaciones
        vt = float(obj.valor_residual) * float(obj._ajuste_aplicable_corrido) / float(obj.valor_nominal) + ic
        assert float(obj.valor_tecnico) == pytest.approx(vt, rel=1e-14)
        probados += 1
    assert probados >= 1                             # DICP / CUAP mientras vivan


def test_el_precio_clean_y_el_ticket_usan_esos_corridos() -> None:
    """El precio sucio y la TIR no cambiaron; lo que cambia es la partición
    sucio = clean × residual + corridos y el interés / principal del ticket."""
    settle, _ = _settle()
    for code, _f, obj in _vivos_con_factor():
        if float(obj.intereses_corridos) <= 0:
            continue
        m = pricing.compute_metrics(code, "tir", 0.08, settle=settle, include_cashflows=False)
        assert not m.get("error"), (code, m.get("error"))
        ic = float(obj.intereses_corridos)
        assert m["intereses_corridos"] == pytest.approx(ic, rel=1e-12)
        assert m["paridad"] == pytest.approx(m["precio"] / m["valor_tecnico"], rel=1e-9)
        t = pricing.ticket_rows(m, nominales=1_000)
        assert t["interes"] == pytest.approx(round(1_000 * ic, 2), abs=0.011)
        assert t["principal"] + t["interes"] == pytest.approx(t["monto_total"], abs=1e-9)


# ── TIR de un precio muy sobre la par ───────────────────────────────────────


def _muestra_curvas(n_por_curva: int = 3):
    from backend.services import curves as cs
    vistos, out = set(), []
    for _k, codes in cs.build_curve_codes().items():
        for c in list(codes)[:n_por_curva]:
            if c not in vistos:
                vistos.add(c)
                out.append(c)
    return out


def test_tir_con_paridad_alta_es_raiz_y_no_la_semilla() -> None:
    """Con paridad ≥ 1,8 la semilla de Newton es -99,9 % o menos y el corte por
    tamaño de paso la daba por buena. La TIR tiene que reproducir el precio
    (con la semilla como "TIR", el precio de vuelta es astronómico)."""
    settle, sd = _settle()
    probados = largos = 0
    for code in _muestra_curvas():
        venc = getattr(bu._objs.get(code), "vencimiento", None)
        venc = venc.date() if isinstance(venc, datetime) else venc
        for par in (1.8, 1.9, 2.0, 2.6):
            m = pricing.compute_metrics(code, "paridad", par, settle=settle, include_cashflows=False)
            if m.get("error"):
                continue
            t = m["tirea"]
            assert np.isfinite(t) and t > -1.0, (code, par, t)
            back = pricing.compute_metrics(code, "tir", t, settle=settle, include_cashflows=False)
            assert back["precio"] == pytest.approx(m["precio"], rel=1e-5), (code, par, t)
            probados += 1
            # un bono de más de 5 años a paridad 1,9 no rinde -50 %: la TIR
            # verdadera es de un dígito (la semilla era -99,99 %)
            if venc is not None and (venc - sd).days > 5 * 365 and par <= 2.0:
                assert t > -0.5, (code, par, t)
                largos += 1
    assert probados >= 40 and largos >= 5


def test_tir_baja_cuando_sube_el_precio_tambien_sobre_la_par() -> None:
    settle, _ = _settle()
    for code in _muestra_curvas(2):
        tirs = []
        for par in (0.6, 1.0, 1.4, 1.79, 1.81, 1.89, 1.91, 1.99, 2.01, 2.4, 3.0):
            m = pricing.compute_metrics(code, "paridad", par, settle=settle, include_cashflows=False)
            if m.get("error") or not np.isfinite(m.get("tirea", np.nan)):
                tirs = []
                break
            tirs.append(m["tirea"])
        assert all(a > b for a, b in zip(tirs, tirs[1:])), (code, tirs)


def test_la_biseccion_no_corre_en_una_convergencia_normal(monkeypatch) -> None:
    """Es una red de seguridad: con un precio cualquiera cerca de la par, la
    TIR sale de Newton (mismo resultado de siempre) y la bisección no se llama."""
    import rentafija

    llamadas = []
    orig = rentafija._raiz_por_biseccion
    monkeypatch.setattr(rentafija, "_raiz_por_biseccion", lambda *a, **k: llamadas.append(1) or orig(*a, **k))
    settle, _ = _settle()
    pricing._flujos_cache.clear() if hasattr(pricing._flujos_cache, "clear") else None
    for code in _muestra_curvas(2):
        for par in (0.5, 0.9, 1.0, 1.1, 1.5):
            pricing.compute_metrics(code, "paridad", par, settle=settle, include_cashflows=False)
    assert llamadas == []


# ── Parser de números es-AR ─────────────────────────────────────────────────


def test_parse_ar_num_rechaza_lo_mal_formado_y_no_adivina() -> None:
    # lo de siempre no cambia
    assert parse_ar_num("204.600") == 204600.0 and parse_ar_num("1.000") == 1000.0
    assert parse_ar_num("1.234,56") == 1234.56 and parse_ar_num("1.234.567,89") == 1234567.89
    assert parse_ar_num("11.75") == 11.75 and parse_ar_num("87.30") == 87.3
    assert parse_ar_num("-1.234") == -1234.0 and parse_ar_num("+5") == 5.0
    assert parse_ar_num(",5") == 0.5 and parse_ar_num("1\u00a0234,5") == 1234.5
    assert parse_ar_num("96.123456") == 96.123456
    # un entero que arranca en 0 no lleva puntos de miles (daba 85 y 500)
    assert parse_ar_num("0.085") == 0.085 and parse_ar_num("0.500") == 0.5
    assert parse_ar_num("-0.125") == -0.125
    # mal formado → None (daban 1,2345 · 123456 · 5)
    for malo in ("1,234.5", "1.234.56", "+-5", "--5", "-+5", "12.34,5", "1.23,5", "0.123,5",
                 "100.000.00", "1.2.3", "1,2,3", "1..000", ".1.000"):
        assert parse_ar_num(malo) is None, malo


# ── Total return puntual de YAS ─────────────────────────────────────────────


def _bullet_pesos():
    """Una letra / bono bullet a tasa fija en pesos que venza dentro de 10 días
    a 2 años (la que haya: las letras van venciendo)."""
    from backend.services import curves as cs
    _s, sd = _settle()
    for code in cs.build_curve_codes().get("lecap", []):
        o = bu._objs.get(code)
        v = getattr(o, "vencimiento", None)
        v = v.date() if isinstance(v, datetime) else v
        if o is not None and getattr(o, "cupones", None) == 1 and v and 10 < (v - sd).days < 730:
            return code, v
    pytest.skip("sin una letra bullet viva en la curva")


def test_tr_a_vencimiento_anualiza_hasta_el_ultimo_pago() -> None:
    """Salida a 4000 días de una letra que vence antes: el período es hasta el
    cobro, y la TEA de comprar y esperar ES la TIR de entrada."""
    code, venc = _bullet_pesos()
    settle, sd = _settle()
    salida = (sd + timedelta(days=4000)).strftime("%d/%m/%Y")
    out = pricing.tr_puntual(code, "tir", 0.35, settle=settle, fecha_salida=salida)
    assert not out.get("error"), out.get("error")
    assert out["a_vencimiento"] is True and out["dias_salida"] == 4000
    pago = datetime.strptime(out["ultimo_pago"], "%d/%m/%Y").date()
    assert venc <= pago <= venc + timedelta(days=7)          # el hábil de pago
    assert out["dias"] == (pago - sd).days < 4000
    assert out["tea"] == pytest.approx(0.35, abs=1e-9)
    assert out["tna"] == pytest.approx(out["tr"] * 365.0 / out["dias"], rel=1e-12)
    # salida ANTES del vencimiento: como siempre, los días hasta la salida
    antes = pricing.tr_puntual(code, "tir", 0.35, settle=settle,
                               fecha_salida=(sd + timedelta(days=5)).strftime("%d/%m/%Y"))
    assert antes["a_vencimiento"] is False and antes["dias"] == antes["dias_salida"] == 5
    assert antes["ultimo_pago"] is None
    assert antes["tea"] == pytest.approx(0.35, abs=1e-9)     # salida flat, sin cobros


def test_tr_de_un_bono_indexado_dice_que_no_lleva_el_ajuste() -> None:
    settle, _ = _settle()
    esperado = {"CER": "CER", "UVA": "UVA", "A3500": "A3500"}
    vistos = set()
    for code, o in sorted(bu._objs.items()):
        aj = str(getattr(o, "ajuste_sobre_capital", "") or "").upper()
        clave = "PROY" if "PROY" in aj else (aj or "nada")
        if clave in vistos:
            continue
        out = pricing.tr_puntual(code, "tir", 0.08, settle=settle)
        if out.get("error"):
            continue
        vistos.add(clave)
        assert out["sin_ajuste"] == (None if clave in ("PROY", "nada") else esperado[clave]), code
    assert {"CER", "nada"} <= vistos


@pytest.mark.asyncio
async def test_http_tr_muestra_el_periodo_real_y_la_aclaracion() -> None:
    import httpx
    from backend.main import create_app

    code, _venc = _bullet_pesos()
    settle, sd = _settle()
    cer = next(c for c, o in sorted(bu._objs.items())
               if str(getattr(o, "ajuste_sobre_capital", "") or "").upper() == "CER"
               and not pricing.tr_puntual(c, "tir", 0.08, settle=settle).get("error"))
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/yas/tr", data={"code": code, "mode": "tir", "value": "35", "u": "pct",
                                           "plazo": "24hs", "nominales": "1000000",
                                           "fecha_salida": (sd + timedelta(days=4000)).strftime("%d/%m/%Y")})
        assert r.status_code == 200
        assert "El período termina con el último pago" in r.text and "4.000" in r.text
        r = await ac.post("/yas/tr", data={"code": cer, "mode": "tir", "value": "8", "u": "pct",
                                           "plazo": "24hs", "nominales": "1000000"})
        assert r.status_code == 200 and "TR real período" in r.text
        assert "sin el CER que se devengue en el período" in r.text


# ── Ticket por importe ──────────────────────────────────────────────────────


def test_ticket_por_importe_devuelve_los_nominales_del_monto_mostrado() -> None:
    """El monto que la pantalla muestra para N nominales, tipeado como importe,
    da N (con el piso de importe ÷ precio daba N − 1 cuando el monto se había
    redondeado para abajo: 210 de 400 casos)."""
    for precio, ic in ((0.70634, 0.0123), (0.825001, 0.0), (1.0456789, 0.031), (825.0, 47.14)):
        m = {"precio": precio, "intereses_corridos": ic}
        for n in list(range(1, 400)) + [1_000_000, 12_345_678]:
            t = pricing.ticket_rows(m, nominales=n)
            t2 = pricing.ticket_rows(m, importe=t["monto_total"])
            assert t2["vn_ticket"] == n, (precio, n, t2)
            assert t2["resto"] == 0.0 and t2["monto_total"] == t["monto_total"]


def test_ticket_por_importe_es_el_mayor_entero_que_entra() -> None:
    for precio in (0.001, 0.0049, 0.33333, 1.0, 825.0):
        for imp in (0.0, 0.01, 10.0, 1234.56, 1e6):
            t = pricing.ticket_rows({"precio": precio, "intereses_corridos": 0.0}, importe=imp)
            vn, p, tope = Decimal(repr(t["vn_ticket"])), Decimal(repr(precio)), Decimal(repr(imp))
            assert pricing._centavos(vn * p) <= tope, (precio, imp)
            assert pricing._centavos((vn + 1) * p) > tope, (precio, imp)       # uno más ya no entra
            assert t["resto"] >= 0


# ── TNA fuera de rango ──────────────────────────────────────────────────────


def test_una_tna_absurda_es_un_error_y_no_una_tirea_positiva() -> None:
    """180/360 con TNA -500 %: (1 - 2,5)² - 1 = +125 % y la pantalla mostraba
    un precio. Ahora es un error en palabras."""
    settle, _ = _settle()
    m = pricing.compute_metrics("AL30D", "tna", -5.0, settle=settle, include_cashflows=False)
    assert "La TNA no puede ser menor" in (m.get("error") or "") and "200,00" in m["error"]
    assert not np.isfinite(m.get("tirea", np.nan))
    # justo adentro del rango sigue valuando (TIREA apenas arriba de -100 %)
    ok = pricing.compute_metrics("AL30D", "tna", -1.9, settle=settle, include_cashflows=False)
    assert not ok.get("error") and -1.0 < ok["tirea"] < -0.99
    # una TNA normal no cambió
    n = pricing.compute_metrics("AL30D", "tna", 0.10, settle=settle, include_cashflows=False)
    assert n["tirea"] == pytest.approx(1.05 ** 2 - 1, rel=1e-12)


@pytest.mark.asyncio
async def test_http_yas_tna_absurda_dice_el_motivo_sin_el_nombre_de_la_excepcion() -> None:
    import httpx
    from backend.main import create_app

    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/yas/recompute", data={"code": "AL30D", "mode": "tna", "value": "-500", "u": "pct",
                                                  "plazo": "24hs", "nominales": "1000"})
    assert r.status_code == 200
    assert "La TNA no puede ser menor" in r.text and "ValueError" not in r.text


# ── Liquidación explícita en lo que valúa "al mercado" ───────────────────────


def test_alertas_y_credito_valuan_con_la_liquidacion_de_curvas(monkeypatch) -> None:
    """Sin fecha, rentafija usa el plazo habitual de la FICHA: una cargada en
    t + 2 daba otra TIR que la de Curvas para el mismo precio."""
    import inspect

    from backend.routes import credito, ordenes
    from backend.services import alertas

    assert 'settlement_date_str("24hs")' in inspect.getsource(alertas.current_value)
    assert 'settlement_date_str("24hs")' in inspect.getsource(credito)
    assert 'settlement_date_str("24hs")' in inspect.getsource(ordenes._theo_ref)

    vistos = []
    orig = pricing.metrics_for_market_price
    monkeypatch.setattr(pricing, "metrics_for_market_price",
                        lambda code, px, settle=None: vistos.append(settle) or orig(code, px, settle))
    from backend.services import marketdata_store, symbols as syms
    store = marketdata_store.get_store()
    store.update_from_md(syms.md_symbol("AL30D", "24hs"), {"LA": {"price": 61.5, "size": 1, "date": 0}})
    v = alertas.current_value("AL30D", "tir")
    assert v is not None and vistos and vistos[-1] == pricing.settlement_date_str("24hs")
