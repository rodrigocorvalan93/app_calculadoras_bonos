"""Barra superior (10/12) — A2: navegación por grupos con nombre (Inicio +
Mercado / Análisis / Historia / Cartera / Operar, armados en el server por rol)
y A4: buscador a la vista, estado del feed en palabras y UN menú de usuario
(administración, conexión, salud, novedades, tema, panel del dólar, atajos,
salir). El JS (estado del feed, desplegables, orden de Ctrl+K) corre de verdad
en Node: `tests/ui_shell_harness.cjs`."""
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


def _resumen(grupos) -> list:
    """[(label, [labels de adentro])] — un link suelto lleva lista vacía."""
    return [(g["label"], [t["label"] for t in g.get("tabs", [])]) for g in grupos]


def _nav(html: str) -> str:
    return html.split('<nav class="tabs"', 1)[1].split("</nav>", 1)[0]


def _barra(html: str) -> list:
    """La nav tal como quedó en el HTML: [(label, [items])], en orden."""
    out = []
    patron = (r'<a data-ord="\d+"(?: aria-current="page")? class="tab[^"]*"[^>]*href="[^"]+">([^<]+)</a>'
              r'|<button type="button" data-dd-btn class="tab nav-group-btn[^"]*"[^>]*>([^<]+)<span'
              r'|<a data-ord="\d+"(?: aria-current="page")? class="dd-item[^"]*"[^>]*href="[^"]+">([^<]+)</a>')
    for suelto, grupo, item in re.findall(patron, _nav(html)):
        if suelto:
            out.append((suelto, []))
        elif grupo:
            out.append((grupo, []))
        else:
            out[-1][1].append(item)
    return out


def _menu_usuario(html: str) -> str:
    return html.split('id="user-menu" role="menu"', 1)[1].split("</header>", 1)[0]


# ── A2 · grupos en el server ─────────────────────────────────────────────────
ESPERADO_SU = [
    ("Inicio", []),
    ("Mercado", ["Mercado", "Curvas", "Futuros", "Dólares", "Tasas"]),
    ("Análisis", ["YAS", "Comparador", "Gráficos", "Forwards", "Break-even", "Total Return", "Escenario",
                  "Proyecciones", "Nueva especie"]),
    ("Historia", ["Históricos", "Qué pasó"]),
    ("Cartera", ["Posiciones", "Matriz Tenencias", "Fondos", "CAFCI", "Créditos"]),
    ("Operar", ["Órdenes", "Alertas"]),
]


def test_grupos_del_superuser_segun_el_encargo() -> None:
    g = auth.nav_groups_for("superuser")
    assert _resumen(g) == ESPERADO_SU
    assert [x["kind"] for x in g] == ["link"] + ["group"] * 5
    assert [x["key"] for x in g] == ["home", "mercado", "analisis", "historia", "cartera", "operar"]
    # cada pestaña del rol aparece UNA vez, con su path y su posición en auth.TABS
    planas = [x for x in g if x["kind"] == "link"] + [t for x in g if x["kind"] == "group" for t in x["tabs"]]
    assert sorted(t["key"] for t in planas) == sorted(auth.TAB_KEYS)
    orden = {k: i for i, k in enumerate(auth.TAB_KEYS)}
    paths = {k: p for k, _, p in auth.TABS}
    assert all(t["ord"] == orden[t["key"]] and t["path"] == paths[t["key"]] for t in planas)
    # `tab_keys` = lo que resalta el grupo de la pestaña activa
    assert next(x for x in g if x["key"] == "mercado")["tab_keys"] == {"mercado", "curves", "futuros", "dolares", "tasas"}
    assert g[0]["tab_keys"] == {"home"}


