"""Barra superior (10/12): pestañas en FILA, a un click (las que no entran
pasan al menú «Más»; la activa queda siempre a la vista), buscador a la vista,
estado del feed en palabras y UN menú de usuario (administración, conexión,
salud, novedades, tema, panel del dólar, atajos, salir).

Hubo una barra por GRUPOS con desplegables (Mercado / Análisis / Historia /
Cartera / Operar) que duró horas: al desk no le gustó y pidió las pestañas como
antes. Acá queda fijado que no vuelven los grupos sin pedido.

El JS (estado del feed, desplegables, pestañas que no entran, orden de Ctrl+K)
corre de verdad en Node: `tests/ui_shell_harness.cjs`."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from backend.config import settings
from backend.services import auth

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "backend" / "static" / "js" / "app.js").read_text(encoding="utf-8")
CSS = (ROOT / "backend" / "static" / "css" / "style.css").read_text(encoding="utf-8")
BASE = (ROOT / "backend" / "templates" / "base.html").read_text(encoding="utf-8")

SU, SU_CLAVE = "su_test", "clave-de-test-2026!"


@pytest.fixture()
def auth_on(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "app_users_path", str(tmp_path / "store.json"))
    auth.refresh()
    auth.ensure_bootstrapped()
    yield
    auth.refresh()


def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _login(ac: AsyncClient, user: str, clave: str) -> None:
    r = await ac.post("/login", data={"username": user, "password": clave, "next": "/inicio"})
    assert r.status_code == 303, r.text[:200]


def _nav(html: str) -> str:
    return html.split('<nav class="tabs"', 1)[1].split("</nav>", 1)[0]


def _barra(html: str) -> list:
    """Las pestañas de la barra tal como quedaron en el HTML, en orden."""
    return re.findall(r'<a(?: aria-current="page")? class="tab[^"]*" href="[^"]+">([^<]+)</a>', _nav(html))


def _menu_usuario(html: str) -> str:
    return html.split('id="user-menu" role="menu"', 1)[1].split("</header>", 1)[0]


TODAS = [label for _k, label, _p in auth.TABS]


# ── pestañas en fila ─────────────────────────────────────────────────────────
def test_no_hay_grupos_en_el_server() -> None:
    """La barra son las pestañas de `auth.nav_for`, en el orden de `auth.TABS`."""
    for viejo in ("NAV_GROUPS", "NAV_SUELTAS", "NAV_RESTO", "TAB_GROUP", "nav_groups_for"):
        assert not hasattr(auth, viejo), viejo
    assert [t["label"] for t in auth.nav_for("superuser")] == TODAS
    assert TODAS[:4] == ["Inicio", "Mercado", "Curvas", "YAS"]


def test_la_nav_se_renderiza_una_vez_por_rol_y_pestana_activa(auth_on) -> None:
    """`nav_html(tabs, activa)` (global de Jinja, main.py): 24 links por página
    que sólo dependen del rol y de la pestaña activa → un render por par y el
    mismo string después; un cambio de pestañas del rol lo rearma."""
    from backend.main import app
    nav_html = app.state.templates.env.globals["nav_html"]
    tabs = auth.nav_for("basico")
    a = nav_html(tabs, "yas")
    assert nav_html(tabs, "yas") is a                                # mismo objeto: no se volvió a renderizar
    assert 'aria-current="page" class="tab active" href="/yas">YAS<' in a and a.count('aria-current="page"') == 1
    b = nav_html(tabs, "curves")
    assert b is not a and 'class="tab active" href="/curves">Curvas<' in b and 'class="tab " href="/yas">YAS<' in b
    assert "tab active" not in nav_html(tabs, None) and "tab active" not in nav_html(tabs, "admin")
    assert nav_html([], "yas") == "" and nav_html(None, None) == ""  # sin sesión: barra sin pestañas
    auth.set_role_tabs("basico", ["yas"])
    tabs2 = auth.nav_for("basico")
    c = nav_html(tabs2, "yas")
    assert tabs2 is not tabs and c.count("<a") == 2                  # Inicio (siempre) + YAS
    assert 'class="tab " href="/inicio">Inicio<' in c and 'aria-current="page" class="tab active" href="/yas">YAS<' in c
    # ni desplegables ni botones adentro del nav: links a un click
    su = str(nav_html(auth.nav_for("superuser"), "curves"))
    assert su.count("<a") == len(TODAS) and "<button" not in su and "dd-menu" not in su and "data-dd" not in su


# ── render por HTTP con cada rol ─────────────────────────────────────────────
@pytest.mark.asyncio
async def test_http_superuser_pestanas_en_fila_y_menu_de_usuario(auth_on) -> None:
    async with _client() as ac:
        await _login(ac, SU, SU_CLAVE)
        r = await ac.get("/curves")
        ini = await ac.get("/inicio")
    assert r.status_code == 200 and ini.status_code == 200
    assert _barra(r.text) == TODAS                                  # todas, en fila, en el orden de auth.TABS
    nav = _nav(r.text)
    assert nav.count('aria-current="page"') == 1 and 'aria-current="page" class="tab active" href="/curves">Curvas<' in nav
    assert 'aria-current="page" class="tab active" href="/inicio">Inicio<' in _nav(ini.text)
    assert "<button" not in nav and "nav-group" not in r.text and "nav-menu-" not in r.text
    # las que no entran: «Más», FUERA del nav (que recorta) y oculto hasta que app.js mida
    t = r.text
    assert re.search(r'</nav>\s*(?:<!--.*?-->\s*)*<div class="tab-more" id="nav-more" data-dd hidden>', t, re.S)
    assert 'data-dd-btn id="nav-more-btn" class="tab nav-more-btn"' in t and 'aria-controls="nav-more-menu"' in t
    assert '<div class="dd-menu dd-right" id="nav-more-menu" role="menu" aria-label="Más pestañas"></div>' in t
    assert ">Más<span" in t
    # barra: buscador a la vista, feed, campana (superuser) y UN menú de usuario
    assert 'class="tb-search" onclick="if (window.ckOpen) window.ckOpen()"' in t
    assert 'aria-label="Buscar bono o pantalla (Ctrl+K)"' in t and "Buscar</span>" in t and ">Ctrl K</kbd>" in t
    assert 'id="live-link" class="live-link" href="/salud"' in t and 'id="live-dot"' in t and 'id="live-meta"' in t
    assert 'id="alert-bell"' in t and 'id="alert-bell-badge"' in t
    um = _menu_usuario(t)
    assert f"{SU} · superuser" in um
    assert re.search(r'class="user-av" aria-hidden="true">ST</span><span class="user-name">su_test</span>', t)
    orden = [um.index(x) for x in ('href="/admin"', 'href="/conexion"', 'href="/salud"', 'href="/novedades"',
                                   'data-theme-opt="dark"', 'data-theme-opt="light"', 'data-theme-opt="delta"',
                                   'id="um-rail"', "window.yvShortcuts()", 'href="/logout"')]
    assert orden == sorted(orden)
    for txt in ("Administración", "Conexión al broker", "Salud de la app", "Novedades", ">Oscuro<", ">Claro<", ">Delta<",
                "Panel del dólar", "Atajos de teclado", "Salir"):
        assert txt in um, txt
    # los controles sueltos de antes ya no están en la barra
    barra = t.split("</header>", 1)[0]
    assert "user-chip" not in barra and 'role="tablist"' not in barra and t.count('href="/logout"') == 1
    assert barra.count("rail-toggle") == 1                     # sólo la campana: ningún otro botón suelto
    # los relojes siguen como estaban
    assert 'id="clock-ar"' in t and 'id="clock-ny"' in t and 'class="mkt-clocks"' in t


@pytest.mark.asyncio
async def test_http_premium_y_basico(auth_on) -> None:
    async with _client() as su:
        await _login(su, SU, SU_CLAVE)
        await su.post("/admin/users", data={"username": "pepe", "password": "clave123", "role": "premium", "email": ""})
        await su.post("/admin/users", data={"username": "ana_lopez", "password": "clave123", "role": "basico", "email": ""})
    async with _client() as ac:
        await _login(ac, "pepe", "clave123")
        r = await ac.get("/posiciones")
    assert r.status_code == 200
    b = _barra(r.text)
    assert b == [t["label"] for t in auth.nav_for("premium")] and b[0] == "Inicio"
    assert "Posiciones" in b and "Órdenes" in b and "Alertas" not in b and "Fondos" not in b
    nav = _nav(r.text)
    assert 'href="/alertas"' not in r.text and 'href="/fondos"' not in r.text
    assert 'aria-current="page" class="tab active" href="/posiciones">Posiciones<' in nav
    um = _menu_usuario(r.text)
    assert 'id="alert-bell"' not in r.text and 'href="/admin"' not in um
    assert 'href="/conexion"' in um and 'href="/logout"' in um and "pepe · premium" in um
    assert '>PE</span><span class="user-name">pepe</span>' in r.text

    async with _client() as ac:
        await _login(ac, "ana_lopez", "clave123")
        r = await ac.get("/yas")
        prohibida = await ac.get("/posiciones")
    assert r.status_code == 200 and prohibida.status_code == 403
    b = _barra(r.text)
    assert b == [t["label"] for t in auth.nav_for("basico")]
    assert b[0] == "Inicio" and "YAS" in b and "Curvas" in b
    nav = _nav(r.text)
    # el básico no ve las pestañas que no tiene, ni un link a ellas
    for no in ('href="/posiciones"', 'href="/matriz"', 'href="/ordenes"', 'href="/mercado"', 'href="/futuros"'):
        assert no not in nav, no
    assert 'aria-current="page" class="tab active" href="/yas">YAS<' in nav
    um = _menu_usuario(r.text)
    assert 'href="/admin"' not in um and 'href="/conexion"' in um and "ana_lopez · basico" in um
    assert '>AL</span><span class="user-name">ana_lopez</span>' in r.text      # iniciales de las dos partes del usuario
    # la página de error (403) también lleva la barra del rol, sin romperse
    assert _barra(prohibida.text) == b


@pytest.mark.asyncio
async def test_http_sin_muro_de_login_la_barra_anda() -> None:
    assert settings.auth_enabled is False
    async with _client() as ac:
        r = await ac.get("/inicio")
        y = await ac.get("/yas")
    assert r.status_code == 200 and y.status_code == 200
    assert _barra(r.text) == TODAS
    um = _menu_usuario(r.text)
    for x in ('data-theme-opt="dark"', 'data-theme-opt="light"', 'data-theme-opt="delta"', 'id="um-rail"',
              'href="/salud"', 'href="/novedades"', "window.yvShortcuts()"):
        assert x in um, x
    assert 'class="tb-search"' in r.text and 'id="user-menu-btn"' in r.text
    # el estado del panel del dólar y del tema sigue en Alpine con las claves de siempre
    assert 'x-data="yvRail()" @yv-rail.window="toggleRail()"' in r.text and 'x-data="themeSwitcher()"' in r.text
    assert 'localStorage.getItem("fx_rail") !== "0"' in r.text and 'localStorage.setItem("fx_rail", this.railOpen ? "1" : "0")' in r.text
    assert 'localStorage.setItem("yas_theme", name)' in r.text
    assert """:class="{ 'rail-closed': !railOpen }\"""" in r.text and 'x-show="railOpen"' in r.text
    assert "md-update[fxRailOpen()] from:body" in r.text


