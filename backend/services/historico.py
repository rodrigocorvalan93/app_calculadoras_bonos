"""Históricos macro (BCRA) — lee bcra_data_backup.json una vez, cacheado.

El json mapea cada variable a un string {fecha_ISO: {col: valor}}
(DataFrame.to_json orient=index). Lo parseamos sin pandas y cacheamos; la
data macro cambia 1x/día, así que releer es explícito (refresh()).

Series: a3500 (FX mayorista), BADLAR, TAMAR, CER, UVA, inflación mensual.
"""
from __future__ import annotations

import itertools
import json
import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

# Los horarios de publicación del BCRA son de Buenos Aires: la comparación va
# en reloj BA explícito, no en el local del server (deployado en UTC, los slots
# 11:00/15:30 caían 08:00/12:30 BA — antes de que el BCRA publique — y el riel
# servía macro de ayer todo el día). Mismo criterio que dolares._TZ_BA.
_TZ_BA = ZoneInfo("America/Argentina/Buenos_Aires")

logger = logging.getLogger("backend.historico")

REPO_ROOT = Path(__file__).resolve().parents[2]

# La data macro del BCRA cambia ~1x/día. NO se re-lee en cada request (el riel
# pega cada 15s): sólo se re-lee el backup al cruzar estos horarios (hora local),
# que es cuando se actualiza el archivo. Como mucho 2 re-lecturas por día.
_MACRO_REFRESH_TIMES = ((11, 0), (15, 30))
_macro_slot: Optional[Tuple[Any, int]] = None

# key del json → (columna interna, label de display)
_SERIES_META: Dict[str, Tuple[str, str]] = {
    "a3500": ("tca3500", "A3500 · FX mayorista"),
    "badlar": ("BADLAR", "BADLAR (%)"),
    "tamar": ("TAMAR", "TAMAR (%)"),
    "CER": ("CER", "CER (índice)"),
    "UVA": ("UVA", "UVA ($)"),
    "inflamom": ("inflacionmom", "Inflación mensual (%)"),
}

_lock = threading.Lock()
_cache: Optional[Dict[str, Any]] = None
# Versión de carga (monótona): key de los memos derivados (/historicos/data).
# id(dict) no sirve: CPython reusa direcciones.
_load_ver = itertools.count(1)


def _json_path() -> str:
    env = os.getenv("BCRA_BACKUP_PATH")
    if env:
        env = os.path.expandvars(os.path.expanduser(env))
        if os.path.isfile(env):
            return env
    return str(REPO_ROOT / "bcra_data_backup.json")


def _load() -> Dict[str, Any]:
    out: Dict[str, Any] = {"loaded": False, "error": None, "series": {}, "path": None}
    path = _json_path()
    out["path"] = path
    if not os.path.isfile(path):
        out["error"] = f"No se encontró {path}"
        return out
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"Error leyendo bcra_data_backup.json: {exc}"
        return out

    series: Dict[str, Dict[str, Any]] = {}
    for key, (col, label) in _SERIES_META.items():
        s = raw.get(key)
        if not s:
            continue
        try:
            inner = json.loads(s) if isinstance(s, str) else s
        except (ValueError, TypeError):
            continue
        if not isinstance(inner, dict):
            continue
        pts: List[Tuple[str, float]] = []
        for dstr, rec in inner.items():
            v = rec.get(col) if isinstance(rec, dict) else rec
            if v is None:
                continue
            try:
                val = float(v)
            except (TypeError, ValueError):
                continue
            pts.append((str(dstr)[:10], val))   # 'YYYY-MM-DD'
        pts.sort(key=lambda p: p[0])
        if pts:
            series[key] = {"label": label, "points": pts}
    out["series"] = series
    out["loaded"] = bool(series)
    out["ver"] = next(_load_ver)
    if not series:
        out["error"] = out["error"] or "Sin series macro en el json."
    logger.info("[historico] %d series macro cargadas", len(series))
    return out


def ensure_loaded() -> Dict[str, Any]:
    """Fast path SIN lock cuando ya está cargado (lectura de referencia,
    atómica por el GIL): los lectores viven en el event loop (riel del dólar
    en todas las pestañas) y tomar el lock incondicionalmente los dejaba
    esperando los ~50 ms de un refresh() en curso — anulando el executor del
    macro_maybe_refresh. Mismo patrón que historico_byma.ensure_loaded."""
    global _cache
    c = _cache
    if c is not None:
        return c
    with _lock:
        if _cache is None:
            _cache = _load()
        return _cache


