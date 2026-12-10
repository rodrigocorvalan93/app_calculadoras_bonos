"""Históricos · Macro — «Todas (xlsx)» sin frenar el proceso (10/12).

`GET /historicos/macro.xlsx` armaba el libro (12 hojas, ~77 mil filas) con
`pandas.to_excel` + openpyxl: un objeto por celda, 4,5-7 s de CPU en el MISMO
proceso que atiende las pantallas en vivo la primera vez de cada versión de
los datos. Ahora lo arma `backend/services/xlsx_min.py` (zip + XML a mano,
stdlib): ~0,25 s, cediendo el GIL entre tramos. Medido en el mismo arnés
(primera descarga con `/market/seq` sondeando al lado):

    antes    7,8 s · /market/seq durante: p95 6,5 · p99 15,1 · máx 192 ms
    después  0,46 s · /market/seq durante: p95 4,1 · p99  8,1 · máx  13 ms

Acá se verifica que el archivo es el mismo: mismas hojas, mismos valores
(leyéndolo con openpyxl y con pandas contra el libro armado como antes),
fechas como fechas, y que el escritor genérico no rompe con celdas raras.
"""
from __future__ import annotations

import io
import math
import threading
import zipfile
from datetime import date, datetime

import numpy as np
import openpyxl
import pandas as pd
import pytest
from httpx import ASGITransport, AsyncClient

from backend.routes import historico as rh
from backend.services import historico, xlsx_min


def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def _libro_de_antes() -> bytes:
    """El armado anterior, tal cual: pandas + openpyxl."""
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        hojas = [(s["key"], s["label"]) for s in historico.series_list()] + \
                [(s["key"], s["label"]) for s in historico.series_list_proyectadas()]
        for k, _label in hojas:
            data = historico.series_points(k)
            corte = data.get("corte")
            df = pd.DataFrame({"Fecha": [pd.Timestamp(p[0]) for p in data["points"]],
                               "Valor": [p[1] for p in data["points"]]})
            if corte:
                df["Tramo"] = ["proyectado" if p[0] > corte else "observado" for p in data["points"]]
            df.to_excel(xw, sheet_name=k[:31], index=False)
    return buf.getvalue()


# ── el escritor ──────────────────────────────────────────────────────────────
def test_libro_minimo_tipos_de_celda_ida_y_vuelta() -> None:
    cols = [
        [date(2026, 12, 10), date(1999, 1, 4), None, date(2031, 1, 31)],
        [1.5, 869.6366820131, float("nan"), -0.0],
        [3, 10 ** 15, None, -7],
        ["observado", "proyectado", None, "ñ & <b> \"x\" 'y'"],
        [True, False, None, True],
        [datetime(2026, 12, 10, 14, 30, 15), None, datetime(2000, 1, 1), datetime(2026, 1, 1, 23, 59, 59)],
        [np.float64(2.25), 7, "texto", date(2020, 2, 29)],          # columna mezclada + numpy
        [float("inf"), float("-inf"), None, 1e-300],
        [None, None, None, None],
    ]
    enc = ["Fecha", "Valor", "Entero", "Texto", "Lógico", "Fecha y hora", "Mezcla", "Raros", "Vacía"]
    b = xlsx_min.libro([("Datos", enc, cols)])
    assert b[:2] == b"PK" and zipfile.ZipFile(io.BytesIO(b)).testzip() is None
    ws = openpyxl.load_workbook(io.BytesIO(b))["Datos"]
    assert ws.dimensions == "A1:I5" and [c.value for c in ws[1]] == enc
    assert all(c.font.b for c in ws[1]) and not ws["A2"].font.b     # encabezado en negrita
    filas = [[c.value for c in fila] for fila in ws.iter_rows(min_row=2)]
    assert [f[0] for f in filas] == [datetime(2026, 12, 10), datetime(1999, 1, 4), None, datetime(2031, 1, 31)]
    assert ws["A2"].is_date and ws["A2"].number_format == "mm-dd-yy"          # formato 14: fecha corta del sistema
    assert [f[1] for f in filas][:2] == [1.5, 869.6366820131] and filas[2][1] is None and filas[3][1] == 0
    assert [f[2] for f in filas] == [3, 10 ** 15, None, -7]
    assert [f[3] for f in filas] == ["observado", "proyectado", None, "ñ & <b> \"x\" 'y'"]
    assert [f[4] for f in filas] == [True, False, None, True]
    assert filas[0][5] == datetime(2026, 12, 10, 14, 30, 15) and filas[3][5] == datetime(2026, 1, 1, 23, 59, 59)
    assert ws["F2"].is_date and filas[1][5] is None
    assert [f[6] for f in filas] == [2.25, 7, "texto", datetime(2020, 2, 29)]
    assert [f[7] for f in filas] == [None, None, None, 1e-300]      # ±inf: celda vacía, como pandas
    assert [f[8] for f in filas] == [None] * 4
    assert ws.column_dimensions["A"].width >= 12                    # una fecha entera se ve sin ensanchar
    # pandas lo lee con las fechas como fechas
    df = pd.read_excel(io.BytesIO(b))
    assert str(df["Fecha"].dtype).startswith("datetime64") and df["Valor"][1] == 869.6366820131
    assert list(df["Texto"].dropna()) == ["observado", "proyectado", "ñ & <b> \"x\" 'y'"]