@pytest.mark.asyncio
async def test_http_sin_sesion_el_menu_ofrece_lo_que_no_pide_cuenta(auth_on) -> None:
    """Con el muro puesto y sin sesión, una página pública que usa la plantilla
    de la app (un 404 bajo /.well-known/) no tiene `request.state.user`: la
    barra no tiene pestañas y el menú ofrece igual tema, panel del dólar,
    salud, novedades y atajos — sin administración, conexión ni salir."""
    async with _client() as ac:
        r = await ac.get("/.well-known/no-existe", headers={"accept": "text/html"})
    assert r.status_code == 404 and 'id="user-menu-btn"' in r.text
    assert _barra(r.text) == []
    um = _menu_usuario(r.text)
    for x in ('data-theme-opt="dark"', 'data-theme-opt="light"', 'data-theme-opt="delta"', 'id="um-rail"',
              'href="/salud"', 'href="/novedades"', "window.yvShortcuts()"):
        assert x in um, x
    for no in ('href="/admin"', 'href="/conexion"', 'href="/logout"', 'class="dd-h"'):
        assert no not in um, no
    assert '<span class="user-name">Menú</span>' in r.text and 'id="alert-bell"' not in r.text


# ── markup / JS / CSS: lo que no puede volver ────────────────────────────────
def test_pestanas_en_fila_con_mas_y_sin_grupos() -> None:
    assert "{{ nav_html(request.state.nav_tabs, request.state.nav_active) }}" in BASE
    for viejo in ("nav_groups", "nav-group"):
        assert viejo not in BASE and viejo not in JS and viejo not in CSS, viejo
    assert "user-chip" not in BASE and ".user-chip" not in CSS
    # una fila que recorta: lo que no entra lo mide app.js y lo pasa a «Más»
    regla = re.search(r"\n\.tabs \{([^}]*)\}", CSS).group(1)
    assert "flex-wrap: nowrap" in regla and "overflow: hidden" in regla
    assert ".tab.tab-overflow { display: none; }" in CSS and ".tab-more { position: relative;" in CSS
    assert "// ── Pestañas que no entran: pasan al menú «Más»" in JS and "window.yvNavTabs" in JS
    # los atajos g + letra y Ctrl+K leen los links del nav (los ocultos siguen ahí)
    assert """document.querySelector('.topbar nav a[href="' + path + '"]')""" in JS
    assert 'CHORD = { i: "/inicio", m: "/mercado", c: "/curves", y: "/yas"' in JS


