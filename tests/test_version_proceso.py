"""Un proceso = una versión (10/12): `backend/services/version_proceso.py`.

La carpeta del código vive en OneDrive y los archivos cambian DEBAJO de una app
abierta cuando otra PC actualiza. El desk mandó dos capturas de una app con el
Python de una versión y las plantillas / CSS / JS de otra. Acá queda fijado
que un proceso sirve los estáticos y las plantillas con los que arrancó, y que
avisa (Salud + cartel) cuando el código en disco ya no es el suyo."""
from __future__ import annotations

import os
import time
from pathlib import Path

import jinja2
import pytest
from httpx import ASGITransport, AsyncClient

from backend.services import latido, salud, version_proceso as vp

ROOT = Path(__file__).resolve().parents[1]


def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


@pytest.fixture(autouse=True)
def _estado_limpio():
    vp._reset_para_tests()
    yield
    vp._reset_para_tests()


# ── estáticos desde la foto del arranque ─────────────────────────────────────
@pytest.mark.asyncio
async def test_estaticos_se_sirven_de_la_foto_no_del_disco() -> None:
    from backend.main import STATIC_DIR, app
    foto = app.state.estaticos_foto
    assert len(foto) >= 15 and {"js/app.js", "css/style.css", "excel/functions.js"} <= set(foto)
    en_disco = (STATIC_DIR / "js" / "app.js").read_bytes()
    # un archivo que SÓLO está en la foto se sirve (no hay nada en disco con ese nombre)…
    foto["js/zz_solo_en_memoria.js"] = vp.Estatico(b"var x = 1;\n", "text/javascript; charset=utf-8", time.time())
    # …y uno de la foto con otro contenido que el del disco sirve el de la FOTO
    original = foto["js/charts.js"]
    foto["js/charts.js"] = vp.Estatico(b"/* la version con la que arranco */", original.tipo, time.time())
    try:
        async with _client() as ac:
            r = await ac.get("/static/js/app.js?v=1")
            solo = await ac.get("/static/js/zz_solo_en_memoria.js")
            fijo = await ac.get("/static/js/charts.js")
            cond = await ac.get("/static/js/app.js", headers={"if-none-match": r.headers["etag"]})
            otro = await ac.get("/static/js/app.js", headers={"if-none-match": '"otro"'})
            head = await ac.head("/static/css/style.css")
            excel = await ac.get("/static/excel/functions.js")
            falta = await ac.get("/static/js/no-existe.js")
            fuga = await ac.get("/static/../main.py")
            post = await ac.post("/static/js/app.js")
    finally:
        foto.pop("js/zz_solo_en_memoria.js", None)
        foto["js/charts.js"] = original
    assert r.status_code == 200 and r.content == en_disco == foto["js/app.js"].cuerpo
    assert r.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert "javascript" in r.headers["content-type"] and r.headers["etag"] == foto["js/app.js"].etag
    assert r.headers["last-modified"].endswith("GMT")
    assert solo.status_code == 200 and solo.content == b"var x = 1;\n"
    assert fijo.status_code == 200 and fijo.content == b"/* la version con la que arranco */"
    assert cond.status_code == 304 and cond.content == b"" and cond.headers["etag"] == r.headers["etag"]
    assert otro.status_code == 200
    assert head.status_code == 200 and head.content == b"" and int(head.headers["content-length"]) == len(foto["css/style.css"].cuerpo)
    assert excel.status_code == 200 and excel.headers["cache-control"] == "no-cache, must-revalidate"
    assert falta.status_code == 404 and fuga.status_code in (400, 404)
    assert post.status_code in (403, 405)


