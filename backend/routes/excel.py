"""API JSON para el add-in de Excel (tiempo real, reemplazo del feed Reuters).

Diseño:
- El add-in sondea `/excel/v1/seq` (entero plano, ~µs) cada 1 s y sólo cuando
  la secuencia avanzó baja `/excel/v1/snapshot` — el mismo patrón seq→refresh
  que usa la web (static/js/app.js).
- El snapshot se construye UNA vez por ventana de 1 s y se cachean los bytes ya
  serializados (patrón cache_seq, acá para JSON): N libros de Excel conectados
  cuestan 1 build por tick + N lookups de dict — el costo del server no escala
  con la cantidad de usuarios.
- Todo sale de caches en memoria (store del WS, fx, futuros, cauciones, MAE):
  cero I/O en el path de request → target p95 < 50 ms.
- Desde el complemento v29 (10/12) el snapshot viaja POR DIFERENCIAS: el
  add-in manda la base que tiene (`?since=<seq>&ts=<ts>`, los dos campos del
  último snapshot que recibió) y el server responde sólo las filas cuyo
  símbolo cambió después de esa seq, más las secciones chicas que cambiaron
  (ver "Snapshot por diferencias" más abajo). Sin `since` responde el
  snapshot completo de siempre, byte a byte (complementos ≤ v28 en caché).

Auth: token POR USUARIO (header `X-OMS-Token` o `?token=`), habilitado/cortado
por el superuser desde /admin. El gating corre en el middleware auth_guard de
main.py; acá los handlers asumen request ya autenticada. `/excel/manifest.xml`
es público (es el instalador del add-in, no expone datos).
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, FrozenSet, Mapping, Optional, Tuple

from fastapi import APIRouter, Query, Request
from fastapi.responses import PlainTextResponse, Response

from backend.config import settings
from backend.services import (
    bna_fx as bna_fx_svc,
    cauciones as cauciones_svc,
    dolares as dolares_svc,
    futuros as futuros_svc,
    fx as fx_svc,
    historico as historico_svc,
    mae as mae_svc,
    marketdata_store as mds,
)

logger = logging.getLogger("backend.excel")

router = APIRouter(prefix="/excel", tags=["excel"])

# Un build por segundo como máximo aunque la seq avance varias veces adentro
# (los libros sondean a 1 Hz: más frescura que eso no llega a ninguna celda).
_MIN_BUILD_INTERVAL = 1.0
# Con la seq quieta (fuera de rueda) refresca igual cada tanto: SIOPEL/MAE/fx
# no pasan por el store y no bumpean la seq.
_STALE_TTL = 5.0
_MAX_CACHE_ENTRIES = 32     # querys distintas de ?codes= reales son un puñado

# key "" (sin filtro) → la generación vigente (`_Gen`, ver "Snapshot por
# diferencias"); key de `?codes=` → (seq, armado, JSON, gzip).
_cache: Dict[str, Any] = {}
_cache_lock = threading.Lock()
# Un productor por key: `_cache_lock` protege el dict, no el build. Sin esto,
# N libros que llegaban en la misma ventana con la entrada vencida
# reconstruían y serializaban N veces el mismo universo (auditoría E08); con
# 2.000 símbolos son ~30 ms de GIL por build. Los que esperan leen el
# resultado del productor al soltarse el lock (double-check).
_build_locks: Dict[str, threading.Lock] = {}


def _vwap_precio(snap: mds.MarketSnapshot) -> Optional[float]:
    """VWAP en la MISMA escala que el precio de la especie. `snap.vwap()` es
    efectivo ÷ nominal: en una acción ya es el precio, pero en un bono (que
    cotiza cada 100 de VN) sale ÷ 100 — 0,5677 al lado de un último de 56,77
    (decisión del desk, 10/12: corregirlo en el add-in; los cierres guardados
    no se tocan). Se decide por el dato, sin clasificar la especie: si el
    último (o el cierre) está ~100 veces arriba del cociente, va × 100."""
    v = snap.vwap()
    if v is None:
        return None
    ref = snap.last if snap.last else snap.close
    try:
        if ref and v > 0 and 30.0 < float(ref) / v < 300.0:
            return v * 100.0
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    return v


def _q(snap: mds.MarketSnapshot) -> Dict[str, Any]:
    """Snapshot de una especie en dict compacto (sin None: el JSON de ~2k
    símbolos baja a la mitad y Excel trata ausente == sin dato)."""
    d: Dict[str, Any] = {}
    for k, v in (
        ("last", snap.last), ("bid", snap.bid), ("ask", snap.offer),
        ("bid_size", snap.bid_size), ("ask_size", snap.offer_size),
        ("last_size", snap.last_size), ("open", snap.open), ("close", snap.close),
        ("high", snap.high), ("low", snap.low), ("vol", snap.volume),
        ("nominal", snap.nominal), ("trades", snap.trade_count),
        ("vwap", _vwap_precio(snap)), ("last_ts", snap.last_ts), ("close_date", snap.close_ts),
    ):
        if v is not None:
            d[k] = v
    try:
        if snap.last is not None and snap.close:
            d["var"] = snap.last / snap.close - 1.0
    except (TypeError, ZeroDivisionError):
        pass
    return d


def _build(codes: Optional[FrozenSet[str]]) -> Dict[str, Any]:
    """Arma el snapshot completo desde los caches en memoria. Corre a lo sumo
    1 vez/s (ver _snapshot_bytes); el resto de los requests comparten bytes."""
    store = mds.get_store()
    seq = store.seq()
    quotes: Dict[str, Dict[str, Any]] = {}
    extras: Dict[str, Any] = {}
    if codes:
        # Filtro ?codes=: lookup directo de los símbolos pedidos (2 por
        # especie) en vez de recorrer y copiar los ~2k del store para
        # quedarse con un puñado (auditoría: el filtro escalaba con el
        # universo, no con lo pedido). Sin extras: igual que antes.
        from backend.services import symbols as syms
        for code in sorted(codes):
            if code in ("PESOS", "DOLAR"):
                continue
            for plazo in ("CI", "24hs"):
                snap = store.get(syms.md_symbol(code, plazo))
                if snap is not None:
                    quotes.setdefault(code, {})[plazo] = _q(snap)
    else:
        quotes, extras, _n = _quotes_de(store.get_many(store.symbols()))

    out: Dict[str, Any] = {"seq": seq, "ts": time.time(),
                           "quotes": quotes, "extras": extras}
    out.update(_secciones())
    return out


def _clasificar(sym: str) -> Optional[Tuple[Optional[str], str]]:
    """Dónde viaja un símbolo del store en el snapshot: (especie, plazo) → fila
    de `quotes`; (None, símbolo) → `extras` (índices y símbolos crudos no
    estándar); None → no viaja suelto (futuros y cauciones tienen sección
    propia). UNA regla para el snapshot completo y para el delta."""
    if sym.startswith("DLR/"):
        return None                           # futuros: sección propia con tasas
    parts = sym.split(" - ")
    if len(parts) == 4 and parts[0] == "MERV":
        code, plazo = parts[2], parts[3]
        if code in ("PESOS", "DOLAR"):
            return None                       # cauciones: sección propia por plazo
        if plazo in ("CI", "24hs"):
            return code, plazo
    return None, sym


def _quotes_de(snaps: Mapping[str, Optional[mds.MarketSnapshot]],
               desde: Optional[int] = None) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any], int]:
    """(quotes, extras, filas) de un barrido del store. Con `desde`, sólo los
    símbolos cuya seq es MAYOR (los que cambiaron después de esa secuencia):
    cada fila va ENTERA (`_q`), así en el delta reemplaza a la anterior."""
    quotes: Dict[str, Dict[str, Any]] = {}
    extras: Dict[str, Any] = {}
    n = 0
    for sym, snap in snaps.items():
        if snap is None or (desde is not None and snap.seq <= desde):
            continue
        donde = _clasificar(sym)
        if donde is None:
            continue
        n += 1
        code, plazo = donde
        if code is None:
            extras[plazo] = _q(snap)
        else:
            quotes.setdefault(code, {})[plazo] = _q(snap)
    return quotes, extras, n


def _secciones() -> Dict[str, Any]:
    """Secciones chicas del snapshot (fx, mayorista, a3500, bna, macro,
    futuros, cauciones, MAE, salud), en el orden de siempre."""
    out: Dict[str, Any] = {}
    # Secciones livianas (siempre van, con o sin filtro ?codes=). Cada una es
    # failure-silent: un hiccup de una fuente no debe dejar sin datos al resto.
    try:
        f24, fci = fx_svc.get_fx("24hs"), fx_svc.get_fx("CI")
        out["fx"] = {"mep": f24.usb, "ccl": f24.ccl, "canje": f24.canje,
                     "mep_base": f24.usb_base, "ccl_base": f24.ccl_base,
                     "mep_ci": fci.usb, "ccl_ci": fci.ccl}
    except Exception:  # noqa: BLE001
        logger.exception("[excel] fx section failed")
        out["fx"] = {}
    try:
        out["mayorista"] = dolares_svc.official_fx()
    except Exception:  # noqa: BLE001
        logger.exception("[excel] mayorista section failed")
        out["mayorista"] = {}
    try:
        # A3500 OFICIAL (Com. BCRA) con su fecha: =OMS.FX("a3500") / ("a3500_fecha").
        # `mayorista.close` es el cierre anterior del feed (SIOPEL / DLR/SPOT) y
        # NO cambia cuando el BCRA publica el A3500 del día (~15:30): la celda
        # quedaba clavada en el dato de ayer toda la rueda. Sale de la serie en
        # memoria (services.historico), que el warmup relee al publicarse.
        out["a3500"] = dolares_svc.a3500_official()
    except Exception:  # noqa: BLE001
        logger.exception("[excel] a3500 section failed")
        out["a3500"] = {}
    try:
        # Dólar BNA billete / divisa (compra · venta · fecha) para =OMS.FX("bna_…"):
        # lo trae un poller HORARIO en thread de fondo (services.bna_fx); acá
        # sólo se lee memoria. Pedido del desk, sólo para el add-in.
        out["bna"] = bna_fx_svc.snapshot()
    except Exception:  # noqa: BLE001
        logger.exception("[excel] bna section failed")
        out["bna"] = {}
    try:
        # Último dato de cada serie BCRA (valor + fecha) para =OMS.MACRO EN
        # VIVO: la misma `_calc_macro` del batch, así la celda, el botón
        # "Probar" y el riel de la web muestran el mismo número. Cambia 1×/día,
        # pero antes MACRO era una async clásica con memo de 5 min y la celda
        # no se enteraba del refresh de la app hasta tocarla o un Ctrl+Alt+F9.
        out["macro"] = _macro_section()
    except Exception:  # noqa: BLE001
        logger.exception("[excel] macro section failed")
        out["macro"] = {}
    try:
        out["futuros"] = {"may": futuros_svc.rows("may"), "min": futuros_svc.rows("min")}
    except Exception:  # noqa: BLE001
        logger.exception("[excel] futuros section failed")
        out["futuros"] = {}
    try:
        out["cauciones"] = {
            "ARS": cauciones_svc.byma_rows("PESOS", include_close_only=True),
            "USD": cauciones_svc.byma_rows("DOLAR", include_close_only=True),
        }
    except Exception:  # noqa: BLE001
        logger.exception("[excel] cauciones section failed")
        out["cauciones"] = {}
    try:
        if mae_svc.enabled():
            # Fila default (max volumen, compat con hojas viejas) + "plazos":
            # {CI: {...}, 24hs: {...}} para que OMS.QUOTE(...; "CI"; "mae")
            # pueda elegir segmento (antes pedir CI devolvía t+1 en silencio).
            def _mae_row(t: str):
                row = mae_svc.match(t)
                if row is not None:
                    pl = mae_svc.match_por_plazo(t)
                    if pl:
                        row = {**row, "plazos": pl}
                return row
            out["mae"] = {t: _mae_row(t) for t in mae_svc.tickers()}
            out["mae_cauciones"] = mae_svc.cauciones_rows()
    except Exception:  # noqa: BLE001
        logger.exception("[excel] mae section failed")
    try:
        # Sólo viaja cuando hay algo que avisar (broker conectado sin market
        # data → precios posiblemente viejos): el taskpane lo muestra en ámbar.
        # Sin esto Excel repetía el engaño de la web: seq avanzando por MAE y
        # celdas con los precios persistidos de la última rueda buena.
        from backend.services import feed_health
        h = feed_health.snapshot()
        if h.get("warn"):
            out["health"] = {"warn": h["warn"]}
    except Exception:  # noqa: BLE001
        logger.exception("[excel] health section failed")
    return out


def _snapshot_vigente(codes_key: str) -> Optional[Tuple[bytes, Optional[bytes]]]:
    """(body, gzip) cacheados si siguen valiendo (ventana mínima de build o
    misma seq dentro del TTL de quietud); None si hay que reconstruir."""
    cur_seq = mds.get_store().seq()
    now = time.monotonic()
    with _cache_lock:
        ent = _cache.get(codes_key)
    if isinstance(ent, tuple):
        seq_b, at, body, gz = ent
        if (now - at) < _MIN_BUILD_INTERVAL or (seq_b == cur_seq and (now - at) < _STALE_TTL):
            return body, gz
    return None


_GZIP_LEVEL = 5


def _dumps(obj: Any) -> bytes:
    """El JSON compacto de siempre (mismas opciones en el snapshot completo,
    en cada sección suelta y en el delta: los bytes tienen que coincidir)."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")


