"""Encabezado de pantalla en una línea + tablas densas (10/12).

Pedido del desk (maqueta A1 + A3):

A1 · Cada pantalla abría con un `<h1>` y un párrafo de 55 a 104 palabras que
     mezclaba cómo se usa con cómo está hecha ("store en memoria alimentado por
     el WS al broker", "uPlot", "respaldo cada 30 s"). Ahora todas usan la
     macro `partials/_page_head.html`: título, UNA línea (≤ 90 caracteres) y un
     «? Cómo se usa» cerrado por defecto con la ayuda reescrita para quien
     opera. Medido a 1500×950: el encabezado pasó de 55-116 px a 28 px.
A3 · Curvas: la fila medía 47-73 px (la convención de la TNA iba en una
     segunda línea) y entraban 9-11 bonos; ahora 28 px y 14-20. Sin tocar el
     HTML de la fila (memoizado por fila en el server; Mercado lo reemplaza
     por delta): la plantilla de la TABLA decide con las filas que recibe y el
     CSS hace el resto — convención en el título si es una sola, columnas que
     ninguna fila usa ocultas con aviso al pie, Código fijo al desplazar y
     alto de fila elegible (Compacta / Cómoda) que se recuerda por usuario.
"""
from __future__ import annotations

import html as html_mod
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from backend.services import bond_universe, curves, marketdata_store as mds, prefs, symbols as syms

ROOT = Path(__file__).resolve().parent.parent
TPL = ROOT / "backend" / "templates"
CSS = (ROOT / "backend" / "static" / "css" / "style.css").read_text(encoding="utf-8")
JS = (ROOT / "backend" / "static" / "js" / "app.js").read_text(encoding="utf-8")

# Todas las pantallas (con AUTH_ENABLED=0 la suite es superuser: entra a todas).
PAGINAS = {
    "/inicio": "inicio.html", "/mercado": "mercado.html", "/curves": "curves.html", "/yas": "yas.html",
    "/futuros": "futuros.html", "/dolares": "dolares.html", "/historicos": "historicos.html",
    "/graficos": "graficos.html", "/posiciones": "posiciones.html", "/matriz": "matriz.html",
    "/nueva": "nueva.html", "/comparador": "comparador.html", "/breakeven": "breakeven.html",
    "/tasas": "tasas.html", "/forwards": "forwards.html", "/total-return": "total_return.html",
    "/escenario": "escenario.html", "/proyecciones": "proyecciones.html", "/que-paso": "que_paso.html",
    "/creditos": "creditos.html", "/cafci": "cafci.html", "/ordenes": "ordenes.html",
    "/alertas": "alertas.html", "/fondos": "fondos.html", "/portafolio": "portafolio.html", "/salud": "salud.html",
    "/novedades": "novedades.html", "/conexion": "conexion.html", "/admin": "admin.html",
}
# Lo que la ayuda NO puede nombrar: cómo está hecha la pantalla por dentro.
VETADAS = re.compile(
    r"\b(store|ws|websocket|htmx|uplot|seq|cach[eé]\w*|alpine|localstorage|polling|pollers?|thread|executor|jinja|swap)\b"
    r"|respaldo cada", re.I)
BAJADA_MAX = 90


def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def _texto(frag: str) -> str:
    return re.sub(r"\s+", " ", html_mod.unescape(re.sub(r"<[^>]+>", " ", frag))).strip()


def _cabecera(pagina: str) -> dict:
    """Las piezas del encabezado nuevo de una página ya renderizada."""
    heads = re.findall(r'<header class="page-head[^"]*">(.*?)</header>', pagina, re.S)
    assert len(heads) == 1, f"un solo encabezado por pantalla (hay {len(heads)})"
    h = heads[0]
    sub = re.search(r'<p class="ph-sub">(.*?)</p>', h, re.S)
    det = re.search(r"<details class=\"ph-help\"([^>]*)>(.*?)</details>", h, re.S)
    cuerpo = re.search(r'<div class="ph-help-body" id="([^"]+)">(.*)</div>', det.group(2), re.S) if det else None
    return {
        "html": h,
        "h1": re.findall(r"<h1>(.*?)</h1>", h, re.S),
        "bajada": _texto(sub.group(1)) if sub else "",
        "details_attrs": det.group(1) if det else None,
        "summary": re.search(r"<summary[^>]*aria-controls=\"([^\"]+)\"[^>]*>(.*?)</summary>", det.group(2), re.S) if det else None,
        "ayuda_id": cuerpo.group(1) if cuerpo else None,
        "ayuda": _texto(cuerpo.group(2)) if cuerpo else "",
    }


