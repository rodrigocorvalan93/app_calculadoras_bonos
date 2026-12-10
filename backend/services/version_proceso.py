"""Un proceso = una versión (10/12).

La carpeta del código vive en OneDrive: cuando una PC actualiza (`git pull`),
los archivos cambian DEBAJO de las apps que están abiertas en las demás (y en
la propia). El Python de un proceso ya está en memoria, pero las plantillas se
releían del disco en cada pedido y el CSS / JS se servían del disco: una app
abierta quedaba con el Python de una versión y el HTML / CSS / JS de otra. El
10/12 el desk mandó dos capturas de eso — la barra vieja con el JavaScript
nuevo, y al rato la barra nueva sin estilos — y una plantilla nueva que usa
algo que el Python viejo no tiene es directamente un 500 en todas las
pantallas.

Tres piezas, para que un proceso sirva SIEMPRE la versión con la que arrancó y
avise cuándo hay que reiniciarlo:

- **Estáticos en memoria** (`foto_estaticos`): los archivos de `static/` se
  leen una vez al crear la app (860 KB, 20 archivos) y se sirven de ahí; lo
  que cambie en disco después no se ve hasta reiniciar.
- **Plantillas fijas** (`precargar_plantillas`): Jinja sin `auto_reload` y con
  todas las plantillas compiladas al arrancar (128; sin la precarga, una que se
  usa por primera vez a las dos horas se compilaría del disco de ese momento).
- **Vigilante** (`iniciar` / `estado`): un thread compara cada `CADA_S` el
  código en disco (los `.py` de la raíz y de `backend/`, las plantillas y los
  estáticos) con la foto del arranque. Por contenido, no por fecha: OneDrive
  retoca fechas sin cambiar nada. Si cambió, `/salud` y un cartel en cada
  pestaña dicen «la app se actualizó: cerrala y volvé a abrirla».

`OMS_RELOAD=1` (desarrollo con `--reload`) o `APP_VERSION_FIJA=0` vuelven a
leer plantillas y estáticos del disco en cada pedido, como antes. El vigilante
no corre en la suite (no hay lifespan): `estado()` devuelve "sin cambios".

Queda afuera: un módulo de Python que el proceso importa por primera vez
DESPUÉS de que el disco cambió se carga con el código nuevo (los imports
perezosos de `backend/`). Es raro y el cartel de reinicio ya está en pantalla
para ese momento.
"""
from __future__ import annotations

import email.utils
import hashlib
import logging
import mimetypes
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("backend.version")

RAIZ = Path(__file__).resolve().parents[2]
CADA_S = 45.0                     # cada cuánto se mira el disco
_GRACIA_S = 20.0                  # un cambio tiene que durar esto para avisar (una escritura a medias no cuenta)
_SUFIJOS = (".py", ".html", ".js", ".css", ".json", ".svg", ".png", ".ico", ".webmanifest", ".xml", ".txt")   # sin .md: la documentación no pide reinicio
_EXCLUIR_DIRS = {"__pycache__", ".git", ".pytest_cache", ".ruff_cache", "node_modules", "tests", "tools", "docs"}


def congelado() -> bool:
    """¿Este proceso fija plantillas y estáticos al arrancar? Sí, salvo en
    desarrollo (`OMS_RELOAD=1`: uvicorn --reload) o con `APP_VERSION_FIJA=0`."""
    if (os.getenv("OMS_RELOAD") or "").strip() == "1":
        return False
    return (os.getenv("APP_VERSION_FIJA") or "1").strip() != "0"


# ── estáticos en memoria ─────────────────────────────────────────────────────
class Estatico:
    """Un archivo de `static/` tal como estaba al arrancar."""
    __slots__ = ("cuerpo", "tipo", "etag", "modificado")

    def __init__(self, cuerpo: bytes, tipo: str, mtime: float) -> None:
        self.cuerpo = cuerpo
        self.tipo = tipo
        self.etag = '"' + hashlib.md5(cuerpo, usedforsecurity=False).hexdigest() + '"'
        self.modificado = email.utils.formatdate(mtime, usegmt=True)


# Tipos fijos para lo que la app sirve: en Windows `mimetypes` lee el registro
# y hay PCs donde `.js` figura como text/plain; con `X-Content-Type-Options:
# nosniff` el navegador no ejecuta un script servido así.
_TIPOS = {".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css", ".html": "text/html",
          ".json": "application/json", ".webmanifest": "application/manifest+json", ".svg": "image/svg+xml",
          ".png": "image/png", ".ico": "image/vnd.microsoft.icon", ".xml": "application/xml", ".txt": "text/plain",
          ".md": "text/markdown", ".woff2": "font/woff2"}