# ── Snapshot por diferencias (complemento v29, 10/12) ────────────────────────
# El snapshot completo son ~548 KB (48 KB gzip) y casi nada cambia entre dos
# sondeos. El add-in manda la base que tiene — `seq` y `ts` del último snapshot
# que recibió — y recibe sólo lo que cambió desde ahí, que fusiona sobre lo
# suyo. Piezas:
#
# - GENERACIÓN (`_Gen`): UN barrido del store + las secciones chicas por
#   ventana (la misma ventana de siempre: `_MIN_BUILD_INTERVAL` / `_STALE_TTL`).
#   De ahí salen las dos respuestas: el snapshot completo (perezoso: el JSON de
#   ~548 KB y su gzip se arman sólo si alguien lo pide — con todos los Excel en
#   v29, casi nunca) y los deltas contra cada base. La generación vigente vive
#   en `_cache[""]`, la key del snapshot sin filtro. Un Excel que ya tiene la
#   vigente y vuelve con la seq más adelante no espera otra ventana: se arma la
#   siguiente (`_DELTA_REFRESCO_MIN`; ver `_delta_entry`).
# - BASE: toda respuesta (completa o delta) deja al cliente parado en una
#   generación; se identifica con (seq, ts) y queda anotada en `_bases`. Un
#   `since` que no está ahí no lo entregó este proceso (reinicio, otro server)
#   o ya es demasiado viejo → snapshot completo.
# - FILAS: viajan las de los símbolos con `MarketSnapshot.seq` > seq de la
#   base. La seq se lee ANTES que los símbolos: un tick que entra durante el
#   barrido queda con seq mayor y vuelve a viajar en el delta siguiente
#   (repetido, nunca perdido). Cada fila va entera (`_q`) y reemplaza a la
#   anterior: un campo que pasó a no tener dato simplemente no está.
# - SECCIONES chicas: sólo las que cambiaron de contenido desde la base
#   (se comparan los bytes ya serializados; `sec_rev` = generación del último
#   cambio). Medido: fx + mayorista + a3500 + bna + macro + futuros +
#   cauciones son ~13,5 KB (2,7 KB gzip) y MAE, con la API prendida, bastante
#   más; mandarlas siempre era más que las cotizaciones del delta. Una sección
#   que deja de existir (p. ej. `health`) viaja en `drop`.
# - RESTORE: `store.restore()` repone símbolos con seq 0, que ningún delta
#   puede llevar (0 nunca es mayor que la base). Sin restore, el conjunto de
#   símbolos en seq 0 sólo se achica (un tick los saca); si en un barrido
#   aparece uno que no estaba, hubo un restore y sube la `epoca`: las bases
#   anteriores van a snapshot completo.
# - CACHE: los deltas se guardan en la generación por base, ya gzipeados (N
#   Excel con el mismo `since` = un armado); a lo sumo `_DELTA_BASES_MAX` por
#   generación y se van con ella.
_GEN_KEY = ""                 # key de `_cache` donde vive la generación vigente
_BASES_MAX = 600              # generaciones recordadas como base (≥ 10 min a 1/s)
_DELTA_BASES_MAX = 16         # deltas (bases distintas) guardados por generación
_DELTA_MAX_FRAC = 0.5         # cambió más de la mitad del store → conviene el completo…
_DELTA_MIN_FILAS = 64         # …salvo que sean pocas filas en términos absolutos
_TS_TOL = 5e-4                # el `ts` vuelve del cliente como texto: se compara con tolerancia
_DELTA_REFRESCO_MIN = 0.5     # piso entre generaciones cuando el que pide ya tiene la vigente

_GRANDE: Tuple[None, None] = (None, None)      # marca en `_Gen.deltas`: "para esta base, el completo"


class _Gen:
    """Una foto del store (referencias a los snapshots, que son copy-on-write)
    y de las secciones chicas, de la que salen el snapshot completo y los
    deltas de esa ventana."""

    __slots__ = ("rev", "seq", "ts", "at", "epoca", "store", "snaps", "secs", "sec_json",
                 "sec_rev", "idas", "full", "deltas", "lock_full", "lock_delta")

    def __init__(self, rev: int, seq: int, ts: float, epoca: int, store: Any,
                 snaps: Mapping[str, Optional[mds.MarketSnapshot]], secs: Dict[str, Any],
                 sec_json: Dict[str, bytes], sec_rev: Dict[str, int], idas: Dict[str, int]) -> None:
        self.rev, self.seq, self.ts, self.epoca, self.store = rev, seq, ts, epoca, store
        self.at = time.monotonic()
        self.snaps, self.secs, self.sec_json = snaps, secs, sec_json
        self.sec_rev, self.idas = sec_rev, idas
        self.full: Optional[Tuple[bytes, Optional[bytes]]] = None
        self.deltas: Dict[int, Tuple[Optional[bytes], Optional[bytes]]] = {}
        self.lock_full = threading.Lock()
        self.lock_delta = threading.Lock()

    def completo(self) -> Tuple[bytes, Optional[bytes]]:
        """(JSON, gzip) del snapshot completo: el mismo dict y el mismo orden
        de claves que `_build(None)`. Un armado por generación."""
        ent = self.full
        if ent is None:
            with self.lock_full:
                ent = self.full
                if ent is None:
                    quotes, extras, _n = _quotes_de(self.snaps)
                    data: Dict[str, Any] = {"seq": self.seq, "ts": self.ts,
                                            "quotes": quotes, "extras": extras}
                    data.update(self.secs)
                    body = _dumps(data)
                    gz = gzip.compress(body, _GZIP_LEVEL) if len(body) >= 1024 else None
                    ent = self.full = (body, gz)
                    _DELTA_STATS["completos_armados"] += 1
        return ent

    def delta(self, base: Tuple[int, int, float, int]) -> Optional[Tuple[bytes, bytes]]:
        """(JSON, gzip) de lo que cambió desde `base` (una entrada de `_bases`)
        hasta esta generación; None si conviene el snapshot completo."""
        rev = base[0]
        ent = self.deltas.get(rev)
        if ent is None:
            with self.lock_delta:
                ent = self.deltas.get(rev)
                if ent is None:
                    body = _delta_body(self, base)
                    ent = _GRANDE if body is None else (body, gzip.compress(body, _GZIP_LEVEL))
                    while len(self.deltas) >= _DELTA_BASES_MAX:
                        self.deltas.pop(next(iter(self.deltas)))
                    self.deltas[rev] = ent
                    _DELTA_STATS["deltas_armados"] += 1
        return None if ent is _GRANDE else ent      # type: ignore[return-value]