# ── A1 · encabezado en una línea ─────────────────────────────────────────────
@pytest.mark.asyncio
async def test_cada_pantalla_trae_el_encabezado_en_una_linea_con_su_ayuda() -> None:
    bond_universe.ensure_loaded()
    vistas = {}
    async with _client() as ac:
        for ruta in PAGINAS:
            r = await ac.get(ruta)
            assert r.status_code == 200, f"{ruta}: {r.status_code}"
            vistas[ruta] = r.text
    for ruta, pagina in vistas.items():
        c = _cabecera(pagina)
        assert len(c["h1"]) == 1 and _texto(c["h1"][0]), f"{ruta}: un <h1> con texto"
        assert pagina.count("<h1") == 1, f"{ruta}: no queda otro <h1> en la pantalla"
        assert 'class="yas-header"' not in pagina and 'class="yas-head"' not in pagina, f"{ruta}: encabezado viejo"
        # la bajada: UNA línea, qué se ve acá
        assert 20 <= len(c["bajada"]) <= BAJADA_MAX, f"{ruta}: bajada de {len(c['bajada'])} caracteres: {c['bajada']!r}"
        # la ayuda: <details> CERRADO, con un <summary> (foco y Enter / Espacio nativos) que nombra su panel
        assert c["details_attrs"] is not None, f"{ruta}: sin ayuda"
        assert "open" not in c["details_attrs"], f"{ruta}: la ayuda arranca cerrada"
        assert c["summary"] and "Cómo se usa" in _texto(c["summary"].group(2)), f"{ruta}: botón «Cómo se usa»"
        assert c["summary"].group(1) == c["ayuda_id"], f"{ruta}: aria-controls apunta al panel"
        assert len(c["ayuda"].split()) >= 25, f"{ruta}: ayuda demasiado corta ({c['ayuda']!r})"
        # ni la bajada ni la ayuda nombran la implementación
        for parte in ("bajada", "ayuda"):
            m = VETADAS.search(c[parte])
            assert not m, f"{ruta}: la {parte} nombra la implementación: «{m.group(0)}» en {c[parte][max(0, m.start() - 40):m.end() + 40]!r}"


def test_todas_las_plantillas_de_pagina_usan_la_macro() -> None:
    """Ninguna página arma su encabezado a mano: una pantalla nueva copia el
    patrón (y este test le pide la bajada corta y la ayuda)."""
    sin_macro = {"base.html", "auth_base.html", "login.html", "forgot.html", "reset.html", "error.html"}
    paginas = sorted(p.name for p in TPL.glob("*.html") if p.name not in sin_macro)
    assert paginas == sorted(PAGINAS.values()), "hay una página nueva: sumala a PAGINAS"
    for nombre in paginas:
        src = (TPL / nombre).read_text(encoding="utf-8")
        assert '{% from "partials/_page_head.html" import page_head %}' in src, nombre
        assert src.count("{% call page_head(") == 1 and "yas-header" not in src, nombre
        # la bajada escrita en la plantilla (el primer literal después del título)
        m = re.search(r'\{% call page_head\("([^"]+)", "([^"]+)"', src)
        assert m and len(m.group(2)) <= BAJADA_MAX, f"{nombre}: bajada de {len(m.group(2)) if m else '?'} caracteres"
    macro = (TPL / "partials" / "_page_head.html").read_text(encoding="utf-8")
    assert '<details class="ph-help">' in macro and "<summary" in macro and "caller()" in macro


