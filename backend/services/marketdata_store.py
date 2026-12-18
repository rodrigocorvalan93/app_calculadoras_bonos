"""Thread-safe in-memory store for live market data.

Decoupled from the transport: the WS reader writes into it via
`update_from_md(symbol, marketData_dict)`, REST polling fallbacks could
write too. Routes read from it without touching the broker.

Snapshot fields mirror what the legacy `OMSprices.market_snapshot`
exposes (BI / OF / LA + OP/CL/HI/LO + EV/NV/TV), so we can plug into
the same templates as the legacy app.
"""
from __future__ import annotations

import math
import copy
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Dict, Iterable, List, Optional, Tuple


@dataclass
class MarketSnapshot:
    symbol: str
    bid: Optional[float] = None
    bid_size: Optional[float] = None
    offer: Optional[float] = None
    offer_size: Optional[float] = None
    last: Optional[float] = None
    last_size: Optional[float] = None
    last_ts: Optional[str] = None
    close_ts: Optional[str] = None       # CL.date — fecha del cierre previo
    open: Optional[float] = None
    close: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    volume: Optional[float] = None       # EV — accumulated $ traded
    trade_count: Optional[float] = None  # TV — # of trades today
    nominal: Optional[float] = None      # NV — accumulated nominal
    open_interest: Optional[float] = None  # OI — interés abierto (futuros)
    bids: Optional[List[Dict[str, Any]]] = None    # profundidad BI (hasta 5 niveles)
    offers: Optional[List[Dict[str, Any]]] = None  # profundidad OF (hasta 5 niveles)
    updated_at: float = field(default_factory=time.time)
    seq: int = 0                          # seq global del store en el ÚLTIMO update de este símbolo

    def vwap(self) -> Optional[float]:
        if self.volume and self.nominal and self.nominal != 0:
            return self.volume / self.nominal
        return None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["vwap"] = self.vwap()
        return d


