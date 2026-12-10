"""Versiones fijas de las dependencias: `backend/constraints.txt`.

`backend/requirements.txt` dice QUÉ necesita la app, con pisos y algún techo.
Casi nada tiene techo, así que una instalación nueva toma "lo último de hoy":
el 04/12 una versión nueva de una dependencia INDIRECTA (opentelemetry-api
1.46, que arrastra FastAPI) rompió toda instalación nueva y el CI, y cada PC
quedaba con versiones distintas según el día en que había instalado.

`backend/constraints.txt` dice con qué versiones EXACTAS se probó: una línea
`paquete==versión` por cada paquete del CIERRE de dependencias (los de
requirements.txt y todo lo que ellos arrastran). Es un archivo de
*constraints* de pip, no otro requirements: no instala nada por sí solo, sólo
fija la versión de lo que requirements.txt pide (directa o indirectamente).
Por eso puede listar paquetes de una sola plataforma (uvloop no existe en
Windows; colorama y tzdata sólo hacen falta ahí) sin molestar en las otras.

    pip install -r backend/requirements.txt -c backend/constraints.txt

Lo usan los lanzadores (`run_backend (CORRER APP).bat`, `correr_app.command`),
`deploy/deploy.ps1` y el CI. Los lanzadores y el deploy, si pip no puede con
las versiones fijas (un Python sin paquete compilado para alguna), reintentan
SIN el archivo y avisan: la app arranca igual. El CI falla fuerte.

Esta herramienta regenera el archivo desde el entorno en el que corre (uno
que pasa la suite) y muestra qué cambió. Biblioteca estándar sola.

    python -m backend.tools.fijar_versiones              # regenera y muestra qué cambió
    python -m backend.tools.fijar_versiones --comparar   # sólo muestra; no escribe
    python -m backend.tools.fijar_versiones --check      # coherencia del archivo con requirements.txt
    python -m backend.tools.fijar_versiones --fijar tzdata==2026.6   # paquete de otra plataforma

Subir versiones a propósito: en un entorno limpio `pip install --upgrade -r
backend/requirements.txt` (sin `-c`), correr la suite, y recién ahí esta
herramienta. Qué entra al archivo:

  * sólo el cierre de requirements.txt (se camina `Requires-Dist` de cada
    paquete instalado); lo demás que tenga el entorno (pip, herramientas
    sueltas del que desarrolla) NO se fija y se informa;
  * una dependencia cuenta si su marcador vale en ALGUNA plataforma donde
    corre la app (Windows / macOS / Linux, Python `PYTHONS`): así entran las
    de otra plataforma. Como acá no están instaladas, su versión se conserva
    del archivo anterior (o se da con `--fijar`); sin versión conocida quedan
    sin fijar y se avisa;
  * el entorno tiene que cumplir requirements.txt (pisos y techos) y cada
    versión fijada lo que le piden quienes la arrastran: si no, no se escribe.

El archivo sale en ASCII puro y con fin de línea LF: pip viejo lo lee con el
codec de la consola de Windows (cp1252) y un byte fuera de rango lo tumba.
"""
from __future__ import annotations

import argparse
import importlib.metadata as _md
import os
import platform
import re
import sys
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

RAIZ = Path(__file__).resolve().parents[2]
REQUIREMENTS = RAIZ / "backend" / "requirements.txt"
CONSTRAINTS = RAIZ / "backend" / "constraints.txt"

# Versiones de Python para las que las versiones fijas tienen sentido (las que
# prefiere el .bat y las del CI; se suma siempre la del intérprete que corre).
PYTHONS = ("3.12", "3.13", "3.14")
# Plataformas donde corre la app: PCs del desk y servicio (Windows), Macs del
# desk, y Linux (CI, VM de referencia).
PLATAFORMAS: Tuple[Mapping[str, str], ...] = (
    {"sys_platform": "win32", "platform_system": "Windows", "os_name": "nt", "platform_machine": "AMD64"},
    {"sys_platform": "darwin", "platform_system": "Darwin", "os_name": "posix", "platform_machine": "arm64"},
    {"sys_platform": "linux", "platform_system": "Linux", "os_name": "posix", "platform_machine": "x86_64"},
)
# Lo que trae cualquier venv y nadie "pide": no se informa como sobrante.
_BASE_VENV = frozenset({"pip", "setuptools", "wheel", "distribute"})
_COL_COMENTARIO = 32