def test_estado_del_feed_en_palabras_y_ctrlk_sin_clicks_a_botones_ocultos() -> None:
    i = JS.index("function meta(rtt) {")
    meta = JS[i:JS.index("// Estado real del feed del broker", i)]
    for txt in ("'Feed caído'", "'Precios viejos'", "'Sin conexión'", "'En vivo · '", "'Conectando…'", "'En vivo'", "'Mercado quieto'"):
        assert txt in meta, txt
    assert "t/min" not in meta and "⚠" not in meta                              # ni "5 t/min" ni el glyph: palabras
    assert "liveLink('/conexion'" in meta and "liveLink('/salud'" in meta
    # Ctrl+K: orden de la barra, tema por atributo, panel por evento
    ck = JS[JS.index("Ctrl+K: búsqueda global"):JS.index("Atajos de teclado con leyenda")]
    assert "out.sort(" in ck
    assert 'new CustomEvent("yv-rail")' in ck and ".theme-switch button[title" not in ck and "rail-toggle" not in ck
    # el menú sigue al atributo data-theme (lo cambian Ctrl+K y la sincronización de prefs)
    assert "MutationObserver" in BASE and 'attributeFilter: ["data-theme"]' in BASE


def test_css_de_la_barra() -> None:
    titulo = "Barra superior: pestañas en fila, buscador y menú de usuario (10/12)"
    assert titulo in CSS
    bloque = CSS[CSS.index(titulo):]
    for sel in (".dd-menu {", "[data-dd].open > .dd-menu { display: block; }", ".dd-item.active {", ".tb-search {",
                ".user-btn {", ".dd-menu.dd-right {", '[data-theme="dark"] .dd-menu {'):
        assert sel in bloque, sel
    # celular: buscador en la lupa, targets de 36 px, las pestañas bajan a su renglón con «Más» al lado
    movil = bloque[bloque.index("@media (max-width: 980px)"):]
    assert ".tb-search-txt, .tb-search .tb-kbd { display: none; }" in movil
    assert ".dd-item { min-height: 38px;" in movil and ".nav-more-btn { min-height: 36px; }" in movil
    assert ".tabs { order: 3; flex: 1 1 calc(100% - 76px);" in movil and ".tab-more { order: 4; }" in movil
    # el tema ya no se esconde a ≤ 820 (vive en el menú) y los relojes siguen ocultándose a ≤ 1100
    assert ".theme-switch { display: none; }" not in CSS and ".mkt-clocks { display: none; }" in CSS
    # en el celular el texto del feed sólo se lee si es una alarma
    assert ".live-meta:not(.feed-down-txt) { display: none; }" in CSS


