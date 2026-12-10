"""Specs de instrumento (lámina mínima / tick / límites) — REST cacheado.

`rest/instruments/detail?marketId=ROFX&symbol=<symbol>` devuelve el
instrumento; sus specs son estáticas, así que se cachean por símbolo (para
toda la sesión). Usa el cliente REST autenticado del WS (cookies del login).
Failure-silent: si el broker no está logueado o el campo no viene, None.
"""
from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from backend.config import settings

_lock = threading.Lock()
_cache: Dict[str, Optional[Dict[str, Any]]] = {}
# Contexto (host + versión de sesión del broker) al que pertenecen las
# entradas: un hot-swap de /conexion o un re-login las invalida — los specs
# y sobre todo los NEGATIVOS del broker anterior no valen para el nuevo.
_cache_ctx: Optional[Tuple[str, int]] = None
# El símbolo lo arma el usuario (libro de Mercado, ticket de Órdenes mientras
# tipea): sin tope, cada string nuevo era un REST al broker + una entrada
# para siempre. Con tope, al llenarse se descarta la mitad más vieja.
_MAX_CACHE = 4096
# Fallo de transporte / sesión del REST (≠ "el broker respondió que no
# existe", que es permanente): símbolo → monotonic hasta el que no se
# reintenta. Y los pedidos en vuelo, uno por (contexto, símbolo).
_NEG_TTL_S = 45.0
_ESPERA_S = 0.5             # tope que un render del libro espera el REST del broker
_fallos: Dict[str, float] = {}
_vuelo: Dict[tuple, tuple] = {}

# Nombres posibles en Primary (defensivo: varían entre versiones).
_LAMINA_KEYS: Tuple[str, ...] = ("minTradeVol", "roundLot", "minLot", "lotSize", "minSize")
_TICK_KEYS: Tuple[str, ...] = ("minPriceIncrement", "tickSize", "priceIncrement")


def _num(d: Dict[str, Any], keys: Tuple[str, ...]) -> Optional[float]:
    for k in keys:
        v = d.get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return None


def _extract(inst: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "lamina": _num(inst, _LAMINA_KEYS),
        "tick": _num(inst, _TICK_KEYS),
        "low_limit": _num(inst, ("lowLimitPrice",)),
        "high_limit": _num(inst, ("highLimitPrice",)),
        "currency": inst.get("currency"),
    }


