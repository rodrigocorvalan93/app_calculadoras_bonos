"""Curvas / Mercado / histórico valúan con el precio EXACTO (revisión 18/12).

Antes: `pricing._market_key` redondeaba el precio de mercado a 2 decimales y
calculaba con ese. Una LECAP a 118,945 se valuaba a 118,94 / 118,95. Peor caso
del redondeo, medido sobre las 436 especies de las curvas a una TIR plausible:
mediana ±0,3 bps de TIREA, ±6 bps en una LECAP a un mes (T15E7), ±22 en una ON
a 9 días, ±65 en una a 7; 92 bonos con más de 1 bp. Y la TIR de Curvas no
coincidía con la de YAS para el mismo precio.

Después: 4 decimales (más fino que cualquier tick del mercado) → la TIR de la
fila es la de `compute_metrics` con ese precio. Un precio CONVERTIDO por FX
(pata cruzada, especie en pesos de un bono en dólares) sigue a 2 decimales: su
precisión es la del CCL / MEP y con más decimales cada movimiento del FX
recalcularía toda la curva."""
from __future__ import annotations

import pytest

from backend.routes import curves as cr
from backend.services import bond_universe, curves, fx as fx_svc, marketdata_store, pricing
from backend.services import symbols as syms


def _lecap() -> str:
    bond_universe.ensure_loaded()
    code = next(iter(curves.build_curve_codes().get("lecap") or []), None)
    if code is None:
        pytest.skip("sin LECAP en el universo")
    return code


def test_la_metrica_de_mercado_usa_el_precio_exacto() -> None:
    code = _lecap()
    settle = pricing.settlement_date_str("24hs")
    base = pricing.compute_metrics(code, "tir", 0.30, settle=settle, include_cashflows=False)
    px = round(base["precio_mercado_pct"], 2) + 0.005          # un precio con tercer decimal
    exacto = pricing.compute_metrics(code, "precio", px, settle=settle, include_cashflows=False)
    m = pricing.metrics_for_market_price(code, px, settle)
    assert m is not None
    assert m["tirea"] == exacto["tirea"] and m["tna"] == exacto["tna"]
    # Lo que daba antes: la TIR del precio redondeado a 2 decimales.
    viejo = pricing.compute_metrics(code, "precio", round(px, 2), settle=settle, include_cashflows=False)
    assert viejo["tirea"] != exacto["tirea"]
    # Y 4 decimales alcanzan: el quinto no cambia la clave (ruido de float).
    k1 = pricing._market_key(code, px, settle)
    k2 = pricing._market_key(code, px + 1e-9, settle)
    assert k1 is not None and k2 is not None and k1[0] == k2[0] and k1[2] == round(px, 4)


def test_la_fila_de_curvas_da_la_tir_de_yas_para_el_mismo_precio() -> None:
    code = _lecap()
    settle = pricing.settlement_date_str("24hs")
    base = pricing.compute_metrics(code, "tir", 0.30, settle=settle, include_cashflows=False)
    px = round(base["precio_mercado_pct"], 2) + 0.005
    store = marketdata_store.get_store()
    store.update_from_md(syms.md_symbol(code, "24hs"),
                         {"LA": {"price": px, "size": 1}, "BI": [{"price": px - 0.015, "size": 1}],
                          "OF": [{"price": px + 0.015, "size": 1}]})
    row = cr._row_for_code(code, "24hs", book=True, settle=settle)
    assert row is not None
    for clave, precio in (("tirea", px), ("tirea_bid", px - 0.015), ("tirea_offer", px + 0.015)):
        yas = pricing.compute_metrics(code, "precio", precio, settle=settle, include_cashflows=False)
        assert row[clave] == pytest.approx(yas["tirea"], abs=1e-12), clave


def test_el_precio_convertido_por_fx_sigue_a_dos_decimales() -> None:
    """Pata en pesos de un bono en dólares: el precio ÷ CCL se redondea a 2
    decimales ANTES de la métrica, así un movimiento chico del FX no cambia la
    clave (misma métrica cacheada, sin recalcular la curva)."""
    fx1 = fx_svc.FxSnapshot(ccl=1480.00, usb=1450.00)
    fx2 = fx_svc.FxSnapshot(ccl=1480.02, usb=1450.02)
    a = cr._px_convertido(91_350.0, "ARS", "USD", fx1)
    b = cr._px_convertido(91_350.0, "ARS", "USD", fx2)
    assert a is not None and a == round(a, 2) and a == b
    assert cr._px_convertido(91_350.0, "ARS", "USD", fx_svc.FxSnapshot()) is None      # sin FX: None, no revienta
    # La pata propia no se convierte: llega exacta.
    assert fx_svc.normalize_price(61.7235, "USD", "USD", fx1) == 61.7235


def test_ar_px_muestra_los_decimales_que_trae_el_precio() -> None:
    from backend.locale_ar import fmt_num, fmt_px
    assert fmt_px(87.3) == "87,30" and fmt_px(87.30) == fmt_num(87.3, 2)
    assert fmt_px(118.945) == "118,945"                 # antes "118,94" / "118,95"
    assert fmt_px(118.94500000000001) == "118,945"      # ruido de float del feed
    assert fmt_px(0.1234) == "0,1234" and fmt_px(0.12344) == "0,1234"
    assert fmt_px(82500) == "82.500,00" and fmt_px(1234.5) == "1.234,50"
    assert fmt_px(None) == fmt_num(None, 2) and fmt_px("x") == fmt_num(None, 2)
    # Un precio con 2 decimales se ve EXACTAMENTE como antes (sin cambios de ancho).
    for v in (0.01, 1.0, 56.77, 101.5, 99999.99, 1622.0):
        assert fmt_px(v) == fmt_num(v, 2)


@pytest.mark.asyncio
async def test_http_el_libro_y_la_fila_muestran_el_tercer_decimal() -> None:
    """El click en una punta del libro carga en el ticket el TEXTO de la celda:
    con 2 decimales fijos una punta a x,xx5 entraba redondeada."""
    import httpx

    from backend.main import create_app

    code = _lecap()
    settle = pricing.settlement_date_str("24hs")
    base = pricing.compute_metrics(code, "tir", 0.30, settle=settle, include_cashflows=False)
    px = round(base["precio_mercado_pct"], 2) + 0.005
    store = marketdata_store.get_store()
    store.update_from_md(syms.md_symbol(code, "24hs"),
                         {"LA": {"price": px, "size": 1}, "BI": [{"price": px - 0.015, "size": 10}],
                          "OF": [{"price": px + 0.015, "size": 10}]})
    from backend.locale_ar import fmt_num, fmt_px
    assert fmt_px(px) != fmt_num(px, 2)
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        libro = await c.get(f"/mercado/book/{code}", params={"plazo": "24hs"})
        tabla = await c.get("/curves/table", params={"curve": "lecap", "plazo": "24hs"})
    assert libro.status_code == 200 and tabla.status_code == 200
    for txt in (fmt_px(px), fmt_px(px - 0.015), fmt_px(px + 0.015)):
        assert txt in libro.text, txt
    assert f">{fmt_px(px)}<" in tabla.text
