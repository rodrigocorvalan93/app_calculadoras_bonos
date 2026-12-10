"""Versiones fijas de las dependencias: `backend/constraints.txt`.

04/12: `backend/requirements.txt` tiene casi todo con piso y sin techo, y una
versión nueva de una dependencia INDIRECTA (opentelemetry-api 1.46, que
arrastra FastAPI) rompió toda instalación nueva y el CI. Como los lanzadores
sólo corrían pip cuando cambiaba requirements.txt, cada PC quedaba con
versiones distintas según el día en que había instalado.

Ahora una instalación nueva usa las versiones EXACTAS probadas
(`pip install -r backend/requirements.txt -c backend/constraints.txt`) en los
lanzadores, el deploy y el CI; si pip no puede con ellas (un Python sin
paquete compilado para alguna versión fijada) los lanzadores y el deploy
reintentan SIN el archivo y avisan — la app arranca igual —, y el CI falla.

Acá: (1) el archivo es coherente con requirements.txt (cada requisito, con
sus pisos y techos, queda satisfecho por la versión fijada; sin repetidos;
formato; ASCII), verificado además con `packaging`, la biblioteca que usa pip;
(2) el comparador de versiones y el evaluador de marcadores de la herramienta
(biblioteca estándar sola) coinciden con `packaging`; (3) el cierre: qué entra
y qué no; (4) la herramienta regenera, muestra qué cambió y no reescribe sin
cambios; (5) los lanzadores / deploy / CI usan el archivo, y el bloque REAL de
`correr_app.command` corrido con un pip de mentira reintenta sin constraints.
"""
from __future__ import annotations

import importlib.metadata as md
import io
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from backend.tools import fijar_versiones as fv

ROOT = Path(__file__).resolve().parent.parent
REQ = ROOT / "backend" / "requirements.txt"
CON = ROOT / "backend" / "constraints.txt"
BAT = ROOT / "run_backend (CORRER APP).bat"
CMD = ROOT / "correr_app.command"

LINUX = {"sys_platform": "linux", "platform_system": "Linux", "os_name": "posix", "platform_machine": "x86_64",
         "platform_release": "", "platform_version": "", "python_version": "3.12", "python_full_version": "3.12.3",
         "implementation_name": "cpython", "implementation_version": "3.12.3",
         "platform_python_implementation": "CPython", "extra": ""}
WINDOWS = {**LINUX, "sys_platform": "win32", "platform_system": "Windows", "os_name": "nt", "platform_machine": "AMD64"}


