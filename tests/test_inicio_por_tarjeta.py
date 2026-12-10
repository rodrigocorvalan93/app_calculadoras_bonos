"""Inicio actualiza sólo la tarjeta que cambió (10/12).

Antes: un pedido por tick que traía el cuerpo entero (~41 KB, ~1.900 nodos) y
htmx lo reemplazaba completo aunque hubiera cambiado una sola tarjeta. Ahora
cada tarjeta sale con su identidad (`data-card`) y la huella de su contenido
(`data-h`); por tick el navegador manda las huellas que tiene a
`/inicio/body/tarjetas` y recibe sólo las tarjetas distintas (204 = ninguna).
El server arma todo UNA vez por tick para todas las pestañas (`_armado`) y no
vuelve a pasar por Jinja la tarjeta cuyos datos no cambiaron.

Acá: el server (huellas estables / distintas, la ruta de tarjetas, un armado
por tick, memo por tarjeta, la página) y el JS real de app.js en Node
(`tests/inicio_tarjetas_harness.cjs`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Tuple

import pytest
from httpx import ASGITransport, AsyncClient

from backend.routes import inicio as ri
from backend.services import auth, bond_universe, curves, inicio, marketdata_store, symbols as syms

ROOT = Path(__file__).resolve().parents[1]
ORDEN = ["tc", "tasas", "mercado", "globales", "bonares", "lideres", "cer", "lecap", "dolarlinked", "tamar", "duales", "futuros"]
_CARD = re.compile(r'<div class="card ini-card[^"]*" data-card="([a-z]+)" data-h="([0-9a-f]*)">')


def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def _huellas(html: str) -> List[Tuple[str, str]]:
    return _CARD.findall(html)


def _h(pares: List[Tuple[str, str]]) -> str:
    return ",".join(f"{i}:{h}" for i, h in pares)


def _tick(code: str, px: float, cierre: float | None = None) -> None:
    md: dict = {"LA": {"price": px, "size": 100, "date": "2026-12-09T14:00:00-03:00"}, "NV": {"size": 5e6}}
    if cierre is not None:
        md["CL"] = {"price": cierre, "date": "2026-12-08"}
    marketdata_store.get_store().update_from_md(syms.md_symbol(code, "24hs"), md)


def _ruido() -> None:
    """Un tick de un símbolo que ninguna tarjeta muestra: la seq avanza."""
    st = marketdata_store.get_store()
    st.update_from_md("MERV - XMEV - ZZTARJETAS - 24hs", {"LA": {"price": 100.0 + (st.seq() % 97) / 100, "size": 1, "date": "1"}})


@pytest.fixture
def sembrado() -> Dict[str, str]:
    """Un bono con precio en CER, LECAP y globales. El de CER es uno que sólo
    está en esa curva (ni dual ni pata de otra tarjeta) y se siembra con un
    precio fijo: la tarjeta lo muestra aunque sin la serie del BCRA al día no
    tenga TIR."""
    bond_universe.ensure_loaded()
    tbl = curves.build_curve_codes()
    otras = {c for k in inicio.CURVAS_NECESARIAS if k != "cer" for c in tbl.get(k, [])}
    cer = next(c for c in tbl["cer"] if c not in otras and c + "v" not in otras)
    _tick(cer, 187.5, 186.9)
    lecap = tbl["lecap"][0]
    _tick(lecap, 104.2, 104.0)
    glob = tbl["globales"][0]
    _tick(glob, 71.3, 71.0)
    return {"cer": cer, "lecap": lecap, "globales": glob}


# ── huellas ─────────────────────────────────────────────────────────────────
def test_huella_es_deterministica_y_depende_del_contenido() -> None:
    a = inicio.huella("<table><tr><td>1,00</td></tr></table>")
    assert a == inicio.huella("<table><tr><td>1,00</td></tr></table>")           # misma entrada, misma huella (entre procesos también: blake2b)
    assert re.fullmatch(r"[0-9a-f]{12}", a)
    assert a != inicio.huella("<table><tr><td>1,01</td></tr></table>")
    assert a != inicio.huella("<table><tr><td>1,00</td></tr></table>", "ini-rows2")   # las clases de la tarjeta también cuentan


@pytest.mark.asyncio
async def test_huellas_estables_entre_ticks_y_un_bono_de_cer_marca_solo_cer(sembrado) -> None:
    async with _client() as ac:
        r = await ac.get("/inicio/body")
        assert r.status_code == 200
        h0 = _huellas(r.text)
        assert [i for i, _ in h0] == ORDEN                       # las doce tarjetas, cada una con su identidad
        assert all(re.fullmatch(r"[0-9a-f]{12}", h) for _, h in h0)
        assert r.text.count('data-card="') == 12 and f'href="/yas?code={sembrado["cer"]}"' in r.text
        # un tick que no toca ninguna tarjeta: otro armado, mismas huellas
        _ruido()
        r1 = await ac.get("/inicio/body")
        assert _huellas(r1.text) == h0 and r1.headers.get("x-seq-cache") is None      # se re-armó (no es el hit del cache)
        # se mueve UN bono de CER: cambia la huella de esa tarjeta y de ninguna otra
        _tick(sembrado["cer"], 188.1)
        h2 = _huellas((await ac.get("/inicio/body")).text)
        assert [i for (i, a), (_, b) in zip(h0, h2) if a != b] == ["cer"]
        # vuelve al precio anterior: vuelve la huella anterior (es del contenido, no del tick)
        _tick(sembrado["cer"], 187.5)
        assert _huellas((await ac.get("/inicio/body")).text) == h0
        # otro segmento: sólo el suyo
        _tick(sembrado["lecap"], 104.6)
        h3 = _huellas((await ac.get("/inicio/body")).text)
        assert [i for (i, a), (_, b) in zip(h0, h3) if a != b] == ["lecap"]


# ── la ruta de tarjetas ─────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_tarjetas_devuelve_solo_las_distintas(sembrado) -> None:
    async with _client() as ac:
        h0 = _huellas((await ac.get("/inicio/body")).text)
        # el navegador ya tiene todo: 204 sin cuerpo (no toca el DOM)
        r = await ac.get("/inicio/body/tarjetas", params={"h": _h(h0)})
        assert r.status_code == 204 and r.content == b"" and r.headers["cache-control"] == "no-store"
        assert "x-full" not in r.headers
        # se mueve un bono de CER: con las huellas viejas llega SÓLO esa tarjeta
        _tick(sembrado["cer"], 189.0)
        r = await ac.get("/inicio/body/tarjetas", params={"h": _h(h0)})
        assert r.status_code == 200 and r.headers["x-cards"] == "1" and r.headers["cache-control"] == "no-store"
        nuevas = _huellas(r.text)
        assert [i for i, _ in nuevas] == ["cer"] and nuevas[0][1] != dict(h0)["cer"]
        assert r.text.count("data-card=") == 1 and "189,00" in r.text
        # es la MISMA tarjeta que trae el cuerpo entero (un solo armado, un solo markup)
        cuerpo = (await ac.get("/inicio/body")).text
        assert r.text in cuerpo and _huellas(cuerpo) == [(i, dict(nuevas).get(i, h)) for i, h in h0]
        assert len(r.content) < len(cuerpo.encode()) / 4          # una tarjeta, no los ~40 KB
        # con las huellas al día, otra vez 204
        h1 = _huellas(cuerpo)
        assert (await ac.get("/inicio/body/tarjetas", params={"h": _h(h1)})).status_code == 204
        # dos tarjetas atrasadas: vuelven las dos, en el orden de la página
        viejas = [(i, "0" * 12 if i in ("lecap", "tc") else h) for i, h in h1]
        r = await ac.get("/inicio/body/tarjetas", params={"h": _h(viejas)})
        assert [i for i, _ in _huellas(r.text)] == ["tc", "lecap"] and r.headers["x-cards"] == "2"
        assert dict(_huellas(r.text)) == {i: h for i, h in h1 if i in ("tc", "lecap")}
        # una tarjeta sin huella en el navegador (render suelto) también vuelve
        sin = [(i, "" if i == "tasas" else h) for i, h in h1]
        assert [i for i, _ in _huellas((await ac.get("/inicio/body/tarjetas", params={"h": _h(sin)})).text)] == ["tasas"]


@pytest.mark.asyncio
async def test_tarjetas_conjunto_distinto_pide_el_swap_completo(sembrado) -> None:
    async with _client() as ac:
        h0 = _huellas((await ac.get("/inicio/body")).text)
        casos = {
            "sin h": None,
            "falta una": _h(h0[:-1]),
            "sobra una": _h(h0 + [("nueva", "abc")]),
            "otro orden": _h(h0[::-1]),
            "otra tarjeta": _h([("panel", h) if i == "lideres" else (i, h) for i, h in h0]),
            "no se entiende": "tc,tasas",
            "larguísimo": "tc:" + "a" * 5000,
        }
        for nombre, h in casos.items():
            r = await ac.get("/inicio/body/tarjetas", params={"h": h} if h is not None else None)
            assert r.status_code == 200 and r.headers.get("x-full") == "1" and r.content == b"", nombre
            assert r.headers["cache-control"] == "no-store", nombre


@pytest.mark.asyncio
async def test_tarjetas_viaja_comprimida_y_todos_los_roles_la_ven(sembrado) -> None:
    async with _client() as ac:
        h0 = _huellas((await ac.get("/inicio/body")).text)
        viejas = [(i, "0" * 12 if i == "lecap" else h) for i, h in h0]
        r = await ac.get("/inicio/body/tarjetas", params={"h": _h(viejas)}, headers={"Accept-Encoding": "gzip"})
        assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip" and "Accept-Encoding" in r.headers.get("vary", "")
        assert [i for i, _ in _huellas(r.text)] == ["lecap"]
        r = await ac.get("/inicio/body/tarjetas", params={"h": _h(viejas)}, headers={"Accept-Encoding": "identity"})
        assert r.headers.get("content-encoding") is None and [i for i, _ in _huellas(r.text)] == ["lecap"]
    # sub-ruta de Inicio: la ve todo rol (como /inicio/body) y el access-log de
    # los sondeos la calla igual que al cuerpo (1 pedido por tick por pestaña)
    assert auth.can_access_path("basico", "/inicio/body/tarjetas")
    from backend.main import _QuietPolls
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                            ("127.0.0.1:1", "GET", "/inicio/body/tarjetas?h=tc%3Aabc", "1.1", 200), None)
    assert _QuietPolls().filter(rec) is False
    rec.args = ("127.0.0.1:1", "GET", "/inicio/body/tarjetas?h=tc%3Aabc", "1.1", 500)
    assert _QuietPolls().filter(rec) is True                      # un 5xx del panel sí sale


# ── un armado por tick para todos ───────────────────────────────────────────
@pytest.mark.asyncio
async def test_un_armado_por_tick_lo_comparten_el_cuerpo_y_las_tarjetas(sembrado, monkeypatch) -> None:
    # el armado también vence por tiempo (2 s, fuentes que no pasan por el store): acá se
    # cuentan armados por TICK, así que un runner lento no tiene que colar uno por reloj
    monkeypatch.setattr(ri, "_TTL_S", 300.0)
    async with _client() as ac:
        h0 = _huellas((await ac.get("/inicio/body")).text)
        # en serie: cuerpo + tarjetas + tarjetas con otras huellas = UN armado
        _tick(sembrado["cer"], 190.0)
        antes = dict(ri.armado_stats)
        await ac.get("/inicio/body")
        await ac.get("/inicio/body/tarjetas", params={"h": _h(h0)})
        await ac.get("/inicio/body/tarjetas", params={"h": _h([(i, "0" * 12) for i, _ in h0])})
        assert ri.armado_stats["miss"] - antes["miss"] == 1
        assert ri.armado_stats["hit"] - antes["hit"] == 2          # el cuerpo cayó en el armado; las dos de tarjetas lo reusaron
        # a la vez (8 pestañas reciben el mismo tick): un armado, el resto lo espera
        _tick(sembrado["cer"], 190.4)
        antes = dict(ri.armado_stats)
        estados = [_h(h0), _h([(i, "0" * 12) for i, _ in h0])]
        rs = await asyncio.gather(*[ac.get("/inicio/body") for _ in range(3)],
                                  *[ac.get("/inicio/body/tarjetas", params={"h": estados[k % 2]}) for k in range(5)])
        assert all(r.status_code == 200 for r in rs)
        assert ri.armado_stats["miss"] - antes["miss"] == 1
        # las cinco respuestas de tarjetas salieron de ESE armado: misma tarjeta CER en todas
        cer = {dict(_huellas(r.text))["cer"] for r in rs[3:]}
        assert len(cer) == 1 and cer == {dict(_huellas(rs[0].text))["cer"]}
        # la elección de tarjetas se memoiza por armado (con su gzip): dos combinaciones pedidas
        assert len(ri._armado_ent["resp"]) == 2


@pytest.mark.asyncio
async def test_el_server_solo_renderiza_la_tarjeta_que_cambio(sembrado) -> None:
    async with _client() as ac:
        await ac.get("/inicio/body")
        _ruido()
        antes = dict(inicio.hechas_stats)
        await ac.get("/inicio/body")                               # nada cambió: ninguna pasa por Jinja
        assert inicio.hechas_stats["renderizadas"] == antes["renderizadas"]
        assert inicio.hechas_stats["reusadas"] - antes["reusadas"] == 12
        _tick(sembrado["cer"], 191.0)
        antes = dict(inicio.hechas_stats)
        r = await ac.get("/inicio/body")
        assert inicio.hechas_stats["renderizadas"] - antes["renderizadas"] == 1       # sólo CER
        assert inicio.hechas_stats["reusadas"] - antes["reusadas"] == 11
        assert "191,00" in r.text


def test_memo_por_tarjeta_compara_datos_y_clases() -> None:
    tj = inicio.Tarjetas()
    datos = [{"label": "x", "value": 1.5}]
    assert tj.previa("zz_test", datos) is None
    tj.anotar("zz_test", datos, "", "abc", "<div>1,50</div>")
    otra = inicio.Tarjetas()
    assert otra.previa("zz_test", [{"label": "x", "value": 1.5}]) == "<div>1,50</div>"      # datos iguales (otra lista): se reusa
    assert otra.items == [("zz_test", "abc", "<div>1,50</div>")]
    assert inicio.Tarjetas().previa("zz_test", [{"label": "x", "value": 1.6}]) is None       # cambió un valor
    assert inicio.Tarjetas().previa("zz_test", datos, "ini-rows2") is None                   # cambiaron las clases
    assert inicio.Tarjetas().previa("zz_test", [{"label": "x", "value": float("nan")}]) is None
    inicio._HECHAS.pop("zz_test", None)


# ── la página y el partial ──────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_pagina_declara_el_panel_por_tarjetas(sembrado) -> None:
    async with _client() as ac:
        page = (await ac.get("/inicio")).text
        cuerpo = (await ac.get("/inicio/body")).text
    m = re.search(r'<div id="inicio-body"[^>]*>', page)
    assert m, "sin contenedor"
    cont = m.group(0)
    assert "data-flash-scope" in cont and "data-cards-scope" in cont and 'data-cards="/inicio/body/tarjetas"' in cont
    assert 'hx-get="/inicio/body"' in cont and 'hx-swap="innerHTML"' in cont
    # md-update sigue en el trigger (con un app.js viejo la página anda como antes y el
    # CSS no atenúa el panel en cada pedido); `refresh` = el swap completo de red de seguridad
    assert 'hx-trigger="md-update from:body, every 30s, refresh"' in cont
    # la página trae las mismas tarjetas y huellas que el cuerpo: el primer tick no reemplaza nada
    assert [i for i, _ in _huellas(page)] == ORDEN and _huellas(page) == _huellas(cuerpo)
    # la pizarra y la línea «hoy» siguen con su propio pedido
    assert 'id="inicio-hoy" data-skip-same hx-get="/inicio/hoy" hx-trigger="every 300s"' in page
    assert 'id="inicio-pizarra" data-flash-scope' in page and 'hx-get="/inicio/pizarra"' in page
    # adentro del contenedor sólo hay grillas con tarjetas (app.js compara esa armazón)
    assert cuerpo.count('<div class="ini-grid">') == 4 and cuerpo.count("</table>") >= 3
    for frag in ('id="ini-tbl-lecap"', 'class="table-scroll"', "Panel líder", "Futuros de dólar"):
        assert frag in cuerpo, frag


def test_partial_suelto_sin_tj_renderiza_con_la_huella_vacia() -> None:
    from backend.main import app
    html = app.state.templates.env.get_template("partials/inicio_body.html").render(
        tc=[], tasas=[], mercado=[], futuros=[], lideres=[], plazo="24hs", bonos=inicio.tarjetas_bonos({}))
    assert [i for i, _ in _huellas(html)] == ORDEN and all(h == "" for _, h in _huellas(html))
    assert 'class="card ini-card ini-rows2" data-card="lideres"' in html and 'class="card ini-card ini-span3" data-card="futuros"' in html
    # con `tj` las huellas salen y la colección queda en el orden de la página
    tj = inicio.Tarjetas()
    html2 = app.state.templates.env.get_template("partials/inicio_body.html").render(
        tc=[], tasas=[], mercado=[], futuros=[], lideres=[], plazo="24hs", bonos=inicio.tarjetas_bonos({}), tj=tj)
    assert [i for i, _h, _ in tj.items] == ORDEN
    assert _huellas(html2) == [(i, h) for i, h, _ in tj.items] and all(h for _, h in _huellas(html2))
    for i, h, card in tj.items:                                    # cada tarjeta anotada es la que quedó en el cuerpo
        assert str(card) in html2 and f'data-card="{i}" data-h="{h}"' in str(card)
    # sacándole identidad y huella, el markup es el mismo de siempre
    limpio = re.sub(r' data-card="[a-z]+" data-h="[0-9a-f]*"', "", html2)
    assert limpio == re.sub(r' data-card="[a-z]+" data-h="[0-9a-f]*"', "", html)


# ── el JS real ──────────────────────────────────────────────────────────────
def test_app_js_el_bloque_de_tarjetas_vive_en_el_motor_live() -> None:
    js = (ROOT / "backend" / "static" / "js" / "app.js").read_text(encoding="utf-8")
    ini, fin = js.index("// htmx custom"), js.index("// ── Orden por columna")
    i = js.index("paneles live por TARJETAS")
    assert ini < i < fin                                           # junto al motor live, no al final del archivo
    bloque = js[i:fin]
    assert "window.__tarjetas = {" in bloque and "'[data-card]'" in bloque and "getAttribute('data-h')" in bloque
    assert "X-Full" in bloque and "cardsFull(scope)" in bloque     # conjunto distinto / error → swap completo
    assert "scope.__lastHtml = null" in bloque                     # el skip de swaps idénticos no queda desfasado
    assert "flashDiff(camb[i].nu, camb[i].snap)" in bloque and "tables:injected" in bloque and "__anchosCol.todas(vivas)" in bloque
    # el cuerpo entero se intercepta ANTES del snapshot de flashes (un swap que no ocurre no lo paga)
    assert js.index("addEventListener('htmx:beforeSwap', cardsAntesDelSwap)") < js.index("pre[t.id || 'x'] = snapshot(t);")
    # Safari / WebKit: nada de lookbehind ni .at() en lo nuevo
    assert "(?<" not in bloque and ".at(" not in bloque and "structuredClone" not in bloque


@pytest.fixture(scope="module")
def casos_js() -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node no disponible")
    r = subprocess.run([node, str(ROOT / "tests" / "inicio_tarjetas_harness.cjs")], capture_output=True, text=True, timeout=120)
    assert r.stdout.strip(), r.stderr
    return json.loads(r.stdout)


def test_harness_js_completo(casos_js) -> None:
    assert len(casos_js) >= 50
    malos = {k: v for k, v in casos_js.items() if v is not True}
    assert not malos, malos


@pytest.mark.parametrize("caso", [
    "B_solo_esa_tarjeta_es_un_nodo_nuevo", "B_flashes_en_la_tarjeta_reemplazada", "B_las_demas_sin_flash",
    "B_boton_copiar_solo_en_esa", "B_anchos_solo_en_esa", "B_scroll_horizontal_conservado", "B_link_ver_la_curva",
    "C_204_no_toca_el_dom", "D_data_noflash_no_flashea", "D_anchos_en_una_pasada",
    "E_aparece_una_tarjeta_pide_el_completo", "E_desaparece_una_tarjeta_pide_el_completo",
    "F_cuerpo_entero_reemplaza_solo_la_distinta", "F_conjunto_distinto_deja_el_swap_completo",
    "F_desaparece_una_deja_el_swap_completo", "G_un_pedido_en_vuelo", "G_el_tick_pendiente_se_pide_al_terminar",
    "H_oculta_no_pide_tarjetas", "H_oculta_tampoco_el_respaldo", "I_plazo_vencido_pide_el_completo_y_libera",
    "J_y_se_aplica_por_tarjeta",
])
def test_caso_js(casos_js, caso) -> None:
    assert casos_js.get(caso) is True, casos_js.get(caso)