def _tipo_de(nombre: str) -> str:
    ext = os.path.splitext(nombre)[1].lower()
    tipo = _TIPOS.get(ext) or mimetypes.guess_type(nombre)[0] or "application/octet-stream"
    if tipo.startswith("text/"):          # como Starlette: charset sólo en los text/*
        tipo += "; charset=utf-8"
    return tipo


def foto_estaticos(directorio: Path) -> Dict[str, Estatico]:
    """{ruta relativa con `/`: Estatico} de todo lo que hay bajo `directorio`.
    Un archivo que no se puede leer (marcador de OneDrive sin bajar) queda
    afuera: ese pedido cae al disco como antes."""
    foto: Dict[str, Estatico] = {}
    base = Path(directorio)
    for dirpath, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in _EXCLUIR_DIRS]
        for nombre in files:
            p = Path(dirpath) / nombre
            try:
                cuerpo = p.read_bytes()
                mtime = p.stat().st_mtime
            except OSError:
                continue
            rel = p.relative_to(base).as_posix()
            foto[rel] = Estatico(cuerpo, _tipo_de(nombre), mtime)
    return foto


_estaticos: Dict[str, Estatico] = {}


def publicar_estaticos(foto: Dict[str, Estatico]) -> None:
    """La foto que sirve este proceso (la deja `main.create_app`), para quien
    necesite leer un estático TAL COMO se sirve y no como está en disco."""
    global _estaticos
    _estaticos = foto


def estatico(rel: str) -> Optional[Estatico]:
    return _estaticos.get(rel)


# ── plantillas fijas ─────────────────────────────────────────────────────────
def precargar_plantillas(env: Any, directorio: Path) -> Tuple[int, List[str]]:
    """Compila todas las plantillas ahora, así el proceso no vuelve a leer
    ninguna del disco. (cuántas, errores). Una que no compila no frena nada:
    fallará al usarse, como siempre."""
    n, errores = 0, []
    base = Path(directorio)
    for p in sorted(base.rglob("*.html")):
        nombre = p.relative_to(base).as_posix()
        try:
            env.get_template(nombre)
            n += 1
        except Exception as e:  # noqa: BLE001 — sintaxis rota, archivo ilegible
            errores.append(f"{nombre}: {type(e).__name__}: {e}"[:200])
    return n, errores


# ── vigilante del código en disco ────────────────────────────────────────────
def _archivos(raiz: Path) -> List[Path]:
    """Lo que hace a "la versión" de un proceso: los `.py` de la raíz
    (rentafija, indices, especies…) y todo `backend/` menos tests / tools."""
    out: List[Path] = []
    try:
        out.extend(p for p in raiz.iterdir() if p.is_file() and p.suffix == ".py")
    except OSError:
        pass
    for dirpath, dirs, files in os.walk(raiz / "backend"):
        dirs[:] = [d for d in dirs if d not in _EXCLUIR_DIRS]
        for nombre in files:
            if nombre.endswith(_SUFIJOS):
                out.append(Path(dirpath) / nombre)
    return out


def _huella(p: Path) -> Optional[str]:
    try:
        return hashlib.blake2b(p.read_bytes(), digest_size=12).hexdigest()
    except OSError:
        return None


def tomar_foto(raiz: Path = RAIZ) -> Dict[str, Tuple[int, int, str]]:
    """{ruta relativa: (tamaño, mtime_ns, huella del contenido)}."""
    foto: Dict[str, Tuple[int, int, str]] = {}
    for p in _archivos(raiz):
        try:
            st = p.stat()
        except OSError:
            continue
        h = _huella(p)
        if h is not None:
            foto[p.relative_to(raiz).as_posix()] = (st.st_size, st.st_mtime_ns, h)
    return foto