# ── (1) el archivo versionado ────────────────────────────────────────────────
def test_constraints_es_coherente_con_requirements() -> None:
    """Cada requisito de requirements.txt tiene su versión fijada y esa
    versión cumple sus pisos y techos. Si este test falla después de tocar
    requirements.txt: instalar, correr la suite y regenerar con
    `python -m backend.tools.fijar_versiones`."""
    req, con = REQ.read_text(encoding="utf-8"), CON.read_text(encoding="utf-8")
    assert fv.revisar(req, con) == []
    pins, rotos = fv.leer_constraints(con)
    assert rotos == [] and len(pins) >= 40

    # formato: `paquete==versión` (nombre normalizado, versión concreta) + nota opcional
    lineas = [l for l in con.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    for linea in lineas:
        assert re.fullmatch(r"[a-z0-9][a-z0-9-]*==[0-9][A-Za-z0-9.!+]*(\s+#.*)?", linea), linea
    nombres = [l.split("==")[0] for l in lineas]
    assert len(nombres) == len(set(nombres)), "paquetes repetidos"
    assert nombres == sorted(nombres), "el archivo va ordenado por nombre (diffs legibles)"
    assert all("*" not in v for v in pins.values())

    # lo mismo con `packaging` (la biblioteca que usa pip), independiente de la herramienta
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    directos = [Requirement(l.split(" #")[0].strip()) for l in req.splitlines()
                if l.strip() and not l.lstrip().startswith("#")]
    assert len(directos) >= 25
    for r in directos:
        nombre = canonicalize_name(r.name)
        assert nombre in pins, f"{nombre}: en requirements.txt y sin versión fijada"
        assert r.specifier.contains(pins[nombre], prereleases=True), f"{nombre}=={pins[nombre]} no cumple {r.specifier}"
        assert not r.extras                       # un extra arrastra paquetes: tendría que estar en el cierre
    # los de una sola plataforma también están fijados (el entorno de referencia es uno solo)
    assert {"colorama", "tzdata", "uvloop"} <= set(pins)
    # el techo que dejó el incidente del 04/12 sigue valiendo en los DOS archivos
    assert "opentelemetry-api>=1.44,<1.46" in req and fv.cumple(pins["opentelemetry-api"], ">=1.44,<1.46")


def test_los_dos_archivos_los_puede_leer_un_pip_viejo_en_windows() -> None:
    """pip < 24.1 decodifica los archivos de requisitos con el codec de la
    consola (cp1252 en Windows), estricto: un byte sin definir ahí (Á, Í, una
    comilla tipográfica en UTF-8) lo tumba con UnicodeDecodeError. El deploy
    del server no actualiza pip. constraints.txt va en ASCII puro."""
    assert CON.read_bytes().isascii()
    REQ.read_bytes().decode("cp1252")             # no tira


# ── (2) versiones y marcadores: igual que `packaging` ────────────────────────
def test_cumple_coincide_con_packaging() -> None:
    from packaging.specifiers import SpecifierSet

    versiones = ["1.0", "1.0.0", "1.0.post1", "1.0.post2", "1.0rc1", "1.0.dev1", "1.45.2", "1.46", "1.46.0",
                 "1.46.0rc1", "2.9.0.post0", "2026.10.23", "0.0.6", "3!1.0", "1.0+local", "2.0a1", "1.5.1",
                 "1.4.5", "1.4", "0.163.1", "2.5.5", "2.8", "3", "50.0.2"]
    specs = ["", ">=1.44,<1.46", ">=1.0", ">1.0", "<1.0", "<=1.0", "==1.0", "!=1.0", "==1.*", "!=1.*", "~=1.4",
             "~=1.4.5", "<3,>=2.9.0.post0", "==1.0.*", ">=1.0rc1", "<1.46", ">=2", "<2.8,>=2.0.0",
             "==2026.10.23", ">1.0.post1", "<1.0rc2", ">=0.0.2", ">=0.115,<1.0", "<4,>=2", "== 1.0", ">= 1.4 , < 2"]
    for v in versiones:
        for s in specs:
            esperado = SpecifierSet(s).contains(v, prereleases=True)
            assert fv.cumple(v, s) == esperado, (v, s, esperado)
    with pytest.raises(ValueError):
        fv.cumple("no-es-version", ">=1")
    with pytest.raises(ValueError):
        fv.cumple("1.0", "=>1")
    assert fv.norm("Jinja2") == "jinja2" and fv.norm("pydantic_core") == "pydantic-core"
    assert fv.norm("typing.extensions") == fv.norm("Typing_Extensions") == "typing-extensions"


def test_marcadores_coinciden_con_packaging() -> None:
    from packaging.markers import Marker
    from packaging.requirements import Requirement

    marcadores = {
        'sys_platform == "win32"', 'python_version < "3.11"', 'python_version >= "3.14"',
        "python_full_version < '3.11'", 'extra == "standard"', 'os_name == "nt"', 'implementation_name == "cpython"',
        'sys_platform != "win32" and sys_platform != "cygwin" and platform_python_implementation != "PyPy"',
        '(sys_platform == "win32" or sys_platform == "darwin") and python_version >= "3.12"',
        'platform_machine in "x86_64 AMD64"', '"arm" in platform_machine', 'platform_system not in "Windows"',
        'python_version == "3.12"', 'python_version != "3.12"', "extra == 'socks' and python_version >= '3'",
        'sys_platform == "win32" or (os_name == "posix" and platform_machine != "arm64")',
        'python_version < "3.13" or extra == "Full_Stack"', 'python_version ~= "3.12"',
    }
    # ... y todos los que traen los paquetes instalados (los reales del cierre)
    for dist in md.distributions():
        for linea in dist.requires or []:
            try:
                m = Requirement(linea).marker
            except Exception:
                continue
            if m is not None:
                marcadores.add(str(m))
    assert len(marcadores) > 20
    entornos = [fv.entorno_actual(), LINUX, WINDOWS, *fv.entornos_destino(LINUX)]
    comparados = 0
    for texto in sorted(marcadores):
        extras = {""} | {fv.norm(e) for e in re.findall(r"""extra\s*==\s*["']([^"']+)["']""", texto)}
        for entorno in entornos:
            for extra in extras:
                e = {**entorno, "extra": extra}
                try:
                    esperado = Marker(texto).evaluate(e)
                except Exception:                 # packaging no lo pudo evaluar en ese entorno
                    continue
                assert fv.marcador_vale(texto, e) == esperado, (texto, e)
                comparados += 1
    assert comparados > 200
    # vacío = siempre; lo que no se entiende = True (ante la duda, la dependencia entra al cierre)
    assert fv.marcador_vale("", LINUX) and fv.marcador_vale("variable_inventada == 'x'", LINUX)
    assert fv.marcador_vale("sys_platform ==", LINUX) and fv.marcador_vale("(sys_platform == 'linux'", LINUX)


def test_parsear_requisito() -> None:
    r = fv.parsear_requisito('uvloop>=0.15.1; sys_platform != "win32" and sys_platform != "cygwin"   # nota')
    assert (r.nombre, r.spec, r.extras) == ("uvloop", ">=0.15.1", ())
    assert r.marcador == 'sys_platform != "win32" and sys_platform != "cygwin"'
    r = fv.parsear_requisito("Uvicorn[Standard, http2] >= 0.30 , < 1.0")
    assert (r.nombre, r.spec, r.extras) == ("uvicorn", ">=0.30,<1.0", ("http2", "standard"))
    assert fv.parsear_requisito("six (>=1.5)").spec == ">=1.5"          # metadata vieja
    assert fv.parsear_requisito("pydantic_core==2.50.4").nombre == "pydantic-core"
    assert fv.parsear_requisito("certifi").spec == ""
    for no in ("", "   ", "# comentario", "-r otro.txt", "--only-binary=:all:", "paquete @ https://x/y.whl"):
        assert fv.parsear_requisito(no) is None, no
    reqs = fv.leer_requirements(REQ.read_text(encoding="utf-8"))
    assert {"fastapi", "opentelemetry-api", "colorama", "uvloop", "pytest"} <= {r.nombre for r in reqs}
    assert next(r for r in reqs if r.nombre == "opentelemetry-api").spec == ">=1.44,<1.46"


# ── (3) el cierre: qué se fija y qué no ──────────────────────────────────────
REQS_DEMO = 'app-web>=1.0,<2.0\ncolorines>=0.4; sys_platform == "win32"\n'
INST_DEMO = {
    "app-web": ("1.2", ["nucleo>=2,<3", "colorines>=0.4; sys_platform == 'win32'", "rapido; sys_platform != 'win32'",
                        "extra-solo>=1; extra == 'full'", "viejo>=1; python_version < '3.11'"]),
    "nucleo": ("2.5", ["Tipos_Ext (>=4)", "zona; sys_platform == 'win32'"]),
    "tipos-ext": ("4.1", []),
    "rapido": ("0.9", ["tipos-ext"]),
    "suelto": ("9.9", ["tipos-ext"]),             # instalado, pero requirements.txt no lo arrastra
    "pip": ("26.0", []),
}


def test_cierre_fija_lo_que_arrastra_requirements_y_nada_mas() -> None:
    directos = fv.leer_requirements(REQS_DEMO)
    res = fv.resolver(directos, INST_DEMO, previos={}, actual=LINUX)
    assert res.problemas == []
    assert res.fijados == {"app-web": "1.2", "nucleo": "2.5", "tipos-ext": "4.1", "rapido": "0.9"}
    assert res.sobrantes == ["suelto"]                                  # ni pip ni lo que nadie pide
    assert "extra-solo" not in res.nodos and "viejo" not in res.nodos   # extra no pedido · Python que no se usa
    # de otra plataforma: sin versión conocida quedan sin fijar (y se avisa); con una anterior se conservan
    assert res.sin_fijar == ["colorines", "zona"] and res.ajenos == {}
    assert res.nodos["colorines"].plataformas == {"win32"} and res.nodos["rapido"].plataformas == {"darwin", "linux"}
    assert res.nodos["app-web"].directo and res.nodos["nucleo"].padres == {"app-web"}
    assert res.nodos["tipos-ext"].padres == {"nucleo", "rapido"}
    res = fv.resolver(directos, INST_DEMO, previos={"colorines": "0.4.6", "zona": "2026.6", "muerto": "1"}, actual=LINUX)
    assert res.ajenos == {"colorines": "0.4.6", "zona": "2026.6"} and res.sin_fijar == [] and "muerto" not in res.pins
    texto = fv.armar_texto(res, "CPython 3.12.3 en linux")
    assert texto.isascii() and "\r" not in texto and texto.endswith("\n")
    assert fv.revisar(REQS_DEMO, texto) == []
    cuerpo = [l for l in texto.splitlines() if not l.startswith("#")]
    assert cuerpo[0] == "app-web==1.2"                                  # directo: sin nota
    assert "colorines==0.4.6                # solo win32" in cuerpo      # directo y de una plataforma
    assert "nucleo==2.5                     # <- app-web" in cuerpo
    assert "rapido==0.9                     # solo darwin / linux ; <- app-web" in cuerpo
    assert "zona==2026.6                    # solo win32 ; <- nucleo" in cuerpo
    assert fv.leer_constraints(texto)[0] == res.pins

    # el mismo cierre visto desde Windows: lo de Windows está instalado, lo otro se conserva
    inst_win = {k: v for k, v in INST_DEMO.items() if k != "rapido"}
    inst_win.update({"colorines": ("0.4.6", []), "zona": ("2026.6", [])})
    res_win = fv.resolver(directos, inst_win, previos=res.pins, actual=WINDOWS)
    assert res_win.problemas == [] and res_win.pins == res.pins and res_win.ajenos == {"rapido": "0.9"}
    assert fv.diferencias(res.pins, res_win.pins) == []                 # mismas versiones: el archivo no se reescribe

    # un extra pedido sí arrastra lo suyo
    res = fv.resolver(fv.leer_requirements("app-web[full]>=1.0\n"), {**INST_DEMO, "extra-solo": ("1.3", [])}, {}, actual=LINUX)
    assert res.fijados["extra-solo"] == "1.3" and res.problemas == []


def test_un_entorno_que_no_cumple_no_sirve_de_referencia() -> None:
    def problemas(reqs: str, inst: dict, previos: dict | None = None, manuales: dict | None = None) -> list:
        return fv.resolver(fv.leer_requirements(reqs), inst, previos or {}, manuales, actual=LINUX).problemas

    # el entorno tiene una versión por encima del techo de requirements.txt (el caso del 04/12)
    assert problemas("app-web>=1.0,<1.2\n", INST_DEMO) == ["app-web==1.2 no cumple '>=1.0,<1.2' que pide requirements.txt"]
    # una indirecta que no cumple lo que pide quien la arrastra
    roto = {**INST_DEMO, "nucleo": ("3.1", [])}
    assert problemas(REQS_DEMO, roto) == ["nucleo==3.1 no cumple '>=2,<3' que pide app-web"]
    # un requisito de ESTA plataforma que no está instalado
    assert problemas(REQS_DEMO + "falta>=1\n", INST_DEMO) == ["falta: lo pide requirements.txt y no esta instalado en este entorno"]
    assert problemas("app-web[full]\n", INST_DEMO) == ["extra-solo: lo pide app-web y no esta instalado en este entorno"]
    # la versión conservada de un paquete de otra plataforma también tiene que cumplir
    assert problemas(REQS_DEMO, INST_DEMO, {"colorines": "0.3"}) == [
        "colorines==0.3 no cumple '>=0.4' que pide app-web", "colorines==0.3 no cumple '>=0.4' que pide requirements.txt"]
    # --fijar sólo sirve para lo que no está instalado acá y está en el cierre
    assert problemas(REQS_DEMO, INST_DEMO, manuales={"Nucleo": "2.9"})[0].startswith("--fijar nucleo==2.9: en este entorno esta instalado 2.5")
    assert problemas(REQS_DEMO, INST_DEMO, manuales={"cualquiera": "1"}) == ["--fijar cualquiera: no esta en el cierre de requirements.txt"]
    # lo que hace falta sólo donde está su padre: la dependencia de un paquete de Windows
    # instalado acá por otro motivo no es "faltante" en Linux
    inst = {**INST_DEMO, "colorines": ("0.4.6", ["consola-win>=1"])}
    res = fv.resolver(fv.leer_requirements(REQS_DEMO), inst, {}, actual=LINUX)
    assert res.problemas == [] and res.nodos["consola-win"].plataformas == {"win32"} and "consola-win" in res.sin_fijar


def test_revisar_detecta_un_archivo_incoherente() -> None:
    bueno = "app-web==1.2\ncolorines==0.4.6   # solo win32\n"
    assert fv.revisar(REQS_DEMO, bueno) == []
    casos = {
        "app-web==1.2\n": "colorines: esta en requirements.txt y no tiene version fijada",
        "app-web==2.0\ncolorines==0.4.6\n": "app-web==2.0 no cumple '>=1.0,<2.0' de requirements.txt",
        bueno + "app-web==1.3\n": "linea 3: app-web esta repetido",
        bueno + "Otro_Paquete==1.0\n": "no es 'paquete==version'",
        bueno + "otro>=1.0\n": "no es 'paquete==version'",
        bueno + "otro==1.*\n": "no es 'paquete==version'",
        bueno + "# versión\n": "no ASCII",
        bueno.replace("\n", "\r\n"): "CRLF",
    }
    for texto, esperado in casos.items():
        problemas = fv.revisar(REQS_DEMO, texto)
        assert problemas and any(esperado in p for p in problemas), (texto, problemas)


# ── (4) la herramienta: regenera, muestra qué cambió, no reescribe sin cambios ─
def test_main_regenera_muestra_y_no_reescribe_sin_cambios(tmp_path: Path, capsys) -> None:
    req, con = tmp_path / "requirements.txt", tmp_path / "constraints.txt"
    req.write_text(REQS_DEMO, encoding="utf-8")
    base = ["--requirements", str(req), "--constraints", str(con)]

    def correr(*extra: str, inst: dict = INST_DEMO) -> tuple[int, str]:
        rc = fv.main([*base, *extra], instalados=inst, actual=LINUX)
        return rc, capsys.readouterr().out

    # --check sin archivo, --comparar sin archivo: nada se escribe
    assert correr("--check")[0] == 1
    rc, out = correr("--comparar")
    assert rc == 0 and not con.exists() and "no se escribió nada" in out
    assert "colorines (sólo win32; lo pide requirements.txt, app-web)" in out and "--fijar colorines==<versión>" in out

    # primera vez, con las versiones de lo que es de otra plataforma
    rc, out = correr("--fijar", "colorines==0.4.6", "--fijar", "zona==2026.6")
    assert rc == 0 and "actualizado" in out and "no se fijan): suelto" in out
    primero = con.read_bytes()
    assert primero.isascii() and b"\r" not in primero
    assert b"# Entorno de referencia: CPython 3.12.3 en linux\n" in primero
    assert fv.leer_constraints(primero.decode())[0] == {"app-web": "1.2", "colorines": "0.4.6", "nucleo": "2.5",
                                                        "rapido": "0.9", "tipos-ext": "4.1", "zona": "2026.6"}
    assert correr("--check") == (0, f"[versiones] {con.name} es coherente con requirements.txt (6 paquetes fijados)\n")
    assert not list(tmp_path.glob("*.tmp"))

    # sin cambios: no se reescribe (los lanzadores reinstalan cuando el archivo cambia)
    sello = con.stat().st_mtime_ns
    rc, out = correr()
    assert rc == 0 and "sin diferencias" in out and con.stat().st_mtime_ns == sello and con.read_bytes() == primero

    # sube una indirecta, aparece una nueva y otra deja de hacer falta: --comparar lo muestra y no toca
    nuevo = {**INST_DEMO, "nucleo": ("2.6", ["tipos-ext>=4", "nueva>=1"]), "nueva": ("1.0", []),
             "tipos-ext": ("4.0", [])}
    rc, out = correr("--comparar", inst=nuevo)
    assert rc == 0 and con.read_bytes() == primero and "4 diferencia(s)" in out
    assert re.search(r"~ nucleo\s+2\.5 -> 2\.6\s+\(sube\)", out) and re.search(r"~ tipos-ext\s+4\.1 -> 4\.0\s+\(baja\)", out)
    assert re.search(r"\+ nueva\s+1\.0\s+\(nuevo\)", out) and re.search(r"- zona\s+2026\.6\s+\(sale", out)
    rc, out = correr(inst=nuevo)
    assert rc == 0 and "actualizado" in out
    pins = fv.leer_constraints(con.read_text())[0]
    assert pins["nucleo"] == "2.6" and pins["nueva"] == "1.0" and "zona" not in pins
    assert pins["colorines"] == "0.4.6"           # la de otra plataforma se conserva sin --fijar

    # un entorno que no cumple requirements.txt no pisa el archivo
    antes = con.read_bytes()
    rc, out = correr(inst={**nuevo, "app-web": ("2.1", [])})
    assert rc == 1 and "NO sirve de referencia" in out and "app-web==2.1 no cumple" in out and con.read_bytes() == antes
    rc, out = correr("--fijar", "colorines")
    assert rc == 1 and "se espera paquete==version" in out and con.read_bytes() == antes

    # --check sobre un archivo que quedó incoherente (alguien subió un piso en requirements.txt)
    req.write_text(REQS_DEMO.replace("app-web>=1.0", "app-web>=1.5"), encoding="utf-8")
    rc, out = correr("--check")
    assert rc == 1 and "app-web==1.2 no cumple '>=1.5,<2.0'" in out and "fijar_versiones" in out


def test_la_herramienta_corre_como_modulo_sobre_el_entorno_real(monkeypatch) -> None:
    """`python -m backend.tools.fijar_versiones --check` (sólo los archivos) y
    `--comparar` (este entorno contra el archivo; nunca escribe). En el CI, que
    instala con el archivo, no hay diferencias; en una PC con otras versiones
    las lista. En los dos casos sale bien y deja el archivo como estaba."""
    antes = CON.read_bytes()
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    r = subprocess.run([sys.executable, "-m", "backend.tools.fijar_versiones", "--check"], cwd=ROOT, env=env,
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert r.returncode == 0 and "es coherente con requirements.txt" in r.stdout, r.stdout + r.stderr
    r = subprocess.run([sys.executable, "-m", "backend.tools.fijar_versiones", "--comparar"], cwd=ROOT, env=env,
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert "Traceback" not in r.stderr, r.stderr
    assert "[versiones] entorno:" in r.stdout and CON.read_bytes() == antes
    # una salida que no puede con un carácter (la tubería cp1252 del runner de Windows) no lo tumba
    salida = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdout", salida)
    fv._p("sólo acá")
    fv._p("antes → después")                       # la flecha no existe en cp1252
    salida.flush()
    assert salida.buffer.getvalue().decode("cp1252").split() == ["sólo", "acá", "antes", "?", "despu?s"]


# ── (5) lanzadores, deploy y CI ──────────────────────────────────────────────
def test_el_bat_instala_las_versiones_fijas_y_reintenta_sin_ellas() -> None:
    bat = BAT.read_text(encoding="utf-8")
    assert bat.isascii()
    fijas = '"%PY%" -m pip install -r "backend\\requirements.txt" -c "backend\\constraints.txt" --only-binary=:all:'
    libre = '"%PY%" -m pip install -r "backend\\requirements.txt" --only-binary=:all:'
    i_dep = bat.index("REM --- 3) dependencias")
    i_fijas, i_libre = bat.index(fijas), bat.index(libre)
    assert i_dep < i_fijas < i_libre and bat.count(fijas) == 1 and bat.count(libre) == 1
    # reinstala si cambió CUALQUIERA de los dos archivos
    cabeza = bat[i_dep:i_fijas]
    for archivo in ("requirements", "constraints"):
        cmp_ = f'fc /b "backend\\{archivo}.txt" "%VENVDIR%\\{archivo}.instalado" >nul 2>&1\nif errorlevel 1 set "REINSTALAR=1"\n'
        assert cmp_ in cabeza, archivo
    assert cabeza.index('set "REINSTALAR="') < cabeza.index("fc /b") < cabeza.index("if defined REINSTALAR (")
    # el reintento: sólo si falló el intento con versiones fijas, avisa, y su pip es lo ÚLTIMO
    # del bloque (el `if errorlevel 1` de abajo mira ESE resultado: el error de siempre)
    reintento = bat[i_fijas + len(fijas):i_libre]
    assert reintento.lstrip("\n").startswith("  if errorlevel 1 (\n")
    assert "[AVISO]" in reintento and "SIN versiones fijas" in reintento and "arranca igual" in reintento
    assert "exit /b" not in reintento and "pause" not in reintento       # nunca corta el arranque
    assert 'echo sin versiones fijas> "%VENVDIR%\\versiones.sin_fijar"' in reintento
    despues = bat[i_libre + len(libre):].split("\n")
    assert despues[1].strip() == ")" and despues[2].strip() == "if errorlevel 1 ("
    assert "[ERROR] La instalacion de dependencias fallo" in despues[5]
    # las marcas: se copian las dos al terminar bien; la de "sin fijar" se borra antes de instalar
    resto = bat[i_libre:]
    assert resto.index('copy /y "backend\\requirements.txt" "%VENVDIR%\\requirements.instalado" >nul') \
        < resto.index('copy /y "backend\\constraints.txt" "%VENVDIR%\\constraints.instalado" >nul') \
        < resto.index("-m uvicorn backend.main:app")
    assert bat.index('del "%VENVDIR%\\versiones.sin_fijar" >nul 2>&1') < i_fijas
    aviso = 'if exist "%VENVDIR%\\versiones.sin_fijar" echo   [AVISO] : dependencias SIN versiones fijas'
    assert bat.index("echo   Python  :") < bat.index(aviso) < bat.index("-m uvicorn backend.main:app")
    # ningún otro .bat de la raíz instala dependencias (si alguno lo hace, tiene que usar el archivo)
    for otro in ROOT.glob("*.bat"):
        if otro != BAT:
            assert "pip install" not in otro.read_text(encoding="utf-8", errors="replace"), otro.name


def _bloque_dependencias_del_command() -> str:
    cmd = CMD.read_text(encoding="utf-8")
    ini = cmd.index("# --- 3) dependencias")
    return cmd[ini:cmd.index('echo "====', ini)]


def test_el_command_instala_las_versiones_fijas_y_reintenta_sin_ellas() -> None:
    cmd = CMD.read_text(encoding="utf-8")
    assert cmd.startswith("#!/bin/zsh") and "\r" not in cmd
    bloque = _bloque_dependencias_del_command()
    fijas = '"$PY" -m pip install -r backend/requirements.txt -c backend/constraints.txt --only-binary=:all:'
    libre = '"$PY" -m pip install -r backend/requirements.txt || {'
    assert bloque.count(fijas) == 1 and bloque.count(libre) == 1 and bloque.index(fijas) < bloque.index(libre)
    assert '! cmp -s backend/requirements.txt "$VENVDIR/requirements.instalado"' in bloque
    assert '! cmp -s backend/constraints.txt "$VENVDIR/constraints.instalado"' in bloque
    assert 'cp backend/constraints.txt "$VENVDIR/constraints.instalado"' in bloque
    assert "[AVISO]" in bloque[bloque.index(fijas):bloque.index(libre)]
    aviso = 'if [ -f "$VENVDIR/versiones.sin_fijar" ]; then'
    assert cmd.index('echo "  Python  :') < cmd.index(aviso) < cmd.index("exec ")


@pytest.mark.skipif(sys.platform == "win32", reason="el .command es de macOS: se corre con zsh / bash / sh")
def test_el_bloque_real_del_command_con_un_pip_de_mentira(tmp_path: Path) -> None:
    """Se extrae el bloque de dependencias TAL CUAL está en correr_app.command
    y se corre con un `python` de mentira que anota cada llamada y falla
    cuando se le pide: (a) todo bien → una instalación, con `-c`; (b) pip no
    puede con las versiones fijas → reintenta SIN `-c`, avisa, sigue (exit 0)
    y deja la marca `versiones.sin_fijar`; (c) tampoco puede sin ellas → corta
    con error y no deja marcas de "instalado"; (d) nada cambió → no llama a
    pip; (e) cambió constraints.txt → reinstala."""
    shell = shutil.which("zsh") or shutil.which("bash") or shutil.which("sh")
    if not shell or not shutil.which("cmp"):
        pytest.skip("sin shell POSIX / cmp")
    raiz, venv, registro = tmp_path / "repo", tmp_path / "venv", tmp_path / "llamadas.log"
    (raiz / "backend").mkdir(parents=True)
    (venv / "bin").mkdir(parents=True)
    (raiz / "backend" / "requirements.txt").write_text("fastapi>=0.115\n", encoding="utf-8")
    (raiz / "backend" / "constraints.txt").write_text("fastapi==0.163.1\n", encoding="utf-8")
    falso = venv / "bin" / "python"
    falso.write_text('#!/bin/sh\necho "$*" >> "$REGISTRO"\ncase " $* " in\n'
                     '  *" --upgrade pip "*) exit 0 ;;\n'
                     '  *" -c "*) [ -n "$FALLAN_FIJAS" ] && exit 1 ; exit 0 ;;\n'
                     '  *) [ -n "$FALLA_TODO" ] && exit 1 ; exit 0 ;;\nesac\n', encoding="utf-8", newline="\n")
    falso.chmod(0o755)
    guion = tmp_path / "bloque.sh"
    guion.write_text(f'PY="{falso}"\nVENVDIR="{venv}"\n{_bloque_dependencias_del_command()}\necho "SIGUE EL ARRANQUE"\n',
                     encoding="utf-8", newline="\n")
    con_c = "-m pip install -r backend/requirements.txt -c backend/constraints.txt --only-binary=:all:"
    sin_c = "-m pip install -r backend/requirements.txt"

    def correr(**falla: str) -> tuple[int, str, list]:
        registro.write_text("", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("FALLAN_FIJAS", "FALLA_TODO")}
        # sesión nueva = sin terminal: el `read -k` de zsh (la "tecla para cerrar") no espera a nadie
        r = subprocess.run([shell, str(guion)], cwd=raiz, env={**env, "REGISTRO": str(registro), **falla},
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
                           start_new_session=True)
        return r.returncode, r.stdout + r.stderr, registro.read_text(encoding="utf-8").splitlines()

    def marcas() -> set:
        return {p.name for p in venv.iterdir() if p.is_file()}

    # (b) pip no puede con las versiones fijas: reintenta sin ellas, avisa y el arranque sigue
    rc, out, llamadas = correr(FALLAN_FIJAS="1")
    assert rc == 0 and "SIGUE EL ARRANQUE" in out, out
    assert llamadas == ["-m pip install --upgrade pip", con_c, sin_c]
    assert "[AVISO] pip no pudo instalar las versiones fijas" in out and "la app arranca igual" in out
    assert marcas() == {"requirements.instalado", "constraints.instalado", "versiones.sin_fijar"}
    # (d) nada cambió: ni una llamada a pip (no se reintenta en cada arranque)
    rc, out, llamadas = correr(FALLAN_FIJAS="1")
    assert rc == 0 and llamadas == [] and "SIGUE EL ARRANQUE" in out
    # (e) cambió constraints.txt (versiones nuevas) → reinstala; ahora pip puede: se va la marca
    (raiz / "backend" / "constraints.txt").write_text("fastapi==0.166.0\n", encoding="utf-8")
    rc, out, llamadas = correr()
    assert rc == 0 and llamadas == ["-m pip install --upgrade pip", con_c] and "[AVISO]" not in out
    assert marcas() == {"requirements.instalado", "constraints.instalado"}
    assert (venv / "constraints.instalado").read_text(encoding="utf-8") == "fastapi==0.166.0\n"
    # ... y si cambia requirements.txt, también
    (raiz / "backend" / "requirements.txt").write_text("fastapi>=0.116\n", encoding="utf-8")
    assert correr()[2] == ["-m pip install --upgrade pip", con_c]
    assert correr()[2] == []
    # (c) no se puede instalar de ninguna forma: corta con error y no marca nada como instalado
    (raiz / "backend" / "requirements.txt").write_text("fastapi>=0.117\n", encoding="utf-8")
    rc, out, llamadas = correr(FALLAN_FIJAS="1", FALLA_TODO="1")
    assert rc == 1 and "SIGUE EL ARRANQUE" not in out and "[ERROR] La instalacion de dependencias fallo" in out
    assert llamadas == ["-m pip install --upgrade pip", con_c, sin_c]
    assert (venv / "requirements.instalado").read_text(encoding="utf-8") == "fastapi>=0.116\n"   # la de antes
    assert "versiones.sin_fijar" not in marcas()
    assert correr()[2] == ["-m pip install --upgrade pip", con_c]        # el próximo arranque lo vuelve a intentar


def test_deploy_y_ci_usan_las_versiones_fijas() -> None:
    ps1 = (ROOT / "deploy" / "deploy.ps1").read_text(encoding="utf-8")
    fijas = "& $py -m pip install -q -r backend\\requirements.txt -c backend\\constraints.txt\n"
    libre = '& $py -m pip install -q -r backend\\requirements.txt; Check-Exit "pip install"\n'
    assert ps1.count(fijas) == 1 and ps1.count(libre) == 1
    entre = ps1[ps1.index(fijas) + len(fijas):ps1.index(libre)]
    assert entre.startswith("if ($LASTEXITCODE -ne 0) {\n") and "Write-Warning" in entre and "SIN versiones fijas" in entre
    assert "throw" not in entre and "exit" not in entre.replace("(exit $LASTEXITCODE)", "")   # el deploy sigue
    assert ps1.index(libre) < ps1.index("nssm restart")
    nuevas = ps1[ps1.index("# Versiones fijas"):ps1.index("& $py -m backend.tools.https_local")]
    assert nuevas.isascii()                       # PowerShell 5.1 lee el .ps1 sin BOM como ANSI

    yml = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    fijas = "run: python -m pip install -r backend/requirements.txt -c backend/constraints.txt\n"
    libre = "run: python -m pip install -r backend/requirements.txt\n"
    assert yml.count(fijas) == 1 and yml.count(libre) == 1
    # en el CI no hay reintento: si pip no puede con las versiones fijas, el job falla
    paso = yml[yml.rindex("- name:", 0, yml.index(fijas)):yml.index(fijas) + len(fijas)]
    assert "||" not in paso and "continue-on-error" not in paso
    assert "if: github.event.inputs.versiones != 'ultimas'" in paso
    # "lo último" sólo a mano (workflow_dispatch → versiones: ultimas), sin corridas automáticas nuevas
    paso = yml[yml.rindex("- name:", 0, yml.index(libre)):yml.index(libre) + len(libre)]
    assert "if: github.event.inputs.versiones == 'ultimas'" in paso
    disparos = yml[yml.index("\non:"):yml.index("\njobs:")]
    assert "default: fijas" in disparos and "- ultimas" in disparos and "schedule" not in yml
    assert re.findall(r"^  (\w+):", disparos, flags=re.M) == ["push", "pull_request", "workflow_dispatch"]
    assert re.findall(r"^  ([\w-]+):\s*$", yml[yml.index("\njobs:"):], flags=re.M) == ["pytest"]   # ni un job nuevo
    # el cache de pip del runner también depende del archivo de versiones
    assert "cache-dependency-path: |\n            backend/requirements.txt\n            backend/constraints.txt\n" in yml