def refresh() -> Dict[str, Any]:
    """Carga FUERA del lock y swap adentro: el lock protege el swap, no los
    ~50 ms de json.load — así un lector concurrente sigue sirviendo la versión
    vieja en vez de bloquearse."""
    global _cache
    nuevo = _load()
    with _lock:
        _cache = nuevo
        return _cache


def status() -> Dict[str, Any]:
    c = ensure_loaded()
    return {"loaded": c["loaded"], "error": c["error"], "path": c["path"], "n": len(c["series"])}


def series_list() -> List[Dict[str, Any]]:
    c = ensure_loaded()
    return [{"key": k, "label": v["label"], "n": len(v["points"])} for k, v in c["series"].items()]


def macro_refresh_pendiente() -> bool:
    """¿`macro_maybe_refresh` tendría algo que hacer ahora? La misma comparación
    de (fecha, horario cruzado) contra `_macro_slot`, sin lock ni I/O: el riel
    del dólar la consulta en el loop y sólo salta al executor cuando es que sí
    (dos veces por día, no en cada tick — auditoría 08/11)."""
    now = datetime.now(_TZ_BA)
    idx = None
    for i, (h, m) in enumerate(_MACRO_REFRESH_TIMES):
        if (now.hour, now.minute) >= (h, m):
            idx = i
    return idx is not None and _macro_slot != (now.date(), idx)


def macro_maybe_refresh() -> None:
    """Re-lee el backup BCRA (barato; NO toca la API del BCRA) sólo cuando se
    cruza un horario programado (11:00 / 15:30 hora de Buenos Aires). Idempotente: dispara
    como mucho 1 re-lectura por horario por día, aunque el riel pegue cada 15s.
    """
    global _macro_slot
    now = datetime.now(_TZ_BA)
    idx = None
    for i, (h, m) in enumerate(_MACRO_REFRESH_TIMES):
        if (now.hour, now.minute) >= (h, m):
            idx = i                                   # último horario ya cruzado hoy
    if idx is None:
        return
    key = (now.date(), idx)
    with _lock:
        if _macro_slot == key:
            return
        _macro_slot = key
    refresh()                                          # fuera del lock (refresh lo toma)


def macro_snapshot() -> List[Dict[str, Any]]:
    """Resumen macro para el riel del dólar: última observación (valor + fecha)
    de cada serie YA cacheada, más 'aplicable' (promedio de los últimos N días
    hábiles, igual que el legacy `indices.py`) para TAMAR/BADLAR.

    Reusa los puntos en memoria → NO hace fetch al BCRA; el riel lo puede pedir
    cada 15s sin costo. La re-lectura del backup la dispara `macro_maybe_refresh`
    (a las 11:00 / 15:30), no esta función — que queda pura (sin side-effects).

    Cada item: {key, label, fmt, value, date, aplicable?}
      fmt = 'pct' (el valor ya viene en %, formatear con ar_pct_pp) |
            'num' (índice/$, formatear con ar_num).
    """
    series = ensure_loaded()["series"]

    def _last(key: str) -> Optional[Tuple[str, float]]:
        s = series.get(key)
        return s["points"][-1] if s and s["points"] else None

    def _tail_mean(key: str, n: int) -> Optional[float]:
        s = series.get(key)
        if not s or not s["points"]:
            return None
        vals = [v for _, v in s["points"][-n:]]
        return sum(vals) / len(vals) if vals else None

    def _ar_date(iso: str) -> str:
        return f"{iso[8:10]}/{iso[5:7]}/{iso[0:4]}" if iso and len(iso) >= 10 else iso

    # (key del json, label, formato, ventana 'aplicable' o None)
    specs = [
        ("tamar", "TAMAR", "pct", 5),
        ("badlar", "BADLAR", "pct", 5),
        ("CER", "CER", "num", None),
        ("UVA", "UVA", "num", None),
        ("inflamom", "Inflación m/m", "pct", None),
    ]
    out: List[Dict[str, Any]] = []
    for key, label, fmt, n in specs:
        p = _last(key)
        if not p:
            continue
        item: Dict[str, Any] = {"key": key.lower(), "label": label, "fmt": fmt,
                                "value": p[1], "date": _ar_date(p[0])}
        if n:
            item["aplicable"] = _tail_mean(key, n)
        out.append(item)
    return out