def _p(msg: str = "") -> None:
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:            # consola cp1252 / tubería del runner de Windows
        print(msg.encode("ascii", "replace").decode("ascii"), flush=True)


def norm(nombre: str) -> str:
    """Nombre de paquete normalizado (PEP 503): `Jinja2`, `pydantic_core` y
    `typing.extensions` son `jinja2`, `pydantic-core`, `typing-extensions`."""
    return re.sub(r"[-_.]+", "-", nombre.strip()).lower()


# ── Versiones y especificadores (PEP 440, lo que usan los paquetes reales) ───
_RE_VERSION = re.compile(r"""^\s*v?
    (?:(?P<epoch>\d+)!)?
    (?P<rel>\d+(?:\.\d+)*)
    (?:[-_.]?(?P<pre_l>alpha|a|beta|b|preview|pre|c|rc)[-_.]?(?P<pre_n>\d*))?
    (?:-(?P<post_n1>\d+)|[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>\d*))?
    (?P<dev>[-_.]?dev[-_.]?(?P<dev_n>\d*))?
    (?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?
    \s*$""", re.X | re.I)
_PRE = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "c": 2, "rc": 2, "pre": 2, "preview": 2}
_RE_CLAUSULA = re.compile(r"^\s*(===|==|!=|~=|>=|<=|>|<)\s*(\S+)\s*$")


@dataclass(frozen=True)
class _Version:
    epoch: int
    rel: Tuple[int, ...]
    pre: Optional[Tuple[int, int]]
    post: Optional[int]
    dev: Optional[int]

    @property
    def base(self) -> Tuple[int, Tuple[int, ...]]:
        rel = self.rel
        while len(rel) > 1 and rel[-1] == 0:          # 1.0 == 1.0.0
            rel = rel[:-1]
        return (self.epoch, rel)

    @property
    def clave(self) -> tuple:
        """Orden de PEP 440: dev < a < b < rc < final < post."""
        if self.pre is None and self.post is None and self.dev is not None:
            pre: Tuple[int, int] = (-1, 0)
        elif self.pre is None:
            pre = (3, 0)
        else:
            pre = self.pre
        post = -1 if self.post is None else self.post
        dev = (1, 0) if self.dev is None else (0, self.dev)
        return (*self.base, pre, post, dev)


def _version(texto: str) -> Optional[_Version]:
    m = _RE_VERSION.match(texto or "")
    if not m:
        return None
    pre = (_PRE[m["pre_l"].lower()], int(m["pre_n"] or 0)) if m["pre_l"] else None
    post = None
    if m["post_n1"] is not None or m["post_l"]:
        post = int(m["post_n1"] or m["post_n2"] or 0)
    dev = int(m["dev_n"] or 0) if m["dev"] else None
    return _Version(int(m["epoch"] or 0), tuple(int(x) for x in m["rel"].split(".")), pre, post, dev)


def es_version(texto: str) -> bool:
    return _version(texto) is not None


def _clausula(v: _Version, cruda: str, op: str, objetivo: str) -> bool:
    if op == "===":
        return cruda.strip().lower() == objetivo.strip().lower()
    if op in ("==", "!=") and objetivo.endswith(".*"):
        pref = _version(objetivo[:-2])
        if pref is None:
            raise ValueError(f"especificador invalido: {op}{objetivo}")
        n = len(pref.rel)
        igual = v.epoch == pref.epoch and (v.rel + (0,) * n)[:n] == pref.rel
        return igual if op == "==" else not igual
    s = _version(objetivo)
    if s is None:
        raise ValueError(f"especificador invalido: {op}{objetivo}")
    if op == "==":
        return v.clave == s.clave
    if op == "!=":
        return v.clave != s.clave
    if op == ">=":
        return v.clave >= s.clave
    if op == "<=":
        return v.clave <= s.clave
    if op == ">":       # 1.0.post1 NO es "> 1.0" (salvo que el piso sea una post)
        return v.clave > s.clave and not (v.post is not None and s.post is None and v.base == s.base)
    if op == "<":       # 1.46rc1 NO es "< 1.46" (salvo que el techo sea una pre)
        pre_v, pre_s = v.pre is not None or v.dev is not None, s.pre is not None or s.dev is not None
        return v.clave < s.clave and not (pre_v and not pre_s and v.base == s.base)
    # "~=1.4.5"  ->  ">=1.4.5" y "==1.4.*"
    if len(s.rel) < 2:
        raise ValueError(f"especificador invalido: {op}{objetivo}")
    n = len(s.rel) - 1
    return v.clave >= s.clave and v.epoch == s.epoch and (v.rel + (0,) * n)[:n] == s.rel[:n]