def _finito(v: Any) -> Optional[float]:
    """float FINITO o None. `"nan"` / `"inf"` son strings JSON válidos y
    `float()` los acepta: sin este filtro un NaN entraba al store, pasaba por
    verdadero en los `if last_ref:` del OMS y anulaba la banda de precio y el
    tope de notional (NaN comparado con cualquier cosa da False)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _md_value(v: Any, key: str = "price") -> Optional[float]:
    """Extract `price` / `size` from a Primary marketData field.

    Primary's schema is inconsistent across entries: list-of-dict for
    BI/OF/LA, plain dict sometimes, scalar for OP/HI/LO/EV/NV/TV. Same
    tolerant decoder used by the recorder. Sólo devuelve floats finitos.
    """
    if v is None:
        return None
    if isinstance(v, list):
        if not v:
            return None
        v = v[0]
    if isinstance(v, dict):
        val = v.get(key)
        return _finito(val) if val is not None else None
    if isinstance(v, (int, float)):
        return _finito(v)
    return None


def _depth_levels(raw: Any) -> Optional[List[Dict[str, Any]]]:
    """Normaliza el array BI/OF de Primary a [{price, size}, ...] (book).

    BI/OF llegan como lista de dicts (un dict por nivel) o, a veces, un
    solo dict. Devolvemos None si no hay nada usable para no pisar el book
    sticky con vacío.
    """
    if raw is None:
        return None
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return None
    out: List[Dict[str, Any]] = []
    for lvl in raw:
        if not isinstance(lvl, dict):
            continue
        p = _finito(lvl.get("price"))
        s = _finito(lvl.get("size"))
        if p is not None:
            out.append({"price": p, "size": s})
    return out or None


_SNAP_NUM_FIELDS = ("bid", "bid_size", "offer", "offer_size", "last", "last_size", "open",
                    "close", "high", "low", "volume", "trade_count", "nominal", "open_interest")


def _sanear_snapshot(snap: "MarketSnapshot") -> None:
    """NaN/inf persistidos (json acepta el token NaN) → None; niveles del book
    sin precio finito afuera. Mismo criterio que el ingest en vivo."""
    for f in _SNAP_NUM_FIELDS:
        v = getattr(snap, f, None)
        if v is not None and _finito(v) is None:
            setattr(snap, f, None)
    for f in ("bids", "offers"):
        lv = getattr(snap, f, None)
        if isinstance(lv, list):
            ok = [x for x in lv if isinstance(x, dict) and _finito(x.get("price")) is not None]
            setattr(snap, f, ok or None)


class MarketDataStore:
    def __init__(self) -> None:
        self._data: Dict[str, MarketSnapshot] = {}
        self._lock = threading.Lock()
        self._updates = 0
        self._last_update_at: float = 0.0

    def update_from_md(self, symbol: str, market_data: Dict[str, Any]) -> MarketSnapshot:
        """Merge a Primary `marketData` envelope into the snapshot for `symbol`.

        Only fields that come back with a value overwrite the current
        snapshot — the rest stay sticky, which is what you want for an
        order book + trade tape coming in over a stream.
        """
        now = time.time()
        with self._lock:
            # Copy-on-write: se muta una COPIA y recién al final se publica.
            # get()/get_many() entregan la referencia sin lock y los workers
            # leen campo por campo (pricing, filas): mutando el mismo objeto,
            # una fila podía salir con el `last` nuevo y la `seq` vieja (o al
            # revés) si el tick entraba en el medio. Con COW, quien tiene una
            # referencia ve un snapshot consistente (el anterior).
            prev = self._data.get(symbol)
            snap = copy.copy(prev) if prev is not None else MarketSnapshot(symbol=symbol)
            for entry, attr_price, attr_size in (
                ("BI", "bid", "bid_size"),
                ("OF", "offer", "offer_size"),
                ("LA", "last", "last_size"),
            ):
                raw = market_data.get(entry)
                if raw is None:
                    continue
                p = _md_value(raw, "price")
                s = _md_value(raw, "size")
                if p is not None:
                    setattr(snap, attr_price, p)
                if s is not None:
                    setattr(snap, attr_size, s)
                if entry == "LA":
                    # LA puede venir como dict O lista-de-dicts (igual que _md_value);
                    # antes sólo se leía la fecha del caso dict → con lista el last_ts
                    # quedaba viejo aunque el precio sí actualizara.
                    d = raw[0] if (isinstance(raw, list) and raw) else raw
                    ts = d.get("date") if isinstance(d, dict) else None
                    if ts:
                        snap.last_ts = str(ts)
                if entry == "BI":
                    levels = _depth_levels(raw)
                    if levels:
                        snap.bids = levels
                elif entry == "OF":
                    levels = _depth_levels(raw)
                    if levels:
                        snap.offers = levels

            # IV (Index Value): lo que publica un índice (I.MERVAL) en vez de
            # LA — se mapea a `last` así el tape/equities lo leen igual que a
            # cualquier papel. Bonos/acciones nunca traen IV (no-op).
            iv = market_data.get("IV")
            if iv is not None:
                p = _md_value(iv, "price")
                if p is not None:
                    snap.last = p
                    d = iv[0] if (isinstance(iv, list) and iv) else iv
                    ts = d.get("date") if isinstance(d, dict) else None
                    if ts:
                        snap.last_ts = str(ts)

            for entry, attr in (
                ("OP", "open"),
                ("CL", "close"),
                ("HI", "high"),
                ("LO", "low"),
                ("EV", "volume"),
                ("TV", "trade_count"),
                ("NV", "nominal"),
                ("OI", "open_interest"),
            ):
                raw = market_data.get(entry)
                if raw is None:
                    continue
                v = _md_value(raw, "price") if entry in ("OP", "CL", "HI", "LO") else _md_value(raw, "size")
                if v is None and entry in ("EV", "TV", "NV", "OI"):
                    # Los acumulados suelen venir {"size": …} o escalar, pero
                    # algún gateway los manda como {"price": …} (visto en OI y
                    # en el EV de ROFEX): probamos la otra clave antes de tirar.
                    v = _md_value(raw, "price")
                if v is not None:
                    setattr(snap, attr, v)
                if entry == "CL":
                    # CL puede venir como dict O lista-de-dicts (igual que LA arriba):
                    # con la forma lista, el isinstance(raw, dict) fallaba y close_ts
                    # quedaba viejo/blanco en las filas priceadas por cierre.
                    d = raw[0] if (isinstance(raw, list) and raw) else raw
                    ts = d.get("date") if isinstance(d, dict) else None
                    if ts:
                        snap.close_ts = str(ts)

            snap.updated_at = now
            self._updates += 1
            # seq por símbolo: los paneles por filas piden "lo que cambió desde
            # la seq S" y esto responde en O(filas) sin diffear nada. Se pone
            # ANTES de publicar: un snapshot publicado no se vuelve a tocar
            # (get() lo entrega sin lock y to_persist lo lee fuera del lock).
            snap.seq = self._updates
            self._data[symbol] = snap
            self._last_update_at = now
            return snap

    def get(self, symbol: str) -> Optional[MarketSnapshot]:
        with self._lock:
            return self._data.get(symbol)

    def get_many(self, symbols: Iterable[str]) -> Dict[str, Optional[MarketSnapshot]]:
        with self._lock:
            return {s: self._data.get(s) for s in symbols}

    def symbols(self) -> List[str]:
        with self._lock:
            return sorted(self._data.keys())

    def snapshots(self) -> List[Tuple[str, MarketSnapshot]]:
        """[(símbolo, copia shallow)] de TODO el store — para el cierre completo
        del día. El lock se sostiene sólo para la copia (~µs por símbolo)."""
        with self._lock:
            return [(sym, copy.copy(snap)) for sym, snap in self._data.items()]

    def seq(self) -> int:
        """Secuencia global de updates (monótona). La UI la sondea (~1/s, costo
        ~µs) y sólo re-renderiza los paneles vivos cuando avanzó — así un tick
        llega a pantalla en ~1 s y, sin mercado, no se re-renderiza nada."""
        with self._lock:
            return self._updates

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "symbols": len(self._data),
                "updates": self._updates,
                "last_update_at": self._last_update_at,
                "stale_seconds": time.time() - self._last_update_at if self._last_update_at else None,
            }

    # ── persistencia entre reinicios (ver store_persist) ────────────────
    def to_persist(self) -> Dict[str, Dict[str, Any]]:
        """Estado serializable de todos los snapshots (sin vwap, que es
        derivado). Para volcar a disco y reponer al próximo boot.

        El lock se sostiene sólo para listar las referencias (~0,1 ms con
        2.000 símbolos): los snapshots son copy-on-write (`update_from_md`
        publica uno NUEVO y no vuelve a tocar el publicado), así que se leen
        fuera del lock sin copiarlos. Con un `copy.copy` por símbolo el lock
        global del store quedaba tomado ~3 ms cada 5 min (medido 18/12),
        frenando los ticks del WS y los store.get()/seq() del camino en vivo."""
        with self._lock:
            items = list(self._data.items())
        # `vars()` plano, no `asdict`: los campos son escalares salvo las
        # listas de niveles del libro, que `update_from_md` reemplaza enteras
        # (nunca muta en el lugar) — el JSON que sale es el mismo y el
        # `asdict` recursivo de ~2000 dataclasses costaba 32-37 ms cada 5 min
        # (revisión 22/10), con `gc.collect` encima.
        return {sym: dict(vars(snap)) for sym, snap in items}

    def restore(self, symbols: Dict[str, Any]) -> int:
        """Repone snapshots persistidos SIN bumpear la secuencia: no son
        ticks — la UI no debe flashear ni el dot marcar 'live'; feed_alive
        sigue honesto porque updated_at conserva el timestamp original.
        No pisa símbolos que ya tengan data más nueva (p. ej. si el WS
        conectó antes de que corriera el restore). Devuelve # repuestos."""
        valid = {f.name for f in fields(MarketSnapshot)}
        n = 0
        with self._lock:
            for sym, d in (symbols or {}).items():
                if not isinstance(d, dict):
                    continue
                try:
                    snap = MarketSnapshot(**{k: v for k, v in d.items() if k in valid})
                except (TypeError, ValueError):
                    continue
                snap.symbol = sym
                # La `seq` persistida es del proceso ANTERIOR (p. ej. 800.001)
                # y la global de éste arranca en 0: con ella puesta, el delta
                # de Mercado (`seq de la fila > since`) reenviaba la fila de
                # todo símbolo restaurado en CADA tick hasta que la seq nueva
                # la superara. Un snapshot repuesto no es un tick: seq 0.
                snap.seq = 0
                _sanear_snapshot(snap)
                cur = self._data.get(sym)
                if cur is not None and (cur.updated_at or 0) >= (snap.updated_at or 0):
                    continue
                self._data[sym] = snap
                n += 1
        return n