# ── JS real en Node ──────────────────────────────────────────────────────────
@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_barra_en_node() -> None:
    r = subprocess.run([shutil.which("node"), str(ROOT / "tests" / "ui_shell_harness.cjs")],
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert r.returncode in (0, 1), r.stderr
    out = json.loads(r.stdout)
    for caso in ("vivo_y_quieto", "alarmas", "conectando", "recien_abierta", "sin_conexion",      # estado del feed en palabras
                 "click", "teclado", "flechas", "cierra_al_activar", "en_pantalla",               # desplegables
                 "ctrlk_orden",                                                                   # Ctrl+K en el orden de la barra
                 "pestanas",                                                                      # las que no entran → «Más»
                 "reiniciar"):                                                                    # cartel "la app se actualizó"
        assert out[caso]["ok"], (caso, out[caso])
    assert out["ok"]
    v = out["vivo_y_quieto"]
    assert v["antes"]["txt"] == "" and v["quieto"]["txt"] == "Mercado quieto"       # nada inventado antes de la primera seq
    assert re.fullmatch(r"En vivo · \d\d:\d\d", v["vivo"]["txt"]) and v["escrituras_sin_cambio"] == 0
    assert out["alarmas"]["caido"] == {"txt": "Feed caído", "href": "/conexion", "dot": "down", "alarma": True,
                                       "title": "Feed caído — click para reconectar o cambiar de broker"}
    assert out["ctrlk_orden"]["orden"] == ["Inicio", "Mercado", "Curvas", "YAS", "Gráficos", "Tasas", "Suelta"]
    # pestañas en fila: la activa siempre a la vista, el resto que no entra en «Más», en orden
    p = out["pestanas"]
    assert p["activa"]["visibles"] == [0, 1, 2, 3, 8] and p["activa"]["menu"] == ["/p4", "/p5", "/p6", "/p7", "/p9"]
    assert not p["todas"]["mas"] and p["cinco"]["mas"] and p["sinRearmar"]