def cumple(version: str, spec: str) -> bool:
    """¿`version` satisface `spec` (">=1.44,<1.46", "==1.*", "")? ValueError
    si alguno de los dos no se puede leer."""
    v = _version(version)
    if v is None:
        raise ValueError(f"version invalida: {version!r}")
    for parte in (spec or "").split(","):
        if not parte.strip():
            continue
        m = _RE_CLAUSULA.match(parte)
        if not m:
            raise ValueError(f"especificador invalido: {parte.strip()!r}")
        if not _clausula(v, version, m[1], m[2]):
            return False
    return True


# ── Marcadores de entorno (PEP 508) ──────────────────────────────────────────
_RE_TOKEN = re.compile(r"""\s*(?:
    (?P<par>[()])
  | (?P<txt>"[^"]*"|'[^']*')
  | (?P<op>===|==|!=|~=|<=|>=|<|>|\bnot\s+in\b|\bin\b)
  | (?P<log>\band\b|\bor\b)
  | (?P<var>[A-Za-z_][A-Za-z0-9_.]*)
)""", re.X)
_ALIAS_VAR = {"os.name": "os_name", "sys.platform": "sys_platform", "platform.version": "platform_version",
              "platform.machine": "platform_machine", "platform.python_implementation": "platform_python_implementation",
              "python_implementation": "platform_python_implementation"}


class _MarcadorIlegible(ValueError):
    pass


def _tokens(marcador: str) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    pos = 0
    while pos < len(marcador):
        if not marcador[pos:].strip():
            break
        m = _RE_TOKEN.match(marcador, pos)
        if not m or m.end() == pos:
            raise _MarcadorIlegible(marcador)
        tipo = m.lastgroup or ""
        valor = m[tipo]
        if tipo == "op":
            valor = re.sub(r"\s+", " ", valor)
        out.append((tipo, valor))
        pos = m.end()
    return out


def _comparar(izq: str, op: str, der: str) -> bool:
    if op == "in":
        return izq in der
    if op == "not in":
        return izq not in der
    # Como `packaging`: si lo de la derecha es una versión, se compara como
    # versión (python_version < "3.11"); si no, como texto (sys_platform == "win32").
    if es_version(der[:-2] if der.endswith(".*") else der) and es_version(izq):
        return cumple(izq, op + der)
    if op == "==":
        return izq == der
    if op == "!=":
        return izq != der
    if op == "<":
        return izq < der
    if op == "<=":
        return izq <= der
    if op == ">":
        return izq > der
    if op == ">=":
        return izq >= der
    raise _MarcadorIlegible(op)


def marcador_vale(marcador: str, entorno: Mapping[str, str]) -> bool:
    """Evalúa un marcador PEP 508 (`sys_platform == "win32" and python_version
    < "3.13"`) en `entorno`. Vacío = True. Lo que no se entiende también vale
    True: ante la duda, la dependencia entra al cierre."""
    if not (marcador or "").strip():
        return True
    try:
        toks = _tokens(marcador)
        pos = 0

        def valor() -> str:
            nonlocal pos
            if pos >= len(toks):
                raise _MarcadorIlegible(marcador)
            tipo, v = toks[pos]
            pos += 1
            if tipo == "txt":
                return v[1:-1]
            if tipo == "var":
                clave = _ALIAS_VAR.get(v, v)
                if clave not in entorno:
                    raise _MarcadorIlegible(v)
                return entorno[clave]
            raise _MarcadorIlegible(marcador)

        def atomo() -> bool:
            nonlocal pos
            if pos < len(toks) and toks[pos] == ("par", "("):
                pos += 1
                r = disyuncion()
                if pos >= len(toks) or toks[pos] != ("par", ")"):
                    raise _MarcadorIlegible(marcador)
                pos += 1
                return r
            es_extra = pos < len(toks) and toks[pos] == ("var", "extra")
            izq = valor()
            if pos >= len(toks) or toks[pos][0] != "op":
                raise _MarcadorIlegible(marcador)
            op = toks[pos][1]
            pos += 1
            es_extra = es_extra or (pos < len(toks) and toks[pos] == ("var", "extra"))
            der = valor()
            if es_extra:                              # los extras se comparan normalizados
                izq, der = norm(izq) if izq else izq, norm(der) if der else der
            return _comparar(izq, op, der)

        def conjuncion() -> bool:
            nonlocal pos
            r = atomo()
            while pos < len(toks) and toks[pos] == ("log", "and"):
                pos += 1
                r = atomo() and r                     # se evalúa siempre: hay que consumir los tokens
            return r

        def disyuncion() -> bool:
            nonlocal pos
            r = conjuncion()
            while pos < len(toks) and toks[pos] == ("log", "or"):
                pos += 1
                r = conjuncion() or r
            return r

        r = disyuncion()
        if pos != len(toks):
            raise _MarcadorIlegible(marcador)
        return r
    except (_MarcadorIlegible, ValueError):
        return True