def test_el_mapa_de_grupos_es_coherente_y_no_toca_el_orden_de_tabs() -> None:
    miembros = [t for _, _, ts in auth.NAV_GROUPS for t in ts]
    assert len(miembros) == len(set(miembros))                       # ninguna pestaña en dos grupos
    assert set(miembros) <= set(auth.TAB_KEYS)                       # ni una key que no exista
    assert not set(miembros) & set(auth.NAV_SUELTAS)
    assert auth.TAB_GROUP == {t: g for g, _, ts in auth.NAV_GROUPS for t in ts}
    assert auth.TAB_GROUP["curves"] == "mercado" and auth.TAB_GROUP["quepaso"] == "historia"
    assert [lbl for _, lbl, _ in auth.NAV_GROUPS] == ["Mercado", "Análisis", "Historia", "Cartera", "Operar"]
    # el orden de la lista de pestañas (Ctrl+K, /admin) es el de siempre
    assert list(auth.TAB_KEYS)[:10] == ["home", "mercado", "curves", "yas", "futuros", "dolares",
                                        "historicos", "graficos", "posiciones", "matriz"]
    assert [t["key"] for t in auth.nav_for("superuser")] == list(auth.TAB_KEYS)


def test_basico_y_premium_ven_solo_sus_grupos(auth_on) -> None:
    # básico por default: sin Cartera ni Operar (no tiene ninguna de sus pestañas)
    assert _resumen(auth.nav_groups_for("basico")) == [
        ("Inicio", []),
        ("Mercado", ["Curvas", "Dólares", "Tasas"]),
        ("Análisis", ["YAS", "Comparador", "Gráficos", "Break-even", "Nueva especie"]),
        ("Historia", ["Históricos", "Qué pasó"]),
    ]
    # premium: todo menos lo reservado al superuser → Operar queda con UNA
    # pestaña y se pinta como link directo a Órdenes; Cartera sin Fondos
    prem = _resumen(auth.nav_groups_for("premium"))
    assert prem[:4] == ESPERADO_SU[:4]
    assert prem[4] == ("Cartera", ["Posiciones", "Matriz Tenencias", "CAFCI", "Créditos"])
    assert prem[5] == ("Órdenes", [])
    ordenes = auth.nav_groups_for("premium")[5]
    assert ordenes["kind"] == "link" and ordenes["key"] == "ordenes" and ordenes["path"] == "/ordenes"


def test_una_pestana_es_link_grupo_vacio_no_va_y_se_rearma_al_cambiar_las_pestanas(auth_on) -> None:
    antes = auth.nav_groups_for("basico")
    assert auth.nav_groups_for("basico") is antes                    # cacheado por rol (el middleware lo pide siempre)
    auth.set_role_tabs("basico", ["yas", "curves", "tasas", "ordenes"])
    g = auth.nav_groups_for("basico")
    assert g is not antes                                            # el cambio en /admin invalida solo
    assert _resumen(g) == [("Inicio", []), ("Mercado", ["Curvas", "Tasas"]), ("YAS", []), ("Órdenes", [])]
    assert [x["kind"] for x in g] == ["link", "group", "link", "link"]
    auth.set_role_tabs("basico", [])
    assert _resumen(auth.nav_groups_for("basico")) == [("Inicio", [])]
    # un rol que no existe: sólo Inicio (ALWAYS_TABS), nunca un error
    assert _resumen(auth.nav_groups_for(None)) == [("Inicio", [])]


