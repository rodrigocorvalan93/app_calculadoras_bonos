"""MAE Market Data (A3 Mercados) — fuente OTC/SIOPEL para cauciones, repo y
renta fija, complementaria al book de BYMA.

Mismo patrón que el snapshot de forex (`indices.fetch_mae_forex_snapshot`):
un poller en background refresca snapshots en memoria; el path de request
SÓLO lee de cache → cumple el target sub-50 ms y nunca pega a la API. Sin
`MAE_API_KEY` (o si la API falla) degrada a vacío y la app sigue andando.

La API es REST paginada (`pageNumber` + header `x-pagination`); cada fila es
una `EntidadCotizacion` (renta fija/cauciones) o `Repo`. OJO: renta fija trae
último/cierre/mín/máx/volumen/variación pero **NO** bid/offer/profundidad —
es cinta + volumen, complementaria al libro de BYMA (no lo reemplaza).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from backend.services import latido
from backend.services.fuente_externa import Fuente, lapso, motivo_de, motivo_http, proxima_espera

logger = logging.getLogger("backend.mae")

_API_BASE = "https://api.mae.com.ar/MarketData/v1/mercado"
_TIMEOUT = 4
_MAX_PAGES = 25            # tope defensivo de paginación
_TTL = 20.0                # cada cuánto se refresca el snapshot (s)
# "Fresco" para /salud = el último refresh SANO es de hace menos que esto. Era
# `_TTL` contra un `ts` que se pisaba también cuando MAE no respondía: con MAE
# caído /salud decía "ok · 0 renta fija · snapshot fresco" (log del 15/12) y,
# sano, parpadeaba a "warn" cuando el refresh tardaba más de 20 s.
_FRESCO_S = 75.0
# Un endpoint que falla conserva su último lote bueno este tiempo (un timeout
# suelto no vacía cauciones / renta fija por un ciclo); pasado eso se vacía:
# un precio de hace rato no se muestra como si fuera de ahora.
_GRACIA_S = 90.0
_ESPERA_MAX_S = 60.0       # con MAE sin responder NADA, el sondeo se espacia hasta acá
_ENDPOINTS = (("rentafija", "cotizaciones/rentafija"),
              ("cauciones", "cotizaciones/cauciones"),
              ("repo", "cotizaciones/repo"))

# Moneda MAE (anexo del doc) → leg de la app. X = Dólar Transferencia ≈ cable;
# D = USD (MEP/local); $ y T = pesos. La preferencia es OBLIGATORIA para
# pricing: una fila en otra moneda produce una TIR plausible pero corrida por
# el canje entero (o -100% si es la pesos). Con leg=native la moneda de la
# FICHA manda (USD=cable→X, USB=MEP→D, resto pesos); sin fila en la moneda
# correcta el match devuelve None (el panel muestra "—"), nunca otra moneda.
_LEG_MONEDAS = {"USD": ("X",), "USB": ("D",), "ARS": ("$", "T"), "native": ()}


def _pref_monedas(code: str, leg: str) -> tuple:
    pref = _LEG_MONEDAS.get(leg, ())
    if pref:
        return pref
    from backend.services import pricing  # lazy: evita ciclo de import

    mon = ((pricing.bond_meta(code) or {}).get("moneda") or "").upper()
    return _LEG_MONEDAS.get(mon) or _LEG_MONEDAS["ARS"]

_lock = threading.Lock()
_snap: Dict[str, Any] = {"rentafija": [], "cauciones": [], "repo": [],
                         "by_ticker": {}, "ts": 0.0}
_ok_ts: Dict[str, float] = {}      # último lote bueno por endpoint (epoch)
_ok_total = 0.0                    # último refresh con los TRES endpoints sanos
_caidos: Tuple[str, ...] = ()      # endpoints que fallaron en el último refresh
_fuente = Fuente(logger, "mae", "MAE (renta fija / cauciones / repo)",
                 reintento="se reintenta solo, a lo sumo cada minuto")


def enabled() -> bool:
    return bool(os.getenv("MAE_API_KEY"))


def _num(x: object) -> Optional[float]:
    try:
        v = float(x)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


# ── Fetch (sólo el poller/refresh lo llama; nunca el path de request) ───────

def _traer(path: str, params: Optional[Dict[str, Any]] = None) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Trae TODAS las páginas de un endpoint MAE → (filas, error). `error` es
    None si todas las páginas respondieron; si no, el motivo en palabras (y
    las filas que se alcanzó a traer). Un HTTP que no es 2xx también es error
    (antes cortaba en silencio: una clave vencida dejaba todo vacío sin decir
    nada)."""
    api_key = os.getenv("MAE_API_KEY")
    if not api_key:
        return [], None
    import requests  # lazy: legacy ya lo usa para forex
    headers = {"x-api-key": api_key}
    out: List[Dict[str, Any]] = []
    page = 1
    while page <= _MAX_PAGES:
        q = dict(params or {})
        q["pageNumber"] = page
        try:
            r = requests.get(f"{_API_BASE}/{path}", headers=headers, params=q, timeout=_TIMEOUT)
            if not r.ok:
                return out, motivo_http(int(r.status_code))
            data = r.json()
        except Exception as exc:  # noqa: BLE001
            logger.debug("[mae] %s page %d falló: %s", path, page, exc)
            return out, motivo_de(exc)
        if not isinstance(data, list) or not data:
            break
        out.extend(d for d in data if isinstance(d, dict))
        # Paginación por header x-pagination (Page/TotalPages); si no está, corto.
        total_pages = None
        try:
            xp = r.headers.get("x-pagination")
            if xp:
                total_pages = int(json.loads(xp).get("TotalPages"))
        except Exception:  # noqa: BLE001
            total_pages = None
        if total_pages is None or page >= total_pages:
            break
        page += 1
    return out, None