@pytest.mark.asyncio
async def test_lo_que_el_parrafo_viejo_decia_de_util_sigue_en_la_ayuda() -> None:
    """La ayuda se reescribió, no se recortó: lo que servía para operar sigue."""
    esperado = {
        "/graficos": ("zoom", "doble click", "hasta 3 curvas", "Dur mín", "Excluir bonos", "TEM", "margen sobre TAMAR / BADLAR", "T30J6", "leyenda"),
        "/curves": ("Last", "Enter", "rojo en el gráfico", "Esc", "Combinar curvas", "Compacta / Cómoda"),
        "/mercado": ("libro", "VWAP", "CSV", "OCLH", "MAE"),
        "/posiciones": ("no se actualiza sola", "↻ Precios BYMA", "↻ Cartera"),
        "/forwards": ("fila = bono corto", "columna = bono largo", "What-if"),
        "/dolares": ("cable", "MEP", "canje"),
        "/escenario": ("carry", "ganancia de capital", "Calcular"),
        "/ordenes": ("PAPER", "LIVE"),
        "/historicos": ("Desde / Hasta", "zoom", "Actualizar"),
        "/inicio": ("Mi pizarra", "Ctrl+K"),
    }
    async with _client() as ac:
        for ruta, frases in esperado.items():
            ayuda = _cabecera((await ac.get(ruta)).text)["ayuda"]
            for f in frases:
                assert f in ayuda, f"{ruta}: la ayuda perdió «{f}»"


@pytest.mark.asyncio
async def test_el_control_de_densidad_va_en_inicio_curvas_y_mercado_y_se_aplica_antes_de_la_tabla() -> None:
    async with _client() as ac:
        for ruta in ("/inicio", "/curves", "/mercado"):
            c = _cabecera((await ac.get(ruta)).text)["html"]
            assert 'data-dens-set="compacta"' in c and 'data-dens-set="comoda"' in c, ruta
            # el script que pone <html data-densidad> va en el encabezado: corre antes de que exista la tabla
            assert 'localStorage.getItem("tbl_densidad")' in c and 'setAttribute("data-densidad","comoda")' in c, ruta
        pagina = (await ac.get("/curves")).text
        assert pagina.index('localStorage.getItem("tbl_densidad")') < pagina.index('id="curve-table"')
        # las demás no llevan el control (no tienen esas tablas)
        assert "data-dens-set" not in (await ac.get("/yas")).text


def test_la_densidad_se_recuerda_por_usuario(tmp_path, monkeypatch) -> None:
    """localStorage `tbl_densidad` viaja a /prefs: está en la allowlist del
    server y en la lista de claves que app.js sincroniza."""
    assert "tbl_densidad" in prefs.CLAVES
    claves_js = re.findall(r'"([^"]+)"', re.search(r"var KEYS = \[(.*?)\];", JS, re.S).group(1))
    assert "tbl_densidad" in claves_js
    # una clave que app.js manda y el server no acepta se pierde en silencio
    assert set(claves_js) <= set(prefs.CLAVES), set(claves_js) - set(prefs.CLAVES)
    monkeypatch.setenv("PREFS_PATH", str(tmp_path / "prefs.json"))
    assert prefs.set_user("ana", {"tbl_densidad": "comoda"})["tbl_densidad"] == "comoda"
    assert prefs.load_user("ana")["tbl_densidad"] == "comoda"


# ── A3 · tabla de Curvas ─────────────────────────────────────────────────────
def _env():
    from backend.main import app
    return app.state.templates.env


def _fila_c(code: str, conv, tipo: str = "FIJA", index: str = "") -> dict:
    return {"code": code, "tna_convention_label": conv, "tipo_tasa_interes": tipo, "index": index, "tirea": 0.1}


def _tabla_curvas(rows: list[dict]) -> str:
    # filas ya renderizadas (como llegan del memo por fila): la tabla no las toca
    htmls = [f'<tr data-code="{r["code"]}"><td>{r["code"]}</td><td class="c-tna">7,70%<span class="conv" style="color:var(--cyan);font-size:9.5px"> '
             f'{r["tna_convention_label"] or ""}</span></td></tr>' for r in rows]
    out = _env().get_template("partials/curve_table.html").render(
        selected_def=SimpleNamespace(label="Curva de prueba"), rows=rows, rows_html=htmls, row_meta={}, plazo="24hs",
        only_quoting=True, leg="native")
    assert "".join(htmls) in out, "las filas pre-renderizadas salen tal cual, en orden y sin separadores"
    return out


def _tabla_tag(out: str, tid: str) -> str:
    return re.search(rf'<table id="{tid}"[^>]*>', out, re.S).group(0)


def _titulos(out: str) -> list[str]:
    return [_texto(t) for t in re.findall(r"<th\b[^>]*>(.*?)</th>", out, re.S)]