def entorno_actual() -> Dict[str, str]:
    """Las variables de marcador del intérprete que corre."""
    vi = sys.version_info
    completa = platform.python_version().rstrip("+")          # "3.13.0+" de un Python compilado a mano
    return {
        "sys_platform": sys.platform, "platform_system": platform.system(), "os_name": os.name,
        "platform_machine": platform.machine(), "platform_release": platform.release(),
        "platform_version": platform.version(), "python_version": f"{vi[0]}.{vi[1]}",
        "python_full_version": completa, "implementation_name": sys.implementation.name,
        "implementation_version": completa, "platform_python_implementation": platform.python_implementation(),
        "extra": "",
    }


def entornos_destino(actual: Optional[Mapping[str, str]] = None) -> List[Dict[str, str]]:
    """Plataformas × versiones de Python donde tiene que valer el archivo."""
    actual = dict(actual or entorno_actual())
    pythons = list(PYTHONS)
    if actual.get("python_version") and actual["python_version"] not in pythons:
        pythons.append(actual["python_version"])
    out: List[Dict[str, str]] = []
    for plat in PLATAFORMAS:
        for py in pythons:
            e = {"platform_release": "", "platform_version": "", "implementation_name": "cpython",
                 "platform_python_implementation": "CPython", "extra": ""}
            e.update(plat)
            e.update({"python_version": py, "python_full_version": py + ".0", "implementation_version": py + ".0"})
            out.append(e)
    return out


# ── Requisitos (líneas de requirements.txt y `Requires-Dist`) ────────────────
_RE_REQUISITO = re.compile(r"^\s*(?P<nombre>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*"
                           r"(?:\[(?P<extras>[^\]]*)\])?\s*(?P<spec>[^;@]*?)\s*(?:;\s*(?P<marcador>.*))?$")


@dataclass(frozen=True)
class Requisito:
    nombre: str                    # normalizado
    extras: Tuple[str, ...]
    spec: str                      # ">=0.115,<1.0" ("" = cualquier versión)
    marcador: str                  # "" = siempre
    original: str


def parsear_requisito(linea: str) -> Optional[Requisito]:
    """Una línea `nombre[extras] spec ; marcador`. None si no es un requisito
    por nombre (vacía, comentario, opción `-r` / `--x`, URL)."""
    texto = re.split(r"(?:^|\s)#", linea, maxsplit=1)[0].strip()
    if not texto or texto.startswith("-") or "@" in texto.split(";", 1)[0]:
        return None
    m = _RE_REQUISITO.match(texto)
    if not m:
        return None
    spec = m["spec"].strip()
    if spec.startswith("(") and spec.endswith(")"):           # metadata vieja: "six (>=1.5)"
        spec = spec[1:-1].strip()
    spec = ",".join(p.strip().replace(" ", "") for p in spec.split(",") if p.strip())
    extras = tuple(sorted(norm(e) for e in (m["extras"] or "").split(",") if e.strip()))
    return Requisito(norm(m["nombre"]), extras, spec, (m["marcador"] or "").strip(), texto)


def leer_requirements(texto: str) -> List[Requisito]:
    out = []
    for linea in texto.splitlines():
        r = parsear_requisito(linea)
        if r is not None:
            out.append(r)
    return out


# ── El archivo de constraints ────────────────────────────────────────────────
_RE_PIN = re.compile(r"^(?P<nombre>[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)==(?P<version>[A-Za-z0-9][A-Za-z0-9.!+_-]*)$")


