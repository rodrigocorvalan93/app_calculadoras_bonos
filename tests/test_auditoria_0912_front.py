"""Revisión de frontend del 09/12 — lo que no vuelve.

Nueve hallazgos reproducidos sobre `static/js/charts.js` / `static/js/app.js`
(más uno de prefs), todos con el JS REAL en Node (`auditoria_0912_front_harness.cjs`,
DOM mínimo + uPlot falso que avisa la escala en un microtask como el real):

1. **Gráficos: el gráfico grande no seguía los ticks.** El hook `setScale` del
   primer autoscale llega en un microtask, después de apagar `selfSet`, y
   dejaba `userZoomed = true` desde la creación → todo refresh caía en
   `setData(data, false)`, que en uPlot NO repinta. Quedaba la foto de cuando
   se eligió la curva (la tabla y los tooltips sí seguían) y una ★ corregida no
   se dibujaba. Antes, en el harness: `resets = [false, false, …]`,
   `repintados = 1`. Ahora "hay zoom" = la escala x no cubre los datos
   dibujados (criterio de `mk`): sin zoom re-escala, con zoom conserva la
   ventana (`setData(data, false)` + `setScale("x", ventana)`).
2. **Mercado: el filtro de tabla se deshacía con cada tick** (el delta por
   filas reemplaza el `<tr>` y la fila nueva llegaba sin `display:none`).
3. **Orden por columna** con sufijos k / M / MM / B y fechas DD/MM/AAAA
   (`parseAr("1,2M")` = 1,2; `parseAr("09/11/2026")` = 9) y **flash** rojo
   cuando un volumen pasaba de 950,0k a 1,0M.
4. **Gráficos: `recreate` pegajoso** — un cambio de métrica pisado por el
   refresh en vivo dejaba el eje "TIREA (%)" con datos de TEM.
5. **Fondos: el placeholder "cargando"** se reemplazaba a sí mismo con
   outerHTML y el panel quedaba sin gráficos (el afterSwap no cae sobre
   `#fondos-detalle`); además volvía sin `vs` / `clase` / `rango`.
6. **uPlot sin destroy** cuando htmx reemplaza la caja (YAS: una instancia por
   recompute; Fondos: tres por fondo abierto).
7. **Estados pegados**: cartel "Sin curvas con cotización." del cuadro,
   "Cargando gráfico…" eterno de Históricos si el pedido falla, Ctrl+K sin
   bonos hasta recargar si `/market/codes` falló una vez.
8. **Tooltip de las ★** armaba HTML con el texto pegado por el usuario.
9. **Ejes es-AR**: "7.25%" → "7,25%"; la leyenda decía "Time:" / "Value:".
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "backend" / "static" / "js"


@pytest.fixture(scope="module")
def casos() -> dict:
    if shutil.which("node") is None:
        pytest.skip("node no disponible")
    r = subprocess.run([shutil.which("node"), str(ROOT / "tests" / "auditoria_0912_front_harness.cjs")],
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    return json.loads(r.stdout)


def test_harness_completo(casos) -> None:
    assert len(casos) >= 55
    malos = {k: v for k, v in casos.items() if v is not True}
    assert not malos, malos


@pytest.mark.parametrize("caso", [
    # 1 · el gráfico grande sigue los ticks, con y sin zoom
    "g_tick_sin_zoom_repinta", "g_tick_con_zoom_conserva_y_repinta", "g_tras_doble_click_sigue",
    "g_estrella_corregida_se_dibuja", "g_sin_hook_de_zoom",
    # 2 · el delta por filas conserva el filtro
    "delta_no_deshace_el_filtro", "delta_fila_que_deja_de_cumplir_se_oculta", "delta_fila_que_pasa_a_cumplir_aparece",
    # 3 · orden y flash
    "sort_volumen_con_sufijos", "sort_fechas", "sort_numeros_de_siempre", "flash_volumen_que_sube_es_verde",
    # 4 · recreate pegajoso
    "g_refresh_aborta_el_anterior", "g_recrea_con_el_eje_nuevo", "g_despues_no_recrea",
    # 6 · charts que htmx reemplaza
    "fondos_10_paneles_3_vivos", "fondos_swap_ajeno_no_destruye", "yas_8_recomputes_1_vivo",
    "multi_celda_que_se_va_destruye_su_chart",
    # 7 · estados pegados
    "multi_vuelven_las_curvas_sin_cartel", "macro_error_con_reintento", "macro_reintenta", "macro_corte_de_red",
    "ck_503_no_queda_como_bajado", "ck_reintenta_al_reabrir", "ck_con_respuesta_no_vuelve_a_pedir",
    # 8 · tooltip escapado
    "tip_estrella_escapado",
    # 9 · ejes y leyendas es-AR
    "eje_y_coma", "eje_x_coma", "eje_miles", "multi_eje_es_ar", "locate_leyenda_y_eje", "macro_leyenda_fecha_y_eje",
    # prefs
    "prefs_sube_la_que_el_server_no_tiene", "prefs_nada_nuevo_sin_post", "prefs_get_caido_no_pisa_el_server",
    "prefs_valor_que_el_server_no_guarda_no_insiste",
])
def test_caso(casos, caso) -> None:
    assert casos.get(caso) is True, casos.get(caso)


def test_js_sin_los_patrones_viejos() -> None:
    charts = (JS / "charts.js").read_text(encoding="utf-8")
    app = (JS / "app.js").read_text(encoding="utf-8")
    assert "userZoomed" not in charts.replace("flag `userZoomed`", "") and "selfSet = true" not in charts
    assert 'return v + "%"' not in charts and 'v) + "%"; });' not in charts   # ejes de tasa: yvEje.pcts
    assert charts.count("values: yvEje.pcts") >= 3 and charts.count("yvEje.nums") >= 5
    assert "}).catch(function () {});" not in charts                # los dos catch vacíos de Históricos
    assert 'grid.textContent = "Sin curvas con cotización."' not in charts
    assert charts.count("yvCharts.track(") >= 6                     # macro, tasas por curva, comp, proy, fondos, locate
    assert "series = [ {}," not in charts                           # la leyenda decía "Value:"
    assert "catch(function () { codes = []; })" not in app
    # Safari / WebKit: nada de lookbehind ni .at() en lo nuevo
    assert "(?<" not in app and "(?<" not in charts


# ── 5: Fondos — el placeholder apunta al contenedor y conserva la consulta ──
def _placeholder(query: str, destino: str, estado: dict, f: int = 0) -> str:
    from backend.main import app

    tpl = app.state.templates.env.get_template("partials/fondos_cargando.html")
    return tpl.render(request=SimpleNamespace(url=SimpleNamespace(query=query)), estado=estado, destino=destino, f=f)


def test_fondos_placeholder_va_al_contenedor_con_la_misma_consulta() -> None:
    cargando = {"cargando": True, "error": None}
    det = _placeholder("f=473&vs=cer&clase=B&rango=d30", "detalle", cargando, 473)
    assert 'hx-get="/fondos/detalle?f=473&amp;vs=cer&amp;clase=B&amp;rango=d30"' in det
    assert 'hx-target="#fondos-detalle" hx-swap="innerHTML"' in det and 'hx-trigger="load delay:700ms"' in det
    assert 'hx-swap="outerHTML"' not in det and 'hx-target="this"' not in det
    tab = _placeholder("vs=a3500&ver=x", "tablero", cargando)
    assert 'hx-get="/fondos/tablero?vs=a3500&amp;ver=x"' in tab and 'hx-target="#fondos-tablero" hx-swap="innerHTML"' in tab
    # sin query (pedido a mano): el de siempre
    assert 'hx-get="/fondos/tablero"' in _placeholder("", "tablero", cargando)
    assert 'hx-get="/fondos/detalle?f=7"' in _placeholder("", "detalle", cargando, 7)
    # la query va escapada como atributo (no se interpola HTML)
    raro = _placeholder('f=1&vs="><script>x</script>', "detalle", cargando, 1)
    assert "<script>x" not in raro and "&#34;&gt;&lt;script&gt;" in raro
    # variante de error: mismo destino, reintento a los 20 s
    err = _placeholder("f=473&vs=cer", "detalle", {"cargando": False, "error": "No encuentro Delta_VCP.txt"}, 473)
    assert 'hx-trigger="load delay:20s"' in err and 'hx-target="#fondos-detalle" hx-swap="innerHTML"' in err
    assert "No encuentro Delta_VCP.txt" in err and "Reintentar ahora" in err


@pytest.mark.asyncio
async def test_http_fondos_detalle_cargando_conserva_la_referencia(monkeypatch) -> None:
    from httpx import ASGITransport, AsyncClient

    from backend.main import app
    from backend.services import fondos as fsvc

    monkeypatch.setattr(fsvc, "asegurar", lambda: None)
    monkeypatch.setattr(fsvc, "estado", lambda: {"cargado": False, "cargando": True, "error": None})
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        r = await ac.get("/fondos/detalle", params={"f": 473, "vs": "cer", "rango": "d30"})
        assert r.status_code == 200
        assert 'hx-get="/fondos/detalle?f=473&amp;vs=cer&amp;rango=d30"' in r.text
        assert 'hx-target="#fondos-detalle"' in r.text and "Leyendo cuotapartes" in r.text
        t = await ac.get("/fondos/tablero", params={"vs": "cer", "ver": "x"})
        assert 'hx-get="/fondos/tablero?vs=cer&amp;ver=x"' in t.text and 'hx-target="#fondos-tablero"' in t.text