def test_una_pestana_sin_grupo_cae_en_mas(monkeypatch) -> None:
    def con(grupos) -> list:
        monkeypatch.setattr(auth, "NAV_GROUPS", grupos)
        monkeypatch.setattr(auth, "TAB_GROUP", {t: g for g, _, ts in grupos for t in ts})
        monkeypatch.setattr(auth, "_nav_groups_cache", {})
        return _resumen(auth.nav_groups_for("superuser"))

    def sin(*keys) -> list:
        return [(g, lbl, tuple(t for t in ts if t not in keys)) for g, lbl, ts in ORIG]

    ORIG = list(auth.NAV_GROUPS)
    # dos pestañas que nadie agrupó (p. ej. recién agregadas a TABS): grupo "Más", al final, en el orden de TABS
    r = con(sin("forwards", "tasas"))
    assert r[-1] == ("Más", ["Tasas", "Forwards"]) and r[1] == ("Mercado", ["Mercado", "Curvas", "Futuros", "Dólares"])
    assert "Forwards" not in dict(r)["Análisis"]
    # una sola: link directo, tampoco desaparece
    r = con(sin("creditos"))
    assert r[-1] == ("Créditos", []) and "Créditos" not in dict(r)["Cartera"]
    # con todo agrupado no hay "Más"
    assert con(ORIG) == ESPERADO_SU


def test_la_nav_se_renderiza_una_vez_por_rol_y_pestana_activa(auth_on) -> None:
    """`nav_html(grupos, activa)` (global de Jinja, main.py): ~30 links por
    página que sólo dependen del rol y de la pestaña activa → un render por
    par y el mismo string después; un cambio de pestañas del rol lo rearma."""
    from backend.main import app
    nav_html = app.state.templates.env.globals["nav_html"]
    g = auth.nav_groups_for("basico")
    a = nav_html(g, "yas")
    assert nav_html(g, "yas") is a                                   # mismo objeto: no se volvió a renderizar
    assert 'aria-current="page" class="dd-item active" role="menuitem" href="/yas">YAS<' in a
    b = nav_html(g, "curves")
    assert b is not a and 'href="/curves">Curvas<' in b and 'class="dd-item active" role="menuitem" href="/yas"' not in b
    assert "nav-group active" not in nav_html(g, None) and "nav-group active" not in nav_html(g, "admin")
    assert nav_html([], "yas") == "" and nav_html(None, None) == ""  # sin sesión: barra sin pestañas
    auth.set_role_tabs("basico", ["yas"])
    g2 = auth.nav_groups_for("basico")
    c = nav_html(g2, "yas")
    assert g2 is not g and "nav-menu-" not in c                      # dos links sueltos, ningún desplegable
    assert 'class="tab " href="/inicio">Inicio<' in c and 'aria-current="page" class="tab active" href="/yas">YAS<' in c
    # no depende del usuario: el markup sale sólo de los grupos y la activa
    assert str(nav_html(auth.nav_groups_for("superuser"), "curves")).count('role="menuitem"') == 23