def _delta_body(g: _Gen, base: Tuple[int, int, float, int]) -> Optional[bytes]:
    """JSON del delta base → `g`. Aplicado sobre el snapshot completo de la
    base da exactamente el completo de `g`: filas de los símbolos que cambiaron
    (enteras), secciones cuyo contenido cambió y, en `drop`, las que ya no
    están. None = demasiadas filas: sale más barato el completo compartido."""
    b_rev, b_seq, b_ts, _epoca = base
    if b_rev == g.rev:
        quotes, extras, n = {}, {}, 0        # el cliente ya está en esta generación
    else:
        quotes, extras, n = _quotes_de(g.snaps, b_seq)
    if n > _DELTA_MIN_FILAS and n > len(g.snaps) * _DELTA_MAX_FRAC:
        return None
    partes = [_dumps({"seq": g.seq, "ts": g.ts, "delta": True, "base": b_seq, "base_ts": b_ts,
                      "quotes": quotes, "extras": extras})[:-1]]
    for nombre, cuerpo in g.sec_json.items():
        if g.sec_rev.get(nombre, g.rev) > b_rev:
            partes.append(b"," + _dumps(nombre) + b":" + cuerpo)
    idas = [nombre for nombre, r in g.idas.items() if r > b_rev]
    if idas:
        partes.append(b',"drop":' + _dumps(idas))
    partes.append(b"}")
    return b"".join(partes)


_gen_lock = threading.Lock()                  # un armado de generación a la vez
_gen_estado: Dict[str, Any] = {"rev": 0, "epoca": 0, "ts": 0.0, "store": None, "z": frozenset(),
                               "sec_json": {}, "sec_rev": {}, "idas": {}}
_bases: Deque[Tuple[int, int, float, int]] = deque(maxlen=_BASES_MAX)   # (rev, seq, ts, epoca)
_bases_lock = threading.Lock()
# Contadores del proceso (diagnóstico y tests): generaciones armadas, cuántos
# JSON completos / deltas se ARMARON y qué se sirvió a los pedidos con `since`.
_DELTA_STATS: Dict[str, Any] = {"generaciones": 0, "completos_armados": 0, "deltas_armados": 0,
                                "deltas": 0, "completos": 0, "motivos": {}}


def delta_stats() -> Dict[str, Any]:
    """Copia de los contadores del snapshot por diferencias."""
    d = dict(_DELTA_STATS)
    d["motivos"] = dict(d["motivos"])
    return d


def _delta_reset() -> None:
    """Olvida generación, bases y contadores (tests / bench)."""
    with _gen_lock:
        with _cache_lock:
            _cache.pop(_GEN_KEY, None)
        with _bases_lock:
            _bases.clear()
        _gen_estado.update(store=None, z=frozenset(), sec_json={}, sec_rev={}, idas={})
        _DELTA_STATS.update(generaciones=0, completos_armados=0, deltas_armados=0,
                            deltas=0, completos=0, motivos={})


def _gen_vigente() -> Optional[_Gen]:
    """La generación cacheada si sigue valiendo: misma regla que el snapshot
    de siempre (ventana mínima de armado, o misma seq dentro del TTL de
    quietud). Sólo lookups: se puede llamar desde el event loop."""
    store = mds.get_store()
    cur_seq = store.seq()
    now = time.monotonic()
    with _cache_lock:
        g = _cache.get(_GEN_KEY)
    if isinstance(g, _Gen) and g.store is store:
        edad = now - g.at
        if edad < _MIN_BUILD_INTERVAL or (g.seq == cur_seq and edad < _STALE_TTL):
            return g
    return None


def _gen_nueva() -> _Gen:
    """Barre el store y arma las secciones chicas. Corre bajo `_gen_lock`."""
    st = _gen_estado
    store = mds.get_store()
    seq = store.seq()                          # ANTES de leer los símbolos (ver arriba)
    snaps = store.get_many(store.symbols())
    # (seq, ts) identifica la generación: el ts nunca se repite ni queda a
    # menos de 1 ms del anterior (el reloj de Windows puede no avanzar entre
    # dos armados pegados, y `_base_de` compara con tolerancia).
    ts = st["ts"] = max(time.time(), st["ts"] + 1e-3)
    secs = _secciones()
    sec_json = {k: _dumps(v) for k, v in secs.items()}
    z = frozenset(s for s, sn in snaps.items() if sn is not None and sn.seq == 0)
    if st["store"] is not store:
        # Otro store = otra numeración de seq: ninguna base anterior sirve.
        with _bases_lock:
            _bases.clear()
        st["store"] = store
        st["epoca"] += 1
    elif not z <= st["z"]:
        st["epoca"] += 1                       # apareció un símbolo en seq 0: hubo un restore
    st["z"] = z
    st["rev"] += 1
    rev = st["rev"]
    previo = st["sec_json"]
    sec_rev, idas = dict(st["sec_rev"]), dict(st["idas"])
    for k, cuerpo in sec_json.items():
        if previo.get(k) != cuerpo:
            sec_rev[k] = rev
        idas.pop(k, None)
    for k in previo:
        if k not in sec_json:
            sec_rev.pop(k, None)
            idas[k] = rev
    st.update(sec_json=sec_json, sec_rev=sec_rev, idas=idas)
    g = _Gen(rev, seq, ts, st["epoca"], store, snaps, secs, sec_json, sec_rev, idas)
    with _bases_lock:
        _bases.append((rev, seq, ts, st["epoca"]))
    _DELTA_STATS["generaciones"] += 1
    return g


def _gen_actual(reemplazar: Optional[_Gen] = None) -> _Gen:
    """La generación vigente, armándola si venció (un armado por ventana: los
    que llegan juntos esperan al productor y leen su resultado). `reemplazar`:
    esa generación ya no sirve aunque siga en ventana (ver `_delta_entry`)."""
    g = _gen_vigente()
    if g is not None and g is not reemplazar:
        return g
    with _gen_lock:
        g = _gen_vigente()
        if g is not None and g is not reemplazar:
            return g
        g = _gen_nueva()
        with _cache_lock:
            if _GEN_KEY not in _cache and len(_cache) >= _MAX_CACHE_ENTRIES:
                viejo = next(iter(_cache))
                _cache.pop(viejo)
                _build_locks.pop(viejo, None)
            _cache[_GEN_KEY] = g
        return g


def _base_de(since: Optional[int], ts: Optional[float], g: _Gen
             ) -> Tuple[Optional[Tuple[int, int, float, int]], str]:
    """(base, "") si el cliente puede recibir un delta hasta `g`; si no
    (None, motivo) y le toca el snapshot completo."""
    if since is None or ts is None:
        return None, "sin_base"                # `since` sin `ts`, o ilegibles
    if since > g.seq:
        return None, "reinicio"                # la seq volvió a empezar (o viene de otro server)
    base = cerca = None
    with _bases_lock:
        mas_vieja = _bases[0][1] if _bases else None
        for ref in reversed(_bases):           # la base de casi todos es de las últimas
            if ref[1] != since:
                continue
            if ref[2] == ts:
                base = ref
                break
            if cerca is None and abs(ref[2] - ts) < _TS_TOL:
                cerca = ref
    base = base or cerca
    if base is None or base[0] > g.rev:
        return None, ("vieja" if mas_vieja is not None and since < mas_vieja else "desconocida")
    if base[3] != g.epoca:
        return None, "restore"                 # entraron símbolos en seq 0 después de esa base
    return base, ""


def _cuenta(modo: str) -> None:
    if modo == "delta":
        _DELTA_STATS["deltas"] += 1
    else:
        _DELTA_STATS["completos"] += 1
        m = _DELTA_STATS["motivos"]
        motivo = modo.partition(":")[2]
        m[motivo] = m.get(motivo, 0) + 1