def test_foto_estaticos_lee_todo_el_arbol(tmp_path: Path) -> None:
    (tmp_path / "js").mkdir()
    (tmp_path / "js" / "a.js").write_text("var a;", encoding="utf-8")
    (tmp_path / "css").mkdir()
    (tmp_path / "css" / "b.css").write_bytes(b"body{}")
    (tmp_path / "icono.png").write_bytes(b"\x89PNG")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "x.pyc").write_bytes(b"0")
    foto = vp.foto_estaticos(tmp_path)
    assert set(foto) == {"js/a.js", "css/b.css", "icono.png"}
    assert foto["js/a.js"].cuerpo == b"var a;" and "charset=utf-8" in foto["js/a.js"].tipo
    assert foto["css/b.css"].tipo.startswith("text/css") and foto["icono.png"].tipo == "image/png"
    # tipos fijos, no los del registro de Windows (un .js como text/plain no se ejecuta con nosniff)
    assert vp._tipo_de("app.js") == "text/javascript; charset=utf-8" and vp._tipo_de("x.CSS") == "text/css; charset=utf-8"
    assert vp._tipo_de("functions.json") == "application/json" and vp._tipo_de("favicon.ico") == "image/vnd.microsoft.icon"
    assert vp._tipo_de("manifest.webmanifest").startswith("application/manifest+json")
    assert vp._tipo_de("raro.zzz") == "application/octet-stream"
    assert foto["js/a.js"].etag.startswith('"') and foto["js/a.js"].etag != foto["css/b.css"].etag
    (tmp_path / "js" / "a.js").write_text("var cambiado;", encoding="utf-8")       # el disco cambia…
    assert foto["js/a.js"].cuerpo == b"var a;"                                      # …la foto no


# ── plantillas fijas ─────────────────────────────────────────────────────────
def test_plantillas_sin_auto_reload_y_todas_compilan() -> None:
    from backend.main import TEMPLATES_DIR, app
    env = app.state.templates.env
    assert vp.congelado() and env.auto_reload is False
    n, errores = vp.precargar_plantillas(env, TEMPLATES_DIR)
    assert errores == [] and n == len(list(TEMPLATES_DIR.rglob("*.html"))) and n > 100
    assert env.cache is None or env.cache.capacity >= n            # entran todas en el cache de Jinja


def test_una_plantilla_precargada_no_se_vuelve_a_leer_del_disco(tmp_path: Path) -> None:
    (tmp_path / "p.html").write_text("version 1", encoding="utf-8")
    (tmp_path / "rota.html").write_text("{% if %}", encoding="utf-8")
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(tmp_path)), auto_reload=False)
    n, errores = vp.precargar_plantillas(env, tmp_path)
    assert n == 1 and len(errores) == 1 and errores[0].startswith("rota.html: ")
    p = tmp_path / "p.html"
    p.write_text("version 2 (la trajo OneDrive)", encoding="utf-8")
    os.utime(p, (time.time() + 60, time.time() + 60))
    assert env.get_template("p.html").render() == "version 1"
    # con auto_reload (desarrollo) sí la relee: es lo que se apagó
    dev = jinja2.Environment(loader=jinja2.FileSystemLoader(str(tmp_path)), auto_reload=True)
    assert dev.get_template("p.html").render().startswith("version 2")


def test_congelado_se_apaga_en_desarrollo(monkeypatch) -> None:
    monkeypatch.delenv("OMS_RELOAD", raising=False)
    monkeypatch.delenv("APP_VERSION_FIJA", raising=False)
    assert vp.congelado()
    monkeypatch.setenv("OMS_RELOAD", "1")
    assert not vp.congelado()
    monkeypatch.delenv("OMS_RELOAD")
    monkeypatch.setenv("APP_VERSION_FIJA", "0")
    assert not vp.congelado()


# ── vigilante del código en disco ────────────────────────────────────────────
def _otra_fecha(p: Path) -> None:
    """Un archivo reescrito con el MISMO tamaño en el mismo instante que la
    foto puede quedar con la misma fecha (en Windows la fecha de un archivo
    tiene la resolución del reloj del sistema, ~15 ms). En la vida real el
    cambio llega minutos después; acá se le corre la fecha."""
    t = time.time() + 5
    os.utime(p, (t, t))


