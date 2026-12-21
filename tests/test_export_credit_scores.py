"""Exportador del score de crédito (`export_credit_scores.py`).

Lee la hoja "Output (2)" del Excel de research y escribe `credit_scores.json`
para la pestaña Créditos. Desde el 21/12 además dice qué entró: emisores por
balance, cuáles quedaron atrasados, cuáles se saltearon y qué cambió contra el
JSON anterior. El formato del JSON no cambió (lo lee `OMScredit`).

Datos sintéticos: ningún emisor ni número real.
"""
from __future__ import annotations

import json
from datetime import date, datetime

import openpyxl
import pytest

import export_credit_scores as ex

# Columnas (base 0) de la hoja, como las lee el exportador.
_COL = {"last_q": 0, "sector": 1, "compania": 2, "nd_ebitda": 4, "ebitda_int": 5,
        "ebitda_capex_int": 6, "current": 7, "pasivo_pn": 8, "liq": 9, "st": 10,
        "score": 11, "solv": 16, "liqs": 20, "dfn": 28, "ebitda": 29,
        "comentario": 33, "ticker": 37}


def _libro(path, filas, hoja: str = ex.HOJA) -> str:
    """Un libro con `filas` (dicts por nombre de columna) desde la fila 7."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = hoja
    ws.cell(row=6, column=1, value="Last Q")
    for k, f in enumerate(filas):
        for nombre, v in f.items():
            ws.cell(row=7 + k, column=_COL[nombre] + 1, value=v)
    wb.save(path)
    return str(path)


def _fila(ticker, compania, last_q, score=4.0, **mas):
    f = {"last_q": last_q, "sector": "Energía", "compania": compania, "ticker": ticker,
         "nd_ebitda": 1.25, "ebitda_int": 8.5, "ebitda_capex_int": 4.0, "current": 1.6,
         "pasivo_pn": 1.1, "liq": 2.0, "st": 0.15, "score": score, "solv": 4.5,
         "liqs": 3.5, "dfn": 250.0, "ebitda": 200.0}
    f.update(mas)
    return f


_HOY = date(2026, 12, 21)


def _base():
    return [
        _fila("AAA", "Empresa A S.A.", datetime(2026, 9, 30), 4.8, comentario=" ok "),
        _fila("bbb", "Empresa B S.A.", datetime(2025, 12, 31), 3.2),
        _fila("#N/A", "ccc", "#N/A", "#N/A"),                       # no está en Resumen
        _fila(None, "Empresa D S.A.", datetime(2026, 9, 30)),       # sin ticker
        _fila("eee", "Empresa E S.A.", datetime(2026, 6, 30), "#VALUE!"),   # sin score
        _fila("AAA", "Empresa A (repetida)", datetime(2024, 12, 31), 1.0),  # repetido
        _fila("fff", "Empresa F S.A.", "#REF!", 2.5),               # sin fecha de balance
    ]


# ── plazo de los balances ──────────────────────────────────────────────

@pytest.mark.parametrize("last_q, hoy, esperado", [
    (date(2025, 12, 31), date(2026, 12, 21), 3),     # faltan mar, jun y sep 2026
    (date(2026, 9, 30), date(2026, 12, 21), 0),
    (date(2026, 6, 30), date(2026, 12, 21), 1),
    (date(2026, 6, 30), date(2026, 12, 13), 0),      # sep-26 + 75 días = 14/12
    (date(2026, 6, 30), date(2026, 12, 14), 1),
    (date(2026, 8, 31), date(2026, 12, 21), 0),      # ejercicio corrido: el próximo es nov-26
    (date(2026, 1, 31), date(2026, 12, 21), 2),      # abr y jul; oct vence en enero
    (date(2023, 12, 31), date(2026, 12, 21), 11),
])
def test_trimestres_de_atraso(last_q, hoy, esperado) -> None:
    assert ex.trimestres_atraso(last_q, hoy) == esperado


def test_fin_de_mes_al_sumar_trimestres() -> None:
    assert ex._sumar_meses(date(2025, 11, 30), 3) == date(2026, 2, 28)
    assert ex._sumar_meses(date(2023, 11, 30), 3) == date(2024, 2, 29)
    assert ex._sumar_meses(date(2026, 12, 31), 3) == date(2027, 3, 31)


# ── lectura y formato del JSON ─────────────────────────────────────────

def test_el_json_conserva_el_formato(tmp_path) -> None:
    xl = _libro(tmp_path / "libro.xlsx", _base())
    salida = tmp_path / "credit_scores.json"
    inf = ex.export(xl, str(salida), hoy=_HOY)
    data = json.loads(salida.read_text(encoding="utf-8"))

    assert inf["escrito"] and inf["n"] == len(data) == 4
    assert [r["ticker"] for r in data] == ["aaa", "bbb", "eee", "fff"]   # minúsculas, sin repetir
    a = data[0]
    assert a == {
        "ticker": "aaa", "compania": "Empresa A S.A.", "sector": "Energía",
        "last_q": "2026-09-30", "score": 4.8, "score_solvencia": 4.5, "score_liquidez": 3.5,
        "net_debt_ebitda": 1.25, "ebitda_net_interest": 8.5, "ebitda_capex_net_interest": 4.0,
        "current_ratio": 1.6, "pasivo_pn": 1.1, "liquidity_ratio": 2.0, "pct_st_debt": 0.15,
        "deuda_fin_neta_usd": 250.0, "ebitda_usd": 200.0, "comentario": "ok",
    }
    # Un valor con error no viaja (la app lo muestra vacío), el resto sí.
    assert "score" not in data[2] and data[2]["score_solvencia"] == 4.5
    assert "last_q" not in data[3] and data[3]["score"] == 2.5
    assert not list(tmp_path.glob("*.tmp"))


def test_informe_dice_que_entro_y_que_no(tmp_path) -> None:
    xl = _libro(tmp_path / "libro.xlsx", _base())
    emisores, info = ex.leer(xl)
    inf = ex.informe(emisores, info, hoy=_HOY)

    assert [(g["balance"], g["n"], g["trimestres"]) for g in inf["por_balance"]] == [
        ("sep-26", 1, 0), ("jun-26", 1, 1), ("dic-25", 1, 3)]
    assert inf["al_dia"] == 1
    assert [(a["ticker"], a["last_q"], a["trimestres"]) for a in inf["atrasados"]] == [
        ("bbb", "dic-25", 3), ("eee", "jun-26", 1)]
    assert inf["sin_fecha"] == ["fff"] and inf["sin_score"] == ["eee"]
    assert [(s["fila"], s["compania"]) for s in inf["salteados"]] == [(9, "ccc"), (10, "Empresa D S.A.")]
    assert "no está en la hoja Resumen" in inf["salteados"][0]["motivo"]
    assert "sin ticker" in inf["salteados"][1]["motivo"]
    assert inf["duplicados"] == [{"fila": 12, "ticker": "aaa",
                                 "compania": "Empresa A (repetida)", "primera": 7}]
    assert inf["cambios"] is None                       # no había JSON anterior

    txt = ex.texto_informe(inf)
    assert "ÚLTIMO BALANCE CARGADO (al 21/12/2026)" in txt
    assert "faltan 3 trimestres" in txt and "falta 1 trimestre" in txt and "al día" in txt
    assert "bbb (dic-25)" in txt and "eee (fila 11)" in txt
    assert "aaa en las filas 7 y 12" in txt
    assert "CAMBIOS" not in txt


def test_score_fuera_de_rango_se_avisa(tmp_path) -> None:
    xl = _libro(tmp_path / "libro.xlsx", [_fila("zzz", "Empresa Z", datetime(2026, 9, 30), 7.3)])
    emisores, info = ex.leer(xl)
    inf = ex.informe(emisores, info, hoy=_HOY)
    assert inf["fuera_de_rango"] == [{"ticker": "zzz", "score": 7.3}]
    assert "zzz = 7,30" in ex.texto_informe(inf)


# ── cambios contra el JSON anterior ────────────────────────────────────

def test_cambios_contra_el_json_anterior(tmp_path, capsys) -> None:
    salida = tmp_path / "credit_scores.json"
    viejo = [
        _fila("aaa", "Empresa A S.A.", datetime(2025, 12, 31), 4.0),
        _fila("bbb", "Empresa B S.A.", datetime(2025, 12, 31), 3.2),
        _fila("ggg", "Empresa G S.A.", datetime(2025, 12, 31), 2.0),
        _fila("hhh", "Empresa H S.A.", datetime(2026, 3, 31), 3.0),
    ]
    ex.export(_libro(tmp_path / "v1.xlsx", viejo), str(salida), hoy=_HOY)

    nuevo = [
        _fila("aaa", "Empresa A S.A.", datetime(2026, 9, 30), 4.55),   # balance y puntaje nuevos
        _fila("bbb", "Empresa B S.A.", datetime(2025, 12, 31), 3.2),   # igual
        _fila("hhh", "Empresa H S.A.", datetime(2025, 12, 31), 3.0),   # balance MÁS viejo
        _fila("iii", "Empresa I S.A.", datetime(2026, 9, 30), 1.5),    # nuevo
    ]
    capsys.readouterr()
    inf = ex.export(_libro(tmp_path / "v2.xlsx", nuevo), str(salida), hoy=_HOY)
    c = inf["cambios"]
    assert c["balance_nuevo"] == [{"ticker": "aaa", "antes": "dic-25", "ahora": "sep-26"}]
    assert c["balance_viejo"] == [{"ticker": "hhh", "antes": "mar-26", "ahora": "dic-25"}]
    assert [(s["ticker"], s["antes"], s["ahora"]) for s in c["score"]] == [("aaa", 4.0, 4.55)]
    assert c["nuevos"] == ["iii"] and c["quitados"] == ["ggg"] and not c["sin_cambios"]

    out = capsys.readouterr().out
    assert "Balance más nuevo (1): aaa dic-25 -> sep-26" in out
    assert "Balance MÁS VIEJO que antes (1): hhh mar-26 -> dic-25" in out
    assert "aaa 4,00 -> 4,55" in out
    assert "Emisores nuevos (1): iii" in out and "Ya no están (1): ggg" in out
    assert "cerrala y volvé a abrirla" in out

    # Exportar otra vez lo mismo: lo dice, y sugiere mirar si el Excel se guardó.
    inf = ex.export(_libro(tmp_path / "v3.xlsx", nuevo), str(salida), hoy=_HOY)
    assert inf["cambios"]["sin_cambios"]
    out = capsys.readouterr().out
    assert "Ninguno: mismos emisores" in out and "se haya guardado" in out


def test_json_anterior_ilegible_no_rompe(tmp_path) -> None:
    salida = tmp_path / "credit_scores.json"
    salida.write_text("{esto no es json", encoding="utf-8")
    inf = ex.export(_libro(tmp_path / "l.xlsx", _base()), str(salida), hoy=_HOY)
    assert inf["escrito"] and inf["cambios"] is None
    assert len(json.loads(salida.read_text(encoding="utf-8"))) == 4


# ── lo que NO se escribe ───────────────────────────────────────────────

def test_revisar_no_escribe(tmp_path, capsys) -> None:
    salida = tmp_path / "credit_scores.json"
    inf = ex.export(_libro(tmp_path / "l.xlsx", _base()), str(salida), revisar=True, hoy=_HOY)
    assert inf["n"] == 4 and not inf["escrito"] and not salida.exists()
    assert "No se escribió nada" in capsys.readouterr().out


def test_sin_emisores_no_pisa_el_json(tmp_path, capsys) -> None:
    """Un libro guardado sin valores calculados (o con la hoja vacía) no puede
    dejar a la app sin scores."""
    salida = tmp_path / "credit_scores.json"
    salida.write_text('[{"ticker": "aaa", "score": 4.0}]', encoding="utf-8")
    vacio = _libro(tmp_path / "vacio.xlsx", [_fila("#N/A", "ccc", "#N/A")])
    assert ex.main([vacio, "--salida", str(salida)]) == 1
    assert json.loads(salida.read_text(encoding="utf-8")) == [{"ticker": "aaa", "score": 4.0}]
    out = capsys.readouterr().out
    assert "No se exportó nada" in out and "Excel de" in out and "ccc" in out


def test_libro_sin_la_hoja_lo_dice(tmp_path, capsys) -> None:
    """El libro de tenencias por emisor no es el que lee la app."""
    otro = _libro(tmp_path / "otro.xlsx", _base(), hoja="Monto x empresa valores")
    salida = tmp_path / "credit_scores.json"
    assert ex.main([otro, "--salida", str(salida)]) == 1
    out = capsys.readouterr().out
    assert 'no tiene la hoja "Output (2)"' in out and "Monto x empresa valores" in out
    assert not salida.exists()


def test_archivo_que_no_existe_o_no_es_excel(tmp_path, capsys) -> None:
    assert ex.main([str(tmp_path / "no_esta.xlsm")]) == 1
    basura = tmp_path / "basura.xlsm"
    basura.write_bytes(b"esto no es un zip")
    assert ex.main([str(basura), "--salida", str(tmp_path / "x.json")]) == 1
    assert "No se pudo abrir el libro" in capsys.readouterr().out


# ── línea de comandos ──────────────────────────────────────────────────

def test_main_exporta_y_recorta_las_listas(tmp_path, capsys) -> None:
    muchos = [_fila(f"t{i:02d}", f"Empresa {i}", datetime(2025, 12, 31)) for i in range(20)]
    xl = _libro(tmp_path / "l.xlsx", muchos)
    salida = tmp_path / "out.json"
    assert ex.main([xl, "--salida", str(salida)]) == 0
    out = capsys.readouterr().out
    assert "Exportados: 20 emisores" in out and len(json.loads(salida.read_text("utf-8"))) == 20
    assert "… y 8 más (--detalle los lista)" in out and "t19 (dic-25)" not in out

    assert ex.main([xl, "--salida", str(salida), "--detalle", "--revisar"]) == 0
    out = capsys.readouterr().out
    assert "t19 (dic-25)" in out and "más (--detalle" not in out

    # Con más gracia, un balance de hace un año queda menos atrasado.
    assert ex.trimestres_atraso(date(2025, 12, 31), date.today(), 75) >= \
        ex.trimestres_atraso(date(2025, 12, 31), date.today(), 200)