# ── Series PROYECTADAS (13/11) ───────────────────────────────────────────────
# Las series con las que la app VALÚA (rentafija.inputs: observado + proyección
# vigente de la pestaña Proyecciones / indices.py). No están en el backup del
# BCRA (que guarda sólo lo observado): salen de memoria, memoizadas por el id
# del frame (cambia con cada instalación de proyecciones y con cada refresh de
# índices). key de la vista → (clave en inputs, columna, label, clave observada
# para la fecha de corte).
PROYECTADAS: Dict[str, Tuple[str, str, str, str]] = {
    "cer_proy":      ("cer_proyectado",    "CER",          "CER proyectado",                     "CER"),
    "uva_proy":      ("uva_proyectado",    "UVA",          "UVA proyectado",                     "UVA"),
    "a3500_proy":    ("a3500_proyectado",  "tca3500",      "A3500 proyectado",                   "a3500"),
    "tamar_proy":    ("tamar_proyectado",  "TAMAR",        "TAMAR proyectada (%)",               "tamar"),
    "badlar_proy":   ("badlar_proyectado", "BADLAR",       "BADLAR proyectada (%)",              "badlar"),
    "inflamom_proy": ("inflamom",          "inflacionmom", "Inflación mensual obs. + proy. (%)", "inflamom_observado"),
}
_proy_memo: Dict[str, Tuple[int, List[Tuple[str, float]], Optional[str]]] = {}


def es_proyectada(key: str) -> bool:
    return key in PROYECTADAS


def _puntos_proyectada(key: str) -> Tuple[List[Tuple[str, float]], Optional[str]]:
    """(puntos, corte ISO = última observación) de una serie proyectada, desde
    rentafija.inputs. Memo por id del frame: el armado (11k fechas del CER)
    cuesta ~10 ms y se repite sólo cuando cambió la serie."""
    import rentafija
    from backend.services.proyecciones import _a_date

    ikey, col, _label, obs_key = PROYECTADAS[key]
    df = rentafija.inputs.get(ikey)
    if df is None or not len(df):
        return [], None
    memo = _proy_memo.get(key)
    if memo is not None and memo[0] == id(df):
        return memo[1], memo[2]
    pts: List[Tuple[str, float]] = []
    for ix, v in zip(df.index, df[col].to_numpy()):
        d = _a_date(ix)
        if d is None:
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if fv == fv:
            pts.append((d.isoformat(), fv))
    pts.sort(key=lambda p: p[0])
    corte = None
    obs = rentafija.inputs.get(obs_key)
    if obs is not None and len(obs):
        d = _a_date(obs.index[-1])
        corte = d.isoformat() if d else None
    _proy_memo[key] = (id(df), pts, corte)
    return pts, corte


def series_list_proyectadas() -> List[Dict[str, Any]]:
    return [{"key": k, "label": v[2]} for k, v in PROYECTADAS.items()]


def series_points(key: str, days: Optional[int] = None,
                  desde: Optional[str] = None, hasta: Optional[str] = None) -> Dict[str, Any]:
    """Puntos de una serie. Si se pasan `desde`/`hasta` (ISO 'YYYY-MM-DD') se
    recorta a ese rango exacto (tienen prioridad sobre `days`); si no, `days`
    recorta a los últimos N días calendario desde la última observación. Una
    serie PROYECTADA (`PROYECTADAS`) trae además `corte` (última observación) y
    con `days` muestra `days` hacia atrás Y hacia adelante del corte."""
    if key in PROYECTADAS:
        pts, corte = _puntos_proyectada(key)
        if (desde or hasta) and pts:
            pts = [p for p in pts if (not desde or p[0] >= desde) and (not hasta or p[0] <= hasta)]
        elif days and pts and corte:
            from datetime import date, timedelta
            try:
                c = date.fromisoformat(corte)
                lo, hi = (c - timedelta(days=days)).isoformat(), (c + timedelta(days=days)).isoformat()
                pts = [p for p in pts if lo <= p[0] <= hi]
            except ValueError:
                pass
        return {"label": PROYECTADAS[key][2], "points": pts, "corte": corte}
    c = ensure_loaded()
    s = c["series"].get(key)
    if not s:
        return {"label": "", "points": []}
    pts = s["points"]
    if (desde or hasta) and pts:
        pts = [p for p in pts if (not desde or p[0] >= desde) and (not hasta or p[0] <= hasta)]
    elif days and pts:
        from datetime import date, timedelta
        try:
            cutoff = (date.fromisoformat(pts[-1][0]) - timedelta(days=days)).isoformat()
            pts = [p for p in pts if p[0] >= cutoff]
        except (ValueError, OverflowError):      # días fuera de escala (?days=1e11): toda la serie
            pass
    return {"label": s["label"], "points": pts}
