"""Market data diagnostics + snapshot lookup endpoints.

For now this is enough to verify the WS pipeline:

  GET /market/diag                 → JSON: WS stats + store stats
  GET /market/snapshot/{code}      → JSON: latest snapshot for a code
                                     (resolves to a BYMA ticker on both
                                     24hs and CI)

The proper Mercado tab (curve table + book detail UI) lands once the
WS pipeline has been validated against a live broker.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, AsyncIterator, Dict

from fastapi import APIRouter, Query, Request
from fastapi.responses import PlainTextResponse, StreamingResponse

from backend.services import fx as fx_svc, marketdata_store as mds, primary_ws, symbols as syms

router = APIRouter(prefix="/market", tags=["market"])
logger = logging.getLogger("backend.market")


@router.get("/seq", response_class=PlainTextResponse)
async def seq() -> PlainTextResponse:
    """Secuencia global del store (texto plano, ~µs). Fallback del front
    cuando EventSource no está disponible (ver /market/events): la sondea
    cada 1 s y dispara `md-update` sólo cuando avanza."""
    return PlainTextResponse(str(mds.get_store().seq()))


# Cadencia del chequeo interno de la seq por conexión SSE. Es un int bajo
# mutex (~µs): 4 chequeos/s por cliente no mueven la aguja, y la latencia
# tick→pantalla queda en ≤250 ms + render (vs ~1 s del polling HTTP).
_SSE_TICK_SECONDS = 0.25
_SSE_HEARTBEAT_SECONDS = 15.0


@router.get("/events")
async def events(request: Request) -> StreamingResponse:
    """SSE: pushea la secuencia del store cuando avanza (+ heartbeat como
    comentario cada 15 s para que proxies/keep-alives no corten la conexión).

    Reemplaza el polling 1/s de /market/seq: cero requests de sondeo, latencia
    de tick casi instantánea y — clave en el celular — la radio del teléfono
    no se despierta una vez por segundo. El primer evento manda la seq actual
    como baseline. El cliente cae solo al polling si EventSource falla
    (static/js/app.js). Al cortarse el stream queda UNA línea en el log
    (cliente, duración, eventos): el access log sólo ve la apertura y
    `_QuietPolls` la calla, así que un churn de reconexiones cada 2 s —
    proxy que no streamea, pool de conexiones del browser lleno — era
    invisible."""
    cliente = f"{request.client.host}:{request.client.port}" if request.client else "?"

    async def gen() -> AsyncIterator[str]:
        store = mds.get_store()
        last = None
        t0 = beat = time.monotonic()
        eventos = 0
        try:
            # retry: cuánto espera EventSource antes de reconectar solo.
            yield "retry: 2000\n\n"
            while True:
                cur = store.seq()
                now = time.monotonic()
                if cur != last:
                    last = cur
                    beat = now
                    eventos += 1
                    yield f"data: {cur}\n\n"
                elif now - beat >= _SSE_HEARTBEAT_SECONDS:
                    beat = now
                    yield ": hb\n\n"
                await asyncio.sleep(_SSE_TICK_SECONDS)
        finally:
            dur = time.monotonic() - t0
            logger.info("[sse] %s cerró el stream tras %.0f s · %d eventos", cliente, dur, eventos)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-store",
        "X-Accel-Buffering": "no",   # nginx/proxies: no bufferear el stream
    })


_codes_cache: Dict[str, Any] = {}


@router.get("/codes")
async def codes() -> Dict[str, Any]:
    """Universo de códigos para el buscador Ctrl+K: [{c, v}] (código +
    vencimiento). El universo es estático por proceso → se arma UNA vez y
    después es un dict lookup (~ns). ~554 bonos ≈ 15 KB gzipeados una vez
    por sesión de navegador (el cliente lo cachea en memoria)."""
    if not _codes_cache:
        from backend.services import bond_universe
        bond_universe.ensure_loaded()
        items = []
        for code in bond_universe.all_codes():
            o = bond_universe.get(code)
            v = getattr(o, "vencimiento", None)
            try:
                v_iso = (v.date() if hasattr(v, "date") else v).isoformat() if v else ""
            except Exception:  # noqa: BLE001
                v_iso = ""
            items.append({"c": code, "v": v_iso})
        _codes_cache["items"] = items
    return {"items": _codes_cache["items"]}


@router.get("/diag")
async def diag(md: str = Query(""), plazo: str = Query("24hs")) -> Dict[str, Any]:
    """`?md=<código o símbolo>` espía ESE símbolo: la respuesta suma `md_crudo`
    con los últimos `marketData` tal como los mandó el broker (pedirlo, esperar
    a que el bono mueva y volver a pedirlo). `?md=-` lo apaga."""
    from backend.services import equities
    ws = primary_ws.get_ws_client()
    store = mds.get_store()
    try:
        indices = equities.merval_diag()
    except Exception as exc:  # noqa: BLE001 — el diag nunca se cae por el índice
        indices = {"error": str(exc)}
    out = {
        "ws": ws.stats(),
        "store": store.stats(),
        "authenticated": ws.authenticated,
        "indices": indices,
    }
    # Latido del servidor: demora del event loop (ventana de 10 min + totales)
    # y TODAS las tareas de fondo con su último "sigo vivo" (lectura de memoria).
    try:
        from backend.services import latido
        out["latido"] = latido.estado()
    except Exception as exc:  # noqa: BLE001 — el diag nunca se cae por esto
        out["latido"] = {"error": str(exc)}
    try:
        from backend.services import gc_fondo
        out["gc"] = gc_fondo.estado()               # última colección periódica (ms, completa)
    except Exception:  # noqa: BLE001
        pass
    pedido = "".join(ch for ch in (md or "") if ch.isprintable()).strip()[:80]
    if pedido:
        if pedido == "-":
            sym = None
        elif " - " in pedido:
            sym = pedido
        else:
            from backend.services import bond_universe
            sym = syms.md_symbol(bond_universe.resolve(pedido) or pedido.upper(), plazo if plazo in ("24hs", "CI") else "24hs")
        try:
            out["md_crudo"] = ws.espiar(sym)
        except Exception as exc:  # noqa: BLE001
            out["md_crudo"] = {"error": str(exc)}
    return out


@router.get("/health")
async def market_health(request: Request) -> Dict[str, Any]:
    """Estado del feed para el dot de la topbar (liviano; el front lo sondea cada
    ~15 s). Dos alarmas distintas:

    - `feed_down`: sesión del broker abierta PERO el WS desconectado.
    - `warn` (md_stale/data_stale): el caso silencioso — WS CONECTADO pero sin
      market data (broker que autentica y no streamea): el seq sigue avanzando
      por MAE/pollers y los precios que se ven son los persistidos de la última
      rueda buena. Sólo alarma en rueda y con sesión — sin falsos positivos de
      noche ni en paper/dev. Ver services.feed_health.

    `asset_v` = versión de los estáticos con la que se sirvió la página
    (`data-asset-v` del body): si cambió, la pestaña quedó abierta a través de
    un deploy y app.js ofrece recargar."""
    from backend.services import feed_health

    out = feed_health.snapshot()
    out["asset_v"] = getattr(request.app.state, "asset_v", None)
    # El código en disco ya no es el de este proceso (otra PC actualizó y
    # OneDrive trajo los archivos): la pestaña muestra «cerrá y volvé a abrir
    # la app» (app.js checkVersion). Lectura de memoria.
    from backend.services import version_proceso
    if version_proceso.estado()["cambio"]:
        out["reiniciar"] = True
    return out


@router.get("/fx")
async def fx(plazo: str = Query("24hs")) -> Dict[str, Any]:
    """Implicit FX reference: CCL (USD/cable) + USB (MEP) from the
    top-volume liquid sovereign, computed off the in-process store."""
    return fx_svc.get_fx(plazo).to_dict()


@router.get("/snapshot/{code}")
async def snapshot(code: str, plazo: str = Query("24hs")) -> Dict[str, Any]:
    """Latest known market data for a calc code."""
    store = mds.get_store()
    sym_24hs = syms.md_symbol(code, "24hs")
    sym_ci = syms.md_symbol(code, "CI")
    pref = sym_24hs if plazo.lower().startswith("24") else sym_ci
    main = store.get(pref)
    # `last_native`: el último convertido al basis de la ficha (una especie
    # pesos de un hard-dollar ÷ FX de pago) — lo que el autofill de YAS tiene
    # que poner en el input. Antes Alpine usaba el `last` crudo y en AL30 /
    # GD30 precargaba un precio en pesos sobre una ficha en dólares.
    # `quote`: convención de cotización de la ficha (CLEAN / DIRTY): le dice a
    # YAS en cuál de sus dos celdas de precio va ese último.
    quote = None
    try:
        from backend.services import pricing as _pricing
        last_native = _pricing.market_last_native(code, "24hs" if plazo.lower().startswith("24") else "CI")
        quote = str((_pricing.bond_meta(code) or {}).get("quote_price_cnv") or "").upper() or None
    except Exception:  # noqa: BLE001
        last_native = None
    return {
        "code": code,
        "symbol": pref,
        "last_native": last_native,
        "quote": quote,
        "snapshot": main.to_dict() if main else None,
        "also_known": {
            sym_24hs: store.get(sym_24hs).to_dict() if store.get(sym_24hs) else None,
            sym_ci: store.get(sym_ci).to_dict() if store.get(sym_ci) else None,
        },
    }