def _delta_entry(since: Optional[int], ts: Optional[float],
                 solo_cache: bool = False) -> Optional[Tuple[bytes, Optional[bytes], str]]:
    """(JSON, gzip, modo) para un pedido con `since`: modo "delta", o
    "completo:<motivo>" cuando no se puede (o no conviene) responder por
    diferencias — el cuerpo es entonces el snapshot completo de siempre.
    `solo_cache`: sólo lo ya armado (None si falta algo): es el camino del
    event loop, sin locks de armado ni trabajo."""
    g = _gen_vigente() if solo_cache else _gen_actual()
    if g is None:
        return None
    base, motivo = _base_de(since, ts, g)
    if (base is not None and base[0] == g.rev and g.store.seq() != g.seq
            and time.monotonic() - g.at >= _DELTA_REFRESCO_MIN):
        # El cliente YA tiene esta generación y vuelve a preguntar porque la
        # seq avanzó: pasó su segundo de sondeo. La ventana de 1 s se mide
        # desde el armado y el sondeo también es de 1 s, así que por unos ms
        # la generación seguía "vigente" un sondeo de cada dos (medido con un
        # solo Excel: delta vacío / delta con datos, alternados — las celdas
        # se movían cada 2 s). Se arma una nueva; sigue siendo ~1 por segundo
        # (un cliente sólo está parado en la generación vigente si nadie armó
        # otra desde su sondeo anterior).
        if solo_cache:
            return None
        g = _gen_actual(g)
        base, motivo = _base_de(since, ts, g)
    if base is not None:
        if solo_cache:
            ent = g.deltas.get(base[0])
            if ent is None:
                return None
        else:
            ent = g.delta(base) or _GRANDE
        if ent is not _GRANDE:
            _cuenta("delta")
            return ent[0], ent[1], "delta"     # type: ignore[return-value]
        motivo = "grande"
    full = g.full if solo_cache else g.completo()
    if full is None:
        return None
    _cuenta("completo:" + motivo)
    return full[0], full[1], "completo:" + motivo


def _snapshot_entry(codes_key: str) -> Tuple[bytes, Optional[bytes]]:
    """(JSON, JSON gzip) del snapshot: UN build y UNA compresión por ventana.
    Antes se memoizaba sólo el JSON y GZipMiddleware lo comprimía en cada
    request (537 KB → 22 KB, ~5 ms): 24 libros bajando a la vez, p95 102 ms;
    con el gzip memoizado, 33 ms (auditoría 30/09)."""
    if not codes_key:
        # Sin filtro: sale de la generación de la ventana (la misma de la que
        # salen los deltas), con los bytes de siempre.
        return _gen_actual().completo()
    ent = _snapshot_vigente(codes_key)
    if ent is not None:
        return ent
    with _cache_lock:
        lk = _build_locks.get(codes_key)
        if lk is None:
            lk = _build_locks[codes_key] = threading.Lock()
    with lk:
        ent = _snapshot_vigente(codes_key)   # otro libro lo acaba de armar
        if ent is not None:
            return ent
        codes = frozenset(c for c in codes_key.split(",") if c) if codes_key else None
        data = _build(codes)
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        gz = gzip.compress(body, _GZIP_LEVEL) if len(body) >= 1024 else None
        with _cache_lock:
            if len(_cache) >= _MAX_CACHE_ENTRIES:
                viejo = next(iter(_cache))
                _cache.pop(viejo)
                if viejo != codes_key:
                    _build_locks.pop(viejo, None)     # se va con su entrada
            _cache[codes_key] = (data["seq"], time.monotonic(), body, gz)
        return body, gz


def _snapshot_bytes(codes_key: str) -> bytes:
    return _snapshot_entry(codes_key)[0]


_health_flag_cache = {"at": 0.0, "flag": ""}


def _health_flag() -> str:
    """"stale" / "down" / "" según feed_health, memoizado 1 s: el /seq se
    sondea 1/s por libro abierto y el veredicto recorre la canasta líquida."""
    now = time.monotonic()
    if now - _health_flag_cache["at"] < 1.0:
        return _health_flag_cache["flag"]
    flag = ""
    try:
        from backend.services import feed_health
        h = feed_health.snapshot()
        if h.get("feed_down"):
            flag = "down"
        elif h.get("warn"):
            flag = "stale"
    except Exception:  # noqa: BLE001 — la salud nunca rompe el seq
        flag = ""
    _health_flag_cache["at"] = now
    _health_flag_cache["flag"] = flag
    return flag


# ── Actividad del add-in (09/12) ─────────────────────────────────────────────
# Para que /salud pueda decir "ningún Excel le está pidiendo nada a esta app":
# cuándo fue el último sondeo (cada Excel con fórmulas OMS abierto sondea 1/s),
# con qué versión del complemento, y el último cálculo. Memoria del proceso,
# una asignación por pedido; nada de esto se persiste.
_ACTIVIDAD: Dict[str, Any] = {"sondeo_ts": 0.0, "build": "", "sondeos": 0,
                              "calc_ts": 0.0, "calc_items": 0, "calc_ms": 0.0, "calcs": 0}


def _nota_sondeo(request: Request) -> None:
    a = _ACTIVIDAD
    a["sondeo_ts"] = time.time()
    a["sondeos"] += 1
    b = request.headers.get("x-oms-build")
    if b is not None or not a["build"]:
        a["build"] = _beacon_txt(b or "", 24)


def actividad() -> Dict[str, Any]:
    """Copia del estado de actividad del add-in (para /salud y /admin)."""
    return dict(_ACTIVIDAD)


@router.get("/v1/seq", response_class=PlainTextResponse)
async def excel_seq(request: Request) -> PlainTextResponse:
    """Secuencia del store (texto plano). El add-in la sondea 1/s y sólo baja
    el snapshot cuando avanzó — mismo contrato que /market/seq, pero bajo el
    esquema de auth por token del add-in.

    Con el feed degradado viaja un flag después del entero ("123 stale" /
    "123 down"): el seq NO avanza cuando BYMA se frena, así que sin esto el
    add-in mostraba "sin ticks" con precios viejos para siempre. Los add-ins
    viejos hacen parseInt() y siguen leyendo el entero."""
    _nota_sondeo(request)
    flag = _health_flag()
    seq = str(mds.get_store().seq())
    return PlainTextResponse(seq + (" " + flag if flag else ""),
                             headers={"Cache-Control": "no-store"})


@router.get("/v1/ping")
async def ping(request: Request) -> Dict[str, Any]:
    """Chequeo de token para el botón 'Probar conexión' del taskpane."""
    u = getattr(request.state, "user", None) or {}
    return {"ok": True, "user": u.get("username")}


def _json_gz_response(body: bytes, gz: Optional[bytes], request: Request) -> Response:
    """JSON ya serializado; los bytes gzip memoizados si el cliente los acepta
    (GZipMiddleware deja pasar lo que ya trae Content-Encoding)."""
    headers = {"Cache-Control": "no-store"}
    if gz is not None and "gzip" in (request.headers.get("accept-encoding") or ""):
        headers["Content-Encoding"] = "gzip"
        headers["Vary"] = "Accept-Encoding"
        return Response(content=gz, media_type="application/json", headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)


def _num_qs(v: Optional[str], tipo: type) -> Any:
    """`since` / `ts` del query como número finito, o None (nunca un 422: un
    valor ilegible es "no sé qué base tenés" → snapshot completo)."""
    try:
        n = tipo(str(v).strip())
    except (TypeError, ValueError, OverflowError):
        return None
    return n if (n == n and abs(n) < 1e18) else None


@router.get("/v1/snapshot")
async def snapshot(request: Request,
                   codes: str = Query("", description="Filtro opcional: ESPECIES separadas por coma"),
                   since: Optional[str] = Query(None, description="`seq` del snapshot que ya tiene el cliente"),
                   ts: Optional[str] = Query(None, description="`ts` de ese mismo snapshot")) -> Response:
    """Snapshot para el add-in. Sin `since`: el completo de siempre. Con
    `since` + `ts` (complemento v29+): sólo lo que cambió desde esa base —
    `"delta": true`, `base` / `base_ts` = la base sobre la que se fusiona — o
    el completo si esa base no sirve (header `X-OMS-Snap: completo:<motivo>`)."""
    key = ",".join(sorted({c.strip().upper() for c in codes.split(",") if c.strip()}))
    loop = asyncio.get_running_loop()
    if since is not None and not key:
        s, t = _num_qs(since, int), _num_qs(ts, float)
        # Lo ya armado se responde acá mismo (lookups): N Excel con la misma
        # base son un armado en el pool y N−1 respuestas sin pasar por él.
        ent = _delta_entry(s, t, True)
        if ent is None:
            ent = await loop.run_in_executor(None, _delta_entry, s, t)
        resp = _json_gz_response(ent[0], ent[1], request)
        resp.headers["X-OMS-Snap"] = ent[2]
        return resp
    # Al executor: el build de un cache-miss recorre ~2k símbolos del store +
    # fx + futuros + cauciones + MAE y hace un json.dumps de cientos de KB
    # (~40-120 ms GIL-bound). Corriendo inline en el handler async, cada
    # libro con `?codes=` propio (throttle POR key) congelaba el event loop
    # — y con él /market/seq y todos los paneles live de la web — hasta
    # varias veces por segundo. El hit del cache sigue siendo sub-ms.
    body, gz = await loop.run_in_executor(None, _snapshot_entry, key)
    return _json_gz_response(body, gz, request)


# Memo de /v1/hist: (serie, days, versión de la carga macro) → (JSON, gzip).
# La serie ya está en RAM; antes cada OMS.HIST la filtraba, serializaba y
# comprimía de nuevo (A3500 completo 124 KB: p95 8,5 ms → <1 ms).
_HIST_MEMO: Dict[tuple, Tuple[bytes, Optional[bytes]]] = {}
_HIST_MAX = 64