def test_libro_minimo_los_numeros_van_exactos() -> None:
    """`repr` de Python: lo que se lee es bit a bit lo que se escribió
    (openpyxl escribe 16 cifras y pierde el último bit de algunos)."""
    rnd = np.random.default_rng(7)
    vals = [float(v) for v in rnd.uniform(-1e6, 1e6, 500)] + [0.1 + 0.2, 1e22, 5e-324, 1.7976931348623157e308, 1 / 3]
    b = xlsx_min.libro([("n", ["v"], [vals])])
    leidos = [c.value for c in openpyxl.load_workbook(io.BytesIO(b))["n"]["A"][1:]]
    assert [float(v) for v in leidos] == vals


def test_libro_minimo_nombres_de_hoja_y_determinismo() -> None:
    assert xlsx_min.nombres_de_hoja(["a/b", "A/B", "x" * 40, "", "[uno]:*?", "'q'", "cer_proy"]) == \
        ["a_b", "A_B (2)", "x" * 31, "Hoja4", "_uno____", "q", "cer_proy"]
    assert [xlsx_min.col_letra(i) for i in (0, 25, 26, 27, 701, 702)] == ["A", "Z", "AA", "AB", "ZZ", "AAA"]
    assert xlsx_min.serial_fecha(date(1900, 3, 1)) == 61 and xlsx_min.serial_fecha(date(2026, 12, 10)) == 46366
    hojas = [("uno", ["a"], [[1.0, 2.0]]), ("dos & <tres>", ["b", "c"], [["x", "y"], [date(2026, 1, 1), None]]), ("vacía", [], [])]
    b1, b2 = xlsx_min.libro(hojas), xlsx_min.libro(hojas)
    assert b1 == b2                                                  # mismo contenido → mismos bytes
    wb = openpyxl.load_workbook(io.BytesIO(b1))
    assert wb.sheetnames == ["uno", "dos & <tres>", "vacía"] and wb["vacía"].max_row == 1
    assert list(pd.read_excel(io.BytesIO(b1), sheet_name=None)) == ["uno", "dos & <tres>", "vacía"]
    # muchas columnas (pasa de la Z) y el camino general de 4+ columnas
    ancho = xlsx_min.libro([("w", [f"c{i}" for i in range(30)], [[float(i), None, float(-i)] for i in range(30)])])
    w = openpyxl.load_workbook(io.BytesIO(ancho))["w"]
    assert w.dimensions == "A1:AD4" and w["AD2"].value == 29 and w["AD4"].value == -29 and w["AD3"].value is None
    # Excel no representa bien las fechas anteriores al 01/03/1900: van como texto, no con un día corrido
    viejas = xlsx_min.libro([("v", ["f"], [[date(1899, 12, 31), date(1900, 3, 1), None, datetime(1850, 5, 25, 10, 0)]])])
    v = openpyxl.load_workbook(io.BytesIO(viejas))["v"]
    assert [c.value for c in v["A"][1:]] == ["1899-12-31", datetime(1900, 3, 1), None, "1850-05-25T10:00:00"]
    # texto con caracteres que XML no admite: se van, el resto queda
    raro = xlsx_min.libro([("t", ["a\x00b"], [["uno\x0bdos", "  con espacios  "]])])
    t = openpyxl.load_workbook(io.BytesIO(raro))["t"]
    assert [t["A1"].value, t["A2"].value, t["A3"].value] == ["ab", "unodos", "  con espacios  "]


def test_libro_minimo_rechaza_lo_que_no_es_una_tabla() -> None:
    with pytest.raises(ValueError, match="al menos una hoja"):
        xlsx_min.libro([])
    with pytest.raises(ValueError, match="mismo largo"):
        xlsx_min.libro([("x", ["a", "b"], [[1, 2], [1]])])
    with pytest.raises(ValueError, match="demasiadas filas"):
        xlsx_min._hoja_xml(["a"], [range(xlsx_min.MAX_FILAS)], xlsx_min._Textos(), None)