# ── A2 + A4 · render por HTTP con cada rol ───────────────────────────────────
@pytest.mark.asyncio
async def test_http_superuser_grupos_activo_y_menu_de_usuario(auth_on) -> None:
    async with _client() as ac:
        await _login(ac, SU, SU_CLAVE)
        r = await ac.get("/curves")
        ini = await ac.get("/inicio")
    assert r.status_code == 200 and ini.status_code == 200
    assert _barra(r.text) == ESPERADO_SU
    nav = _nav(r.text)
    # el grupo de la pestaña activa queda resaltado y adentro la activa marcada
    assert nav.count('class="nav-group active"') == 1 and nav.count('aria-current="page"') == 1
    activo = nav.split('class="nav-group active"', 1)[1].split('<div class="nav-group', 1)[0]
    assert 'class="tab nav-group-btn active"' in activo and 'aria-controls="nav-menu-mercado"' in activo
    assert "nav-menu-analisis" not in activo and activo.count('role="menuitem"') == 5
    assert 'aria-current="page" class="dd-item active" role="menuitem" href="/curves">Curvas<' in activo
    assert nav.count('class="dd-item active"') == 1 and 'class="tab active"' not in nav
    # en Inicio: el link suelto es el activo y ningún grupo
    nav_i = _nav(ini.text)
    assert 'aria-current="page" class="tab active" href="/inicio">Inicio<' in nav_i
    assert 'nav-group active' not in nav_i and 'dd-item active' not in nav_i
    # desplegables accesibles: botón con aria, menú con rol, un id por grupo
    assert re.findall(r'id="nav-menu-(\w+)" role="menu"', nav) == ["mercado", "analisis", "historia", "cartera", "operar"]
    assert nav.count('aria-haspopup="true" aria-expanded="false"') == 5 and nav.count("data-dd-btn") == 5
    # el viejo "···" ya no está
    assert "nav-more" not in r.text and "tab-more" not in r.text
    # barra: buscador a la vista, feed, campana (superuser) y UN menú de usuario
    t = r.text
    assert 'class="tb-search" onclick="if (window.ckOpen) window.ckOpen()"' in t
    assert "Buscar bono o pantalla</span>" in t and ">Ctrl K</kbd>" in t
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
    assert b[:4] == ESPERADO_SU[:4]
    assert b[4] == ("Cartera", ["Posiciones", "Matriz Tenencias", "CAFCI", "Créditos"]) and b[5] == ("Órdenes", [])
    nav = _nav(r.text)
    assert "nav-menu-operar" not in nav and 'href="/alertas"' not in r.text and 'href="/fondos"' not in r.text
    assert 'class="tab " href="/ordenes">Órdenes<' in nav                      # grupo de una pestaña = link directo
    assert 'aria-current="page" class="dd-item active" role="menuitem" href="/posiciones">Posiciones<' in nav
    um = _menu_usuario(r.text)
    assert 'id="alert-bell"' not in r.text and 'href="/admin"' not in um
    assert 'href="/conexion"' in um and 'href="/logout"' in um and "pepe · premium" in um
    assert '>PE</span><span class="user-name">pepe</span>' in r.text

    async with _client() as ac:
        await _login(ac, "ana_lopez", "clave123")
        r = await ac.get("/yas")
        prohibida = await ac.get("/posiciones")
    assert r.status_code == 200 and prohibida.status_code == 403
    assert _barra(r.text) == [
        ("Inicio", []),
        ("Mercado", ["Curvas", "Dólares", "Tasas"]),
        ("Análisis", ["YAS", "Comparador", "Gráficos", "Break-even", "Nueva especie"]),
        ("Historia", ["Históricos", "Qué pasó"]),
    ]
    nav = _nav(r.text)
    # el básico no ve los grupos de pestañas que no tiene, ni un link a ellas
    for no in ("nav-menu-cartera", "nav-menu-operar", 'href="/posiciones"', 'href="/matriz"', 'href="/ordenes"',
               'href="/mercado"', 'href="/futuros"', ">Cartera<", ">Operar<"):
        assert no not in nav, no
    assert 'class="nav-group active"' in nav and 'aria-current="page" class="dd-item active" role="menuitem" href="/yas">YAS<' in nav
    um = _menu_usuario(r.text)
    assert 'href="/admin"' not in um and 'href="/conexion"' in um and "ana_lopez · basico" in um
    assert '>AL</span><span class="user-name">ana_lopez</span>' in r.text      # iniciales de las dos partes del usuario
    # la página de error (403) también lleva la barra del rol, sin romperse
    assert _barra(prohibida.text)[0] == ("Inicio", []) and "nav-menu-cartera" not in prohibida.text