def _arbol(raiz: Path) -> None:
    (raiz / "backend" / "services").mkdir(parents=True)
    (raiz / "backend" / "templates").mkdir()
    (raiz / "backend" / "static" / "js").mkdir(parents=True)
    (raiz / "backend" / "tools").mkdir()
    (raiz / "backend" / "__pycache__").mkdir()
    (raiz / "tests").mkdir()
    (raiz / "especies.py").write_text("BONOS = []\n", encoding="utf-8")
    (raiz / "backend" / "main.py").write_text("x = 1\n", encoding="utf-8")
    (raiz / "backend" / "services" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (raiz / "backend" / "templates" / "base.html").write_text("<nav>v1</nav>", encoding="utf-8")
    (raiz / "backend" / "static" / "js" / "app.js").write_text("var v = 1;", encoding="utf-8")
    (raiz / "backend" / "tools" / "cli.py").write_text("t = 1\n", encoding="utf-8")
    (raiz / "backend" / "__pycache__" / "main.cpython-312.pyc").write_bytes(b"0")
    (raiz / "tests" / "test_x.py").write_text("t = 1\n", encoding="utf-8")
    (raiz / "secrets.txt").write_text("clave", encoding="utf-8")
    (raiz / "bcra_data_backup.json").write_text("{}", encoding="utf-8")


def test_foto_y_comparar_por_contenido_no_por_fecha(tmp_path: Path) -> None:
    _arbol(tmp_path)
    foto = vp.tomar_foto(tmp_path)
    assert set(foto) == {"especies.py", "backend/main.py", "backend/services/a.py", "backend/templates/base.html",
                         "backend/static/js/app.js"}          # ni tests, ni tools, ni pyc, ni secrets, ni datos
    assert vp.comparar(foto, tmp_path) == []
    # OneDrive retoca la fecha sin cambiar el contenido: no es un cambio
    p = tmp_path / "backend" / "main.py"
    os.utime(p, (time.time() + 300, time.time() + 300))
    assert vp.comparar(foto, tmp_path) == []
    # un archivo nuevo (copia en conflicto, temporal) tampoco
    (tmp_path / "backend" / "main-DAM-NB-RC.py").write_text("x = 9\n", encoding="utf-8")
    assert vp.comparar(foto, tmp_path) == []
    # contenido distinto (mismo tamaño) y un archivo que desaparece: sí
    (tmp_path / "backend" / "templates" / "base.html").write_text("<nav>v2</nav>", encoding="utf-8")
    _otra_fecha(tmp_path / "backend" / "templates" / "base.html")
    (tmp_path / "backend" / "services" / "a.py").unlink()
    (tmp_path / "especies.py").write_text("BONOS = [1]  # ficha nueva\n", encoding="utf-8")
    assert sorted(vp.comparar(foto, tmp_path)) == ["backend/services/a.py", "backend/templates/base.html", "especies.py"]


def test_un_archivo_que_no_se_puede_leer_ahora_no_es_un_cambio(tmp_path: Path, monkeypatch) -> None:
    """OneDrive toma un archivo mientras lo sincroniza: con el mismo tamaño y
    sin poder leerlo no hay prueba de que cambió (no se pide reiniciar por eso)."""
    _arbol(tmp_path)
    foto = vp.tomar_foto(tmp_path)
    p = tmp_path / "backend" / "main.py"
    os.utime(p, (time.time() + 300, time.time() + 300))
    monkeypatch.setattr(vp, "_huella", lambda _p: None)
    assert vp.comparar(foto, tmp_path) == []
    # con otro tamaño sí: eso no necesita leerlo
    p.write_text(p.read_text(encoding="utf-8") + "# más\n", encoding="utf-8")
    assert vp.comparar(foto, tmp_path) == ["backend/main.py"]


def test_la_documentacion_no_pide_reinicio(tmp_path: Path) -> None:
    _arbol(tmp_path)
    (tmp_path / "backend" / "README.md").write_text("v1\n", encoding="utf-8")
    foto = vp.tomar_foto(tmp_path)
    assert "backend/README.md" not in foto


def test_salud_lee_la_version_del_complemento_de_lo_que_se_sirve(monkeypatch) -> None:
    """`/salud` compara el complemento de cada Excel con el functions.js que
    ESTE proceso sirve (la foto), no con el que haya ahora en disco."""
    import backend.main  # noqa: F401 — publica la foto
    real = salud._addin_version()
    assert real.startswith("v") and vp.estatico("excel/functions.js") is not None
    falso = vp.Estatico(b'var OMS_BUILD = "v999 de prueba";\n', "application/javascript", 0.0)
    monkeypatch.setattr(vp, "_estaticos", {**vp._estaticos, "excel/functions.js": falso})
    assert salud._addin_version() == "v999"
    monkeypatch.undo()
    assert salud._addin_version() == real


def test_el_aviso_espera_a_que_el_cambio_dure_y_se_retira_si_vuelve(tmp_path: Path, caplog) -> None:
    _arbol(tmp_path)
    foto = vp.tomar_foto(tmp_path)
    reloj = {"t": 1000.0}
    ahora = lambda: reloj["t"]            # noqa: E731
    vp._una_vuelta(foto, tmp_path, ahora)
    assert vp.estado()["cambio"] is False and vp.estado()["n"] == 0
    js = tmp_path / "backend" / "static" / "js" / "app.js"
    js.write_text("var v = 2; // version nueva", encoding="utf-8")
    vp._una_vuelta(foto, tmp_path, ahora)                          # primera vez que se ve: todavía no avisa
    e = vp.estado()
    assert e["cambio"] is False and e["n"] == 1
    reloj["t"] += vp._GRACIA_S + 1
    with caplog.at_level("WARNING", logger="backend.version"):
        vp._una_vuelta(foto, tmp_path, ahora)
    e = vp.estado()
    assert e["cambio"] is True and e["desde"] == reloj["t"] and e["ejemplos"] == ["backend/static/js/app.js"]
    assert any("cerrala y volvé a abrirla" in r.getMessage() for r in caplog.records)
    desde = e["desde"]
    reloj["t"] += 100
    vp._una_vuelta(foto, tmp_path, ahora)                          # sigue cambiado: la hora del aviso no se mueve
    assert vp.estado()["desde"] == desde
    js.write_text("var v = 1;", encoding="utf-8")                  # el disco vuelve a ser el del arranque
    vp._una_vuelta(foto, tmp_path, ahora)
    assert vp.estado()["cambio"] is False and vp.estado()["n"] == 0


def test_el_vigilante_arranca_marca_el_latido_y_para(tmp_path: Path, monkeypatch) -> None:
    _arbol(tmp_path)
    monkeypatch.setattr(vp, "CADA_S", 0.05)
    monkeypatch.setattr(vp, "_GRACIA_S", 0.0)
    assert "version" in latido.TITULOS
    vp.iniciar(tmp_path)
    try:
        fin = time.monotonic() + 5
        while not vp.estado()["activo"] and time.monotonic() < fin:
            time.sleep(0.02)
        assert vp.estado()["activo"] and vp.estado()["arranque"]
        (tmp_path / "backend" / "main.py").write_text("x = 2\n", encoding="utf-8")
        _otra_fecha(tmp_path / "backend" / "main.py")
        while not vp.estado()["cambio"] and time.monotonic() < fin:
            time.sleep(0.02)
        assert vp.estado()["cambio"] and vp.estado()["ejemplos"] == ["backend/main.py"]
        # `tareas()` lee las marcas en el momento (`estado()` se memoiza 1 s: otro test pudo dejarlo sin esta)
        assert any(t.get("nombre") == "version" for t in latido.tareas())
    finally:
        vp.parar()
    assert vp.estado()["activo"] is False


# ── lo que ve el usuario ─────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_health_y_salud_avisan_que_hay_que_reiniciar() -> None:
    async with _client() as ac:
        antes = (await ac.get("/market/health")).json()
    assert "reiniciar" not in antes
    assert salud._version() is None                                # sin vigilante (suite): no hay ítem
    vp._estado.update(activo=True)
    it = salud._version()
    assert it["estado"] == "ok" and "Al día" in it["texto"]
    vp._estado.update(desde=time.time() - 60, archivos=["backend/static/js/app.js", "backend/templates/base.html",
                                                        "backend/main.py", "backend/routes/curves.py"])
    async with _client() as ac:
        h = (await ac.get("/market/health")).json()
        cuerpo = await ac.get("/salud/body")
    assert h["reiniciar"] is True and "asset_v" in h
    it = salud._version()
    assert it["estado"] == "warn" and "cerrá y volvé a abrir la app" in it["texto"]
    assert "4 archivo(s)" in it["detalle"] and "app.js, base.html, main.py y 1 más" in it["detalle"]
    assert cuerpo.status_code == 200 and "Versión de la app" in cuerpo.text and "cerrá y volvé a abrir" in cuerpo.text
    assert "_version" in salud._FUENTES


def test_el_cartel_de_reinicio_esta_en_app_js() -> None:
    js = (ROOT / "backend" / "static" / "js" / "app.js").read_text(encoding="utf-8")
    assert "function checkReinicio(h)" in js and "checkReinicio(h);" in js
    assert "cerrarla y volver a abrirla" in js and "window.location.href = '/salud'" in js