def test_curvas_convencion_uniforme_va_en_el_titulo_de_la_columna() -> None:
    out = _tabla_curvas([_fila_c("GD30C", "180/360"), _fila_c("GD35C", "180/360"), _fila_c("GD41C", None)])   # el None = bono sin precio
    tag = _tabla_tag(out, "curve-tbl")
    assert 'data-conv="180/360"' in tag and "tbl-dens" in tag
    assert '<span class="th-conv">180/360</span>' in out and "TNA 180/360" in _titulos(out)
    assert 'class="conv"' in out                         # la etiqueta sigue en la fila (el CSS la oculta): la fila no cambió


def test_curvas_convencion_mixta_queda_para_el_tooltip_de_cada_celda() -> None:
    out = _tabla_curvas([_fila_c("S16E7", "35/365"), _fila_c("S29E7", "62/365")])
    assert 'data-conv="mixta"' in _tabla_tag(out, "curve-tbl")
    assert "th-conv" not in out and "TNA" in _titulos(out)
    assert "pasá el mouse por la TNA" in out             # el título de la columna dice dónde mirar
    # sin ninguna etiqueta (nadie tiene precio) no se promete nada
    vacia = _tabla_curvas([_fila_c("A", None), _fila_c("B", None)])
    assert 'data-conv=""' in _tabla_tag(vacia, "curve-tbl") and "pasá el mouse" not in vacia
    # una convención "—" (bullet sin días) tampoco va al título
    assert 'data-conv="mixta"' in _tabla_tag(_tabla_curvas([_fila_c("A", "—"), _fila_c("B", "—")]), "curve-tbl")


def test_curvas_margen_se_oculta_si_ningun_bono_es_de_tasa_variable() -> None:
    sin = _tabla_curvas([_fila_c("GD30C", "180/360"), _fila_c("TZX27", "180/360"),
                         _fila_c("DLK", "90/365", tipo="FIJA", index="A3500")])     # índice sin tasa variable: no cuenta
    tag = _tabla_tag(sin, "curve-tbl")
    assert "oc-16" in tag and 'data-oc="16:Margen"' in tag
    assert _titulos(sin)[15] == "Margen"                 # la columna 16 ES Margen (si se agrega una antes, hay que correr el número)
    assert "Margen oculta: ningún bono de esta curva la usa." in sin and "data-oc-nota" in sin
    for tipo in ("VARIABLE", "VARIABLE_CAP"):
        con = _tabla_curvas([_fila_c("GD30C", "180/360"), _fila_c("TMF27", "32/365 cap", tipo=tipo, index="TAMAR")])
        tag = _tabla_tag(con, "curve-tbl")
        assert "oc-16" not in tag and "data-oc=" not in tag and "tbl-nota" not in con, tipo
    # dato de la FICHA, no del precio: un bono de tasa variable SIN precio ya muestra la columna
    # (no aparece y desaparece con los ticks)
    sin_precio = _fila_c("TMF27", None, tipo="VARIABLE", index="TAMAR")
    sin_precio["tirea"] = None
    assert "oc-16" not in _tabla_tag(_tabla_curvas([sin_precio]), "curve-tbl")


@pytest.mark.asyncio
async def test_curvas_por_http_fila_intacta_y_tabla_densa() -> None:
    bond_universe.ensure_loaded()
    tbl = curves.build_curve_codes()
    code = (tbl.get("globales") or [None])[0]
    if not code:
        pytest.skip("sin curva de globales en el universo")
    mds.get_store().update_from_md(syms.md_symbol(code, "24hs"), {"LA": {"price": 70.0, "size": 10}, "CL": {"price": 69.5}})
    async with _client() as ac:
        r = await ac.get("/curves/table", params={"curve": "globales", "only_quoting": "false"})
        t = await ac.get("/curves/table", params={"curve": "tamar", "only_quoting": "false"})
    assert r.status_code == 200 and "tbl-dens" in _tabla_tag(r.text, "curve-tbl")
    assert "oc-16" in _tabla_tag(r.text, "curve-tbl") and "Margen oculta" in r.text       # globales: nadie usa Margen
    assert f'<tr data-code="{code}">' in r.text
    if 'class="conv"' in r.text:                                                           # el bono valuó: convención al título
        assert 'data-conv="180/360"' in _tabla_tag(r.text, "curve-tbl") and "th-conv" in r.text
    if t.status_code == 200 and 'id="curve-tbl"' in t.text:                                # TAMAR: Margen a la vista
        assert "oc-16" not in _tabla_tag(t.text, "curve-tbl") and "tbl-nota" not in t.text


