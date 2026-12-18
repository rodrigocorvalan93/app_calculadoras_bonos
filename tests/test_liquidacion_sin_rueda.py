"""Ruedas SIN liquidación (revisión 18/12): el 24/12 BYMA opera pero no se
liquida. Lo operado a 24 hs el miércoles 23/12/2026 liquida el lunes 28/12 (el
25 es feriado), no el 24.

Antes: `settlement_date_str("24hs")` del 23/12 devolvía 24/12 y toda TIR de ese
día descontaba 4 días de más. Medido sobre las curvas a una TIR plausible: LECAP
−115 bps de mediana (T15E7 32,0 % → 25,5 %), TAMAR −63, CER −17, bonares −4.
Después: 28/12, la misma TIR que con la liquidación puesta a mano.

El 24 sigue siendo día hábil para todo lo demás: hay rueda (se guarda el
cierre) y cuenta para el lag de los índices."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import dias_habiles as dh

_BA = ZoneInfo("America/Argentina/Buenos_Aires")


def test_liquidacion_salta_la_rueda_sin_liquidacion() -> None:
    assert dh.sin_liquidacion(date(2026, 12, 24))
    assert dh.sin_liquidacion(date(2026, 12, 23)) is None
    # 24 hs del 23 y del 24 → lunes 28 (25 feriado, 26-27 fin de semana).
    assert dh.liquidacion(date(2026, 12, 23), 1) == date(2026, 12, 28)
    assert dh.liquidacion(date(2026, 12, 24), 1) == date(2026, 12, 28)
    # Contado inmediato: el 23 liquida el 23; el 24 no liquida nada ese día.
    assert dh.liquidacion(date(2026, 12, 23), 0) == date(2026, 12, 23)
    assert dh.liquidacion(date(2026, 12, 24), 0) == date(2026, 12, 28)
    # Alrededor: el 22 liquida el 23; el 30 liquida el 04/01 (31 y 1 no hábiles).
    assert dh.liquidacion(date(2026, 12, 22), 1) == date(2026, 12, 23)
    assert dh.liquidacion(date(2026, 12, 30), 1) == date(2027, 1, 4)


def test_el_resto_del_calendario_no_cambia() -> None:
    """Fuera de la rueda sin liquidación, `liquidacion` ES `n_dias_laborales`
    (todo 2026 y 2027, contado y 24 hs), y el 24/12 sigue siendo hábil para el
    lag de los índices y para saber si hay rueda."""
    d = date(2026, 1, 1)
    distintos = []
    while d <= date(2027, 12, 31):
        for n in (0, 1, 2):
            if dh.liquidacion(d, n) != dh.n_dias_laborales(d, n):
                distintos.append((d, n))
        d += timedelta(days=1)
    # Sólo lo que caería el 24/12/2026: contado del 24, 24 hs del 23 y 48 hs del 22.
    assert distintos == [(date(2026, 12, 22), 2), (date(2026, 12, 23), 1), (date(2026, 12, 24), 0)]
    assert dh.n_dias_laborales(date(2026, 12, 23), 1) == date(2026, 12, 24)
    assert dh.siguiente_dia_habil_ar(date(2026, 12, 24)) == date(2026, 12, 24)
    from backend.services import historico_writer as hw
    assert hw._es_habil(date(2026, 12, 24))          # hay rueda: el cierre se guarda
    assert not hw._es_habil(date(2026, 12, 31))


def test_liquidacion_de_las_pantallas(monkeypatch) -> None:
    from backend.services import historico_writer as hw
    from backend.services import pricing, total_return

    monkeypatch.setattr(pricing, "hoy_ba", lambda: date(2026, 12, 23))
    assert pricing.settlement_date_str("CI") == "23/12/2026"
    assert pricing.settlement_date_str("24hs") == "28/12/2026"
    assert total_return.settle_str("24hs") == "28/12/2026"
    monkeypatch.setattr(pricing, "hoy_ba", lambda: date(2026, 12, 24))
    assert pricing.settlement_date_str("CI") == "28/12/2026"
    assert pricing.settlement_date_str("24hs") == "28/12/2026"
    monkeypatch.setattr(pricing, "hoy_ba", lambda: date(2026, 12, 22))
    assert pricing.settlement_date_str("24hs") == "23/12/2026"
    # La reconstrucción de un cierre perdido usa la misma fecha que Curvas ese día.
    assert hw._settle_24hs(date(2026, 12, 23)) == "28/12/2026"
    assert hw._settle_24hs(date(2026, 12, 22)) == "23/12/2026"


def test_liquidacion_por_default_de_rentafija(monkeypatch) -> None:
    """Sin liquidación explícita (alertas, crédito, add-in sin plazo) rentafija
    usa el plazo habitual de la ficha: también salta el 24."""
    import rentafija
    from backend.services import bond_universe, pricing

    bond_universe.ensure_loaded()
    code = next(c for c in ("T15E7", "S29E7", "S16F7", "AL30D", "GD30C") if pricing.bond_meta(c))
    obj = pricing._bond_obj_copy(code)
    if int(getattr(obj, "plazo_habitual_liquidacion", 1) or 0) != 1:
        pytest.skip("la ficha no liquida a 24 hs por default")
    monkeypatch.setattr(rentafija, "hoy_ar", lambda: date(2026, 12, 23))
    obj.generate_cashflows(None)
    assert obj.fecha_settlement == date(2026, 12, 28)
    obj = pricing._bond_obj_copy(code)
    monkeypatch.setattr(rentafija, "hoy_ar", lambda: date(2026, 12, 22))
    obj.generate_cashflows(None)
    assert obj.fecha_settlement == date(2026, 12, 23)


def test_la_tir_del_23_es_la_de_liquidar_el_28(monkeypatch) -> None:
    from backend.services import bond_universe, pricing

    bond_universe.ensure_loaded()
    monkeypatch.setattr(pricing, "hoy_ba", lambda: date(2026, 12, 23))
    probados = 0
    for code, tir in (("T15E7", 0.32), ("S29E7", 0.32), ("S16F7", 0.32), ("AL30D", 0.10)):
        if not pricing.bond_meta(code):
            continue
        bien = pricing.compute_metrics(code, "tir", tir, settle="28/12/2026", include_cashflows=False)
        if bien.get("error"):
            continue
        px = bien["precio_mercado_pct"]
        app = pricing.compute_metrics(code, "precio", px, settle=pricing.settlement_date_str("24hs"),
                                      include_cashflows=False)
        mal = pricing.compute_metrics(code, "precio", px, settle="24/12/2026", include_cashflows=False)
        assert app["tirea"] == pytest.approx(tir, abs=1e-9)
        assert abs(mal["tirea"] - tir) > 5e-4            # lo que mostraba antes: > 5 bps de error
        probados += 1
    assert probados >= 1


def test_caucion_overnight_del_23_es_a_5_dias() -> None:
    from backend.services import cauciones

    assert cauciones._overnight_n(date(2026, 12, 22)) == 1
    assert cauciones._overnight_n(date(2026, 12, 23)) == 5      # vence el 28: el 24 no se liquida
    assert cauciones._overnight_n(date(2026, 12, 18)) == 3      # un viernes cualquiera
    assert cauciones._overnight_n(date(2026, 12, 30)) == 5      # 31 y 1 no hábiles → 04/01


def test_linea_hoy_avisa_la_rueda_sin_liquidacion() -> None:
    from backend.services import hoy as hoy_svc

    cierre = {"estado": "ok", "texto": "✓ al día"}
    h = hoy_svc.linea_hoy(datetime(2026, 12, 23, 12, 0, tzinfo=_BA), cierre=cierre)
    assert h["liq_ci"] == "23/12/2026" and h["liq_24"] == "28/12/2026"
    assert h["sin_liquidacion"] == "El 24/12 no se liquida"
    h = hoy_svc.linea_hoy(datetime(2026, 12, 24, 12, 0, tzinfo=_BA), cierre=cierre)
    assert h["es_habil"] and h["feriado_hoy"] is None        # hay rueda
    assert h["liq_ci"] == "28/12/2026" and h["liq_24"] == "28/12/2026"
    assert h["sin_liquidacion"] == "Hoy no se liquida"
    h = hoy_svc.linea_hoy(datetime(2026, 12, 22, 12, 0, tzinfo=_BA), cierre=cierre)
    assert h["liq_24"] == "23/12/2026" and h["sin_liquidacion"] is None


@pytest.mark.asyncio
async def test_http_inicio_hoy_muestra_el_aviso(monkeypatch) -> None:
    import httpx

    from backend.main import create_app
    from backend.services import hoy as hoy_svc

    real = hoy_svc.linea_hoy
    monkeypatch.setattr(hoy_svc, "linea_hoy",
                        lambda *a, **k: real(datetime(2026, 12, 23, 12, 0, tzinfo=_BA), cierre={"estado": "ok", "texto": "al día"}))
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get("/inicio/hoy")
    assert r.status_code == 200
    assert "24 hs 28/12/2026" in r.text and "El 24/12 no se liquida" in r.text