async def _traer(symbol: str, client: Any, ctx: Tuple[str, int]) -> Optional[Dict[str, Any]]:
    """UN pedido REST del detalle y su resultado al cache (positivo, negativo
    permanente o fallo con vencimiento). Corre como tarea compartida: no se
    cancela aunque el render que la lanzó deje de esperarla."""
    data = None
    try:
        data = await client.get_json(
            "rest/instruments/detail", {"marketId": "ROFX", "symbol": symbol}
        )
    except Exception:  # noqa: BLE001 — failure-silent, como get_json
        data = None
    inst = (data or {}).get("instrument") if isinstance(data, dict) else None
    result = _extract(inst) if isinstance(inst, dict) else None
    with _lock:
        if _cache_ctx != ctx:               # hot-swap / re-login en el medio: no vale para el nuevo
            return result
        # Cachear también el NEGATIVO cuando el broker RESPONDIÓ sin
        # `instrument` (equities/CEDEARs, ONs fuera de ROFX): ese None es
        # permanente para la sesión y antes se re-consultaba por REST en cada
        # miss del seq-cache del book (~1/s con md-update) — un RTT de
        # 20-80 ms por poll.
        if result is not None or isinstance(data, dict):
            if len(_cache) >= _MAX_CACHE:
                for k in list(_cache)[: _MAX_CACHE // 2]:
                    _cache.pop(k, None)
            _cache[symbol] = result
            _fallos.pop(symbol, None)
        else:
            # Fallo de TRANSPORTE / sesión (REST caído, lento, HTML de login):
            # no es permanente, pero tampoco se reintenta en cada render — con
            # el REST roto y el WS vivo eran un GET al broker por segundo y por
            # libro abierto, y el libro tardaba lo que tardara el broker
            # (auditoría 09/12). Se vuelve a probar pasado `_NEG_TTL_S`.
            if len(_fallos) >= _MAX_CACHE:
                for k in list(_fallos)[: _MAX_CACHE // 2]:
                    _fallos.pop(k, None)
            _fallos[symbol] = time.monotonic() + _NEG_TTL_S
    return result


async def detail(symbol: str, espera: Optional[float] = _ESPERA_S) -> Optional[Dict[str, Any]]:
    """Specs del instrumento. En cache → lookup. Si no, UN pedido REST
    compartido por símbolo (N renders simultáneos no mandan N GET) que el
    llamador espera a lo sumo `espera` segundos (None = hasta que termine):
    vencido el tope devuelve None y el pedido sigue de fondo, así el próximo
    render lo encuentra en el cache. Un fallo de transporte / sesión no se
    reintenta hasta `_NEG_TTL_S`."""
    global _cache_ctx
    if not symbol:
        return None
    from backend.services import primary_ws
    from backend.services.primary_ws import get_ws_client

    client = get_ws_client()
    ctx = (client.base_url, primary_ws.context_version())
    if not getattr(client, "authenticated", True):
        return None                          # sin sesión no hay a quién preguntar (ni fallo que recordar)
    with _lock:
        if _cache_ctx != ctx:
            _cache.clear()
            _fallos.clear()
            _cache_ctx = ctx
        if symbol in _cache:
            return _cache[symbol]
        hasta = _fallos.get(symbol)
        if hasta is not None:
            if time.monotonic() < hasta:
                return None
            _fallos.pop(symbol, None)

    loop = asyncio.get_running_loop()
    k = (ctx, symbol)
    ent = _vuelo.get(k)
    if ent is None or ent[0] is not loop or ent[1].done():
        tarea = loop.create_task(_traer(symbol, client, ctx), name="instruments_detail")
        ent = (loop, tarea)
        _vuelo[k] = ent
        tarea.add_done_callback(lambda t, k=k, ent=ent: _fin_vuelo(k, ent, t))
    tarea = ent[1]
    if espera is None:
        return await asyncio.shield(tarea)
    done, _pend = await asyncio.wait({tarea}, timeout=max(0.0, float(espera)))
    if not done:
        return None                          # sigue de fondo y deja el resultado en el cache
    try:
        return tarea.result()
    except Exception:  # noqa: BLE001
        return None


def _fin_vuelo(k: tuple, ent: tuple, tarea: "asyncio.Task") -> None:
    if _vuelo.get(k) is ent:
        _vuelo.pop(k, None)
    if not tarea.cancelled():
        tarea.exception()                    # consumida: sin "exception was never retrieved"


# ── Universo de instrumentos del broker (validación de símbolo pre-trade) ──
# `rest/instruments/all` lista TODOS los instrumentos negociables del broker
# (símbolo + plazo + segmento). Lo usamos para no mandar una orden a un símbolo
# que el broker no tiene —p. ej. una ON que sólo cotiza SENEBI o en otro plazo—:
# así el "Invalid Instrument ... doesn't exist" se convierte en un aviso
# pre-trade accionable con los símbolos/plazos que SÍ existen para ese código.
# El universo es estático en la sesión ⇒ se cachea (por host, para invalidar
# solo con el hot-swap de broker de /conexion). Failure-OPEN: si no se puede
# traer la lista (sin login / error), `valid_symbols` da None y NADIE bloquea.
_sym_lock = threading.Lock()
_sym_cache: Optional[Set[str]] = None
_sym_cache_host: Optional[str] = None


def _instrument_symbol(inst: Any) -> Optional[str]:
    """Símbolo negociable de un instrumento crudo de `rest/instruments/all`
    (defensivo: el símbolo viene anidado en `instrumentId` o plano en `symbol`)."""
    if not isinstance(inst, dict):
        return None
    iid = inst.get("instrumentId")
    if isinstance(iid, dict) and iid.get("symbol"):
        return str(iid["symbol"]).strip()
    s = inst.get("symbol")
    return str(s).strip() if s else None


async def valid_symbols() -> Optional[Set[str]]:
    """Set de símbolos negociables del broker activo, cacheado por sesión/host.
    None si no se pudo traer (sin login / error / vacío) ⇒ el llamador NO debe
    bloquear (fail-open)."""
    global _sym_cache, _sym_cache_host
    from backend.services import primary_ws
    # host + versión de contexto: un re-login (mismo host, otra sesión/cuenta)
    # también invalida el universo cacheado.
    host = (settings.primary_base_url, primary_ws.context_version())
    with _sym_lock:
        if _sym_cache is not None and _sym_cache_host == host:
            return _sym_cache
    from backend.services.primary_ws import get_ws_client

    try:
        data = await get_ws_client().get_json("rest/instruments/all")
    except Exception:  # noqa: BLE001 — fail-open: nunca rompas el envío por esto
        return None
    items = (data or {}).get("instruments") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        return None                         # no cacheamos el fallo: reintenta al próximo login
    syms = {s for s in (_instrument_symbol(it) for it in items) if s}
    if not syms:
        return None
    with _sym_lock:
        _sym_cache, _sym_cache_host = syms, host
    return syms


def match_candidates(symbols: Set[str], code: str, limit: int = 12) -> List[str]:
    """Símbolos del broker cuyo código coincide con `code` (o comparte raíz).
    El código BYMA es el 3er token de `MERV - XMEV - <cod> - <plazo>[ - <seg>]`.
    Primero match EXACTO del código; si no hay, por raíz (4 letras) para sugerir
    series/patas hermanas. Ordenado y acotado a `limit`."""
    from backend.services.symbols import calc_to_md_code

    base = calc_to_md_code(code).strip().upper()
    if not base:
        return []
    stem = base[:4]
    exact: List[str] = []
    prefix: List[str] = []
    for s in symbols:
        toks = [t.strip().upper() for t in s.split(" - ")]
        cod = toks[2] if len(toks) >= 3 and toks[0] == "MERV" else (toks[0] if toks else "")
        if cod == base:
            exact.append(s)
        elif stem and cod.startswith(stem):
            prefix.append(s)
    return sorted(set(exact or prefix))[:limit]


async def resolve(code: str, symbol: str) -> Dict[str, Any]:
    """¿El broker tiene `symbol` en su universo? Devuelve
    {checked, exists, symbol, candidates}. `checked=False` ⇒ no se pudo
    verificar (sin lista) ⇒ el llamador no debe bloquear (fail-open)."""
    syms = await valid_symbols()
    if syms is None:
        return {"checked": False, "exists": False, "symbol": symbol, "candidates": []}
    exists = symbol in syms
    cands = [] if exists else match_candidates(syms, code)
    return {"checked": True, "exists": exists, "symbol": symbol, "candidates": cands}