def leer_constraints(texto: str) -> Tuple[Dict[str, str], List[str]]:
    """`({paquete: versión}, problemas)`. Problemas = líneas que no son
    `paquete==versión` (nombre normalizado), versiones ilegibles y repetidos."""
    pins: Dict[str, str] = {}
    problemas: List[str] = []
    for n, linea in enumerate(texto.splitlines(), 1):
        cuerpo = re.split(r"(?:^|\s)#", linea, maxsplit=1)[0].strip()
        if not cuerpo:
            continue
        m = _RE_PIN.match(cuerpo)
        if not m or not es_version(m["version"]):
            problemas.append(f"linea {n}: {cuerpo!r} no es 'paquete==version' (nombre en minusculas con guiones)")
            continue
        if m["nombre"] != norm(m["nombre"]):
            problemas.append(f"linea {n}: {m['nombre']!r} no esta normalizado (seria {norm(m['nombre'])!r})")
            continue
        if m["nombre"] in pins:
            problemas.append(f"linea {n}: {m['nombre']} esta repetido")
            continue
        pins[m["nombre"]] = m["version"]
    return pins, problemas


def revisar(texto_requirements: str, texto_constraints: str) -> List[str]:
    """Coherencia del archivo con requirements.txt, sin mirar el entorno:
    formato, sin repetidos, ASCII / LF, y cada requisito (también los de una
    sola plataforma) con una versión fijada que cumple sus pisos y techos."""
    pins, problemas = leer_constraints(texto_constraints)
    if not texto_constraints.isascii():
        problemas.append("el archivo tiene caracteres no ASCII (pip viejo en Windows lo lee con cp1252)")
    if "\r" in texto_constraints:
        problemas.append("el archivo tiene fin de linea CRLF")
    vistos: Set[str] = set()
    for r in leer_requirements(texto_requirements):
        if r.nombre not in pins:
            if r.nombre not in vistos:
                problemas.append(f"{r.nombre}: esta en requirements.txt y no tiene version fijada")
            vistos.add(r.nombre)
            continue
        vistos.add(r.nombre)
        try:
            ok = cumple(pins[r.nombre], r.spec)
        except ValueError as e:
            problemas.append(f"{r.nombre}: {e}")
            continue
        if not ok:
            problemas.append(f"{r.nombre}=={pins[r.nombre]} no cumple '{r.spec}' de requirements.txt")
    return problemas


# ── El cierre de dependencias del entorno ────────────────────────────────────
Instalados = Mapping[str, Tuple[str, Sequence[str]]]      # {nombre normalizado: (versión, Requires-Dist)}


def instalados_del_entorno() -> Dict[str, Tuple[str, List[str]]]:
    out: Dict[str, Tuple[str, List[str]]] = {}
    for dist in _md.distributions():
        nombre = dist.metadata["Name"] if dist.metadata else None
        if not nombre:
            continue
        out.setdefault(norm(nombre), (dist.version, list(dist.requires or [])))
    return out


@dataclass
class Nodo:
    nombre: str
    version: Optional[str] = None                 # None = no está instalado en este entorno
    directo: bool = False                         # está en requirements.txt
    padres: Set[str] = field(default_factory=set)
    plataformas: Set[str] = field(default_factory=set)        # sys_platform donde hace falta
    pedidos: Set[Tuple[str, str]] = field(default_factory=set)     # (quién, spec)
    extras: Set[str] = field(default_factory=set)
    aca: bool = False                             # hace falta en ESTE entorno