@pytest.mark.asyncio
async def test_http_sin_muro_de_login_la_barra_anda() -> None:
    assert settings.auth_enabled is False
    async with _client() as ac:
        r = await ac.get("/inicio")
        y = await ac.get("/yas")
    assert r.status_code == 200 and y.status_code == 200
    assert _barra(r.text) == ESPERADO_SU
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
def test_el_mecanismo_viejo_de_los_tres_puntos_se_retiro() -> None:
    for viejo in ("tab-overflow", "nav-more", "tab-menu", "Topbar priority+"):
        assert viejo not in JS, viejo
    for viejo in (".tab-more", ".tab-menu", ".tab.tab-overflow", ".user-chip"):
        assert viejo not in CSS, viejo
    for viejo in ("nav-more", "tab-more", "user-chip"):
        assert viejo not in BASE, viejo
    assert "{{ nav_html(request.state.nav_groups, request.state.nav_active) }}" in BASE
    assert "overflow: hidden" not in re.search(r"\n\.tabs \{([^}]*)\}", CSS).group(1)   # el menú cuelga de la nav
    # los atajos g + letra miran los links del nav (ahora adentro de los desplegables)
    assert """document.querySelector('.topbar nav a[href="' + path + '"]')""" in JS
    assert 'CHORD = { i: "/inicio", m: "/mercado", c: "/curves", y: "/yas"' in JS


def test_estado_del_feed_en_palabras_y_ctrlk_sin_clicks_a_botones_ocultos() -> None:
    i = JS.index("function meta(rtt) {")
    meta = JS[i:JS.index("// Estado real del feed del broker", i)]
    for txt in ("'Feed caído'", "'Precios viejos'", "'Sin conexión'", "'En vivo · '", "'Conectando…'", "'En vivo'", "'Mercado quieto'"):
        assert txt in meta, txt
    assert "t/min" not in meta and "⚠" not in meta                              # ni "5 t/min" ni el glyph: palabras
    assert "liveLink('/conexion'" in meta and "liveLink('/salud'" in meta
    # Ctrl+K: orden de auth.TABS, tema por atributo, panel por evento
    ck = JS[JS.index("Ctrl+K: búsqueda global"):JS.index("Atajos de teclado con leyenda")]
    assert 'getAttribute("data-ord")' in ck and "out.sort(" in ck
    assert 'new CustomEvent("yv-rail")' in ck and ".theme-switch button[title" not in ck and "rail-toggle" not in ck
    # el menú sigue al atributo data-theme (lo cambian Ctrl+K y la sincronización de prefs)
    assert "MutationObserver" in BASE and 'attributeFilter: ["data-theme"]' in BASE


def test_css_de_la_barra() -> None:
    assert "Barra superior: grupos de pestañas, buscador y menú de usuario (10/12)" in CSS
    bloque = CSS[CSS.index("Barra superior: grupos de pestañas, buscador y menú de usuario (10/12)"):]
    for sel in (".dd-menu {", "[data-dd].open > .dd-menu { display: block; }", ".dd-item.active {", ".tb-search {",
                ".user-btn {", ".dd-menu.dd-right {", '[data-theme="dark"] .dd-menu {'):
        assert sel in bloque, sel
    # celular: buscador en la lupa, targets de 36 px, la nav baja a su renglón
    movil = bloque[bloque.index("@media (max-width: 980px)"):]
    assert ".tb-search-txt, .tb-search .tb-kbd { display: none; }" in movil
    assert ".dd-item { min-height: 38px;" in movil and ".nav-group-btn { min-height: 36px; }" in movil
    assert ".tabs { order: 3; flex: 1 0 100%;" in movil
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
                 "ctrlk_orden"):                                                                  # Ctrl+K en el orden de auth.TABS
        assert out[caso]["ok"], (caso, out[caso])
    assert out["ok"]
    v = out["vivo_y_quieto"]
    assert v["antes"]["txt"] == "" and v["quieto"]["txt"] == "Mercado quieto"       # nada inventado antes de la primera seq
    assert re.fullmatch(r"En vivo · \d\d:\d\d", v["vivo"]["txt"]) and v["escrituras_sin_cambio"] == 0
    assert out["alarmas"]["caido"] == {"txt": "Feed caído", "href": "/conexion", "dot": "down", "alarma": True,
                                       "title": "Feed caído — click para reconectar o cambiar de broker"}
    assert out["ctrlk_orden"]["orden"] == ["Inicio", "Mercado", "Curvas", "YAS", "Gráficos", "Tasas", "Suelta"]