# ── A3 · tabla de Mercado ────────────────────────────────────────────────────
def _tabla_mercado(rows: list[dict]) -> str:
    htmls = [f'<tr data-code="{r["code"]}"><td>{r["code"]}</td></tr>' for r in rows]
    out = _env().get_template("partials/mercado_table.html").render(
        selected_def=SimpleNamespace(label="Curva de prueba"), rows=rows, rows_html=htmls, row_meta={}, plazo="24hs",
        only_quoting=True, leg="native", fuente="byma", ym="tir", delta_url="/mercado/rows?curve=x", delta_seq=7, delta_order="abc")
    assert "".join(htmls) in out
    return out


def test_mercado_oculta_5d_y_mae_cuando_ninguna_fila_trae_el_dato() -> None:
    vacias = _tabla_mercado([{"code": "A", "ret_5d": None, "mae": None}, {"code": "B", "ret_5d": None, "mae": None}])
    tag = _tabla_tag(vacias, "mercado-tbl")
    for cls in ("tbl-dens", "oc-10", "oc-21", "oc-22", "oc-23", "oc-24"):
        assert cls in tag, cls
    assert 'data-oc="10:5D %;21,22,23,24:MAE"' in tag
    assert 'data-delta="/mercado/rows?curve=x"' in tag and 'data-seq="7"' in tag and 'data-order="abc"' in tag    # el delta sigue igual
    tit = _titulos(vacias)
    assert tit[9] == "5D %" and tit[20:24] == ["MAE últ", "MAE var", "Vol MAE", "Vol tot"]      # los números de data-oc
    assert "5D % y MAE ocultas: ningún instrumento de esta tabla trae ese dato." in vacias
    # con 5D en UNA fila vuelve esa columna; un 0,00 % es dato
    una = _tabla_mercado([{"code": "A", "ret_5d": 0.0, "mae": None}, {"code": "B", "ret_5d": None, "mae": None}])
    tag = _tabla_tag(una, "mercado-tbl")
    assert "oc-10" not in tag and "oc-21" in tag and 'data-oc="21,22,23,24:MAE"' in tag
    assert "MAE oculta: ningún instrumento" in una
    # con los dos datos no se oculta ni se avisa nada
    todo = _tabla_mercado([{"code": "A", "ret_5d": 0.012, "mae": {"last": 101.0}}, {"code": "B", "ret_5d": None, "mae": None}])
    tag = _tabla_tag(todo, "mercado-tbl")
    assert "oc-" not in tag and "data-oc" not in tag and "tbl-nota" not in todo


@pytest.mark.asyncio
async def test_mercado_por_http_tabla_densa_y_panel_de_acciones() -> None:
    bond_universe.ensure_loaded()
    tbl = curves.build_curve_codes()
    code = (tbl.get("globales") or [None])[0]
    if not code:
        pytest.skip("sin curva de globales en el universo")
    mds.get_store().update_from_md(syms.md_symbol(code, "24hs"), {"LA": {"price": 70.0, "size": 10}, "CL": {"price": 69.5}})
    async with _client() as ac:
        r = await ac.get("/mercado/table", params={"curve": "globales", "only_quoting": "false"})
    assert r.status_code == 200 and "tbl-dens" in _tabla_tag(r.text, "mercado-tbl")
    assert f'<tr data-code="{code}"' in r.text
    eq = (ROOT / "backend/templates/partials/equities_table.html").read_text(encoding="utf-8")
    assert 'id="eq-tbl" class="cashflows curve-table mercado-table tbl-dens"' in eq


def test_las_macros_de_fila_no_cambiaron() -> None:
    """El <tr> de Curvas y de Mercado sale del memo por fila (y del delta): la
    densidad, la convención y las columnas ocultas NO pueden depender de él."""
    fila_c = (TPL / "partials" / "curve_row.html").read_text(encoding="utf-8")
    fila_m = (TPL / "partials" / "mercado_row.html").read_text(encoding="utf-8")
    for src in (fila_c, fila_m):
        for nuevo in ("tbl-dens", "oc-", "data-conv", "densidad", "th-conv"):
            assert nuevo not in src, nuevo
    assert '<span class="conv" style="color:var(--cyan);font-size:9.5px">' in fila_c      # la etiqueta sigue en la fila
    for cls in ("c-last", "c-dy", "c-dur", "c-tir", "c-tna", "c-tem", "c-par", "c-mar"):   # el what-if las necesita
        assert f'class="{cls}' in fila_c, cls