def cierre(directos: Sequence[Requisito], instalados: Instalados,
           actual: Optional[Mapping[str, str]] = None) -> Dict[str, Nodo]:
    """Todo lo que requirements.txt arrastra, caminando `Requires-Dist` de lo
    instalado. Una dependencia entra si su marcador vale en este entorno o en
    alguna plataforma destino (y ahí hace falta quien la pide); las de
    `extra == "x"` sólo si alguien pidió ese extra."""
    actual = dict(actual or entorno_actual())
    destinos = entornos_destino(actual)
    nodos: Dict[str, Nodo] = {}
    cola: deque = deque()

    def pedir(req: Requisito, padre: Optional[Nodo]) -> None:
        plats: Set[str] = set()
        aca = False
        for extra in sorted((padre.extras if padre else set()) | {""}):
            for e in destinos:
                if marcador_vale(req.marcador, {**e, "extra": extra}):
                    plats.add(e["sys_platform"])
            aca = aca or marcador_vale(req.marcador, {**actual, "extra": extra})
        if padre is not None:                     # sólo donde hace falta el que la pide
            plats &= padre.plataformas
            aca = aca and padre.aca
        if not plats and not aca:
            return
        nuevo = req.nombre not in nodos
        nodo = nodos.setdefault(req.nombre, Nodo(req.nombre))
        crecio = not plats <= nodo.plataformas or (aca and not nodo.aca)
        nodo.plataformas |= plats
        nodo.aca = nodo.aca or aca
        if padre is not None:
            nodo.padres.add(padre.nombre)
        else:
            nodo.directo = True
        if req.spec:
            nodo.pedidos.add((padre.nombre if padre else "requirements.txt", req.spec))
        faltan = set(req.extras) - nodo.extras
        nodo.extras |= faltan
        if nuevo or faltan or crecio:             # lo que cambió se propaga a sus dependencias
            cola.append(req.nombre)

    for r in directos:
        pedir(r, None)
    while cola:
        nodo = nodos[cola.popleft()]
        inst = instalados.get(nodo.nombre)
        if inst is None:
            continue
        nodo.version = inst[0]
        for linea in inst[1]:
            r = parsear_requisito(linea)
            if r is not None and r.nombre != nodo.nombre:
                pedir(r, nodo)
    return nodos


def _quien(nodo: Nodo) -> str:
    return ", ".join((["requirements.txt"] if nodo.directo else []) + sorted(nodo.padres))


@dataclass
class Resultado:
    nodos: Dict[str, Nodo]
    fijados: Dict[str, str]                       # instalados acá
    ajenos: Dict[str, str]                        # de otra plataforma (conservados / --fijar)
    sin_fijar: List[str]                          # de otra plataforma, sin versión conocida
    problemas: List[str]                          # el entorno no cumple: no se escribe
    sobrantes: List[str]                          # instalados que nadie pide: no se fijan

    @property
    def pins(self) -> Dict[str, str]:
        return {**self.fijados, **self.ajenos}


def resolver(directos: Sequence[Requisito], instalados: Instalados, previos: Mapping[str, str],
             manuales: Optional[Mapping[str, str]] = None,
             actual: Optional[Mapping[str, str]] = None) -> Resultado:
    """Las versiones a fijar: lo instalado del cierre + lo de otra plataforma
    (de `manuales`, si no del archivo anterior `previos`)."""
    actual = dict(actual or entorno_actual())
    manuales = {norm(k): v for k, v in (manuales or {}).items()}
    nodos = cierre(directos, instalados, actual)
    fijados: Dict[str, str] = {}
    ajenos: Dict[str, str] = {}
    sin_fijar: List[str] = []
    problemas: List[str] = []
    for nombre in sorted(nodos):
        nodo = nodos[nombre]
        if nodo.version is not None:
            fijados[nombre] = nodo.version
            if nombre in manuales and manuales[nombre] != nodo.version:
                problemas.append(f"--fijar {nombre}=={manuales[nombre]}: en este entorno esta instalado "
                                 f"{nodo.version} (se fija lo instalado: instalar la otra y volver a correr)")
            continue
        if nodo.aca:
            problemas.append(f"{nombre}: lo pide {_quien(nodo)} y no esta instalado en este entorno")
            continue
        version = manuales.get(nombre) or previos.get(nombre)
        if version:
            ajenos[nombre] = version
        else:
            sin_fijar.append(nombre)
    for nombre in sorted(set(manuales) - set(nodos)):
        problemas.append(f"--fijar {nombre}: no esta en el cierre de requirements.txt")
    pins = {**fijados, **ajenos}
    for nombre in sorted(nodos):
        if nombre not in pins:
            continue
        for quien, spec in sorted(nodos[nombre].pedidos):
            try:
                ok = cumple(pins[nombre], spec)
            except ValueError as e:
                problemas.append(f"{nombre}: {e} (lo pide {quien})")
                continue
            if not ok:
                problemas.append(f"{nombre}=={pins[nombre]} no cumple '{spec}' que pide {quien}")
    sobrantes = sorted(n for n in instalados if n not in nodos and n not in _BASE_VENV)
    return Resultado(nodos, fijados, ajenos, sin_fijar, problemas, sobrantes)


_TODAS = frozenset(p["sys_platform"] for p in PLATAFORMAS)
_MAX_PADRES = 4