@router.get("/v1/hist/{serie}")
async def hist(request: Request, serie: str, days: Optional[int] = Query(None, ge=1)) -> Response:
    """Serie macro histórica (reemplaza los RHistory del modelo Reuters).
    Series: las de backend.services.historico (a3500, badlar, tamar, CER, UVA…);
    el key matchea case-insensitive."""
    c = historico_svc.ensure_loaded()
    key = next((k for k in c["series"] if k.lower() == serie.strip().lower()), serie)
    mk = (key, days, c.get("ver"))
    ent = _HIST_MEMO.get(mk)
    if ent is None:
        def _build_hist() -> Tuple[bytes, Optional[bytes]]:
            out = historico_svc.series_points(key, days=days)
            out["serie"] = key
            body = json.dumps(out, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
            return body, (gzip.compress(body, _GZIP_LEVEL) if len(body) >= 1024 else None)

        ent = await asyncio.get_running_loop().run_in_executor(None, _build_hist)
        if len(_HIST_MEMO) >= _HIST_MAX:
            _HIST_MEMO.clear()
        _HIST_MEMO[mk] = ent
    return _json_gz_response(ent[0], ent[1], request)


# ── Beacon de diagnóstico del runtime del add-in ─────────────────────────────
# El runtime de funciones custom es HEADLESS (sin consola a mano en el Excel
# de Windows): la única forma de ver desde afuera si arrancó, registró las
# funciones o en qué estado quedó el feed es que ÉL reporte al log del server.
# functions.html/functions.js pegan acá en cada transición de estado; la
# cadena sana es: page-cargada → office-ready → funciones-registradas →
# feed-live → celda-ok. Si se corta, el último estado dice dónde.
_addin_log = logging.getLogger("backend.excel.addin")
_BEACON_MIN_INTERVAL = 2.0            # anti-spam por (página, estado)
_beacon_last: Dict[Tuple[str, str], float] = {}


def _beacon_txt(v: Optional[str], n: int) -> str:
    """Sanitiza texto que viene del webview para el log: sólo ASCII imprimible
    (nada de CR/LF → sin log-forging) y largo acotado."""
    s = "".join(ch if " " <= ch <= "~" else "·" for ch in (v or ""))
    return s[:n] or "-"


@router.get("/v1/beacon")
async def beacon(st: str = Query(""), p: str = Query(""), d: str = Query("")) -> Response:
    """Telemetría mínima del add-in → una línea en el log. PÚBLICO (sin token)
    a propósito: reporta justamente cuando el token falta o está roto. No
    devuelve datos ni toca estado — sólo loguea, sanitizado y con throttle."""
    key = (_beacon_txt(p, 24), _beacon_txt(st, 48))
    now = time.monotonic()
    last = _beacon_last.get(key)
    if last is None or now - last >= _BEACON_MIN_INTERVAL:
        if len(_beacon_last) > 512:   # bound absoluto; llaves reales son ~10
            _beacon_last.clear()
        _beacon_last[key] = now
        _addin_log.info("[addin %s] %s — %s", key[0], key[1], _beacon_txt(d, 220))
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.get("/ca.crt")
async def ca_cert() -> Response:
    """Certificado (público) de la CA local del puente HTTPS — para confiarlo
    en OTRA compu de la mesa: bajar y `certutil -user -addstore -f Root
    oms-local-ca.crt`. No es secreto (la clave privada nunca se sirve)."""
    from backend.services import tls_bridge

    path = tls_bridge.ca_cert_path()
    if not path.exists():
        return PlainTextResponse("Sin CA local: correr `python -m backend.tools.https_local` "
                                 "en el server (el .bat lo hace solo).", status_code=404)
    return Response(content=path.read_bytes(), media_type="application/x-x509-ca-cert",
                    headers={"Content-Disposition": 'attachment; filename="oms-local-ca.crt"'})


# CRL de la CA local, firmada on-demand y cacheada (la firma RSA es ~1 ms;
# schannel además la cachea del suyo hasta next_update).
_CRL_TTL = 3600.0
_crl_cache: Dict[str, Any] = {}


@router.get("/crl")
async def crl() -> Response:
    """CRL (vacía) de la CA local — el punto de distribución (CDP) que llevan
    los certificados del puente. Schannel (runtime de Excel, WinHTTP, curl)
    necesita PODER verificar revocación: en máquinas con política estricta un
    cert sin CRL corta el handshake con CRYPT_E_NO_REVOCATION_CHECK y las
    celdas quedan en "Network request failed" aunque la CA esté confiada.
    PÚBLICO (sin token): Windows la baja sin cookies, y una CRL vacía no
    expone datos. Va por http (uvicorn directo, no el puente): la validación
    de la CRL no puede colgar del mismo https que se está validando."""
    from backend.services import tls_bridge
    from backend.tools import https_local

    now = time.monotonic()
    der = _crl_cache.get("der")
    if der is None or now >= _crl_cache.get("exp", 0.0):
        d = tls_bridge.cert_dir()
        if not (d / https_local.CA_CERT).exists() or not (d / https_local.CA_KEY).exists():
            return PlainTextResponse("Sin CA local: correr `python -m backend.tools.https_local` "
                                     "en el server (el .bat lo hace solo).", status_code=404)
        der = https_local.build_crl(d)
        _crl_cache["der"], _crl_cache["exp"] = der, now + _CRL_TTL
    return Response(content=der, media_type="application/pkix-crl",
                    headers={"Cache-Control": "public, max-age=3600"})


# ── Manifest del add-in (público: es el instalador, no expone datos) ─────────
_MANIFEST_ID = "7c1f4c1e-9b0a-4b6e-9a51-0f2a9e6d4bb1"

_MANIFEST_XML = """<?xml version="1.0" encoding="UTF-8"?>
<OfficeApp xmlns="http://schemas.microsoft.com/office/appforoffice/1.1"
           xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
           xmlns:bt="http://schemas.microsoft.com/office/officeappbasictypes/1.0"
           xmlns:ov="http://schemas.microsoft.com/office/taskpaneappversionoverrides"
           xsi:type="TaskPaneApp">
  <Id>{app_id}</Id>
  <Version>1.2.1.0</Version>
  <ProviderName>Rodrigo Corvalán Salguero</ProviderName>
  <DefaultLocale>es-AR</DefaultLocale>
  <DisplayName DefaultValue="YieldVertex"/>
  <Description DefaultValue="Cotizaciones de la calculadora de bonos en tiempo real (reemplazo Reuters)."/>
  <IconUrl DefaultValue="{base}/static/icons/icon-192.png"/>
  <HighResolutionIconUrl DefaultValue="{base}/static/icons/icon-512.png"/>
  <SupportUrl DefaultValue="{base}/"/>
  <AppDomains>
    <AppDomain>{base}</AppDomain>
  </AppDomains>
  <Hosts>
    <Host Name="Workbook"/>
  </Hosts>
  <DefaultSettings>
    <SourceLocation DefaultValue="{base}/static/excel/taskpane.html{qs}"/>
  </DefaultSettings>
  <Permissions>ReadWriteDocument</Permissions>
  <VersionOverrides xmlns="http://schemas.microsoft.com/office/taskpaneappversionoverrides" xsi:type="VersionOverridesV1_0">
    <!-- RUNTIME COMPARTIDO: las funciones =OMS.* corren en el MISMO webview
         (WebView2) que el taskpane, no en el runtime headless clásico. Motivos:
         (a) el headless valida TLS con su propio stack y en máquinas
         corporativas con política estricta muere con "Network request failed"
         aunque el panel conecte perfecto; (b) al compartir página, el token
         guardado en el panel es la MISMA instancia de OMSFeed que usan las
         celdas — el manifest sin token embebido también autentica. -->
    <Requirements>
      <bt:Sets DefaultMinVersion="1.1">
        <bt:Set Name="SharedRuntime" MinVersion="1.1"/>
      </bt:Sets>
    </Requirements>
    <Hosts>
      <Host xsi:type="Workbook">
        <Runtimes>
          <Runtime resid="OMS.Page.Url" lifetime="long"/>
        </Runtimes>
        <AllFormFactors>
          <ExtensionPoint xsi:type="CustomFunctions">
            <Script>
              <SourceLocation resid="OMS.Functions.Script.Url"/>
            </Script>
            <Page>
              <SourceLocation resid="OMS.Page.Url"/>
            </Page>
            <Metadata>
              <SourceLocation resid="OMS.Functions.Metadata.Url"/>
            </Metadata>
            <Namespace resid="OMS.Namespace"/>
          </ExtensionPoint>
        </AllFormFactors>
        <DesktopFormFactor>
          <FunctionFile resid="OMS.Page.Url"/>
          <ExtensionPoint xsi:type="PrimaryCommandSurface">
            <OfficeTab id="TabHome">
              <Group id="OMS.Group">
                <Label resid="OMS.Group.Label"/>
                <Icon>
                  <bt:Image size="16" resid="OMS.Icon.16"/>
                  <bt:Image size="32" resid="OMS.Icon.32"/>
                  <bt:Image size="80" resid="OMS.Icon.80"/>
                </Icon>
                <Control xsi:type="Button" id="OMS.Taskpane.Button">
                  <Label resid="OMS.Taskpane.Label"/>
                  <Supertip>
                    <Title resid="OMS.Taskpane.Label"/>
                    <Description resid="OMS.Taskpane.Tooltip"/>
                  </Supertip>
                  <Icon>
                    <bt:Image size="16" resid="OMS.Icon.16"/>
                    <bt:Image size="32" resid="OMS.Icon.32"/>
                    <bt:Image size="80" resid="OMS.Icon.80"/>
                  </Icon>
                  <Action xsi:type="ShowTaskpane">
                    <TaskpaneId>OMSTaskpane</TaskpaneId>
                    <SourceLocation resid="OMS.Page.Url"/>
                  </Action>
                </Control>
              </Group>
            </OfficeTab>
          </ExtensionPoint>
        </DesktopFormFactor>
      </Host>
    </Hosts>
    <Resources>
      <bt:Images>
        <bt:Image id="OMS.Icon.16" DefaultValue="{base}/static/icons/icon-192.png"/>
        <bt:Image id="OMS.Icon.32" DefaultValue="{base}/static/icons/icon-192.png"/>
        <bt:Image id="OMS.Icon.80" DefaultValue="{base}/static/icons/icon-192.png"/>
      </bt:Images>
      <bt:Urls>
        <bt:Url id="OMS.Page.Url" DefaultValue="{base}/static/excel/taskpane.html{qs}"/>
        <bt:Url id="OMS.Functions.Script.Url" DefaultValue="{base}/static/excel/functions.js"/>
        <bt:Url id="OMS.Functions.Metadata.Url" DefaultValue="{base}/static/excel/functions.json"/>
      </bt:Urls>
      <bt:ShortStrings>
        <bt:String id="OMS.Namespace" DefaultValue="OMS"/>
        <bt:String id="OMS.Group.Label" DefaultValue="YieldVertex"/>
        <bt:String id="OMS.Taskpane.Label" DefaultValue="YieldVertex"/>
      </bt:ShortStrings>
      <bt:LongStrings>
        <bt:String id="OMS.Taskpane.Tooltip" DefaultValue="Configurar la conexión en tiempo real con la calculadora de bonos."/>
      </bt:LongStrings>
    </Resources>
  </VersionOverrides>
</OfficeApp>
"""


def lan_ip() -> Optional[str]:
    """IP LAN primaria del server (la de la ruta de salida). El connect() UDP no
    manda ningún paquete — sólo hace que el SO elija la interfaz. Para la
    tarjeta de instalación multi-máquina de /admin: el manifest tiene que
    apuntar a una dirección que TODAS las compus resuelvan, y el nombre NetBIOS
    de una notebook (DAM-NB-…) no lo es."""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        try:
            ip = socket.gethostbyname(socket.gethostname())
            return None if ip.startswith("127.") else ip
        except OSError:
            return None


# ── Calculadora YAS en celdas (=OMS.TIREA / PRECIO / TNA / TICKET / CALC) ────
# Diseño anti-carga: las funciones de cálculo NO streamean (corren sólo cuando
# Excel recalcula), el cliente las junta en UN POST batch (ventana de 80 ms) y
# memoiza por argumentos; acá cada (bono, modo, valor, plazo) se computa UNA
# vez por día-índice y se sirve de cache a todos los libros/usuarios. El calc
# es el mismo compute_metrics del YAS web (~1-3 ms), corrido en threadpool
# para no frenar el event loop en un batch frío.
from backend.cache import LockedTTLCache

_CALC_MAX_ITEMS = 40
_calc_cache = LockedTTLCache(maxsize=8192, ttl=600)
_CALC_MODOS = ("precio", "tir", "tna", "margen")
_CALC_NUM = ("tirea", "tna", "tna_raw", "tem", "duration", "paridad", "margen_tna",
             "precio_pct", "precio_clean_pct", "precio_mercado_pct",
             "precio", "precio_clean",
             "intereses_corridos", "dias_corridos", "dias_remanentes",
             "valor_residual", "valor_tecnico")


_TR_NUM = ("dias", "tir_entrada", "tir_salida", "px_ini_pct", "px_fin_pct",
           "pnl_capital_pct", "interes_pct", "capital_pct", "cobrado_pct",
           "tr", "tea", "tna", "nominales", "monto_ini", "monto_fin",
           "interes_m", "capital_m", "cobrado_m", "pnl_capital_m", "pnl_total_m")


def _num_ok(v) -> bool:
    import math
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _calc_one(code: str, modo: str, valor: float, plazo: str,
              nominales: Optional[float], settle_custom: Optional[str] = None,
              fx: Optional[float] = None) -> Dict[str, Any]:
    from backend.services import pricing

    # settle explícito (DD/MM/AAAA) gana sobre el plazo; fx = FX custom, como
    # en la ficha YAS. Ambos van a la cache key: cambian el resultado.
    settle = settle_custom or pricing.settlement_date_str(plazo)
    key = (code, modo, round(valor, 8), settle or "",
           round(fx, 6) if fx is not None else None,
           pricing._index_fingerprint(pricing._bond_index_kind(code)),
           pricing.hoy_ba().toordinal())

    def _factory() -> Dict[str, Any]:
        m = pricing.compute_metrics(code, modo, valor, settle=settle,
                                    fx_override=fx, include_cashflows=False)
        if m.get("error"):
            return {"error": str(m["error"]), "_nocache": True}
        out: Dict[str, Any] = {"codigo": code}
        for k in _CALC_NUM:
            if _num_ok(m.get(k)):
                out[k] = m[k]
        if m.get("tna_convention_label"):
            out["tna_convention_label"] = m["tna_convention_label"]
        fs = m.get("fecha_settlement")
        if fs is not None:
            out["settle"] = fs.strftime("%d/%m/%Y")
        out["_metrics"] = {k: m.get(k) for k in ("precio", "precio_clean",
                                                 "intereses_corridos", "valor_residual")}
        return out

    res = _calc_cache.get_or_compute(key, _factory)
    if res.get("_nocache"):
        _calc_cache.invalidate(key)          # errores: no retenerlos 10 min
        return {"error": res["error"]}
    out = {k: v for k, v in res.items() if k != "_metrics"}
    if nominales and nominales > 0:
        from backend.services.pricing import ticket_rows
        t = ticket_rows(res["_metrics"], float(nominales))
        out.update({k: v for k, v in t.items() if _num_ok(v)})
    return out


def _calc_tr(code: str, modo: str, valor: float, plazo: str,
             nominales: Optional[float], settle_custom: Optional[str],
             fx: Optional[float], tir_salida: Optional[float],
             fecha_salida: Optional[str]) -> Dict[str, Any]:
    """Total return puntual (misma ficha que el YAS): entrada a precio/TIR,
    salida a `tir_salida` en `fecha_salida` (default: flat, settle+90d)."""
    from backend.services import pricing

    settle = settle_custom or pricing.settlement_date_str(plazo)
    nom = float(nominales) if nominales and nominales > 0 else 1_000_000.0
    key = ("tr", code, modo, round(valor, 8), settle or "",
           round(fx, 6) if fx is not None else None,
           round(tir_salida, 8) if tir_salida is not None else None,
           fecha_salida or "", round(nom, 2),
           pricing._index_fingerprint(pricing._bond_index_kind(code)),
           pricing.hoy_ba().toordinal())

    def _factory() -> Dict[str, Any]:
        m = pricing.tr_puntual(code, modo, valor, settle=settle,
                               tir_salida=tir_salida, fecha_salida=fecha_salida,
                               nominales=nom, fx_override=fx)
        if m.get("error"):
            return {"error": str(m["error"]), "_nocache": True}
        out: Dict[str, Any] = {"codigo": code}
        for k in _TR_NUM:
            if _num_ok(m.get(k)):
                out[k] = m[k]
        for k in ("fecha_entrada", "fecha_salida"):
            if m.get(k):
                out[k] = m[k]
        for k in ("salida_flat", "a_vencimiento"):
            out[k] = bool(m.get(k))
        return out

    res = _calc_cache.get_or_compute(key, _factory)
    if res.get("_nocache"):
        _calc_cache.invalidate(key)
        return {"error": res["error"]}
    return res


def _px_mercado(code: str, plazo: str) -> Optional[float]:
    """Precio de mercado para un calc sin precio explícito (last → close), YA
    en el basis de la ficha `code`: la especie en pesos de un hard-dollar
    (AL30, GD30, …O) se divide por el FX de pago y, si su ficha cotiza clean
    (GD30), se pasa a clean — con el último en pesos crudo `=OMS.TIREA("AL30")`
    daba −100 %. Lectura puntual de memoria — NO streamea: el add-in no puede
    anidar QUOTE (streaming) dentro de otra función custom (#¡VALOR! del
    runtime de Office), así que el precio se resuelve acá, una vez por
    recálculo."""
    from backend.services import pricing

    return pricing.market_last_native(code, plazo, usar_cierre=True)


def _px_ticker(code: str, plazo: str) -> Optional[float]:
    """Último (o cierre) crudo del ticker, en la moneda en que cotiza."""
    from backend.services import marketdata_store, symbols as syms

    snap = marketdata_store.get_store().get(syms.md_symbol(code, plazo))
    if snap is None:
        return None
    return snap.last if snap.last is not None else snap.close


def _pata_sin_ficha(code: str):
    """`patas.Leg` si `code` es el ticker de una pata de un hard-dollar SIN
    ficha propia (GD30D de un global, AL30C de un bonar, AEC3O de una ON con
    sólo la nativa): se calcula con la ficha nativa y el precio llevado a su
    dólar. None si el código tiene ficha (camino de siempre) o no se resuelve."""
    from backend.services import patas, pricing

    if not code or pricing.bond_meta(code):
        return None
    lg = patas.leg_de(code)
    return lg if (lg is not None and not lg.propia and lg.basis) else None


def _calc_meta(code: str) -> Dict[str, Any]:
    """Ficha ESTÁTICA del bono para =OMS.VENCIMIENTO (sin precio ni mercado:
    un bono sin cotización hoy también tiene vencimiento). bond_meta está
    memoizado → µs; fechas en ISO (el add-in las muestra DD/MM/AAAA o como
    fecha de Excel)."""
    from backend.services import pricing

    if not code:
        return {"error": "Especie vacía"}
    meta = pricing.bond_meta(code)
    if not meta:
        return {"error": f"Especie desconocida: {code}"}

    def _iso(d: Any) -> Optional[str]:
        if d is None:
            return None
        try:
            return (d.date() if hasattr(d, "date") else d).isoformat()[:10]
        except Exception:  # noqa: BLE001
            return str(d)[:10] or None

    out: Dict[str, Any] = {"codigo": str(meta.get("codigo") or code), "nombre": str(meta.get("nombre") or "")}
    for k in ("vencimiento", "emision"):
        v = _iso(meta.get(k))
        if v:
            out[k] = v
    for k in ("moneda", "tipo_tasa_interes", "index", "ajuste_sobre_capital",
              "legislacion", "calificacion", "frecuencia"):
        if meta.get(k):
            out[k] = str(meta[k])
    out["callable"] = bool(meta.get("callable"))
    return out


_CF_ALCANCES = {"": "pendientes", "pendientes": "pendientes", "pendiente": "pendientes",
                "por pagar": "pendientes", "porpagar": "pendientes", "remanentes": "pendientes",
                "todos": "todos", "todo": "todos", "total": "todos", "completo": "todos"}


def _calc_cashflow(code: str, alcance_raw: object, plazo: str,
                   settle_custom: Optional[str]) -> Dict[str, Any]:
    """Cuadro de flujos para =OMS.CASHFLOW (sin precio): `pricing.cashflow_table`
    con el settle del plazo o el custom. Filas como listas [fecha cupón ISO,
    fecha pago ISO, intereses, amortización, ajuste, total] — el add-in arma
    la matriz (orden de fechas según `tabla`, texto o serial, monto por VN).
    Cacheado como el resto: por código / alcance / settle / índices / día."""
    from backend.services import pricing

    if not code:
        return {"error": "Especie vacía"}
    s = str(alcance_raw or "").strip().lower()
    alcance = _CF_ALCANCES.get(s)
    if alcance is None:
        return {"error": f"Alcance inválido: {alcance_raw!r} (pendientes | todos)"}
    settle = settle_custom or pricing.settlement_date_str(plazo)
    key = ("cf", code, alcance, settle or "",
           pricing._index_fingerprint(pricing._bond_index_kind(code)),
           pricing.hoy_ba().toordinal())

    def _iso(d: Any) -> Optional[str]:
        try:
            return (d.date() if hasattr(d, "date") and callable(d.date) else d).isoformat()[:10]
        except Exception:  # noqa: BLE001
            return None

    def _factory() -> Dict[str, Any]:
        t = pricing.cashflow_table(code, settle=settle, alcance=alcance)
        if t.get("error"):
            return {"error": str(t["error"]), "_nocache": True}
        filas = [[_iso(r["fecha_cpn"]), _iso(r["fecha_pmt"]),
                  r["intereses"], r["amortizacion"], r["ajuste"], r["total"]]
                 for r in t["rows"] if _num_ok(r["total"])]
        return {"codigo": code, "alcance": alcance, "settle": _iso(t.get("settle")),
                "n": len(filas), "filas": filas}

    res = _calc_cache.get_or_compute(key, _factory)
    if res.get("_nocache"):
        _calc_cache.invalidate(key)
        return {"error": res["error"]}
    return res


# Series macro para =OMS.MACRO: alias (case-insensitive, sin espacios ni
# guiones bajos) → key del backup BCRA en services.historico. `tamar5` /
# `badlar5` (o `tamar aplicable`) = promedio de las últimas 5 ruedas: el mismo
# benchmark "aplicable" de la ficha YAS y de OMS.MARGEN.
_MACRO_ALIAS = {
    "a3500": "a3500", "mayorista": "a3500", "oficial": "a3500", "dolar": "a3500", "dólar": "a3500",
    "badlar": "badlar", "tamar": "tamar", "cer": "CER", "uva": "UVA",
    "inflamom": "inflamom", "inflacion": "inflamom", "inflación": "inflamom", "ipc": "inflamom",
}
_MACRO_SERIES_TXT = "a3500 | badlar | tamar | cer | uva | inflamom | tamar5 | badlar5"


def _calc_macro(serie: str) -> Dict[str, Any]:
    """Último dato macro del BCRA para =OMS.MACRO (valor + fecha ISO; el add-in
    elige cuál mostrar). Fuente: services.historico — el MISMO backup en
    memoria que alimenta OMS.HIST y el riel del dólar de la web (µs, sin red),
    así la celda muestra lo mismo que la pantalla. La re-lectura diaria del
    backup la dispara macro_maybe_refresh (11:00 / 15:30 BA), igual que el
    riel: un desk con sólo Excel abierto también ve el dato nuevo."""
    s = str(serie or "").strip().lower().replace(" ", "").replace("_", "").replace("-", "")
    if not s:
        return {"error": f"Serie vacía ({_MACRO_SERIES_TXT})"}
    prom = 0
    if s.endswith("5") and s[:-1] in ("tamar", "badlar"):
        s, prom = s[:-1], 5
    elif s in ("tamaraplicable", "badlaraplicable"):
        s, prom = s.replace("aplicable", ""), 5
    key = _MACRO_ALIAS.get(s)
    if key is None:
        return {"error": f"Serie desconocida: {serie!r} ({_MACRO_SERIES_TXT})"}
    historico_svc.macro_maybe_refresh()
    ser = historico_svc.ensure_loaded()["series"].get(key) or {}
    pts = ser.get("points") or []
    if not pts:
        return {"error": f"Sin datos de {key} en el backup BCRA"}
    fecha, valor = pts[-1][0], pts[-1][1]
    if prom:
        vals = [float(v) for _, v in pts[-prom:]]
        valor = sum(vals) / len(vals)
    return {"serie": key.lower() + (str(prom) if prom else ""), "label": str(ser.get("label") or key),
            "valor": float(valor), "fecha": str(fecha)[:10], "n": len(pts)}


# Series que viajan en CADA snapshot (sección `macro`; ~µs: lookups sobre el
# backup en memoria) para que =OMS.MACRO streamee como =OMS.FX("a3500"): el
# poller del add-in rebaja el snapshot con cada tick y, con la seq quieta,
# cada 30 s, así un refresh de la serie en la app llega solo a la celda. El
# item `tipo: "macro"` del batch /excel/v1/calc queda para los add-ins con un
# functions.js viejo cacheado (misma función, mismos números).
_MACRO_SNAPSHOT_SERIES = ("a3500", "badlar", "tamar", "cer", "uva", "inflamom", "tamar5", "badlar5")


def _macro_section() -> Dict[str, Dict[str, Any]]:
    return {s: _calc_macro(s) for s in _MACRO_SNAPSHOT_SERIES}


def _codigo_calc(raw: object) -> str:
    """Código de la ficha para un item del batch. functions.js (también los ya
    instalados, con el JS cacheado por Office) manda el código EN MAYÚSCULAS,
    y las patas calculadas llevan sufijo en minúscula (`TMVE8v`, `TXMD8v`,
    `TXMD8j`, …): se resuelve contra el universo sin distinguir mayúsculas. Un
    código que no existe sigue en mayúsculas, como antes (mismo mensaje de
    error, mismo símbolo de mercado)."""
    from backend.services import bond_universe

    c = str(raw or "").strip()
    if not c:
        return ""
    return bond_universe.resolve(c) or c.upper()


def _calc_batch(items: list) -> list:
    out = []
    for it in items:
        try:
            code = _codigo_calc(it.get("code"))
            ticker, lg = code, _pata_sin_ficha(code)
            if lg is not None:
                code = lg.calc                          # la ficha nativa valúa la pata
            if it.get("tipo") == "meta":               # ficha estática: no necesita modo ni valor
                out.append(_calc_meta(code))
                continue
            if it.get("tipo") == "macro":              # último dato macro (OMS.MACRO): sin especie ni precio
                out.append(_calc_macro(str(it.get("serie") or code)))
                continue
            plazo = "CI" if str(it.get("plazo") or "").upper().startswith("CI") else "24hs"
            if it.get("tipo") == "cashflow":           # cuadro de flujos (OMS.CASHFLOW): sin precio
                out.append(_calc_cashflow(code, it.get("alcance"), plazo,
                                          str(it.get("settle") or "").strip() or None))
                continue
            modo = str(it.get("modo") or "precio").strip().lower()
            valor_raw = it.get("valor")
            settle = str(it.get("settle") or "").strip() or None
            if valor_raw in (None, "") and modo == "precio":
                px = (_px_ticker(ticker, plazo) if lg is not None else _px_mercado(code, plazo)) if code else None
                if px is None:
                    out.append({"error": f"Sin precio de mercado para {ticker} ({plazo}) — "
                                         "pasá el precio como 2º argumento."})
                    continue
                valor_raw = px
            valor = float(valor_raw)
            if lg is not None and modo == "precio":
                # el precio (de mercado o tipeado) viene en la moneda del ticker
                from backend.services import patas
                conv = patas.precio_ficha(lg, valor, plazo, settle)
                if conv is None:
                    out.append({"error": f"Sin tipo de cambio (CCL / MEP) para llevar {ticker} a la ficha {code}."})
                    continue
                valor = conv
            nom = it.get("nominales")
            nom = float(nom) if nom not in (None, "") else None
            fx = it.get("fx")
            fx = float(fx) if fx not in (None, "") else None
            if not code:
                out.append({"error": "Especie vacía"})
            elif modo not in _CALC_MODOS:
                out.append({"error": f"Modo inválido: {modo!r} (precio | tir | tna | margen)"})
            elif not (valor == valor and abs(valor) < 1e12):     # NaN/inf
                out.append({"error": "Valor inválido"})
            elif it.get("tipo") == "tr":
                ts = it.get("tir_salida")
                ts = float(ts) if ts not in (None, "") else None
                fs = str(it.get("fecha_salida") or "").strip() or None
                out.append(_calc_tr(code, modo, valor, plazo, nom, settle, fx, ts, fs))
            else:
                out.append(_calc_one(code, modo, valor, plazo, nom, settle, fx))
        except Exception as exc:  # noqa: BLE001 — un item roto no voltea el batch
            out.append({"error": f"{type(exc).__name__}: {exc}"})
    return out


# Un batch de cálculo sano tarda milisegundos. Cuando el desk ve una celda
# "ocupada" hay que poder decir DÓNDE se fue el tiempo: esperando un worker del
# pool (pool ocupado por otra cosa) o calculando (qué item). De `_CALC_LENTO_S`
# para arriba queda una línea en el log (ring de /admin incluido).
_CALC_LENTO_S = 1.0


def _calc_batch_medido(items: list, t_encolado: float) -> Tuple[list, float, float, str]:
    """`_calc_batch` + (espera en el pool, tiempo de cálculo, item más lento)."""
    t0 = time.perf_counter()
    espera = t0 - t_encolado
    peor_dt, peor = 0.0, ""
    out: list = []
    for it in items:
        ti = time.perf_counter()
        out.extend(_calc_batch([it]))
        dt = time.perf_counter() - ti
        if dt > peor_dt:
            peor_dt = dt
            peor = (f"{_beacon_txt(str(it.get('tipo') or it.get('modo') or 'calc'), 16)} "
                    f"{_beacon_txt(str(it.get('code') or ''), 24)} {dt * 1000:.0f} ms"
                    if isinstance(it, dict) else f"item inválido {dt * 1000:.0f} ms")
    return out, espera, time.perf_counter() - t0, peor


@router.post("/v1/calc")
async def excel_calc(request: Request) -> Response:
    """Batch de cálculos YAS para el add-in. Body: {"items":[{"code","modo",
    "valor","plazo","nominales"}...]} → {"results":[{...métricas}|{"error"}]}.
    Siempre 200 con error POR ITEM (una celda rota no rompe a las demás)."""
    import asyncio

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return Response(content='{"error":"body inválido"}',
                        media_type="application/json", status_code=400)
    if not isinstance(body, dict):                # `[1]`, `"x"`, `null`: JSON válido, no un objeto
        return Response(content='{"error":"body inválido: se espera un objeto {\\"items\\":[...]}"}',
                        media_type="application/json", status_code=400)
    items = body.get("items")
    if not isinstance(items, list) or not items:
        return Response(content='{"error":"items vacío"}',
                        media_type="application/json", status_code=400)
    if len(items) > _CALC_MAX_ITEMS:
        return Response(
            content=json.dumps({"error": f"máximo {_CALC_MAX_ITEMS} items por batch"}),
            media_type="application/json", status_code=400)
    t_in = time.perf_counter()
    results, espera, calculo, peor = await asyncio.get_running_loop().run_in_executor(
        None, _calc_batch_medido, items, t_in)
    _ACTIVIDAD.update(calc_ts=time.time(), calc_items=len(items),
                      calc_ms=(espera + calculo) * 1000.0, calcs=_ACTIVIDAD["calcs"] + 1)
    if espera + calculo >= _CALC_LENTO_S:
        _addin_log.warning(
            "[excel calc] lento: %d item(s) · espera del pool %.0f ms · cálculo %.0f ms · más lento: %s",
            len(items), espera * 1000, calculo * 1000, peor)
    return Response(content=json.dumps({"results": results}, ensure_ascii=False,
                                       separators=(",", ":"), default=str),
                    media_type="application/json")


def _es_ip_literal(host: str) -> bool:
    import ipaddress
    try:
        ipaddress.ip_address((host or "").strip("[]"))
        return True
    except ValueError:
        return False


def _allowed_manifest_hosts(request: Request) -> FrozenSet[str]:
    """Hosts (host[:port]) a los que se permite apuntar el manifest: loopback,
    la IP LAN del propio server, el host de app_base_url si está configurado, y
    el host con el que se está bajando el manifest SÓLO si es una IP literal.
    Es la barrera contra que un `?base=` apunte el add-in de un colega a un
    host atacante (que capturaría el token OMS que se pega en el taskpane).

    El header Host lo elige el CLIENTE: aceptar cualquier nombre de dominio
    que llegue ahí hacía que la allowlist se validara contra sí misma — un
    dominio del atacante resolviendo HOY a este server entraba solo, el
    manifest quedaba clavado a ese nombre, y mañana el DNS apunta a otro lado
    con el token viajando en la URL. Una IP literal no se puede re-apuntar,
    así que el flujo LAN sigue andando; nombres legítimos (DNS interno /
    Tailscale) se declaran en app_base_url, que es config del server."""
    hosts = {"localhost", "127.0.0.1", "[::1]", "::1"}
    ip = lan_ip()
    if ip:
        hosts.add(ip)
    h = (request.url.hostname or "").lower()
    if h and (h == "localhost" or _es_ip_literal(h)):
        hosts.add(h)
        if request.url.netloc:
            hosts.add(request.url.netloc.lower())
    if settings.app_base_url:
        from urllib.parse import urlsplit
        u = urlsplit(settings.app_base_url)
        if u.hostname:
            hosts.add(u.hostname.lower())
        if u.netloc:
            hosts.add(u.netloc.lower())
    return frozenset(hosts)


def _safe_manifest_base(base: str, request: Request) -> str:
    """Devuelve una URL base http(s) SEGURA para el manifest. Valida el host del
    `?base=` contra la allowlist y RECONSTRUYE la URL desde componentes
    parseados (scheme + host + puerto), descartando userinfo/path/query — así no
    hay forma de inyectar XML ni de apuntar a un host no permitido. Si no valida,
    cae a app_base_url o al host de descarga."""
    from urllib.parse import urlsplit
    allowed = _allowed_manifest_hosts(request)
    cand = (base or "").strip().rstrip("/")
    if cand:
        u = urlsplit(cand)
        host = (u.hostname or "").lower()
        if u.scheme in ("http", "https") and host and host in allowed:
            netloc = host if u.port is None else f"{host}:{u.port}"
            return f"{u.scheme}://{netloc}"
    fallback = (settings.app_base_url or "").rstrip("/")
    if fallback:
        u = urlsplit(fallback)
        if u.scheme in ("http", "https") and u.hostname:
            netloc = u.hostname.lower() if u.port is None else f"{u.hostname.lower()}:{u.port}"
            return f"{u.scheme}://{netloc}"
    # Último recurso: el host de descarga — con la MISMA regla que la
    # allowlist (IP literal / localhost). Un NOMBRE acá tendría el mismo
    # agujero de re-apuntado DNS que se cierra arriba; para servir el add-in
    # por nombre, configurá app_base_url.
    h = (request.url.hostname or "").lower()
    if h and (h == "localhost" or _es_ip_literal(h)):
        return f"{request.url.scheme}://{request.url.netloc}"
    ip = lan_ip()
    if ip:
        return f"{request.url.scheme}://{ip}:{request.url.port or 8000}"
    return f"{request.url.scheme}://127.0.0.1:{request.url.port or 8000}"


def _safe_manifest_token(token: str) -> str:
    """Query `?token=…` para clavar en las URLs del add-in, o "" si no es válido.
    En el runtime CLÁSICO el runtime de funciones es SEPARADO del panel y no
    siempre comparte OfficeRuntime.storage → sin el token en su propia URL, todas
    las celdas dan 401. El token es `secrets.token_urlsafe` (alfabeto
    [A-Za-z0-9_-]): validamos ese alfabeto y longitud, así no hay forma de
    inyectar XML (no interpolamos texto crudo con `<`, `"`, `&`)."""
    tok = (token or "").strip()
    if 8 <= len(tok) <= 128 and all(c.isalnum() or c in "-_" for c in tok):
        return f"?token={tok}"
    return ""


@router.get("/manifest.xml")
async def manifest(request: Request, base: str = Query(""), token: str = Query("")) -> Response:
    """Manifest del add-in con la URL base resuelta: `?base=` explícito (lo usa
    la tarjeta de instalación de /admin para fijar la IP), o app_base_url, o el
    host con el que se está bajando. Se descarga y se sideloadea en Excel — sin
    editar XML a mano. TODO el add-in queda clavado a esa base en esa máquina:
    para otra compu conviene bajarlo apuntado a la IP del server, no al nombre
    de la notebook. El `base` se valida contra una allowlist de hosts y se
    reconstruye desde componentes (no se interpola texto crudo en el XML).

    `?token=` (opcional) se embebe en las URLs de taskpane.html/functions.html
    → el runtime clásico de funciones lee su token de su propia URL (necesario
    donde OfficeRuntime.storage no lo comparte entre runtimes)."""
    base = _safe_manifest_base(base, request)
    qs = _safe_manifest_token(token)
    xml = _MANIFEST_XML.format(app_id=_MANIFEST_ID, base=base, qs=qs)
    return Response(content=xml, media_type="application/xml",
                    headers={"Content-Disposition": 'attachment; filename="oms-bonos-manifest.xml"'})