def comparar(foto: Dict[str, Tuple[int, int, str]], raiz: Path = RAIZ) -> List[str]:
    """Archivos de la foto cuyo CONTENIDO ya no es el del arranque (o que ya
    no están). Barato: sólo se vuelve a leer el que cambió de tamaño o de
    fecha. Los archivos nuevos no cuentan (una copia en conflicto de OneDrive
    o un temporal no son una versión nueva)."""
    cambiados: List[str] = []
    for rel, (tam, mtime_ns, huella) in foto.items():
        p = raiz / rel
        try:
            st = p.stat()
        except OSError:
            cambiados.append(rel)
            continue
        if st.st_size == tam and st.st_mtime_ns == mtime_ns:
            continue
        if st.st_size != tam:
            cambiados.append(rel)
            continue
        h = _huella(p)                # None = no se pudo leer AHORA (OneDrive lo tiene tomado): no prueba un cambio
        if h is not None and h != huella:
            cambiados.append(rel)
    return cambiados


_estado: Dict[str, Any] = {"activo": False, "desde": None, "archivos": [], "visto": None, "arranque": None}
_hilo: Optional[threading.Thread] = None
_parar = threading.Event()


def estado() -> Dict[str, Any]:
    """{activo, cambio, desde (epoch del primer aviso), n, ejemplos, arranque}.
    Lecturas de memoria: lo piden `/market/health` (cada 15 s por pestaña) y
    `/salud`."""
    e = _estado
    archivos = list(e["archivos"])
    return {"activo": bool(e["activo"]), "cambio": bool(e["desde"]), "desde": e["desde"],
            "n": len(archivos), "ejemplos": archivos[:5], "arranque": e["arranque"]}


def _una_vuelta(foto: Dict[str, Tuple[int, int, str]], raiz: Path, ahora: Callable[[], float] = time.time) -> None:
    """Una pasada del vigilante. Un cambio se avisa recién cuando se lo ve en
    dos pasadas separadas por `_GRACIA_S` (OneDrive escribiendo un archivo a
    medias, o un `git pull` por la mitad); si el disco vuelve a ser el del
    arranque, el aviso se retira."""
    cambiados = comparar(foto, raiz)
    e = _estado
    if not cambiados:
        if e["desde"]:
            logger.info("[version] el código en disco volvió a ser el de esta app: se retira el aviso de reinicio")
        e["visto"], e["desde"], e["archivos"] = None, None, []
        return
    t = ahora()
    if e["visto"] is None:
        e["visto"] = t
    e["archivos"] = cambiados
    if e["desde"] is None and t - e["visto"] >= _GRACIA_S:
        e["desde"] = t
        logger.warning("[version] el código en disco cambió (%d archivo(s): %s%s): esta app sigue con la versión "
                       "con la que arrancó. Para tomar la nueva, cerrala y volvé a abrirla.",
                       len(cambiados), ", ".join(cambiados[:4]), " …" if len(cambiados) > 4 else "")


def _loop(raiz: Path) -> None:
    from backend.services import latido
    try:
        foto = tomar_foto(raiz)
    except Exception:  # noqa: BLE001 — sin foto no hay vigilante, y no pasa nada
        logger.debug("[version] no pude tomar la foto del código", exc_info=True)
        latido.apagar("version", "no se pudo leer el código al arrancar")
        return
    _estado["activo"] = True
    while not _parar.wait(CADA_S):
        latido.marcar("version", CADA_S)
        try:
            _una_vuelta(foto, raiz)
        except Exception:  # noqa: BLE001 — una vuelta fallida no mata el vigilante
            logger.debug("[version] vuelta fallida", exc_info=True)


def iniciar(raiz: Path = RAIZ) -> None:
    """Toma la foto del código (en el thread: ~50 ms de lectura) y arranca el
    vigilante. Lo llama el lifespan al EMPEZAR el arranque: la foto tiene que
    ser la del código que este proceso cargó. Idempotente."""
    global _hilo
    if _hilo is not None and _hilo.is_alive():
        return
    _parar.clear()
    _estado.update(activo=False, desde=None, archivos=[], visto=None, arranque=time.time())
    _hilo = threading.Thread(target=_loop, args=(raiz,), name="version-proceso", daemon=True)
    _hilo.start()


def parar() -> None:
    _parar.set()
    _estado["activo"] = False


def _reset_para_tests() -> None:
    _estado.update(activo=False, desde=None, archivos=[], visto=None, arranque=None)


def nombres_cortos(rutas: Iterable[str], tope: int = 3) -> str:
    """"app.js, base.html y 12 más" para el texto de /salud."""
    rutas = list(rutas)
    cortos = [r.rsplit("/", 1)[-1] for r in rutas[:tope]]
    resto = len(rutas) - len(cortos)
    return ", ".join(cortos) + (f" y {resto} más" if resto > 0 else "")