# ── CSS y JS ─────────────────────────────────────────────────────────────────
def test_css_del_bloque_va_antes_del_sistema_de_componentes() -> None:
    a = CSS.index("Encabezado de pantalla en una línea + tablas densas (10/12)")
    b = CSS.index("Sistema de componentes (glow-up 06/11)")
    assert a < b
    bloque = CSS[a:b]
    for frag in (
        ".ph-help > summary", ".ph-help-body",                                       # ayuda
        'table.tbl-dens { --tpy: 4px; --tpx: 8px; }',                                # compacta por defecto
        ':root[data-densidad="comoda"] table.tbl-dens { --tpy: 8px; --tpx: 14px; }',  # cómoda
        "table.tbl-dens td.c-tna .conv { display: none; }",                          # la segunda línea de la fila
        ".table-scroll > table.tbl-dens > * > tr > :first-child",                    # Código fijo
        "position: sticky; left: 0;",
        ":not(.ver-16) > table.oc-16 > * > tr > :nth-child(16)",                     # Margen de Curvas
        ":not(.ver-10) > table.oc-10 > * > tr > :nth-child(10)",                     # 5D % de Mercado
        ":not(.ver-24) > table.oc-24 > * > tr > :nth-child(24)",                     # MAE de Mercado
        "button.tbl-copy { z-index: 5; }",                                           # el ⧉ por encima de la cabecera pegajosa
    ):
        assert frag in bloque, frag
    # alto de fila: 12,5 px × 1,52 = 19 px de línea + 2 × 4 de padding + 1 de borde = 28 px (36 en Cómoda)
    assert "table.tbl-dens > * > tr > td { line-height: 1.52; }" in bloque
    assert round(12.5 * 1.52 + 2 * 4 + 1) == 28 and round(12.5 * 1.52 + 2 * 8 + 1) == 36
    # la barrita de Var % sigue adentro del padding inferior (que ahora es de 4 px)
    assert "table.tbl-dens .var-cell::after { left: var(--tpx); right: var(--tpx); bottom: 1px; height: 2px; }" in bloque


def test_app_js_bloque_al_final_y_toques_minimos_a_los_otros() -> None:
    a = JS.index("// ── Encabezado en una línea + tablas densas (10/12)")
    assert a > JS.index("// ── Curvas: what-if del Last (19/11)"), "el bloque nuevo va al final del archivo"
    bloque = JS[a:]
    for frag in ("window.yvColsOcultas = function (table)", "window.yvTablas = {", "'tables:delta'", "'cv-whatif'",
                 "p.classList.add('ver-' +", "window.__anchosCol.congelar(tbl)", "a.todas(document)"):
        assert frag in bloque, frag
    # no toca la clase de la <table> (tiene id: htmx le repone los atributos al asentar el swap)
    assert "tbl.classList.remove" not in bloque and "tbl.classList.add" not in bloque
    # ⧉ copia lo que se ve: el bloque de copiar tabla consulta las columnas ocultas
    copiar = JS[JS.index("function tsvOf(tables)"):JS.index("function feedback(b)")]
    assert "window.yvColsOcultas ? window.yvColsOcultas(table) : null" in copiar
    assert "if (oc && tr.cells.length === oc.n && oc.idx[c.cellIndex]) return;" in copiar
    # el bloque de anchos congelados sigue exponiendo lo que usa el bloque nuevo (desde el 10/12 suma
    # `asentadas`: la columna que vuelve después del settle, tests/test_columna_oculta_vuelve.py)
    assert ("window.__anchosCol = { congelar: congelar, chequear: congelar, todas: todas, asentadas: asentadas, "
            "_memo: memo };") in JS


def test_tablas_densas_harness_js() -> None:
    """El bloque real de app.js en Node con un DOM falso (tests/ui_pages_harness.cjs)."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node no disponible")
    harness = Path(__file__).resolve().parent / "ui_pages_harness.cjs"
    out = subprocess.run([node, str(harness)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stderr
    res = json.loads(out.stdout.strip().splitlines()[-1])
    assert res["ok"], res["fallos"]