def test_libro_minimo_cede_entre_tramos_y_da_los_mismos_bytes(monkeypatch) -> None:
    monkeypatch.setattr(xlsx_min, "_TRAMO", 100)
    cols = [[date(2020, 1, 1)] * 1000, [float(i) for i in range(1000)]]
    veces = []
    con = xlsx_min.libro([("a", ["f", "v"], cols), ("b", ["f", "v"], cols)], ceder=lambda: veces.append(1))
    assert len(veces) == 2 * 10 + 2                                 # cada tramo y cada hoja
    assert con == xlsx_min.libro([("a", ["f", "v"], cols), ("b", ["f", "v"], cols)])


def test_el_lector_rapido_del_repo_lee_lo_que_escribe(tmp_path) -> None:
    from backend.tools import fondos_carteras as fc

    ruta = tmp_path / "x.xlsx"
    ruta.write_bytes(xlsx_min.libro([("h", ["Fecha", "Valor", "Tramo"],
                                      [[date(2026, 12, 9), date(2026, 12, 10)], [1.25, None], ["observado", "proyectado"]])]))
    d = fc.leer_xlsx_rapido(str(ruta), ["Valor", "Tramo", "Fecha"])
    assert d == {"Valor": [1.25, None], "Tramo": ["observado", "proyectado"], "Fecha": [46365.0, 46366.0]}


# ── el libro de Macro ────────────────────────────────────────────────────────
@pytest.fixture()
def macro_limpio():
    rh._MACRO_XLSX_MEMO.clear()
    yield
    rh._MACRO_XLSX_MEMO.clear()


def _claves() -> list:
    return [s["key"] for s in historico.series_list()] + [s["key"] for s in historico.series_list_proyectadas()]


def test_macro_xlsx_igual_al_de_openpyxl_en_contenido(macro_limpio, monkeypatch) -> None:
    """El libro nuevo contra el armado de antes (pandas + openpyxl), leídos
    los dos con pandas y con openpyxl. Con cada serie recortada a su cabeza y
    su cola (el armado de antes entero son 7 s): el libro completo se
    verifica contra las series en el test de abajo."""
    real = historico.series_points

    def recortada(key, *a, **k):
        d = dict(real(key, *a, **k))
        pts = d["points"]
        d["points"] = pts if len(pts) <= 600 else pts[:300] + pts[-300:]
        return d

    monkeypatch.setattr(historico, "series_points", recortada)
    nuevo = rh._macro_xlsx_bytes()
    viejo = _libro_de_antes()
    a = pd.read_excel(io.BytesIO(viejo), sheet_name=None)
    b = pd.read_excel(io.BytesIO(nuevo), sheet_name=None)
    assert list(b) == list(a) == [k[:31] for k in _claves()] and len(b) >= 12    # mismas hojas, mismo orden
    con_tramo = 0
    for k in a:
        x, y = a[k], b[k]
        assert list(y.columns) == list(x.columns) and len(y) == len(x) > 0, k
        assert str(y["Fecha"].dtype).startswith("datetime64") and (y["Fecha"] == x["Fecha"]).all(), k
        # openpyxl escribía 16 cifras: igual salvo el último bit de algunos valores
        assert np.allclose(y["Valor"].to_numpy(float), x["Valor"].to_numpy(float), rtol=1e-14, atol=0.0), k
        if "Tramo" in x.columns:
            con_tramo += 1
            assert list(y["Tramo"]) == list(x["Tramo"]) and set(y["Tramo"]) == {"observado", "proyectado"}, k
    assert con_tramo >= 6
    # con openpyxl (carga completa: estilos, textos compartidos, relaciones), celda por celda
    wv, wn = openpyxl.load_workbook(io.BytesIO(viejo)), openpyxl.load_workbook(io.BytesIO(nuevo))
    assert wn.sheetnames == wv.sheetnames
    for nombre in wv.sheetnames:
        fv, fn = list(wv[nombre].iter_rows(values_only=True)), list(wn[nombre].iter_rows(values_only=True))
        assert fn[0] == fv[0] and len(fn) == len(fv), nombre         # encabezados y cantidad de filas
        for rv, rn in zip(fv[1:], fn[1:]):
            assert rn[0] == rv[0] and isinstance(rn[0], datetime), nombre             # la fecha, como fecha
            assert rn[1] == pytest.approx(rv[1], rel=1e-14) and rn[2:] == rv[2:], nombre
    ws = wn["cer_proy"]
    assert ws["A2"].is_date and all(c.font.b for c in ws[1]) and ws.column_dimensions["A"].width >= 12