def orden_anormal(snap: Optional[MarketSnapshot], bid_vn: float, offer_vn: float,
                  ratio: float) -> Optional[Dict[str, Any]]:
    """Nivel del book con un tamaño ANORMAL (mano oficial estilo BCRA: p. ej.
    25.000M VN descansando profundo con 35.000M operados en el día).

    La señal es el TAMAÑO ABSOLUTO del nivel, con piso POR PUNTA — los bids
    son más sensibles que los offers (la mano oficial sostiene comprando).
    Una regla puramente relativa metía ruido: 1.000M sobre 125M operados es
    ratio 8× pero una orden chica. El `ratio` quedó sólo como des-ruidador
    de nombres mega-líquidos: el nivel además debe ser ≥ ratio × NV del día
    (sin NV — pre-apertura — alcanza el piso). Recorre TODOS los niveles
    capturados (suelen estar profundos, no en la punta). Devuelve el nivel
    más grande {lado, price, size, pct_vol} o None. Costo: ≤10 comparaciones
    por bono sobre el book ya en memoria — apto para correr por fila."""
    if snap is None:
        return None
    nv = snap.nominal
    best: Optional[Dict[str, Any]] = None
    for lado, piso, levels in (("compra", bid_vn, snap.bids),
                               ("venta", offer_vn, snap.offers)):
        for lvl in levels or ():
            sz = lvl.get("size")
            if not sz or sz < piso:
                continue
            if nv and nv > 0 and sz < ratio * nv:
                continue
            if best is None or sz > best["size"]:
                best = {"lado": lado, "price": lvl.get("price"), "size": float(sz),
                        "pct_vol": (float(sz) / float(nv)) if nv else None}
    return best


_store: Optional[MarketDataStore] = None
_store_init_lock = threading.Lock()


def get_store() -> MarketDataStore:
    """Singleton con double-checked lock. El init lazy sin lock era una carrera
    real al boot: feed WS, warmup, persistencia y primeras requests arrancan en
    paralelo, y el thread del feed CACHEA la referencia de por vida
    (primary_ws.self.store) — si perdía la carrera, escribía cada tick en un
    store huérfano para siempre y la app quedaba en precios persistidos sin
    ningún error visible."""
    global _store
    if _store is None:
        with _store_init_lock:
            if _store is None:
                _store = MarketDataStore()
    return _store
