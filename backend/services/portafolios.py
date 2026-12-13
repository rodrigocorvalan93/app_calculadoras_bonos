"""Carteras teóricas guardadas — Diseño de Portafolio (13/12).

Cada usuario guarda sus carteras por nombre en `data/portafolios.json`
(compartido por OneDrive como la pizarra: la misma cartera en todas las PCs).
Este módulo sólo persiste: la cartera llega ya saneada por
`services.portafolio.normalizar` y se guarda como JSON (fechas ISO).

    PORTAFOLIOS_PATH=…   archivo (default data/portafolios.json; la suite lo apunta a un tmp)
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from backend.services import portafolio as pf

logger = logging.getLogger("backend.portafolios")

REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_PATH = REPO_ROOT / "data" / "portafolios.json"
_TZ_BA = ZoneInfo("America/Argentina/Buenos_Aires")
_lock = threading.Lock()

MAX_CARTERAS = 60


class PortafoliosError(ValueError):
    """Error apto para mostrarle al usuario."""


def _path() -> Path:
    return Path(os.getenv("PORTAFOLIOS_PATH") or _DEFAULT_PATH)


def _vacio() -> Dict[str, Any]:
    return {"v": 1, "users": {}}


def _sane_cartera(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict) or not isinstance(raw.get("spec"), dict):
        return None
    cid = str(raw.get("id") or "")[:32]
    nombre = pf._txt(raw.get("nombre"))
    if not cid or not nombre:
        return None
    try:
        spec = pf.a_json(pf.normalizar(raw["spec"]))
    except ValueError:
        return None
    return {"id": cid, "nombre": nombre, "actualizada": str(raw.get("actualizada") or "")[:25], "spec": spec}


def _sane_user(raw: Any) -> List[Dict[str, Any]]:
    out = []
    for c in (raw or {}).get("carteras") or [] if isinstance(raw, dict) else []:
        s = _sane_cartera(c)
        if s is not None:
            out.append(s)
    return out[:MAX_CARTERAS]


def _load_all(strict: bool = False) -> Dict[str, Any]:
    """`strict=True` (los que ESCRIBEN): un archivo que existe y no se puede
    leer sube el error en vez de devolver vacío — si no, el guardado que sigue
    pisaría las carteras de los demás con sólo la del que guardó."""
    p = _path()
    if not p.is_file():
        return _vacio()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except OSError:
        if strict:
            raise
        logger.exception("[portafolios] archivo ilegible; arranco vacío")
        return _vacio()
    except ValueError as exc:
        from backend.services.archivos import apartar_corrupto
        dst = apartar_corrupto(p, str(exc))
        if strict and dst is None:
            raise OSError(f"portafolios corrupto y no se pudo apartar: {p}") from exc
        logger.error("[portafolios] archivo corrupto (%s); %s", exc,
                     f"apartado como {dst.name}" if dst else "arranco vacío")
        return _vacio()
    if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
        return _vacio()
    return {"v": 1, "users": {u: {"carteras": _sane_user(e)} for u, e in data["users"].items() if isinstance(u, str)}}


def _write(cur: Dict[str, Any]) -> None:
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def listar(user: str) -> List[Dict[str, Any]]:
    """Las carteras del usuario, la más reciente primero (sin las líneas)."""
    cs = (_load_all()["users"].get(user) or {}).get("carteras") or []
    out = [{"id": c["id"], "nombre": c["nombre"], "actualizada": c["actualizada"],
            "n": sum(1 for l in c["spec"].get("lineas") or [] if l.get("code") or l.get("k") != "m"),
            "base": c["spec"].get("base") or "ARS"} for c in cs]
    out.sort(key=lambda c: c["actualizada"], reverse=True)
    return out


def cargar(user: str, cid: str) -> Optional[Dict[str, Any]]:
    for c in (_load_all()["users"].get(user) or {}).get("carteras") or []:
        if c["id"] == cid:
            return c
    return None


def guardar(user: str, spec: Dict[str, Any], nombre: str, cid: Optional[str] = None) -> Dict[str, Any]:
    """Guarda la cartera (ya saneada). Con `cid` pisa ésa; sin `cid` crea una
    nueva. Dos carteras del mismo usuario no pueden llamarse igual."""
    nombre = pf._txt(nombre)
    if not nombre:
        raise PortafoliosError("Ponele un nombre a la cartera para guardarla.")
    limpio = pf.a_json(dict(spec, nombre=nombre))
    with _lock:
        all_ = _load_all(strict=True)
        ent = all_["users"].setdefault(user, {"carteras": []})
        cs: List[Dict[str, Any]] = ent["carteras"]
        if any(c["nombre"].casefold() == nombre.casefold() and c["id"] != cid for c in cs):
            raise PortafoliosError(f"Ya tenés una cartera que se llama «{nombre}».")
        ahora = datetime.now(_TZ_BA).isoformat(timespec="seconds")
        actual = next((c for c in cs if c["id"] == cid), None) if cid else None
        if actual is None:
            if len(cs) >= MAX_CARTERAS:
                raise PortafoliosError(f"Llegaste al tope de {MAX_CARTERAS} carteras guardadas: borrá alguna.")
            actual = {"id": uuid.uuid4().hex[:12]}
            cs.append(actual)
        actual.update(nombre=nombre, actualizada=ahora, spec=limpio)
        _write(all_)
        return {"id": actual["id"], "nombre": nombre, "actualizada": ahora}


def borrar(user: str, cid: str) -> bool:
    with _lock:
        all_ = _load_all(strict=True)
        cs = (all_["users"].get(user) or {}).get("carteras") or []
        quedan = [c for c in cs if c["id"] != cid]
        if len(quedan) == len(cs):
            return False
        all_["users"][user]["carteras"] = quedan
        _write(all_)
        return True