def test_macro_xlsx_completo_exacto_contra_las_series(macro_limpio) -> None:
    """El libro entero (12 hojas, ~77 mil filas): cada valor es bit a bit el
    de la serie y cada fecha, la suya."""
    nuevo = rh._macro_xlsx_bytes()
    libro = pd.read_excel(io.BytesIO(nuevo), sheet_name=None)
    claves = _claves()
    assert list(libro) == [k[:31] for k in claves]
    filas = 0
    for k in claves:
        d = historico.series_points(k)
        y = libro[k[:31]]
        assert list(y.columns) == (["Fecha", "Valor", "Tramo"] if d.get("corte") else ["Fecha", "Valor"]), k
        assert [float(v) for v in y["Valor"]] == [float(p[1]) for p in d["points"]], k
        assert [f.date().isoformat() for f in y["Fecha"]] == [p[0] for p in d["points"]], k
        if d.get("corte"):
            assert list(y["Tramo"]) == ["proyectado" if p[0] > d["corte"] else "observado" for p in d["points"]], k
        filas += len(y)
    assert filas > 50_000
    assert zipfile.ZipFile(io.BytesIO(nuevo)).testzip() is None


def test_macro_xlsx_no_usa_openpyxl_ni_pandas_y_queda_memoizado(macro_limpio, monkeypatch) -> None:
    def prohibido(*a, **k):
        raise AssertionError("el libro de Macro no se arma más con pandas / openpyxl")

    monkeypatch.setattr(pd, "ExcelWriter", prohibido)
    monkeypatch.setattr(pd.DataFrame, "to_excel", prohibido)
    armados = []
    real = xlsx_min.libro

    def contado(hojas, **k):
        armados.append(k)
        return real(hojas, **k)

    monkeypatch.setattr(xlsx_min, "libro", contado)
    a = rh._macro_xlsx_bytes()
    assert a[:2] == b"PK" and len(a) > 100_000
    assert rh._macro_xlsx_bytes() is a and len(armados) == 1         # memo por versión de los datos
    assert callable(armados[0].get("ceder"))                         # cede el GIL entre tramos
    # dos primeras descargas a la vez: un solo armado
    rh._MACRO_XLSX_MEMO.clear()
    armados.clear()
    res: list = []
    hilos = [threading.Thread(target=lambda: res.append(rh._macro_xlsx_bytes())) for _ in range(4)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()
    assert len(armados) == 1 and len(res) == 4 and all(r is res[0] for r in res)
    # otra versión de los datos (proyecciones nuevas): se arma de nuevo
    from backend.services import proyecciones
    monkeypatch.setattr(proyecciones, "token", lambda: ("otra", "versión"))
    assert rh._macro_xlsx_bytes() is not res[0] and len(armados) == 2 and len(rh._MACRO_XLSX_MEMO) == 1


def test_macro_fechas_que_no_son_fechas_quedan_como_texto() -> None:
    assert rh._macro_fechas([("2026-12-10", 1.0), ("2026-12-11", 2.0)]) == [date(2026, 12, 10), date(2026, 12, 11)]
    raras = rh._macro_fechas([("2026-12-10T00:00:00", 1.0), ("sin fecha", 2.0), (None, 3.0)])
    assert raras == [date(2026, 12, 10), "sin fecha", None]
    b = xlsx_min.libro([("x", ["Fecha", "Valor"], [raras, [1.0, 2.0, 3.0]])])     # y el libro igual sale
    ws = openpyxl.load_workbook(io.BytesIO(b))["x"]
    assert [ws["A2"].value, ws["A3"].value, ws["A4"].value] == [datetime(2026, 12, 10), "sin fecha", None]


@pytest.mark.asyncio
async def test_http_macro_xlsx_descarga(macro_limpio) -> None:
    async with _client() as ac:
        r = await ac.get("/historicos/macro.xlsx")
        assert r.status_code == 200 and r.content[:2] == b"PK" and len(r.content) > 100_000
        assert r.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        assert r.headers["content-disposition"] == 'attachment; filename="series_macro.xlsx"'
        assert r.headers.get("content-encoding") == "identity"       # ya viene comprimido: sin gzip encima
        r2 = await ac.get("/historicos/macro.xlsx")
        assert r2.content == r.content
    wb = openpyxl.load_workbook(io.BytesIO(r.content), read_only=True)
    assert "CER" in wb.sheetnames and "a3500_proy" in wb.sheetnames and len(wb.sheetnames) >= 12
    primera = next(wb["CER"].iter_rows(min_row=2, max_row=2, values_only=True))
    assert isinstance(primera[0], datetime) and isinstance(primera[1], (int, float)) and math.isfinite(primera[1])