def _linea(nombre: str, version: str, nodo: Optional[Nodo]) -> str:
    base = f"{nombre}=={version}"
    notas: List[str] = []
    if nodo is not None:
        if nodo.plataformas and not nodo.plataformas >= _TODAS:
            notas.append("solo " + " / ".join(sorted(nodo.plataformas)))
        if not nodo.directo and nodo.padres:
            padres = sorted(nodo.padres)
            resto = len(padres) - _MAX_PADRES
            notas.append("<- " + ", ".join(padres[:_MAX_PADRES]) + (f" (+{resto})" if resto > 0 else ""))
    if not notas:
        return base
    return f"{base:<{_COL_COMENTARIO - 1}} # " + " ; ".join(notas)


def descripcion_entorno(actual: Optional[Mapping[str, str]] = None) -> str:
    a = actual or entorno_actual()
    return f"{a.get('platform_python_implementation', 'CPython')} {a.get('python_full_version', '')} en {a.get('sys_platform', '')}"


def armar_texto(res: Resultado, entorno: str = "") -> str:
    """El contenido de constraints.txt: ASCII, LF, una sola lista ordenada
    por nombre (lo de otra plataforma va en su lugar, con su nota)."""
    lineas = [
        "# Versiones FIJAS de las dependencias (todo el cierre de backend/requirements.txt,",
        "# indirectas incluidas): las del entorno que pasa la suite. NO editar a mano:",
        "#     python -m backend.tools.fijar_versiones            (regenera y muestra que cambio)",
        "#     python -m backend.tools.fijar_versiones --comparar (solo muestra)",
        "# Es un archivo de constraints de pip (no instala nada por si solo):",
        "#     pip install -r backend/requirements.txt -c backend/constraints.txt",
        "# Lo usan los lanzadores, deploy/deploy.ps1 y el CI. Si pip no puede con estas",
        "# versiones (un Python sin paquete compilado para alguna), los lanzadores y el",
        "# deploy reintentan SIN este archivo y avisan; el CI falla.",
        "#   sin nota     = esta en requirements.txt",
        "#   <- x, y      = no esta en requirements.txt: lo arrastran x, y",
        "#   solo win32   = hace falta solo en esa plataforma (donde no esta instalado no se",
        "#                  puede leer su version: se conserva la anterior o va con --fijar)",
        "# ASCII puro a proposito (pip viejo en Windows lo lee con cp1252).",
    ]
    if entorno:
        lineas.append(f"# Entorno de referencia: {entorno}")
    pins = res.pins
    for nombre in sorted(pins):
        lineas.append(_linea(nombre, pins[nombre], res.nodos.get(nombre)))
    texto = "\n".join(lineas) + "\n"
    return texto.encode("ascii", "replace").decode("ascii")


def diferencias(previos: Mapping[str, str], nuevos: Mapping[str, str]) -> List[str]:
    """Qué cambia entre el archivo (`previos`) y lo que se fijaría (`nuevos`)."""
    out: List[str] = []
    for nombre in sorted(set(previos) | set(nuevos)):
        a, b = previos.get(nombre), nuevos.get(nombre)
        if a == b:
            continue
        if a is None:
            out.append(f"  + {nombre:<26} {b}  (nuevo)")
        elif b is None:
            out.append(f"  - {nombre:<26} {a}  (sale: ya no lo pide nadie)")
        else:
            sentido = ""
            va, vb = _version(a), _version(b)
            if va is not None and vb is not None:
                sentido = "  (sube)" if vb.clave > va.clave else "  (baja)"
            out.append(f"  ~ {nombre:<26} {a} -> {b}{sentido}")
    return out


