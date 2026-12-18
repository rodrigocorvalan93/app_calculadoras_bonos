"""/salud · «Índices BCRA» avisa cuando el CER se atrasa (10/12).

Un bono CER valúa con el CER observado de (liquidación − 10 ruedas) y
`indices.main()` corta la serie en hoy: si el BCRA no responde, el margen se
achica una rueda por día y en 0 TODOS los CER base tiran KeyError (se vio el
10/12 con el backup al 13/11). Antes el ítem decía "N series en memoria" sin
mirar la fecha. Acá se fija el cálculo del margen y los tres estados del
ítem, con una serie de mentira (no depende del backup ni de la red)."""
from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from backend.services import salud

HOY = dt.date(2026, 12, 10)            # jueves; 7 y 8/12 son feriado


class _Inputs(dict):
    _loaded = True


def _con_cer(monkeypatch: pytest.MonkeyPatch, ultimo: dt.date, cargado: bool = True,
             hoy: dt.date = HOY) -> None:
    import rentafija
    fechas = [ultimo - dt.timedelta(days=i) for i in range(30, -1, -1)]
    falso = _Inputs(CER=pd.DataFrame({"CER": [100.0 + i for i in range(len(fechas))]}, index=fechas))
    falso._loaded = cargado
    monkeypatch.setattr(rentafija, "inputs", falso)
    monkeypatch.setattr("backend.locale_ar.hoy_ba", lambda: hoy)


def test_margen_con_el_cer_al_dia_son_diez_ruedas(monkeypatch) -> None:
    normal = dt.date(2026, 10, 14)                       # sin feriados ni ruedas raras por delante
    _con_cer(monkeypatch, normal, hoy=normal)
    m = salud._cer_margen()
    assert m is not None and m["ultimo"] == normal
    assert m["margen"] == salud._CER_LAG_RUEDAS
    # Con hoy = 10/12 es una menos: lo del 23/12 liquida el 28 (el 24 no se
    # liquida) y pide el CER del 11/12, una rueda más adelante.
    _con_cer(monkeypatch, HOY)
    m = salud._cer_margen()
    assert m is not None and m["ultimo"] == HOY
    assert m["margen"] == salud._CER_LAG_RUEDAS - 1 and m["corta"] == dt.date(2026, 12, 23)
    it = salud._macro()
    assert it["estado"] == "ok"
    assert "CER al 10/12" in it["texto"]


def test_margen_cero_es_el_caso_del_backup_al_13_11(monkeypatch) -> None:
    """El caso real: backup al 13/11, liquidación 11/12 → hace falta el CER
    del 25/11 y no está."""
    _con_cer(monkeypatch, dt.date(2026, 11, 13))
    m = salud._cer_margen()
    assert m is not None and m["margen"] == 0 and m["corta"] == HOY
    it = salud._macro()
    assert it["estado"] == "err"
    assert "no valúan" in it["texto"] and "13/11" in it["texto"]
    assert "13/11/2026" in it["detalle"]


def test_aviso_antes_de_que_se_corte(monkeypatch) -> None:
    _con_cer(monkeypatch, dt.date(2026, 12, 1))          # faltan 2, 3, 4, 9 y 10/12
    m = salud._cer_margen()
    assert m is not None and 0 < m["margen"] <= salud._CER_MARGEN_AVISO
    assert m["corta"] is not None and m["corta"] > HOY
    it = salud._macro()
    assert it["estado"] == "warn"
    assert "atrasado" in it["texto"] and "01/12" in it["texto"]
    assert f"en {m['margen']} rueda" in it["detalle"]


def test_el_margen_baja_una_rueda_por_rueda_sin_dato(monkeypatch) -> None:
    ultimo = dt.date(2026, 11, 20)
    _con_cer(monkeypatch, ultimo)
    from dias_habiles import n_dias_laborales
    previos = [salud._cer_margen(n_dias_laborales(ultimo, k))["margen"] for k in range(0, 12)]
    assert previos[0] == salud._CER_LAG_RUEDAS
    assert previos == sorted(previos, reverse=True)
    assert previos[-1] == 0
    # fin de semana: sábado y domingo cuentan como la rueda del lunes
    lunes = dt.date(2026, 11, 23)
    assert salud._cer_margen(dt.date(2026, 11, 21))["margen"] == salud._cer_margen(lunes)["margen"]


def test_sin_indices_cargados_no_dispara_la_carga(monkeypatch) -> None:
    _con_cer(monkeypatch, dt.date(2026, 11, 13), cargado=False)
    assert salud._cer_margen() is None
    it = salud._macro()
    assert it["estado"] == "ok" and "CER al" not in it["texto"]


def test_un_fallo_del_calculo_no_voltea_el_item(monkeypatch) -> None:
    _con_cer(monkeypatch, HOY)
    monkeypatch.setattr(salud, "_cer_margen", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert salud._macro()["estado"] == "ok"
