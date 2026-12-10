"""Una columna que se oculta sola tiene que VERSE cuando vuelve (10/12).

Desk: "en Curvas no aparece, en los bonos de tasa variable como los TAMAR o los
duales vistos en su pata TAMAR, el margen sobre la tasa benchmark". El server
la mandaba bien (columna y valores); en el navegador quedaba con ancho CERO si
antes se había visto una curva sin tasa variable (LECAP: Margen oculta con
`oc-16`). Los anchos de columna se congelan por id de tabla + cabecera, que son
iguales en todas las curvas: la columna volvía sin ancho guardado y, con
layout fijo, se quedaba con el sobrante (cero).

Medido en navegador (20 curvas ida y vuelta + Mercado con sus tildes, a 1280 /
1500 / 1920 px, 237 estados): columnas a la vista con ancho cero, 17 → 0.

- `tests/anchos_columna_harness.cjs`: el bloque real de app.js con un layout de
  mentira (falla en los casos A y B con el código anterior).
- Acá además: el server NO oculta Margen en ninguna curva con bonos de tasa
  variable con índice, y sí en las que no tienen.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).resolve().parents[1]
APP_JS = (ROOT / "backend" / "static" / "js" / "app.js").read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_la_columna_que_vuelve_tiene_ancho_en_node() -> None:
    r = subprocess.run([shutil.which("node"), str(ROOT / "tests" / "anchos_columna_harness.cjs")],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode in (0, 1), r.stderr
    out = json.loads(r.stdout)
    for caso in ("A_lecap_mide_sin_margen", "A_margen_se_ve_al_pasar_a_tamar", "A_todas_las_columnas_con_ancho",
                 "A_memo_actualizado", "A_ida_y_vuelta",                       # LECAP → TAMAR por el selector
                 "B_sin_ancho_antes_de_congelar", "B_congelar_mide_la_que_vuelve",   # vuelve por `ver-N` (llegó el dato)
                 "C_settle_sin_cambio_no_lee_el_layout", "C_idem_con_la_columna_oculta",   # el tick normal no paga nada
                 "D_ocultar_no_borra_el_ancho", "D_las_demas_iguales",
                 "E_cero_real_lleva_un_minimo", "E_no_se_remide_en_cada_swap",
                 "F_ratchet_ensancha", "F_las_otras_no_se_achican"):             # el ratchet de siempre
        assert out[caso] is True, (caso, out)
    assert out["ok"]


def test_el_bloque_de_anchos_mira_las_columnas_sin_medir_y_el_settle() -> None:
    i = APP_JS.index("// ── Anchos de columna estables")
    bloque = APP_JS[i:APP_JS.index("// ── Scroll horizontal de las tablas", i)]
    assert "function faltaAncho(cab, ws)" in bloque and "function fresco(ws, medida)" in bloque
    # las dos entradas (una tabla / varias por fases) lo usan
    assert bloque.count("faltaAncho(") >= 3
    # htmx deja las clases de la tabla vieja hasta el settle: se vuelve a mirar ahí
    assert "addEventListener('htmx:afterSettle', function (evt) { asentadas(vivo(evt)); })" in bloque
    assert "tbl.__clsAlCongelar === tbl.className" in bloque                    # y sólo si las clases cambiaron


def _variable(code: str) -> bool:
    from backend.services import pricing
    m = pricing.bond_meta(code) or {}
    return bool(m.get("index")) and (m.get("tipo_tasa_interes") or "").upper() in ("VARIABLE", "VARIABLE_CAP")


@pytest.mark.asyncio
async def test_el_server_no_oculta_margen_en_ninguna_curva_de_tasa_variable() -> None:
    """La columna se oculta por las filas que la tabla MUESTRA. Con la curva
    completa (`only_quoting=false`: no depende de qué precios haya en el
    store) ninguna curva con bonos de tasa variable con índice la oculta."""
    from backend.main import app
    from backend.services import bond_universe, curves
    bond_universe.ensure_loaded()
    cc = curves.build_curve_codes()
    con = sorted(k for k, cods in cc.items() if any(_variable(c) for c in cods or []))
    # las que el desk nombró están entre las de tasa variable
    assert {"tamar", "dualtamar", "corp_tamar"} <= set(con), con
    assert not any(_variable(c) for c in cc["lecap"]) and not any(_variable(c) for c in cc["globales"])
    vistas = 0
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        for k in sorted(cc) + ["mix:lecap,tamar", "mix:lecap,cer"]:
            r = await ac.get("/curves/table", params={"curve": k, "plazo": "24hs", "only_quoting": "false"})
            assert r.status_code == 200, k
            m = re.search(r'<table id="curve-tbl"[^>]*>', r.text)
            if m is None:                       # curva sin filas para mostrar: nada que ocultar
                continue
            vistas += 1
            tabla = m.group(0)
            mostrados = re.findall(r'<tr[^>]*data-code="([^"]+)"', r.text)
            assert mostrados, k
            esperado_oculta = not any(_variable(c) for c in mostrados)
            assert ("oc-16" in tabla) == esperado_oculta, (k, tabla)
            assert ('data-oc="16:Margen"' in tabla) == esperado_oculta, (k, tabla)
            assert ("Margen oculta" in r.text) == esperado_oculta, k          # el pie lo avisa
            # la columna 16 de la cabecera ES Margen (el número va a mano en la plantilla)
            ths = re.findall(r"<th[^>]*>(.*?)</th>", r.text, re.S)
            assert re.sub(r"<[^>]+>", "", ths[15]).strip() == "Margen", (k, ths[15])
            if k in con or k == "mix:lecap,tamar":
                assert not esperado_oculta, (k, "una curva con bonos de tasa variable muestra Margen")
            if k in ("lecap", "globales", "mix:lecap,cer"):
                assert esperado_oculta, k
    assert vistas >= 15