def _escribir(path: Path, texto: str) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="ascii", newline="\n") as fh:
            fh.write(texto)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _leer(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def _manuales(crudos: Sequence[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for crudo in crudos:
        nombre, sep, version = crudo.partition("==")
        if not sep or not nombre.strip() or not es_version(version):
            raise ValueError(f"--fijar {crudo!r}: se espera paquete==version")
        out[norm(nombre)] = version.strip()
    return out


def main(argv: Optional[List[str]] = None, instalados: Optional[Instalados] = None,
         actual: Optional[Mapping[str, str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m backend.tools.fijar_versiones",
        description="Regenera backend/constraints.txt (versiones fijas de todo el cierre de dependencias) "
                    "desde el entorno actual y muestra qué cambió.")
    ap.add_argument("--comparar", "--dry-run", dest="comparar", action="store_true",
                    help="sólo mostrar las diferencias entre este entorno y el archivo; no escribe")
    ap.add_argument("--check", action="store_true",
                    help="sólo revisar que el archivo sea coherente con requirements.txt (no mira el entorno)")
    ap.add_argument("--fijar", action="append", default=[], metavar="PAQUETE==VERSION",
                    help="versión de un paquete de otra plataforma (no instalado acá); se puede repetir")
    ap.add_argument("--requirements", default=str(REQUIREMENTS), help=argparse.SUPPRESS)
    ap.add_argument("--constraints", default=str(CONSTRAINTS), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    p_req, p_con = Path(args.requirements), Path(args.constraints)
    try:
        nombre_con = str(p_con.resolve().relative_to(RAIZ)).replace(os.sep, "/")
    except ValueError:
        nombre_con = p_con.name

    try:
        texto_req = _leer(p_req)
    except OSError as e:
        _p(f"[versiones] no pude leer {p_req}: {e}")
        return 1
    texto_con = ""
    if p_con.exists():
        try:
            texto_con = _leer(p_con)
        except OSError as e:
            _p(f"[versiones] no pude leer {p_con}: {e}")
            return 1

    if args.check:
        if not texto_con:
            _p(f"[versiones] no existe {nombre_con}: correr python -m backend.tools.fijar_versiones")
            return 1
        problemas = revisar(texto_req, texto_con)
        if problemas:
            _p(f"[versiones] {nombre_con} NO es coherente con requirements.txt:")
            for linea in problemas:
                _p("  x " + linea)
            _p("[versiones] regenerarlo: python -m backend.tools.fijar_versiones")
            return 1
        _p(f"[versiones] {nombre_con} es coherente con requirements.txt "
           f"({len(leer_constraints(texto_con)[0])} paquetes fijados)")
        return 0

    try:
        manuales = _manuales(args.fijar)
    except ValueError as e:
        _p(f"[versiones] {e}")
        return 1
    previos, rotos = leer_constraints(texto_con)
    actual = dict(actual or entorno_actual())
    res = resolver(leer_requirements(texto_req), instalados if instalados is not None else instalados_del_entorno(),
                   previos, manuales, actual)
    directos = sum(1 for n in res.nodos.values() if n.directo and n.nombre in res.pins)
    _p(f"[versiones] entorno: {descripcion_entorno(actual)} - {len(res.pins)} paquetes en el cierre "
       f"({directos} de requirements.txt, {len(res.pins) - directos} indirectos"
       + (f", {len(res.ajenos)} de otra plataforma" if res.ajenos else "") + ")")
    if res.sobrantes:
        _p(f"[versiones] instalados acá que requirements.txt no pide (no se fijan): {', '.join(res.sobrantes)}")
    for nombre in res.sin_fijar:
        nodo = res.nodos[nombre]
        _p(f"[versiones] ! {nombre} (sólo {' / '.join(sorted(nodo.plataformas))}; lo pide {_quien(nodo)}) no está instalado "
           f"acá y no tiene versión anterior: queda SIN fijar. Para fijarlo: --fijar {nombre}==<versión>")
    if rotos:
        _p(f"[versiones] ! el {nombre_con} actual tiene líneas que no se entienden (se descartan):")
        for linea in rotos:
            _p("    " + linea)
    if res.problemas:
        _p("[versiones] este entorno NO sirve de referencia (no se escribe nada):")
        for linea in res.problemas:
            _p("  x " + linea)
        return 1

    cambios = diferencias(previos, res.pins)
    if not cambios and not rotos and texto_con:
        _p(f"[versiones] sin diferencias: este entorno tiene las versiones de {nombre_con}")
        return 0
    if not texto_con:
        _p(f"[versiones] {nombre_con} no existe todavía: {len(res.pins)} paquetes a fijar")
    else:
        _p(f"[versiones] {len(cambios)} diferencia(s) entre este entorno y {nombre_con}:")
    for linea in cambios if texto_con else []:
        _p(linea)
    if args.comparar:
        _p("[versiones] (--comparar: no se escribió nada)")
        return 0
    try:
        _escribir(p_con, armar_texto(res, descripcion_entorno(actual)))
    except OSError as e:
        _p(f"[versiones] no pude escribir {p_con}: {e}")
        return 1
    _p(f"[versiones] {nombre_con} actualizado. Correr la suite antes de commitearlo: cuando llegue a cada "
       "PC, el lanzador reinstala con estas versiones en su próximo arranque.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