def _get_all(path: str, params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Las filas de un endpoint MAE ([] si no hay key o falla)."""
    return _traer(path, params)[0]


def _motivo_conjunto(errores: Dict[str, str]) -> str:
    """Un motivo para el aviso: el mismo en los tres endpoints se dice una
    vez; si no, cuál falló con qué."""
    distintos = set(errores.values())
    if len(errores) == len(_ENDPOINTS) and len(distintos) == 1:
        return next(iter(distintos))
    return " · ".join(f"{k}: {v}" for k, v in errores.items())


def refresh() -> bool:
    """Relee los snapshots MAE (sync, blocking). Sólo el poller lo llama.
    True si MAE respondió al menos un endpoint; False si no respondió nada
    (o no hay key): el poller espacia el sondeo con eso."""
    global _ok_total, _caidos
    if not enabled():
        return False
    nuevo: Dict[str, List[Dict[str, Any]]] = {}
    parcial: Dict[str, List[Dict[str, Any]]] = {}
    errores: Dict[str, str] = {}
    for clave, path in _ENDPOINTS:
        filas, err = _traer(path)
        if err is None:
            nuevo[clave] = filas
        else:
            errores[clave] = err
            parcial[clave] = filas           # las páginas que sí llegaron (o nada)
    ahora = time.time()
    with _lock:
        # `cambio` = cambió la RENTA FIJA, que es lo único que usa el match por
        # ticker y por lo tanto la versión `ts`. Hasta el 18/12 subía en cada
        # refresh que respondía (cada 20 s, día y noche, con el mismo contenido)
        # y con cauciones / repo: todas las filas de Mercado e Inicio se
        # re-armaban y se re-renderizaban (tabla de Mercado 6 → 31 ms).
        cambio = False
        for clave, _ in _ENDPOINTS:
            if clave in nuevo:
                if clave == "rentafija" and _snap[clave] != nuevo[clave]:
                    cambio = True
                _snap[clave] = nuevo[clave]
                _ok_ts[clave] = ahora
            elif (ahora - _ok_ts.get(clave, 0.0)) >= _GRACIA_S and _snap[clave] != parcial[clave]:
                # Pasó la gracia: el lote viejo no se muestra como vivo. Queda lo
                # que haya llegado en este intento (las primeras páginas, o nada).
                _snap[clave] = parcial[clave]
                cambio = cambio or clave == "rentafija"
        if cambio:
            # Índice por ticker para el match cross-venue (renta fija).
            by_ticker: Dict[str, List[Dict[str, Any]]] = {}
            for row in _snap["rentafija"]:
                t = str(row.get("ticker") or "").strip().upper()
                if t:
                    by_ticker.setdefault(t, []).append(row)
            _snap["by_ticker"] = by_ticker
            # Versión de los memos que usan el match: SIEMPRE sube cuando el
            # contenido cambia (el reloj de Windows avanza de a ~15 ms: dos
            # lecturas seguidas pueden dar el mismo valor).
            _snap["ts"] = ahora if ahora > _snap["ts"] else _snap["ts"] + 1e-3
        if not errores:
            _ok_total = ahora
        _caidos = tuple(errores)
        n = tuple(len(_snap[c]) for c, _ in _ENDPOINTS)
    resumen = "%d rentafija, %d cauciones, %d repo" % n
    if errores:
        _fuente.fallo(_motivo_conjunto(errores), ahora)
    elif not _fuente.ok(resumen, ahora):
        logger.debug("[mae] snapshot: %s", resumen)    # la rutina de cada 20 s no va a la consola
    return bool(nuevo)


# ── Lectura (path de request: sólo cache en memoria) ────────────────────────

def snapshot_ts() -> float:
    """Timestamp del último snapshot MAE (0.0 si nunca hubo): versión barata
    para los caches que dependen del match cross-venue."""
    with _lock:
        return float(_snap.get("ts") or 0.0)


def status() -> Dict[str, Any]:
    est = _fuente.estado()
    with _lock:
        rf = list(_snap["rentafija"])
        # Sano = sin error ahora y con el último refresh completo reciente. Un
        # snapshot puesto a mano (tests, sin pasar por refresh) cuenta por su `ts`.
        ref = 0.0 if est["error"] else (_ok_total or _snap["ts"])
        base = {"enabled": enabled(), "ts": _snap["ts"],
                "n_rentafija": len(rf), "n_cauciones": len(_snap["cauciones"]),
                "n_repo": len(_snap["repo"]), "fresh": bool(ref) and (time.time() - ref) < _FRESCO_S}
    # Por qué no hay datos, si no los hay (lo leen /salud y /admin · Salud).
    base["error"] = est["error"]
    base["caidos"] = ", ".join(_caidos) if est["error"] else ""      # cuáles; los tres = MAE entero
    base["sin_responder"] = lapso(est["caida_s"]) if est["error"] else None
    base["sin_responder_s"] = round(est["caida_s"]) if est["error"] else 0
    base["fallos"] = est["fallos"]
    base["ultimo_ok"] = _ok_total
    # Qué segmentos manda la API (diagnóstico: si acá no aparece 'CI', el T+0
    # no viene del feed — no es un problema de la app).
    base["plazos_rf"] = sorted({_plazo_norm(r.get("plazo")) for r in rf} - {""})
    # Qué cauciones manda la API, crudas (plazo · moneda · tasa): si acá no hay
    # una de pesos, MAE no la publicó (sin operaciones) — no es que la UI la
    # tire (cauciones_rows no filtra por moneda).
    base["cauciones"] = ", ".join(
        f"{str(r.get('plazo') or '').strip() or '?'} {_moneda_lbl(r.get('moneda') or r.get('monedaCodigo'))} "
        f"{_num(r.get('ultimatasa')) if _num(r.get('ultimatasa')) is not None else _num(r.get('ultimaTasa'))}"
        for r in cauciones_rows_raw()) or "—"
    return base


def cauciones_rows_raw() -> List[Dict[str, Any]]:
    with _lock:
        return list(_snap["cauciones"])


def cauciones_rows() -> List[Dict[str, Any]]:
    """Cauciones normalizadas (tasa/plazo/volumen), ordenadas por plazo.

    `plazo`/`moneda` quedan CRUDOS (consumidos por el snapshot de Excel); se
    agregan `plazo_lbl`/`moneda_lbl` legibles para la UI: la tabla mostraba dos
    filas de 1 día ('001' y '001 D') diferenciadas sólo por una 'D' cruda y sin
    marcar la de pesos → fácil leer la de dólar (1%) como si fuera la de pesos."""
    with _lock:
        raw = list(_snap["cauciones"])
    rows = []
    for r in raw:
        moneda = r.get("moneda") or r.get("monedaCodigo") or "$"
        plazo = str(r.get("plazo") or "").strip()
        rows.append({
            "plazo": plazo,
            "plazo_lbl": _caucion_plazo_lbl(plazo),
            "moneda": moneda,
            "moneda_lbl": _moneda_lbl(moneda),
            "tasa": _num(r.get("ultimatasa")) or _num(r.get("ultimaTasa")),
            "tasa_cierre": _num(r.get("precioCierreAnterior")) or _num(r.get("cierreAyer")),
            "var_pct": _num(r.get("variacion")),
            "volumen": _num(r.get("volumenAcumulado")) or _num(r.get("volumen")),
            "monto": _num(r.get("montoAcumulado")),
            "min": _num(r.get("precioMinimo")), "max": _num(r.get("precioMaximo")),
        })
    rows.sort(key=lambda x: _plazo_key(x["plazo"]))
    return rows


def repo_rows() -> List[Dict[str, Any]]:
    with _lock:
        raw = list(_snap["repo"])
    rows = []
    for r in raw:
        rows.append({
            "rueda": r.get("rueda"), "plazo": str(r.get("plazo") or "").strip(),
            "moneda": r.get("moneda") or "$",
            "tasa_pp": _num(r.get("tasaPP")), "tasa_ult": _num(r.get("ultimaTasa")),
            "tasa_apertura": _num(r.get("tasaApertura")),
            "tasa_min": _num(r.get("tasaMinima")) or _num(r.get("tasaMinimo")),
            "tasa_max": _num(r.get("tasaMaxima")) or _num(r.get("tasaMaximo")),
            "var_pct": _num(r.get("variacion")), "volumen": _num(r.get("volumen")),
            "cant_op": r.get("cantOperaciones"),
        })
    rows.sort(key=lambda x: _plazo_key(x["plazo"]))
    return rows


def _plazo_key(p: str) -> tuple:
    """Ordena plazos tipo '001','003','007' numéricamente; texto al final."""
    try:
        return (0, int(p))
    except (TypeError, ValueError):
        return (1, 0)


def _caucion_plazo_lbl(p: str) -> str:
    """Plazo crudo de caución ('001','007','014') → '1 día' / '7 días'. El
    plazo de una caución ES su cantidad de días. Texto no numérico → crudo."""
    try:
        n = int(p)
    except (TypeError, ValueError):
        return p or ""
    return "1 día" if n == 1 else f"{n} días"


def _moneda_lbl(m: object) -> str:
    """Código de moneda MAE → etiqueta sin ambigüedad. '$'/'T' = pesos (ARS);
    'D' (MEP) / 'X' (cable) = dólar (US$). Antes la de pesos no mostraba nada y
    la de dólar sólo una 'D' cruda → se confundían las dos filas de 1 día."""
    s = ("" if m is None else str(m)).strip().upper()
    if s in ("$", "T", "ARS", "PESOS", "$T", ""):
        return "ARS"
    if s in ("D", "X", "USD", "USB", "DOLAR", "US$"):
        return "US$"
    return s


def _plazo_norm(raw: object) -> str:
    """Plazo MAE crudo → etiqueta de la casa: '000'/'0' → 'CI', '001'/'1' →
    '24hs', '002' → '48hs'. Best-effort con variantes de texto ('CI',
    'CONTADO INMEDIATO', '24HS'); cualquier otra cosa vuelve en mayúsculas."""
    s = ("" if raw is None else str(raw)).strip().upper()   # ojo: 0 es falsy y es CI
    if not s:
        return ""
    try:
        n = int(s)
        return {0: "CI", 1: "24hs", 2: "48hs"}.get(n, f"{n}d")
    except ValueError:
        pass
    if "CI" in s or "INMEDIATO" in s:
        return "CI"
    if "24" in s:
        return "24hs"
    if "48" in s:
        return "48hs"
    return s


def _row_out(best: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "ticker": best.get("ticker"), "segmento": best.get("segmento"),
        "moneda": best.get("moneda"), "plazo": best.get("plazo"),
        "plazo_norm": _plazo_norm(best.get("plazo")),
        "last": _num(best.get("precioUltimo")),
        "close": _num(best.get("precioCierreAnterior")),
        "var_pct": _num(best.get("variacion")),
        "min": _num(best.get("precioMinimo")), "max": _num(best.get("precioMaximo")),
        "volumen": _num(best.get("volumenAcumulado")),   # VN nominal
        "monto": _num(best.get("montoAcumulado")),       # $ operado
    }


def _rows_for(code: str) -> List[Dict[str, Any]]:
    if not code:
        return []
    base = code[:-1].upper() if code[-1:] in ("C", "D") else code.upper()
    with _lock:
        return list(_snap["by_ticker"].get(base, []))


def match(code: str, leg: str = "native", plazo: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Mejor fila MAE de renta fija para un bono nuestro (best-effort).

    Matchea por ticker == código base (sin sufijo C/D); si el `leg` sugiere una
    moneda (cable→X, MEP→D), prioriza esa; si no, la de mayor volumen. Con
    `plazo` ('CI'/'24hs') filtra ESE segmento y devuelve None si no hay fila —
    honesto: antes se aplastaba todo a la fila de mayor volumen (t+1) y pedir
    CI devolvía t+1 en silencio. Devuelve último/var/mín/máx/volumen/monto/
    segmento/moneda — NO trae bid/offer.
    """
    rows = _rows_for(code)
    if plazo:
        target = _plazo_norm(plazo)
        rows = [r for r in rows if _plazo_norm(r.get("plazo")) == target]
    if not rows:
        return None
    # Sólo filas de la moneda del leg/ficha — sin fallback cross-moneda: antes
    # con leg=native (el default) ganaba la fila de MÁS VOLUMEN de cualquier
    # moneda y un GD30C podía pricearse con la fila en pesos (TIR -100%) o la
    # MEP (TIR corrida por el canje).
    pool = [r for r in rows if str(r.get("moneda")) in _pref_monedas(code, leg)]
    if not pool:
        return None
    best = max(pool, key=lambda r: _num(r.get("volumenAcumulado")) or 0.0)
    return _row_out(best)


def match_por_plazo(code: str, leg: str = "native") -> Dict[str, Dict[str, Any]]:
    """Todas las filas MAE del ticker agrupadas por plazo normalizado
    ('CI', '24hs', …), cada una resuelta con la misma preferencia de leg /
    max-volumen que `match`. Alimenta el snapshot de Excel para que
    OMS.QUOTE(...; "CI"; "mae") pueda elegir segmento."""
    rows = _rows_for(code)
    grupos: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        grupos.setdefault(_plazo_norm(r.get("plazo")), []).append(r)
    out: Dict[str, Dict[str, Any]] = {}
    pref = _pref_monedas(code, leg)
    for pl, rs in grupos.items():
        if not pl:
            continue
        pool = [r for r in rs if str(r.get("moneda")) in pref]
        if not pool:   # sin fila en la moneda correcta → sin dato (no cross-moneda)
            continue
        out[pl] = _row_out(max(pool, key=lambda r: _num(r.get("volumenAcumulado")) or 0.0))
    return out


def tickers() -> List[str]:
    """Tickers de renta fija presentes en el snapshot MAE (p. ej. para armar la
    cinta cross-venue completa del snapshot de Excel)."""
    with _lock:
        return list(_snap["by_ticker"].keys())


def volume_for(code: str, leg: str = "native") -> Optional[float]:
    """Volumen MAE (VN nominal) del bono en su leg — para sumar al de BYMA."""
    m = match(code, leg)
    return m["volumen"] if m else None


# ── Poller (background, sólo si hay MAE_API_KEY) ────────────────────────────

class _Poller:
    def __init__(self, interval: float = 20.0) -> None:
        self.interval = interval
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()

    async def _loop(self) -> None:
        espera = self.interval
        while not self._stop.is_set():
            latido.marcar("mae", espera)
            respondio = True
            try:
                respondio = await asyncio.to_thread(refresh)
            except Exception:  # noqa: BLE001
                logger.exception("[mae] poller error")
            # MAE sin responder NADA: el sondeo se espacia (20 → 40 → 60 s) en
            # vez de pegarle tres pedidos cada 20 s; apenas contesta, vuelve.
            espera = proxima_espera(espera, self.interval, bool(respondio), _ESPERA_MAX_S)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=espera)
            except asyncio.TimeoutError:
                pass

    async def start(self) -> None:
        if self._task and not self._task.done():
            return                               # ya corriendo (start doble)
        if not enabled():
            logger.info("[mae] MAE_API_KEY ausente; renta fija/cauciones/repo deshabilitado")
            latido.apagar("mae", "sin MAE_API_KEY")
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop())
        logger.info("[mae] poller iniciado (cada %ss)", self.interval)

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()


_poller: Optional[_Poller] = None


def get_poller() -> _Poller:
    global _poller
    if _poller is None:
        _poller = _Poller()
    return _poller
