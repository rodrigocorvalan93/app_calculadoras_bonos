"""Archivos a petición de OneDrive: bajar el código a ESTA PC antes de arrancar.

Pablo, 13/10: la app murió al importar `backend/services/bna_fx.py` con

    File "<frozen importlib._bootstrap_external>", line 951, in get_data
    OSError: [Errno 22] Invalid argument

El archivo era NUEVO (#242, 07/10) y la carpeta del código vive en la
biblioteca de SharePoint que sincroniza OneDrive: en las otras máquinas del
equipo un archivo nuevo llega como marcador "sólo en la nube" (Archivos a
petición, `FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS`) y el contenido se baja
recién cuando alguien lo abre. Si en ese momento el motor de sincronización
no puede entregarlo (OneDrive cerrado, pausado, sin sesión, sin red),
`ReadFile` falla con un error de la familia ERROR_CLOUD_FILE_* que el runtime
de C de Windows traduce a EINVAL (22): el `read()` de Python lo ve como
"Invalid argument" y no dice más. Lo mismo le puede pasar a cualquier
template, .js o .json que la app abre recién cuando lo necesita.

El .bat corre esta herramienta ANTES de uvicorn (y antes de https_local, que
ya importa medio backend):

  1. recorre la carpeta del proyecto (sin .git, __pycache__, …; `os.scandir`
     con `follow_symlinks=False`: los atributos salen del listado, sin un
     syscall por archivo) y junta los archivos que todavía no tienen
     contenido local — y de ésos, SÓLO los que git versiona (`git ls-files`;
     sin git, sufijo + tamaño) más lo local que lee el arranque (certs/,
     data/, secrets.txt): al lado del código viven proyectos vecinos y
     exportaciones sueltas (470 MB de 562 archivos en la PC del desk, con el
     repo pesando 9,5 MB; 11/11) que no son la app y quedan en la nube;
  2. los LEE enteros — eso le pide la bajada al motor de OneDrive (un
     `attrib +P` solo es un pedido asincrónico: no garantiza nada cuando
     vuelve) — y, si la carpeta está sincronizada por la nube, deja
     "Mantener siempre en este dispositivo" (`attrib -U +P`, lo mismo que el
     botón derecho) SÓLO sobre las carpetas del código (`CARPETAS_CODIGO`:
     backend/, tests/, .git/, certs/, data/…) y los archivos de la raíz que
     git versiona, para que lo que llegue con los próximos git pull venga ya
     bajado y Storage Sense (Windows 11 22H2: "sólo en la nube" lo que no se
     abrió en 30 días) no lo vuelva a vaciar; la raíz NO se fija (hasta el
     11/11 sí, y OneDrive bajaba todo lo vecino a cada PC: una raíz que
     quedó fijada se destraba con `attrib -P`, sin liberar espacio).
     `--todo` = lo de antes (todo lo pendiente y la raíz entera);
  3. si alguno NO se pudo bajar, sale con código 4 y el .bat explica qué
     hacer (abrir OneDrive, esperar que sincronice, volver a arrancar) en vez
     de dejar un traceback de importlib.

Antes de bajar nada BORRA los restos de los cachés por máquina que hasta el
15/10 cada PC reescribía adentro de la carpeta (`CACHES_POR_MAQUINA`: el
snapshot del store cada 5 min, BNA, riesgo país, el dump CER): OneDrive dejaba
la versión perdedora como copia en conflicto con el nombre de la PC
(`data/market_snapshot-DAM-NB-CIO-191.json`, miles, ~6 GB) y este chequeo las
bajaba enteras en cada PC. Borrar un marcador "sólo en la nube" no lo
descarga; ese estado ahora vive en %LOCALAPPDATA%\\bonos
(`backend.services.estado_local`). Con muchos pendientes el progreso sale
resumido por carpeta (no una línea por archivo).

"Sincronizada por la nube" se decide por tres caminos, porque Windows puede
mostrarle los marcadores "disfrazados" a un proceso común (sin el bit de
reparse point ni el tag): el tag de nube (0x9000x01A) en alguna entrada del
listado — para verlo se pide `RtlSetProcessPlaceholderCompatibilityMode(2)`
al arrancar —, los atributos que sólo pone el motor de nube
(RECALL_ON_DATA_ACCESS / PINNED / UNPINNED, visibles aun disfrazados) o la
carpeta bajo una raíz de sincronización de OneDrive (variables `OneDrive*`
y el registro `HKCU\\Software\\Microsoft\\OneDrive\\Accounts`: ahí están
también las bibliotecas de SharePoint, que NO cuelgan de %OneDrive%).

En Mac / Linux no hay nada que hacer (los clones viven fuera de OneDrive y
no existen los marcadores): sale 0 al instante.

    python -m backend.tools.onedrive            # bajar + fijar (lo que corre el .bat)
    python -m backend.tools.onedrive --listar   # sólo informar, no toca nada
    python -m backend.tools.onedrive --sin-pin  # bajar sin fijar la carpeta
    python -m backend.tools.onedrive --carpeta "C:\\otra\\carpeta"   # otra raíz
    python -m backend.tools.onedrive --datos    # las carpetas de DATOS de secrets.txt
                                                # (Delta Bases / Carteras / CAFCI): fijar
                                                # SÓLO lo que la app lee (archivos de la
                                                # raíz, cierres/, Carteras; CAFCI sin pin) +
                                                # bajar lo esencial (ver ESENCIALES_DATOS).
                                                # ONEDRIVE_PIN_DATOS=0 → sin pin; =todo →
                                                # la biblioteca entera (lo de hasta el 11/11)
    python -m backend.tools.onedrive --todo     # código / --datos: todo y la raíz entera
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Tuple

# Constante (no `sys.platform` inline): los tests ejercitan la rama Windows en
# cualquier runner parcheándola.
_PLATFORM = sys.platform

# winnt.h — de estos el módulo `stat` sólo expone DIRECTORY y OFFLINE.
FILE_ATTRIBUTE_DIRECTORY = 0x00000010
FILE_ATTRIBUTE_OFFLINE = 0x00001000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x00040000
FILE_ATTRIBUTE_PINNED = 0x00080000
FILE_ATTRIBUTE_UNPINNED = 0x00100000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000
# Un marcador SIN contenido local lleva alguno de estos tres (el de OneDrive
# "sólo en la nube" es RECALL_ON_DATA_ACCESS; OFFLINE / RECALL_ON_OPEN son los
# de otros proveedores y de las versiones viejas del cliente).
SIN_CONTENIDO = FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS

# Atributos que SÓLO pone el motor de archivos en la nube (el estado de pin
# lo deja OneDrive en cada archivo): verlos en alguna entrada = carpeta
# sincronizada, aunque el proceso vea los marcadores disfrazados.
DE_NUBE = SIN_CONTENIDO | FILE_ATTRIBUTE_PINNED | FILE_ATTRIBUTE_UNPINNED

# Reparse tag de los archivos de un proveedor de nube (RtlIsCloudFilesPlaceholder):
# 0x9000x01A — OneDrive lo deja también en los archivos ya bajados, así que
# sirve para saber si la carpeta está sincronizada aunque todo esté local.
IO_REPARSE_TAG_CLOUD = 0x9000001A
IO_REPARSE_TAG_CLOUD_MASK = 0x0000F000

# ntdll.RtlSetProcessPlaceholderCompatibilityMode (Windows 10 1803+):
# 2 = PHCM_EXPOSE_PLACEHOLDERS — el proceso ve el bit de reparse point y el
# tag de los marcadores (por default a una app "común" se los esconden).
PHCM_EXPOSE_PLACEHOLDERS = 2

# Variables que Windows deja con la raíz de cada OneDrive (personal / empresa).
# Las bibliotecas de SharePoint sincronizadas NO cuelgan de ahí: viven en
# %USERPROFILE%\<Tenant>\<Biblioteca> y sólo figuran en el registro.
_ENV_RAICES = ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")
_REG_ACCOUNTS = r"Software\Microsoft\OneDrive\Accounts"

# Carpetas que no hacen falta para correr la app (o que no deben tocarse):
# .git es grande y consola.version() lo lee a mano sin tirar; los venv nunca
# van adentro del repo. certs/ y data/ SÍ entran: viven adentro del clon (o
# sea, sincronizados) y https_local / las preferencias compartidas (pizarra,
# escenario, alertas) los leen — un cert "sólo en la nube" haría regenerar la
# CA. Los cachés por máquina ya no viven en data/ (CACHES_POR_MAQUINA).
EXCLUIR = frozenset({".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
                     ".venv", "venv", "node_modules", ".claude"})

_MB = 1 << 20
EXIT_SIN_BAJAR = 4           # distinto del 3 = "la app ya está corriendo" de main.py

# Cachés POR MÁQUINA que hasta el 15/10 cada PC reescribía adentro de esta
# carpeta: OneDrive veía el mismo archivo cambiado en dos máquinas y dejaba la
# perdedora al lado con el nombre de la PC ("market_snapshot-DAM-NB-CIO-191.json").
# Desde el 15/10 viven en la carpeta local (backend.services.estado_local); acá
# se borran, sin bajarlas, las copias en conflicto y los temporales huérfanos,
# y el original cuando nadie lo escribió en `ORIGINAL_VIEJO_DIAS` (una PC con
# la versión anterior todavía corriendo lo sigue tocando hasta que reinicia).
# (carpeta relativa a la raíz — "" = la raíz —, archivo original, ¿se borra el
# original viejo?). bcra_data_backup.json está versionado en git: sólo sus copias.
CACHES_POR_MAQUINA = (
    ("data", "market_snapshot.json", True),
    ("data", "riesgo_pais.json", True),
    ("data", "bna_fx.json", True),
    ("", "cer_completo.generated.csv", True),
    ("", "bcra_data_backup.json", False),
)
ORIGINAL_VIEJO_DIAS = 7
TMP_MIN_EDAD_S = 600         # un .tmp más nuevo puede ser una escritura en curso de una PC vieja
DETALLE_MAX = 40             # más pendientes que esto: progreso resumido, no una línea por archivo

# Cachés de Python adentro del clon (15/10): cada PC compilaba sus .pyc en
# `__pycache__` de la carpeta sincronizada y OneDrive los repartía a todas (un
# set por versión de Python, huérfanos de módulos borrados, copias en conflicto
# `<mod>.cpython-314-<PC>.pyc`, y con Archivos a petición una bajada por .pyc
# al importar). Los launchers ahora ponen PYTHONPYCACHEPREFIX en
# %LOCALAPPDATA%\bonos\pycache; con el prefijo activo los de adentro del clon
# ya no se leen ni se escriben, así que se borran (Python regenera todo: no
# hay historia ahí). Sin prefijo (launcher viejo, python a mano) NO se borran:
# volverían a aparecer en el próximo import.
CACHES_PY = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache"})


@dataclass
class Archivo:
    path: Path
    attrs: int
    tag: int
    size: int
    origen: str = ""         # basura: el caché al que pertenece ("market_snapshot.json")
    motivo: str = ""         # basura: "copia en conflicto" / "temporal" / "original viejo"

    @property
    def sin_contenido(self) -> bool:
        return sin_contenido(self.attrs)

    @property
    def nube(self) -> bool:
        return es_nube(self.tag)


@dataclass
class Escaneo:
    root: Path
    total: int = 0                                   # archivos vistos (sin EXCLUIR)
    pendientes: List[Archivo] = field(default_factory=list)
    nube: bool = False                               # algún archivo / carpeta con tag de nube
    root_fijado: bool = False                        # la carpeta raíz ya está "siempre en este dispositivo"
    errores: List[Tuple[Path, OSError]] = field(default_factory=list)   # listados que fallaron
    basura: List[Archivo] = field(default_factory=list)  # restos de cachés por máquina (no se bajan)
    caches_py: List[Path] = field(default_factory=list)  # __pycache__ / .pytest_cache / .ruff_cache del clon


def es_windows() -> bool:
    return _PLATFORM.startswith("win")


def sin_contenido(attrs: int) -> bool:
    return bool(attrs & SIN_CONTENIDO)


def es_nube(tag: int) -> bool:
    return bool(tag) and (tag & ~IO_REPARSE_TAG_CLOUD_MASK) == IO_REPARSE_TAG_CLOUD


def de_nube(attrs: int) -> bool:
    return bool(attrs & DE_NUBE)


def basura_de(carpeta_rel: str, nombre: str, edad_s: Optional[float]) -> Optional[Tuple[str, str]]:
    """(original, motivo) si `nombre` —en `carpeta_rel`, relativa a la raíz:
    "data" o "" — es un resto de un caché por máquina; None si no (o si no
    se puede decidir sin la edad). Sin distinguir mayúsculas, como Windows.

    - copia en conflicto: `<stem>` + "-", " " o "(" + lo que sea + `<ext>`
      ("market_snapshot-DAM-NB-CIO-191.json", "bna_fx (1).json");
    - temporal: `<original>…tmp` con más de `TMP_MIN_EDAD_S` (los `.tmp` /
      `.<pid>.tmp` de los escritores y sus propias copias en conflicto);
    - original viejo: el original mismo, si se puede borrar y nadie lo tocó
      en `ORIGINAL_VIEJO_DIAS`."""
    low = nombre.lower()
    for carpeta, original, borrar_original in CACHES_POR_MAQUINA:
        if carpeta != carpeta_rel:
            continue
        orig = original.lower()
        stem, ext = os.path.splitext(orig)
        if low == orig:
            if borrar_original and edad_s is not None and edad_s > ORIGINAL_VIEJO_DIAS * 86400:
                return original, "original viejo"
            return None
        if low.startswith(orig) and low.endswith(".tmp"):
            if edad_s is not None and edad_s > TMP_MIN_EDAD_S:
                return original, "temporal"
            return None
        if (low.startswith(stem) and low.endswith(ext) and len(low) > len(orig)
                and low[len(stem)] in "- ("):
            return original, "copia en conflicto"
    return None


def _candidato(carpeta_rel: str, nombre: str) -> bool:
    """¿Vale la pena mirar la edad? Prefijo de algún caché de esa carpeta."""
    low = nombre.lower()
    return any(c == carpeta_rel and low.startswith(os.path.splitext(o.lower())[0])
               for c, o, _b in CACHES_POR_MAQUINA)


_CARPETAS_CACHE = frozenset(c for c, _o, _b in CACHES_POR_MAQUINA)


def exponer_marcadores() -> bool:
    """Pide ver los marcadores sin disfraz (reparse point + tag) para ESTE
    proceso. Sólo Windows ≥ 1803; si ntdll no lo tiene o falla, False y se
    sigue con los atributos (RECALL_ON_DATA_ACCESS se ve igual)."""
    if not es_windows():
        return False
    try:
        import ctypes
        fn = ctypes.windll.ntdll.RtlSetProcessPlaceholderCompatibilityMode   # type: ignore[attr-defined]
        fn.restype = ctypes.c_byte
        fn.argtypes = [ctypes.c_byte]
        return fn(PHCM_EXPOSE_PLACEHOLDERS) >= 0
    except Exception:  # noqa: BLE001 — AttributeError / OSError / ValueError
        return False


def raices_onedrive() -> List[str]:
    """Raíces de sincronización de esta cuenta de Windows: variables
    OneDrive* + registro (UserFolder de cada cuenta, bibliotecas de SharePoint
    en `Tenants\\<tenant>` — los NOMBRES de los valores son las carpetas — y
    `ScopeIdToMountPointPathCache`). Vacío fuera de Windows; nunca tira."""
    raices: List[str] = []
    for var in _ENV_RAICES:
        v = (os.environ.get(var) or "").strip()
        if v:
            raices.append(v)
    if not es_windows():
        return raices
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return raices
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _REG_ACCOUNTS) as cuentas:
            for i in range(64):
                try:
                    nombre = winreg.EnumKey(cuentas, i)
                except OSError:
                    break
                with winreg.OpenKey(cuentas, nombre) as cuenta:
                    try:
                        v, _t = winreg.QueryValueEx(cuenta, "UserFolder")
                        if isinstance(v, str) and v.strip():
                            raices.append(v.strip())
                    except OSError:
                        pass
                    for sub, modo in (("Tenants", "nombres"), ("ScopeIdToMountPointPathCache", "datos")):
                        try:
                            with winreg.OpenKey(cuenta, sub) as k:
                                raices.extend(_valores_reg(winreg, k, modo))
                        except OSError:
                            pass
    except OSError:
        pass
    return raices


def _valores_reg(winreg, key, modo: str) -> List[str]:
    """`Tenants` tiene UNA subclave por tenant cuyos valores se llaman como
    las carpetas locales (modo 'nombres'); `ScopeIdToMountPointPathCache`
    tiene los paths como DATOS (modo 'datos')."""
    out: List[str] = []
    claves = [key]
    if modo == "nombres":
        claves = []
        for i in range(64):
            try:
                sub = winreg.EnumKey(key, i)
            except OSError:
                break
            try:
                claves.append(winreg.OpenKey(key, sub))
            except OSError:
                pass
    for k in claves:
        try:
            for i in range(256):
                try:
                    nombre, dato, _t = winreg.EnumValue(k, i)
                except OSError:
                    break
                v = nombre if modo == "nombres" else dato
                if isinstance(v, str) and len(v) > 3 and v[1:3] == ":\\":
                    out.append(v.strip())
        finally:
            if k is not key:
                try:
                    k.Close()
                except Exception:  # noqa: BLE001
                    pass
    return out


def bajo_raiz(root: Path, raices: Iterable[str]) -> bool:
    """¿`root` está adentro (o es) alguna raíz? Comparación por texto con las
    reglas de Windows (`ntpath`: sin distinguir mayúsculas ni `/` de `\\`),
    para que el test corra en cualquier runner."""
    import ntpath
    r = ntpath.normcase(ntpath.normpath(str(root))).rstrip("\\")
    for raiz in raices:
        z = ntpath.normcase(ntpath.normpath(raiz)).rstrip("\\")
        if z and (r == z or r.startswith(z + "\\")):
            return True
    return False


def _atributos(entry: "os.DirEntry[str]") -> Tuple[int, int, int]:
    """(st_file_attributes, st_reparse_tag, st_size) de una entrada del
    listado, sin seguir el reparse point (en Windows sale del FindFirstFile:
    cero syscalls extra; con follow_symlinks=True un marcador de OneDrive
    obligaría a un stat real por archivo). Fuera de Windows los atributos
    no existen → 0."""
    st = entry.stat(follow_symlinks=False)
    return (getattr(st, "st_file_attributes", 0) or 0,
            getattr(st, "st_reparse_tag", 0) or 0,
            int(getattr(st, "st_size", 0) or 0))


def _mtime(entry: "os.DirEntry[str]") -> Optional[float]:
    """mtime de la entrada (en Windows sale del mismo listado: `DirEntry.stat`
    queda cacheado). None si no se puede."""
    try:
        return float(entry.stat(follow_symlinks=False).st_mtime)
    except OSError:
        return None


def _atributos_de(path: Path) -> Tuple[int, int]:
    """(attrs, tag) de una ruta (la raíz). Nunca tira."""
    try:
        st = os.lstat(path)
    except OSError:
        return 0, 0
    return (getattr(st, "st_file_attributes", 0) or 0, getattr(st, "st_reparse_tag", 0) or 0)


def _es_dir(entry: "os.DirEntry[str]") -> bool:
    """Carpeta real (no symlink ni junction: evita loops). Un marcador de
    OneDrive es reparse point pero NO symlink, así que `is_dir(False)` lo ve."""
    try:
        if entry.is_symlink():
            return False
        es_junction = getattr(entry, "is_junction", None)
        if es_junction is not None and es_junction():
            return False
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def escanear(root: Path, excluir: Iterable[str] = EXCLUIR,
             raices: Optional[Iterable[str]] = None, ahora: Optional[float] = None,
             clasificar_basura: bool = True) -> Escaneo:
    """Recorre `root` (sin las carpetas de `excluir`, por nombre, a cualquier
    nivel) y junta los archivos sin contenido local. `nube` = tag de nube o
    atributo de nube en alguna entrada, o `root` bajo una raíz de OneDrive
    (`raices`; default `raices_onedrive()`). Un listado que falla (permisos,
    OneDrive a medio sincronizar) queda en `errores` y se sigue. Los restos
    de cachés por máquina (`basura_de`, sólo en la raíz y en `data/`) van a
    `basura` — ni a `pendientes` ni a `total` — tengan contenido o no;
    `clasificar_basura=False` (carpetas de DATOS: Delta Bases, Carteras,
    CAFCI) no clasifica nada como basura — ahí no hay cachés de la app y un
    archivo de la biblioteca compartida jamás se borra."""
    excl = frozenset(excluir)
    ahora = time.time() if ahora is None else ahora
    esc = Escaneo(root=root)
    attrs, tag = _atributos_de(root)
    esc.root_fijado = bool(attrs & FILE_ATTRIBUTE_PINNED)
    esc.nube = es_nube(tag) or de_nube(attrs) or bajo_raiz(root, raices_onedrive() if raices is None else raices)
    pila = [root]
    while pila:
        d = pila.pop()
        try:
            with os.scandir(d) as it:
                entradas = list(it)
        except OSError as e:
            esc.errores.append((d, e))
            continue
        # carpeta relativa a la raíz, sólo para la raíz y sus hijas directas
        rel = "" if d == root else (d.name if d.parent == root else None)
        rel = rel if (clasificar_basura and rel in _CARPETAS_CACHE) else None
        for entry in entradas:
            if entry.name in excl:
                if entry.name in CACHES_PY and _es_dir(entry):
                    esc.caches_py.append(Path(entry.path))
                continue
            try:
                attrs, tag, size = _atributos(entry)
            except OSError as e:
                esc.errores.append((Path(entry.path), e))
                continue
            if es_nube(tag) or de_nube(attrs):
                esc.nube = True
            if _es_dir(entry):
                pila.append(Path(entry.path))
                continue
            if rel is not None and _candidato(rel, entry.name):
                mt = _mtime(entry)
                b = basura_de(rel, entry.name, None if mt is None else ahora - mt)
                if b is not None:
                    esc.basura.append(Archivo(Path(entry.path), attrs, tag, size, origen=b[0], motivo=b[1]))
                    continue
            esc.total += 1
            if sin_contenido(attrs):
                esc.pendientes.append(Archivo(Path(entry.path), attrs, tag, size))
    esc.pendientes.sort(key=lambda a: str(a.path).lower())
    return esc


def _leer(path: Path) -> None:
    """Lee el archivo entero: con OneDrive corriendo, eso dispara la bajada
    (el open solo no alcanza — el contenido llega con el ReadFile)."""
    with open(path, "rb") as f:
        while f.read(4 * _MB):
            pass


def hidratar(pendientes: Iterable[Archivo],
             avisar: Optional[Callable[[str], None]] = None,
             progreso: Optional[Callable[[int, int], None]] = None) -> List[Tuple[Archivo, OSError]]:
    """Baja cada pendiente leyéndolo. Devuelve los que no se pudieron leer
    (OneDrive cerrado / pausado / sin red → [Errno 22] en Windows).
    `progreso(i, bytes)` después de cada archivo (i desde 1)."""
    fallos: List[Tuple[Archivo, OSError]] = []
    hechos = 0
    for i, a in enumerate(pendientes, 1):
        try:
            _leer(a.path)
        except OSError as e:
            fallos.append((a, e))
            if avisar:
                avisar(f"x {a.path}: {e}")
        else:
            hechos += a.size
            if avisar:
                avisar(f"  {a.path} ({_kb(a.size)}) ok")
        if progreso:
            progreso(i, hechos)
    return fallos


def borrar_basura(basura: Iterable[Archivo]) -> Tuple[int, int, List[Tuple[Archivo, OSError]]]:
    """Borra los restos de cachés por máquina. Un marcador "sólo en la nube"
    se borra sin bajarlo (y el borrado viaja a SharePoint y a las otras PCs).
    Devuelve (borrados, bytes, fallos); uno que ya no está (lo borró otra PC
    y llegó la sincronización) no cuenta como fallo."""
    n = b = 0
    fallos: List[Tuple[Archivo, OSError]] = []
    for a in basura:
        try:
            os.remove(a.path)
        except FileNotFoundError:
            continue
        except OSError as e:
            fallos.append((a, e))
            continue
        n += 1
        b += a.size
    return n, b, fallos


def prefijo_pycache() -> Optional[str]:
    """El PYTHONPYCACHEPREFIX con el que corre este proceso (None = Python
    escribe los .pyc al lado del código). Parcheable en los tests."""
    return getattr(sys, "pycache_prefix", None)


def borrar_caches_py(dirs: Iterable[Path]) -> Tuple[int, int, int, List[Tuple[Path, OSError]]]:
    """Borra las carpetas de caché de Python (de abajo hacia arriba, sin
    seguir links). Un marcador "sólo en la nube" se borra sin bajarlo.
    Devuelve (carpetas borradas, archivos, bytes, fallos)."""
    n_dirs = n_arch = n_bytes = 0
    fallos: List[Tuple[Path, OSError]] = []
    for d in dirs:
        ok = True
        for raiz, carpetas, archivos in os.walk(d, topdown=False, followlinks=False):
            for a in archivos:
                fp = os.path.join(raiz, a)
                try:
                    tam = os.lstat(fp).st_size
                    os.remove(fp)
                except FileNotFoundError:
                    continue
                except OSError as e:
                    fallos.append((Path(fp), e))
                    ok = False
                    continue
                n_arch += 1
                n_bytes += tam
            for c in carpetas:
                try:
                    os.rmdir(os.path.join(raiz, c))
                except FileNotFoundError:
                    pass
                except OSError as e:
                    fallos.append((Path(raiz) / c, e))
                    ok = False
        try:
            os.rmdir(d)
        except FileNotFoundError:
            pass
        except OSError as e:
            if ok:
                fallos.append((d, e))
            continue
        n_dirs += 1
    return n_dirs, n_arch, n_bytes, fallos


def por_carpeta(archivos: Iterable[Archivo], root: Path) -> List[Tuple[str, int, int]]:
    """[(carpeta de primer nivel, archivos, bytes)] de mayor a menor peso;
    "(raíz)" para los archivos sueltos de la raíz."""
    acc: dict = {}
    for a in archivos:
        try:
            partes = a.path.relative_to(root).parts
        except ValueError:
            partes = a.path.parts
        clave = partes[0] if len(partes) > 1 else "(raíz)"
        n, b = acc.get(clave, (0, 0))
        acc[clave] = (n + 1, b + a.size)
    return sorted(((k, n, b) for k, (n, b) in acc.items()), key=lambda t: (-t[2], t[0]))


def por_origen(basura: Iterable[Archivo]) -> List[Tuple[str, int, int]]:
    """[(caché, archivos, bytes)] de mayor a menor peso."""
    acc: dict = {}
    for a in basura:
        n, b = acc.get(a.origen, (0, 0))
        acc[a.origen] = (n + 1, b + a.size)
    return sorted(((k, n, b) for k, (n, b) in acc.items()), key=lambda t: (-t[2], t[0]))


def _attrib(flags: List[str], patron: str, recursivo: bool,
            run: Callable[..., "subprocess.CompletedProcess[str]"] = subprocess.run) -> Tuple[bool, str]:
    """Un `attrib <flags> <patrón> [/S /D]`. attrib viene con Windows, no pide
    admin y sólo cambia el ChangeTime de NTFS, que git no mira. Best-effort:
    nunca tira (el arranque sigue igual)."""
    # attrib escribe sus mensajes en el code page OEM (cp850: "No se restablece
    # el archivo oculto - …\.git", uno por ruta) y Popen(text=True) a secas los
    # decodifica con el ANSI (cp1252) en modo estricto: una ruta con ü / É
    # tiraba UnicodeDecodeError (ValueError, no OSError) y el .bat leía exit 1
    # con todo ya bajado. `oem` sólo existe en Windows; `replace` nunca tira.
    texto = dict(capture_output=True, text=True, errors="replace",
                 encoding="oem" if es_windows() else "utf-8")
    cmd = ["attrib", *flags, patron] + (["/S", "/D"] if recursivo else [])
    try:
        r = run(cmd, timeout=300 if recursivo else 60, **texto)
    except Exception as e:  # noqa: BLE001 — paso best-effort: nunca aborta el arranque
        return False, str(e)
    if r.returncode == 0:
        return True, ""
    det = ((r.stderr or "") + (r.stdout or "")).strip()
    return False, det or f"attrib devolvió {r.returncode}"


def fijar(root: Path, run: Callable[..., "subprocess.CompletedProcess[str]"] = subprocess.run) -> Tuple[bool, str]:
    """"Mantener siempre en este dispositivo" para la carpeta y TODO lo de
    adentro: `attrib -U +P` sobre la raíz (lo NUEVO que cree el motor
    adentro hereda el pin) y `attrib -U +P <raíz>\\* /S /D` (todo lo que ya
    existe; `/S` sólo recorre lo que matchea el patrón, por eso el `\\*`).
    El `-U` importa: un archivo que OneDrive ya marcó "sólo en la nube"
    (Liberar espacio / Storage Sense) lleva UNPINNED y ese estado propio le
    gana al pin de la carpeta. Desde el 11/11 el pre-flight lo usa sólo para
    subcarpetas acotadas (`fijar_parcial`) o con `ONEDRIVE_PIN_DATOS=todo` /
    `--todo`: fijar una raíz entera obliga a OneDrive a bajar TODO lo que
    cuelga de ella (27 GB de Delta Bases en la PC del desk, 11/11)."""
    # Primero el recursivo y recién después la raíz: `root_fijado` (el pin de
    # la raíz) es lo que decide no volver a fijar en el próximo arranque — si
    # el `/S` vence el timeout o lo corta un Ctrl+C, la raíz queda SIN pin y
    # se reintenta (revisión 04/11: con la raíz fijada primero, lo que attrib
    # no alcanzó quedaba sin pin para siempre y `--listar` decía "fijada").
    ok2, det2 = _attrib(["-U", "+P"], str(root / "*"), True, run)
    if not ok2:
        return False, det2                       # la raíz queda sin pin: se reintenta
    return _attrib(["-U", "+P"], str(root), False, run)


def fijar_parcial(root: Path, carpetas: Iterable[Path], patrones: Iterable[str],
                  run: Callable[..., "subprocess.CompletedProcess[str]"] = subprocess.run) -> Tuple[bool, str]:
    """Pin SELECTIVO (11/11): `carpetas` enteras (recursivo, como `fijar`) y
    los archivos que matchean cada patrón relativo a `root` (sin `/S`: un
    `*` son los archivos de la raíz, `Carteras\\*` los de esa carpeta, un
    nombre exacto ese archivo). La raíz NO se fija: lo que OneDrive cree
    adentro después queda a petición, que es la idea. Devuelve (todo ok,
    detalle de lo que falló)."""
    fallos: List[str] = []
    for c in carpetas:
        ok, det = fijar(c, run)
        if not ok:
            fallos.append(f"{c.name}: {det}")
    for p in patrones:
        ok, det = _attrib(["-U", "+P"], str(root / p), False, run)
        if not ok:
            fallos.append(f"{p}: {det}")
    return not fallos, "; ".join(fallos)


def desfijar(root: Path, run: Callable[..., "subprocess.CompletedProcess[str]"] = subprocess.run) -> Tuple[bool, str]:
    """Saca el pin "Mantener siempre en este dispositivo" de la carpeta y de
    todo lo de adentro (`attrib -P`, sin `+U`): OneDrive deja de bajar lo que
    falta y lo que ya está bajado QUEDA (no se libera espacio acá — Storage
    Sense suelta solo lo que nadie abre en 30 días; a mano: botón derecho >
    "Liberar espacio"). Migración del pin entero que ponía el pre-flight
    hasta el 11/11."""
    ok2, det2 = _attrib(["-P"], str(root / "*"), True, run)
    if not ok2:
        return False, det2                       # la raíz sigue fijada: se reintenta
    return _attrib(["-P"], str(root), False, run)


def fijado_parcial(root: Path, carpetas: Iterable[Path], patrones: Iterable[str]) -> bool:
    """¿El pin selectivo ya está puesto? Cada carpeta lleva PINNED y, por
    patrón, el primer archivo que matchea también (un patrón sin archivos no
    cuenta). Unos pocos stat: decide no repetir `fijar_parcial` en cada
    arranque (la raíz no se fija, así que `root_fijado` ya no sirve de marca)."""
    for c in carpetas:
        if not (_atributos_de(c)[0] & FILE_ATTRIBUTE_PINNED):
            return False
    for p in patrones:
        try:
            f = next((x for x in root.glob(p) if x.is_file()), None)
        except OSError:
            f = None
        if f is not None and not (_atributos_de(f)[0] & FILE_ATTRIBUTE_PINNED):
            return False
    return True


def _kb(n: int) -> str:
    return f"{n / 1024:,.0f} KB".replace(",", ".") if n >= 1024 else f"{n} B"


def _tam(n: int) -> str:
    """Tamaño legible es-AR: B / KB / MB / GB."""
    if n >= 1 << 30:
        return f"{n / (1 << 30):.1f} GB".replace(".", ",")
    if n >= _MB:
        return f"{n / _MB:.1f} MB".replace(".", ",")
    return _kb(n)


def _n(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def _say(msg: str) -> None:
    """print que no muere si stdout está redirigido a un cp1252 pobre."""
    try:
        print(msg)
    except UnicodeEncodeError:
        print(msg.encode("ascii", "replace").decode("ascii"))


def default_root() -> Path:
    return Path(__file__).resolve().parents[2]


# ── Carpetas de DATOS (Delta Bases / Carteras / CAFCI), 04/11 ────────────────
# La PC nueva de un superuser arrancó con la biblioteca "Inversiones -
# Documentos" entera como marcadores: cientos de "no pude leer … [Errno 22]",
# particiones de cierres "Error reading bytes from file", y Posiciones /
# Matriz sin composición (positions / delta_especies guardan el EINVAL en
# `error` sin loguearlo). El pre-flight del código no las miraba. Este modo
# (`--datos`) resuelve las carpetas desde secrets.txt (OMSsecrets + deltapaths,
# stdlib los dos; import tardío: el camino del código sigue sin depender de
# nada), las deja "Mantener siempre en este dispositivo" (lo nuevo que escriba
# el writer de otra PC llega ya bajado y Storage Sense no las vacía) y baja
# AHORA sólo lo que la app necesita al arrancar (`ESENCIALES_DATOS` + los
# últimos vectores CAFCI): el resto (cientos de particiones de cierres, la
# historia CAFCI) lo baja OneDrive en segundo plano gracias al pin, y
# `cierres` reintenta solo cada 60 s. Nunca corta el arranque: la app sabe
# correr sin bases; el .bat sólo avisa.
ESENCIALES_DATOS = frozenset({
    # Carteras → Posiciones / Matriz (services.positions, services.delta_especies)
    "delta_composicion.xlsx", "delta_pn.xlsx", "delta_fondos.txt", "delta - especies.xlsx",
    # Delta Bases → Históricos y el writer (historico_byma / fx_hist / acciones_hist / historico_writer)
    "delta - historico_byma_px_tasas.xlsx", "delta - historico_byma_px_tasas.parquet",
    "delta - historico_byma_px_tasas.parquet.src.json",
    "delta - historico_fx.xlsx", "delta - historico_fx.parquet", "delta - historico_fx.parquet.src.json",
    "delta - historico_acciones.parquet", "base_manifest.json", "huecos_ignorados.json",
})
CAFCI_ULTIMOS = 3            # vectores CAFCI (AAAAMMDD.xlsx) más nuevos que se bajan ya
_VARS_CARPETAS = ("DELTA_HISTORICO_DIR", "DELTA_BASES_DIR", "DELTA_CAFCI_DIR")
_VARS_ARCHIVOS = ("DELTA_CAFCI_PATH", "DELTA_ESPECIES_PATH", "DELTA_COMPOSICION_PATH", "DELTA_PN_PATH",
                  "DELTA_FONDOS_PATH", "DELTA_HISTORICO_PATH")


def carpetas_datos_detalle() -> List[Tuple[str, Path, List[Path]]]:
    """[(etiqueta, carpeta, subcarpetas de datos adentro)] que la app lee,
    resueltas desde secrets.txt como lo hace la app (`OMSsecrets.load` +
    `deltapaths`), sin duplicados: una carpeta contenida en otra de la lista
    (Carteras vive adentro de Delta Bases) se recorre una vez y queda como
    subcarpeta de la que la contiene — el pin selectivo la fija aparte. Sólo
    las que existen."""
    raiz = default_root()
    if str(raiz) not in sys.path:
        sys.path.insert(0, str(raiz))
    try:
        import OMSsecrets                                   # noqa: WPS433 — raíz del repo, stdlib
        OMSsecrets.load()
        from backend.services import deltapaths            # stdlib puro
    except Exception as e:  # noqa: BLE001 — sin secrets.txt / sin backend: no hay carpetas
        _say(f"[onedrive] ! no pude resolver las carpetas de datos ({type(e).__name__}: {e})")
        return []
    cand: List[Tuple[str, str]] = []
    hist = deltapaths.historico_dir()
    if hist:
        cand.append(("Delta Bases", hist))
    for var in _VARS_CARPETAS:
        d = deltapaths.expand(os.getenv(var), want="dir")
        if d and os.path.isdir(d):
            cand.append((var, d))
    for var in _VARS_ARCHIVOS:
        f = deltapaths.expand(os.getenv(var), want="file")
        if f and os.path.isfile(f):
            cand.append((var, os.path.dirname(f)))
    out: List[Tuple[str, Path, List[Path]]] = []
    for label, d in cand:
        p = Path(d).resolve()
        padre = next((e for e in out if p == e[1] or e[1] in p.parents), None)
        if padre is not None:
            if p != padre[1] and p not in padre[2]:
                padre[2].append(p)                          # subcarpeta de una ya listada
            continue
        hijas: List[Path] = []
        resto: List[Tuple[str, Path, List[Path]]] = []
        for e in out:
            if p in e[1].parents:                           # la nueva contiene a una listada
                hijas.append(e[1])
                hijas.extend(h for h in e[2] if h not in hijas)
            else:
                resto.append(e)
        out = resto + [(label, p, hijas)]
    return out


def carpetas_datos() -> List[Tuple[str, Path]]:
    """[(etiqueta, carpeta)] — `carpetas_datos_detalle` sin las subcarpetas."""
    return [(label, root) for label, root, _h in carpetas_datos_detalle()]


def modo_pin_datos() -> str:
    """`ONEDRIVE_PIN_DATOS` (secrets.txt / entorno): `selectivo` (default,
    11/11: sólo lo que la app lee), `todo` (la carpeta entera, como hasta el
    11/11 — la PC que quiera toda la biblioteca local) o `no` (`0`: ningún
    pin; se baja sólo lo esencial y el resto a petición)."""
    v = (os.getenv("ONEDRIVE_PIN_DATOS") or "").strip().lower()
    if v in ("0", "no", "off", "false"):
        return "no"
    if v in ("todo", "2", "all", "entera"):
        return "todo"
    return "selectivo"


def es_carpeta_cafci(label: str, root: Path) -> bool:
    """La carpeta de vectores CAFCI (un `AAAAMMDD.xlsx` por día, años de
    historia): por la variable que la trajo o, resuelta de otro modo, por
    su contenido (la mayoría de los xlsx con nombre de fecha)."""
    if "CAFCI" in label.upper():
        return True
    try:
        xlsx = [p for p in root.iterdir() if p.suffix.lower() == ".xlsx"]
    except OSError:
        return False
    fechas = [p for p in xlsx if p.stem.isdigit() and len(p.stem) == 8]
    return len(xlsx) >= 10 and len(fechas) * 2 >= len(xlsx)


def plan_pin(label: str, root: Path, hijas: Iterable[Path]) -> Optional[Tuple[List[Path], List[str]]]:
    """Qué fijar de una carpeta de datos en modo selectivo: (carpetas
    enteras, patrones relativos a `root`). Delta Bases → los archivos de la
    raíz (bases px/tasas + espejo + firma, FX, Especies, Fondos, manifiesto,
    huecos), `cierres/` entera (una partición por rueda, Históricos las lee
    todas) y los archivos de cada subcarpeta de datos (Carteras: composición
    vigente, PN); nada de los años de exportaciones que viven al lado. La
    carpeta CAFCI no se fija (None): sólo se bajan los `CAFCI_ULTIMOS`
    vectores más nuevos y la historia queda a petición."""
    if es_carpeta_cafci(label, root):
        return None
    carpetas = [root / "cierres"] if (root / "cierres").is_dir() else []
    patrones = ["*"]
    for h in hijas:
        try:
            rel = h.relative_to(root)
        except ValueError:
            continue
        if rel.parts and rel.parts[0] == "cierres":
            continue
        patrones.append(os.path.join(str(rel), "*"))
    return carpetas, patrones


def _describir_plan(plan: Optional[Tuple[List[Path], List[str]]]) -> str:
    if plan is None:
        return "sin fijar (sólo se bajan los vectores más nuevos; la historia queda a petición)"
    carpetas, patrones = plan
    partes = []
    for p in patrones:
        partes.append("archivos de la raíz" if p == "*" else f"archivos de {os.path.dirname(p)}")
    partes.extend(f"{c.name}{os.sep} entera" for c in carpetas)
    return " · ".join(partes)


def _es_vector_cafci(nombre: str) -> bool:
    stem, punto, ext = nombre.rpartition(".")
    return bool(punto) and ext.lower() == "xlsx" and stem.isdigit() and len(stem) == 8


def esenciales(esc: Escaneo) -> List[Archivo]:
    """Los pendientes que el arranque necesita YA: `ESENCIALES_DATOS` por
    nombre (sin distinguir mayúsculas) y, de los `CAFCI_ULTIMOS` vectores
    CAFCI (AAAAMMDD.xlsx) más nuevos DE LA CARPETA, los que falten. El resto
    lo baja OneDrive por el pin.

    Los más nuevos se eligen entre TODOS los vectores (bajados o no), no entre
    los pendientes (15/12): con los tres últimos ya en el disco y la historia
    en la nube —el estado normal de una PC con Archivos a petición— cada
    arranque bajaba tres vectores viejos más que la app no abre."""
    out = [a for a in esc.pendientes if a.path.name.lower() in ESENCIALES_DATOS]
    cafci = sorted((a for a in esc.pendientes if _es_vector_cafci(a.path.name)),
                   key=lambda a: a.path.stem, reverse=True)
    if not cafci:
        return out
    try:
        todos = sorted({Path(n).stem for d in {a.path.parent for a in cafci}
                        for n in os.listdir(d) if _es_vector_cafci(n)}, reverse=True)
    except OSError:
        todos = []                                    # sin listado: el criterio de antes
    if todos:
        nuevos = set(todos[:CAFCI_ULTIMOS])
        out.extend(a for a in cafci if a.path.stem in nuevos)
    else:
        out.extend(cafci[:CAFCI_ULTIMOS])
    return out


def _datos(args) -> int:
    """`--datos`: por cada carpeta de datos, fijar (pin) + bajar lo esencial.
    0 = todo lo esencial está (o no hay carpetas de nube); EXIT_SIN_BAJAR =
    algo esencial sigue sin contenido (el .bat avisa y la app arranca igual)."""
    carpetas = carpetas_datos_detalle()
    say = (lambda m: None) if args.quiet else _say   # noqa: E731
    if not carpetas:
        say("[onedrive] sin carpetas de datos configuradas en secrets.txt: nada que bajar")
        return 0
    modo = "todo" if args.todo else modo_pin_datos()
    exponer_marcadores()
    salida = 0
    for label, root, hijas in carpetas:
        esc = escanear(root, excluir=(), clasificar_basura=False)
        if not esc.nube and not esc.pendientes:
            say(f"[onedrive] {label}: carpeta común ({_n(esc.total)} archivos)")
            continue
        for d, e in esc.errores:
            _say(f"[onedrive] ! no pude listar {d}: {e}")
        ese = esenciales(esc)
        total_b = sum(a.size for a in esc.pendientes)
        plan = plan_pin(label, root, hijas) if modo == "selectivo" else None
        if args.listar:
            if modo == "todo":
                pin = "carpeta fijada entera" if esc.root_fijado else "carpeta SIN fijar (se fija entera)"
            elif modo == "no":
                pin = "sin fijar (ONEDRIVE_PIN_DATOS=0)" + ("; la raíz figura fijada: se destraba" if esc.root_fijado else "")
            else:
                pin = ("fijada ENTERA (pre-flight viejo): se destraba y queda " if esc.root_fijado
                       else ("fijado " if plan and fijado_parcial(root, *plan) else "SIN fijar; se fija ")) + _describir_plan(plan)
            _say(f"[onedrive] {label} ({root}): {_n(len(esc.pendientes))} de {_n(esc.total)} archivos 'sólo en la "
                 f"nube' ({_tam(total_b)}), {_n(len(ese))} esenciales para el arranque; {pin}")
            for a in ese:
                _say(f"[onedrive]   {a.path} ({_kb(a.size)})")
            if esc.pendientes:
                salida = EXIT_SIN_BAJAR
            continue
        # 1) pin. Hasta el 11/11 era la carpeta ENTERA (OneDrive bajaba 27 GB
        #    de Delta Bases y 7 GB de CAFCI a cada PC); ahora sólo lo que la
        #    app lee, y una raíz fijada por el pre-flight viejo se destraba.
        if esc.nube and not args.sin_pin:
            if modo == "todo":
                if not esc.root_fijado:
                    ok, det = fijar(root)
                    if ok:
                        say(f"[onedrive] {label}: carpeta marcada \"Mantener siempre en este dispositivo\" "
                            "(ONEDRIVE_PIN_DATOS=todo) — OneDrive baja el resto en segundo plano")
                    else:
                        _say(f"[onedrive] ! {label}: no pude fijar la carpeta con attrib ({det}); a mano: botón "
                             f"derecho sobre {root.name} > \"Mantener siempre en este dispositivo\"")
            else:
                if esc.root_fijado:
                    ok, det = desfijar(root)
                    if ok:
                        _say(f"[onedrive] {label}: dejo de forzar la bajada de la carpeta entera "
                             f"({_n(esc.total)} archivos; el pre-flight la fijaba hasta el 11/11). Lo ya bajado "
                             "queda en el disco: para recuperar espacio, botón derecho sobre la carpeta > "
                             "\"Liberar espacio\" (OneDrive vuelve a bajar lo que la app lea).")
                    else:
                        _say(f"[onedrive] ! {label}: no pude sacar el pin de la carpeta entera ({det}); a mano: "
                             f"botón derecho sobre {root.name} > destildar \"Mantener siempre en este dispositivo\"")
                if plan is not None and not fijado_parcial(root, *plan):
                    ok, det = fijar_parcial(root, *plan)
                    if ok:
                        say(f"[onedrive] {label}: \"Mantener siempre en este dispositivo\" sólo para lo que la "
                            f"app lee ({_describir_plan(plan)}); el resto queda a petición")
                    else:
                        _say(f"[onedrive] ! {label}: no pude fijar {det}; a mano: botón derecho > "
                             "\"Mantener siempre en este dispositivo\" sobre esos archivos / carpetas")
        # 2) lo esencial, ahora
        if not esc.pendientes:
            say(f"[onedrive] {label}: datos completos en esta PC ({_n(esc.total)} archivos)")
            continue
        # "bajando ahora los 0 que…" / "los 1 que…" (log del desk, 15/12): se dice bien.
        if not ese:
            ahora_txt = "ninguno hace falta para arrancar"
        elif len(ese) == 1:
            ahora_txt = "bajando ahora el único que la app necesita al arrancar…"
        else:
            ahora_txt = f"bajando ahora los {_n(len(ese))} que la app necesita al arrancar…"
        otros = "los otros" if ese else "esos"
        _say(f"[onedrive] {label}: {_n(len(esc.pendientes))} de {_n(esc.total)} archivos están 'sólo en la nube' "
             f"({_tam(total_b)}); {ahora_txt}")
        fallos = hidratar(ese, avisar=lambda m: _say(f"[onedrive] {m}") if m.startswith("x ") else say(f"[onedrive] {m}"))
        if fallos:
            salida = EXIT_SIN_BAJAR
            _say(f"[onedrive] ! {label}: {len(fallos)} archivo(s) esenciales siguen sin contenido — OneDrive no "
                 "los entregó (cerrado, pausado, sin sesión o sin red). La app arranca igual, pero Posiciones / "
                 "Matriz / Históricos van a estar vacíos hasta que OneDrive los baje (después: ↻ en la pestaña).")
        resto = len(esc.pendientes) - len(ese)
        # lo que queda en la nube pesa el total menos lo que se acaba de bajar
        resto_b = max(0, total_b - sum(a.size for a in ese))
        if resto > 0:
            if modo == "todo":
                say(f"[onedrive] {label}: {otros} {_n(resto)} (cierres, historia CAFCI…) los baja OneDrive en "
                    "segundo plano; Históricos los toma solo cuando llegan")
            elif plan is not None:
                say(f"[onedrive] {label}: {otros} {_n(resto)} ({_tam(resto_b)} en total) quedan en la nube; "
                    "OneDrive baja en segundo plano lo fijado (cierres…) y el resto sólo si la app lo lee")
            else:
                say(f"[onedrive] {label}: {otros} {_n(resto)} ({_tam(resto_b)}) quedan en la nube y se bajan "
                    "sólo si la app los lee")
    return salida


# ── Carpeta del código: sólo lo que git versiona (11/11) ─────────────────────
# El clon del desk vive en la biblioteca compartida y al lado del código hay
# de todo (proyecto_cauciones_ml con 312 MB de datasets, exportaciones sueltas
# en la raíz: 470 MB de 562 archivos "sólo en la nube" en la PC del desk, con
# el repo versionado pesando 9,5 MB). Se baja y se fija lo que git versiona
# (`git ls-files`), más lo local que la app lee al arrancar (certs/, data/,
# secrets.txt…). Sin git a mano, una heurística por sufijo y tamaño.
CARPETAS_CODIGO = (".git", ".github", "backend", "tests", "deploy", "scripts", "certs", "data")
SIEMPRE_LOCALES = frozenset({"certs", "data"})                 # no versionadas, las lee el arranque
ARCHIVOS_LOCALES = frozenset({"secrets.txt", "auth_store.json", "oms_audit.jsonl",
                              "bcra_data_backup.json", "ust_backup.json"})
_SUFIJOS_CODIGO = frozenset({".py", ".html", ".js", ".cjs", ".css", ".json", ".jsonl", ".txt", ".md", ".bat",
                             ".command", ".ps1", ".sh", ".ini", ".cfg", ".toml", ".yml", ".yaml", ".csv",
                             ".xlsx", ".svg", ".ico", ".png", ".pem", ".crt", ".key", ".gitignore"})
_MAX_SIN_GIT = 20 << 20                                        # sin git: nada de más de 20 MB
_SIN_GIT_EXCLUIR = frozenset({"proyecto_cauciones_ml"})         # sin git: carpetas que no son la app
_PATRONES_RAIZ_SIN_GIT = ("*.py", "*.bat", "*.command", "*.json", "*.txt", "*.md", "*.ini", ".gitignore", "LICENSE")


@dataclass
class Seleccion:
    necesarios: List[Archivo]
    omitidos: List[Archivo]
    fuente: str                                   # "git" | "heurística"
    carpetas_pin: List[Path]
    patrones_pin: List[str]


def archivos_versionados(root: Path) -> Optional[set]:
    """Rutas relativas (normcase) que git versiona en `root`, o None si no hay
    `.git`, no hay git en el PATH o falló (índice "sólo en la nube", clon
    roto): el que llama cae a la heurística."""
    if not (root / ".git").exists():
        return None
    try:
        r = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, timeout=60)
    except Exception:  # noqa: BLE001 — sin git / timeout: heurística
        return None
    if r.returncode != 0 or not r.stdout:
        return None
    out = set()
    for raw in r.stdout.split(b"\0"):
        if raw:
            out.add(os.path.normcase(str(Path(raw.decode("utf-8", "replace")))))
    return out or None


def seleccion_codigo(esc: Escaneo, root: Path, versionados: Optional[set] = None) -> Seleccion:
    """Qué bajar y qué fijar de la carpeta del código: los pendientes que git
    versiona (+ certs/, data/ y los locales que lee el arranque), o sin git
    los que parecen código (sufijo, ≤ 20 MB, fuera de los proyectos vecinos).
    El pin va por carpetas acotadas (`CARPETAS_CODIGO` que existan) y por los
    archivos de la raíz: nombre por nombre con git, por sufijo sin git."""
    if versionados is None:
        versionados = archivos_versionados(root)
    nec: List[Archivo] = []
    omit: List[Archivo] = []
    for a in esc.pendientes:
        try:
            rel = a.path.relative_to(root)
        except ValueError:
            omit.append(a)
            continue
        primero = rel.parts[0] if rel.parts else ""
        if primero in SIEMPRE_LOCALES or (len(rel.parts) == 1 and rel.name in ARCHIVOS_LOCALES):
            nec.append(a)
        elif versionados is not None:
            (nec if os.path.normcase(str(rel)) in versionados else omit).append(a)
        elif (primero not in _SIN_GIT_EXCLUIR and a.size <= _MAX_SIN_GIT
              and (a.path.suffix.lower() in _SUFIJOS_CODIGO or a.path.name in _SUFIJOS_CODIGO)):
            nec.append(a)
        else:
            omit.append(a)
    carpetas = [root / d for d in CARPETAS_CODIGO if (root / d).is_dir()]
    if versionados is not None:
        raiz = sorted({Path(v).name for v in versionados if os.sep not in v and "/" not in v})
        raiz += sorted(n for n in ARCHIVOS_LOCALES if n not in raiz and (root / n).is_file())
        return Seleccion(nec, omit, "git", carpetas, raiz)
    return Seleccion(nec, omit, "heurística", carpetas, list(_PATRONES_RAIZ_SIN_GIT))


def main(argv: Optional[List[str]] = None) -> int:
    """Lo que corre el .bat. Un Ctrl+C a mitad de la bajada o del borrado
    (15/10: el desk lo cortó con miles de copias bajando) sale sin
    traceback y con 0: cmd igual pregunta "¿Desea terminar el trabajo por
    lotes?" y, si se sigue, la app arranca; lo que faltó lo baja OneDrive
    cuando la app lo lea, la carpeta no se fija y el próximo arranque retoma."""
    try:
        return _main(argv)
    except KeyboardInterrupt:
        _say("[onedrive] cortado con Ctrl+C: sigo sin bajar el resto (OneDrive lo baja cuando la app "
             "lo lea; el próximo arranque retoma)")
        return 0


def _main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Bajar a esta PC los archivos del código que OneDrive "
                                             "dejó 'sólo en la nube' (Archivos a petición)")
    ap.add_argument("--listar", action="store_true", help="sólo informar, sin bajar ni fijar")
    ap.add_argument("--sin-pin", action="store_true", help="bajar sin marcar la carpeta "
                                                           "'Mantener siempre en este dispositivo'")
    ap.add_argument("--carpeta", default="", help="carpeta a revisar (default: la raíz del proyecto)")
    ap.add_argument("--datos", action="store_true",
                    help="las carpetas de DATOS de secrets.txt (Delta Bases / Carteras / CAFCI): fijarlas "
                         "y bajar lo esencial para el arranque; nunca corta la app")
    ap.add_argument("--todo", action="store_true",
                    help="como hasta el 11/11: bajar y fijar la carpeta ENTERA (código: también lo que git "
                         "no versiona; --datos: toda la biblioteca, igual que ONEDRIVE_PIN_DATOS=todo)")
    ap.add_argument("--quiet", action="store_true", help="sólo problemas")
    args = ap.parse_args(argv)

    if not es_windows():
        return 0                                     # sin marcadores fuera de Windows
    if args.datos:
        return _datos(args)

    root = Path(args.carpeta).resolve() if args.carpeta else default_root()
    exponer_marcadores()                             # ver tags y reparse points sin disfraz
    esc = escanear(root)
    say = (lambda m: None) if args.quiet else _say   # noqa: E731

    if not esc.nube and not esc.pendientes:
        return 0                                     # carpeta común (fuera de OneDrive): silencio
    for d, e in esc.errores:
        _say(f"[onedrive] ! no pude listar {d}: {e}")

    basura_pendiente = False                         # quedaron restos sin borrar: no se fija (bajaría todo)
    if esc.basura:
        detalle = " · ".join(f"{o} {_n(n)} ({_tam(b)})" for o, n, b in por_origen(esc.basura))
        if args.listar:
            _say(f"[onedrive] {_n(len(esc.basura))} restos de cachés por PC para borrar "
                 f"({_tam(sum(a.size for a in esc.basura))}): {detalle}")
            for a in esc.basura:
                _say(f"[onedrive]   {a.path} ({_kb(a.size)}, {a.motivo})")
        else:
            if len(esc.basura) > DETALLE_MAX:
                # cada borrado de un marcador pasa por OneDrive: con miles, un rato
                _say(f"[onedrive] borrando {_n(len(esc.basura))} restos de cachés por PC "
                     f"({_tam(sum(a.size for a in esc.basura))}) sin bajarlos…")
            n, b, fallos_b = borrar_basura(esc.basura)
            if n:
                _say(f"[onedrive] borré {_n(n)} restos de cachés por PC ({_tam(b)}, sin bajarlos): {detalle}. "
                     "Eran copias en conflicto que OneDrive dejaba porque cada PC guardaba su estado "
                     "adentro de esta carpeta; ahora ese estado vive en %LOCALAPPDATA%\\bonos. "
                     "Quedan en la papelera de la biblioteca de SharePoint; si OneDrive pregunta por "
                     "los archivos borrados, no hace falta restaurarlos.")
            if fallos_b:
                basura_pendiente = True
                a0, e0 = fallos_b[0]
                _say(f"[onedrive] ! {_n(len(fallos_b))} no se pudieron borrar (p. ej. {a0.path.name}: {e0}); "
                     "no se bajan, la carpeta no se fija todavía (OneDrive los bajaría) y se reintenta "
                     "en el próximo arranque")

    if esc.caches_py:
        if args.listar:
            _say(f"[onedrive] {_n(len(esc.caches_py))} carpetas de caché de Python adentro del clon "
                 f"({'se borran al arrancar' if prefijo_pycache() else 'se borran cuando el launcher use PYTHONPYCACHEPREFIX'})")
        elif prefijo_pycache():
            nd, na, nb, fallos_py = borrar_caches_py(esc.caches_py)
            if na or nd:
                _say(f"[onedrive] borré {_n(nd)} carpetas de caché de Python del código ({_n(na)} archivos, "
                     f"{_tam(nb)}): ahora los .pyc de cada PC van a su carpeta local "
                     f"({prefijo_pycache()}) y no viajan por OneDrive")
            if fallos_py:
                a0, e0 = fallos_py[0]
                _say(f"[onedrive] ! {_n(len(fallos_py))} no se pudieron borrar (p. ej. {a0.name}: {e0}); "
                     "se reintenta en el próximo arranque")

    # Sólo lo que git versiona (+ certs/ data/ secrets): lo demás que vive en
    # la carpeta (proyectos vecinos, exportaciones sueltas) no es la app y
    # queda en la nube (11/11). `--todo` = el comportamiento viejo.
    sel = None if args.todo else seleccion_codigo(esc, root)
    pendientes = esc.pendientes if sel is None else sel.necesarios
    omitidos = [] if sel is None else sel.omitidos
    if omitidos:
        det_om = " · ".join(f"{c} {_n(n)} ({_tam(b)})" for c, n, b in por_carpeta(omitidos, root)[:5])
        say(f"[onedrive] {_n(len(omitidos))} archivos de la carpeta no son del código "
            f"({'git no los versiona' if sel.fuente == 'git' else 'no parecen código'}; "
            f"{_tam(sum(a.size for a in omitidos))}: {det_om}) y quedan en la nube")

    if not pendientes:
        say(f"[onedrive] código completo en esta PC ({esc.total} archivos"
            f"{', carpeta fijada' if esc.root_fijado else ''})")
    else:
        if args.listar:
            _say(f"[onedrive] {len(pendientes)} de {esc.total} archivos del código están 'sólo en la nube':")
            for a in pendientes:
                _say(f"[onedrive]   {a.path} ({_kb(a.size)})")
            return EXIT_SIN_BAJAR
        total_b = sum(a.size for a in pendientes)
        n_pend = len(pendientes)
        _say(f"[onedrive] {_n(n_pend)} de {_n(esc.total)} archivos del código están 'sólo en la nube' "
             f"(Archivos a petición de OneDrive, {_tam(total_b)}): bajándolos…")
        # progreso = `say` (--quiet lo calla); un fallo se ve siempre. Con
        # muchos pendientes: resumen por carpeta y avance cada ~10 %, no una
        # línea por archivo (una carpeta con miles se volvía ilegible).
        detalle = n_pend <= DETALLE_MAX
        progreso = None
        if not detalle:
            for carpeta, n, b in por_carpeta(pendientes, root)[:8]:
                say(f"[onedrive]   {carpeta}: {_n(n)} archivos, {_tam(b)}")
            paso = max(1, -(-n_pend // 10))              # ~10 líneas de avance

            def progreso(i: int, hechos: int) -> None:
                if i % paso == 0 or i == n_pend:
                    say(f"[onedrive]   … {_n(i)}/{_n(n_pend)} ({_tam(hechos)} de {_tam(total_b)})")

        def avisar(m: str) -> None:
            if m.startswith("x "):
                _say(f"[onedrive] {m}")                  # un fallo, siempre
            elif detalle:
                say(f"[onedrive] {m}")                   # "… ok" por archivo, sólo con pocos

        fallos = hidratar(pendientes, avisar=avisar, progreso=progreso)
        if fallos:
            _say(f"[onedrive] {len(fallos)} archivo(s) siguen sin contenido: OneDrive no los entregó "
                 "(cerrado, pausado, sin sesión o sin red). La app no puede arrancar así.")
            return EXIT_SIN_BAJAR
    if esc.nube and esc.errores:
        # una carpeta de la nube que no se pudo listar: lo de adentro no se
        # chequeó ni se bajó — mismo trato que un archivo sin contenido
        _say(f"[onedrive] {len(esc.errores)} carpeta(s) no se pudieron listar: lo que tienen adentro "
             "no se bajó. La app no puede arrancar así.")
        return EXIT_SIN_BAJAR

    if not esc.nube or args.sin_pin or args.listar or basura_pendiente:
        return 0
    if sel is None:                                      # --todo: la carpeta entera, como hasta el 11/11
        if not esc.root_fijado:
            ok, det = fijar(root)
            if ok and not (_atributos_de(root)[0] & FILE_ATTRIBUTE_PINNED):
                # attrib devolvió 0 pero la raíz no muestra el pin: se vuelve a
                # intentar en el próximo arranque (root_fijado sigue en False).
                _say("[onedrive] ! attrib corrió pero la carpeta todavía no figura fijada; "
                     "se reintenta en el próximo arranque")
            elif ok:
                say("[onedrive] carpeta marcada \"Mantener siempre en este dispositivo\" (attrib -U +P): "
                    "lo que llegue con los próximos git pull viene ya bajado")
            else:
                _say(f"[onedrive] ! no pude fijar la carpeta con attrib ({det}); a mano: botón derecho "
                     "sobre la carpeta del código > \"Mantener siempre en este dispositivo\"")
        return 0
    if esc.root_fijado:
        # el pre-flight de hasta el 11/11 fijaba la raíz entera: OneDrive bajaba
        # también lo que no es la app (470 MB en la PC del desk)
        ok, det = desfijar(root)
        if ok:
            _say(f"[onedrive] dejo de forzar la bajada de la carpeta entera (fijada por el arranque viejo): "
                 f"lo que no es la app queda a petición. Lo ya bajado sigue en el disco — para recuperar "
                 f"espacio, botón derecho sobre {root.name} > \"Liberar espacio\".")
        else:
            _say(f"[onedrive] ! no pude sacar el pin de la carpeta entera ({det}); a mano: botón derecho "
                 f"sobre {root.name} > destildar \"Mantener siempre en este dispositivo\"")
    if not fijado_parcial(root, sel.carpetas_pin, sel.patrones_pin):
        ok, det = fijar_parcial(root, sel.carpetas_pin, sel.patrones_pin)
        if ok:
            say("[onedrive] \"Mantener siempre en este dispositivo\" sólo para el código ("
                + ", ".join(c.name for c in sel.carpetas_pin) + " y los archivos de la raíz"
                f"{' que git versiona' if sel.fuente == 'git' else ''}): lo que llegue con los próximos "
                "git pull viene ya bajado; lo demás de la carpeta queda a petición")
        else:
            _say(f"[onedrive] ! no pude fijar {det}; a mano: botón derecho sobre backend/ y tests/ > "
                 "\"Mantener siempre en este dispositivo\"")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
