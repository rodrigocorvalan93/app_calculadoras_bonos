"""Cauciones BYMA — tasas (TNA) por plazo, leídas del store en memoria (mismo
WS que los bonos). Símbolos `MERV - XMEV - PESOS - {n}D` / `… - DOLAR - {n}D`.

La caución cotiza directo por TNA (no hay TIR que calcular). Complementa las
cauciones de MAE en la pestaña Tasas. Lee sólo de cache → sub-50 ms.

El overnight del riel / Inicio es el plazo del CALENDARIO (`_overnight_n`:
1D normal, 3D viernes, 4D viernes previo a feriado); la tira de Tasas muestra
1D–7D siempre y los plazos largos sólo si operaron (`tira_rows`); el histórico
diario toma el plazo que de verdad operó (`hist_row`, por volumen).
"""
from __future__ import annotations

from typing import Any, Dict, List

from backend.locale_ar import hoy_ba
from backend.services import marketdata_store

# Mismos plazos que el monitor legacy (OMScauciones.PLAZOS_DEFAULT).
PLAZOS: List[int] = [1, 2, 3, 4, 5, 6, 7, 14, 21, 28, 35, 60, 90, 120]


def _dia_ba(epoch: float):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.fromtimestamp(epoch, ZoneInfo("America/Argentina/Buenos_Aires")).date()


def _last_es_de_hoy(snap: Any) -> bool:
    """¿El last del snapshot es DE HOY (fecha BA)? El store es sticky y se
    persiste entre reinicios: un viernes la caución 1D no opera (liquidaría
    sábado) pero el last del jueves seguía contando como tasa viva y el riel
    la mostraba operando. Manda el last_ts del trade; sin last_ts (feeds que
    no mandan date), el updated_at del snapshot."""
    ts = getattr(snap, "last_ts", None)
    if ts:
        from backend.services.historico_writer import _fecha_dato  # lazy
        d = _fecha_dato(ts)
        if d is not None:
            return d >= hoy_ba()
    ua = getattr(snap, "updated_at", 0.0) or 0.0
    return bool(ua) and _dia_ba(ua) >= hoy_ba()


def _snap_tocado_hoy(snap: Any) -> bool:
    """¿Hubo ALGÚN tick de este snapshot hoy (fecha BA)? Para el book: unas
    puntas restauradas de la rueda anterior no son puntas de hoy."""
    ua = getattr(snap, "updated_at", 0.0) or 0.0
    return bool(ua) and _dia_ba(ua) >= hoy_ba()


def _moneda_tk(moneda: str) -> str:
    return "DOLAR" if str(moneda).upper().startswith("DOL") else "PESOS"


def symbols(moneda: str = "PESOS") -> List[str]:
    """Símbolos BYMA de caución para sembrar en el WS."""
    m = _moneda_tk(moneda)
    return [f"MERV - XMEV - {m} - {n}D" for n in PLAZOS]


def byma_rows(moneda: str = "PESOS", *, include_close_only: bool = False) -> List[Dict[str, Any]]:
    """Filas de caución BYMA con datos en el store, ordenadas por plazo.

    Por defecto sólo filas con cotización viva (last/bid/offer) — lo que
    muestra la pestaña Tasas. Con `include_close_only` entran también las que
    sólo tienen cierre previo (pre-apertura, mercado cerrado, reinicio del
    server): el feed manda el CL en el snapshot inicial aunque no haya
    operaciones, y el riel lo usa de fallback."""
    store = marketdata_store.get_store()
    m = _moneda_tk(moneda)
    rows: List[Dict[str, Any]] = []
    for n in PLAZOS:
        snap = store.get(f"MERV - XMEV - {m} - {n}D")
        if snap is None:
            continue
        last, bid, offer, close = snap.last, snap.bid, snap.offer, snap.close
        # Un last que NO es de hoy no es tasa viva — es el cierre de la última
        # rueda (viernes: la 1D no opera y el last sticky del jueves la mostraba
        # operando en el riel). Se degrada a cierre; un book sin ticks de hoy
        # (restaurado de la persistencia) tampoco cuenta como puntas vivas.
        if last is not None and not _last_es_de_hoy(snap):
            if close is None:
                close = last
            last = None
        if (bid is not None or offer is not None) and not _snap_tocado_hoy(snap):
            bid = offer = None
        if last is None and bid is None and offer is None:
            if not (include_close_only and close is not None):
                continue
        var = None
        try:
            if last is not None and close not in (None, 0):
                var = last - close          # variación de TNA en puntos
        except (TypeError, ZeroDivisionError):
            var = None
        rows.append({
            "plazo": f"{n}D", "_n": n,
            "moneda": "ARS" if m == "PESOS" else "USD",
            "tasa": last, "bid": bid, "offer": offer, "close": close,
            "var": var, "volumen": snap.volume,
        })
    return rows


def best(moneda: str = "PESOS") -> Dict[str, Any] | None:
    """Caución de referencia: el plazo más corto con tasa (para un KPI)."""
    for r in byma_rows(moneda):
        if r["tasa"] is not None:
            return r
    return None


# Plazos overnight candidatos para el KPI del riel. La caución 1D es la de
# mayor volumen casi siempre; cuando hay feriado/finde por medio el overnight
# rueda al 2D/3D/4D, que es entonces el que concentra el volumen. Por eso
# elegimos por volumen entre estos plazos en vez de fijar 1D a mano.
_RAIL_PLAZOS = (1, 2, 3, 4)


def _pick_short(rows: List[Dict[str, Any]]) -> Dict[str, Any] | None:
    """Entre los plazos overnight (1D–4D), el de mayor volumen; sin volumen
    reportado, el más corto de esas candidatas. None si NINGÚN plazo cae en
    1D–4D: un tenor más largo (p. ej. 14D) NO es el overnight y mostrarlo como
    tal confunde (el monitor llegó a mostrar '14D' cuando el 1D aún no operaba).
    Antes el fallback era `(short or rows)[0]` → cuando no había 1D–4D vivo caía
    al plazo más corto de TODOS, que podía ser el 14D. Mejor nada que un tenor
    equivocado."""
    # El overnight del calendario también es candidato cuando cae fuera de
    # 1D–4D (5D el 23/12/2026: el 24 no se liquida y el 25 es feriado); si no,
    # ese día la serie diaria quedaba sin caución.
    on = _overnight_n()
    short = [r for r in rows if r["_n"] in _RAIL_PLAZOS or r["_n"] == on]
    if not short:
        return None
    with_vol = [r for r in short if r["volumen"] is not None]
    if with_vol:
        return max(with_vol, key=lambda r: r["volumen"] or 0.0)
    return short[0]


def _overnight_n(hoy=None) -> int:
    """Plazo (en días) del overnight de la RUEDA por CALENDARIO: la caución
    overnight vence el próximo día hábil, así que n = (próximo hábil después de
    la rueda) − rueda. 1D normal; 3D un viernes; 4D un viernes previo a feriado
    del lunes (el 09/10/2026 con el 12/10 feriado) o un jueves con viernes
    feriado + finde. Un sábado / domingo / feriado la "rueda" es el último
    hábil (el store muestra esa rueda), no hoy. Ante cualquier problema con el
    calendario, 1D: el riel nunca se cae por una fecha."""
    from datetime import timedelta

    try:
        import dias_habiles as dh
        rueda = hoy or hoy_ba()
        while dh.siguiente_dia_habil_ar(rueda) != rueda:      # finde / feriado → la rueda anterior
            rueda -= timedelta(days=1)
        # `liquidacion`: una caución no puede vencer en una rueda sin liquidación
        # (el 23/12/2026 el overnight es 5D, al 28: el 24 no se liquida).
        return (dh.liquidacion(rueda, 1) - rueda).days
    except Exception:  # noqa: BLE001
        return 1


def _placeholder(moneda: str, n: int) -> Dict[str, Any]:
    """Fila sin dato de un plazo que HOY no está en el store (ni vivo ni con
    cierre): misma forma que las de byma_rows, con `sin_dato`."""
    return {"plazo": f"{n}D", "_n": n,
            "moneda": "ARS" if _moneda_tk(moneda) == "PESOS" else "USD",
            "tasa": None, "bid": None, "offer": None, "close": None,
            "var": None, "volumen": None, "sin_dato": True}


def rail_pick(moneda: str = "PESOS", *, calendario: bool = True) -> Dict[str, Any] | None:
    """Caución overnight de referencia.

    `calendario=True` (riel / Inicio): el plazo del overnight sale del
    CALENDARIO (`_overnight_n`: vence el próximo día hábil → 1D normal, 3D un
    viernes, 4D un viernes previo a feriado del lunes) y se muestra ESE plazo:
    operado hoy, o su cierre previo marcado `es_cierre`, o `sin_dato` si el
    store todavía no tiene nada de él. Antes se elegía por volumen entre 1D-4D
    y el viernes 09/10/2026 (lunes feriado) el riel mostraba "3D · cierre
    previo" — el overnight "normal" de un viernes, pero ese día el 3D vence en
    feriado y lo que opera es el 4D. Si el plazo del calendario no está en el
    store pero OTRO plazo 1D-4D operó HOY, gana el que operó (el mercado sabe
    más que nuestro calendario: un feriado que `holidays` no trae); nunca el
    cierre viejo de un plazo que no es el del día.

    `calendario=False` (hist_row): el plazo que REALMENTE operó más (mayor
    volumen entre 1D-4D) — lo que corresponde a la serie histórica, que no
    inventa un plazo que no operó.

    En ambos: nunca un plazo fuera de 1D-4D; sin NINGÚN dato de caución, None."""
    all_rows = byma_rows(moneda, include_close_only=True)
    if calendario:
        n = _overnight_n()
        r = {row["_n"]: row for row in all_rows}.get(n)
        if r is not None:
            if r["tasa"] is not None:
                _memo_hoy(moneda, r)
                return r
            pick = dict(r)
            if r["close"] is not None:
                pick.update(tasa=r["close"], var=None, es_cierre=True)   # existe pero aún no operó
            else:
                pick.update(tasa=None, var=None, sin_dato=True)          # sólo puntas, sin cierre ni operación
            return pick
        live = _pick_short([r for r in all_rows if r["tasa"] is not None])
        if live is not None:
            _memo_hoy(moneda, live)
            return live
        return _placeholder(moneda, n) if all_rows else None
    pick = _pick_short([r for r in all_rows if r["tasa"] is not None])
    if pick is not None:
        _memo_hoy(moneda, pick)
        return pick
    closed = _pick_short([r for r in all_rows if r["close"] is not None])
    if closed is None:
        return None
    pick = dict(closed)
    pick.update(tasa=pick["close"], var=None, es_cierre=True)
    return pick


# Plazos que la tira de Tasas muestra SIEMPRE (pedido del desk 09/10): 1D a
# 7D con lo que haya — tasa viva, sólo puntas, cierre previo o "hoy no hay" —
# porque son los plazos que uno mira para ubicar el overnight del día; de 14D
# en adelante sólo los que operaron hoy.
TIRA_FIJA = (1, 2, 3, 4, 5, 6, 7)


def tira_rows(moneda: str = "PESOS") -> List[Dict[str, Any]]:
    """Filas de la tira de cauciones de la pestaña Tasas, ordenadas por plazo.

    1D–7D van siempre: con cotización viva como en byma_rows; con sólo cierre
    previo o sin snapshot, una fila `sin_dato` ("hoy no hay": el 1D y el 2D un
    viernes, el 3D cuando el lunes es feriado) que conserva `close` si lo hay.
    Los plazos más largos (14D, 21D, …) entran sólo si OPERARON hoy (tasa viva
    + volumen > 0; un volumen sticky de otra rueda no cuenta porque el last de
    esa rueda ya se degradó a cierre). `es_overnight` marca el plazo del
    calendario (_overnight_n). Lista vacía si el store no tiene NINGUNA caución
    de la moneda (la pestaña muestra "¿broker offline?")."""
    por_n = {r["_n"]: r for r in byma_rows(moneda, include_close_only=True)}
    if not por_n:
        return []
    on = _overnight_n()
    out: List[Dict[str, Any]] = []
    for n in PLAZOS:
        r = por_n.get(n)
        if n in TIRA_FIJA:
            if r is None:
                r = _placeholder(moneda, n)
            else:
                r = dict(r)
                r["sin_dato"] = r["tasa"] is None and r["bid"] is None and r["offer"] is None
        else:
            if r is None or r["tasa"] is None or not ((r["volumen"] or 0.0) > 0):
                continue
            r = dict(r)
            r["sin_dato"] = False
        r["es_overnight"] = n == on
        out.append(r)
    return out


def rail_picks() -> List[Dict[str, Any]]:
    """Cauciones overnight de referencia para el riel, en orden ARS → USD.
    Sólo incluye las monedas con dato en el store (lista vacía si no hay)."""
    out: List[Dict[str, Any]] = []
    for moneda in ("PESOS", "DOLAR"):
        pick = rail_pick(moneda)
        if pick is not None:
            out.append(pick)
    return out


def vwap_evnv(snap: Any, dias: int) -> float | None:
    """Tasa promedio ponderada del día SI viene codificada en los acumuladores
    EV/NV del feed — dato del server en cada snapshot, NO una grabación local
    (mismo espíritu que el VWAP de bonos = EV/NV×100 que ya usa Mercado). Si
    para caución un acumulador es el contado y el otro el monto a vencimiento,
    entonces (mayor/menor − 1) · 365/n es el VWAP de tasa.

    AUTOVALIDADO contra el propio rango del día que publica la API: sólo se
    devuelve si cae entre el mínimo y el máximo operados (±0,5 pp). Si el
    broker manda EV = NV (una sola plata), da 0% fuera de rango → None: jamás
    un número inventado. No hay endpoint alternativo: `rest/data/getTrades`
    responde `{trades: []}` para caución (ver
    proyecto_cauciones_ml/diagnostico_endpoints.py)."""
    try:
        ev, nv = getattr(snap, "volume", None), getattr(snap, "nominal", None)
        lo, hi = getattr(snap, "low", None), getattr(snap, "high", None)
        if not ev or not nv or ev <= 0 or nv <= 0 or dias <= 0:
            return None
        if lo is None or hi is None:
            return None                      # sin rango del día no hay validación
        r = float(ev) / float(nv)
        if r < 1.0:                          # orientación desconocida: probar ambas
            r = 1.0 / r
        tasa = (r - 1.0) * 365.0 / float(dias) * 100.0
        if not (float(lo) - 0.5 <= tasa <= float(hi) + 0.5):
            return None
        return tasa
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def book(moneda: str = "PESOS", dias: int = 1) -> Dict[str, Any] | None:
    """Detalle completo de UNA caución para el card del libro en Tasas:
    stats del día + profundidad con acumulado (tasa por nivel, monto en $)
    + VWAP del día si el feed lo codifica (vwap_evnv). Todo del store en
    memoria (sub-ms). Las puntas y stats restauradas de otra rueda no cuentan
    (mismos guards que byma_rows); None si el store no conoce el símbolo."""
    from datetime import timedelta

    m = _moneda_tk(moneda)
    n = int(dias)
    snap = marketdata_store.get_store().get(f"MERV - XMEV - {m} - {n}D")
    if snap is None:
        return None
    hoy = _snap_tocado_hoy(snap)
    last_hoy = snap.last is not None and _last_es_de_hoy(snap)

    def levels(raw):
        out: List[Dict[str, Any]] = []
        cum = 0.0
        for lvl in (raw if hoy else None) or []:
            tasa, monto = lvl.get("price"), lvl.get("size")
            cum += (monto or 0.0)
            out.append({"tasa": tasa, "monto": monto, "cum": cum})
        for lvl in out:                    # fracción → degradé de profundidad
            lvl["frac"] = lvl["cum"] / cum if cum > 0 else 0.0
        return out

    last = snap.last if last_hoy else None
    close = snap.close if snap.close is not None else (None if last_hoy else snap.last)
    var = (last - close) if (last is not None and close is not None) else None
    return {
        "plazo": f"{n}D", "dias": n,
        "moneda": "ARS" if m == "PESOS" else "USD",
        "tasa": last, "close": close, "var": var,
        # Stats "del día" gateadas por OPERACIÓN de hoy (last_hoy), no por
        # cualquier tick: con la caución cotizada pero sin operar (viernes,
        # pre-apertura), un cambio de puntas prendía `hoy` y el card mostraba
        # el OHLC/monto/ops/VWAP de AYER como si fueran de hoy. La profundidad
        # (levels) sí usa `hoy`: las puntas vigentes son de esta rueda.
        "open": snap.open if last_hoy else None,
        "high": snap.high if last_hoy else None,
        "low": snap.low if last_hoy else None,
        "monto": snap.volume if last_hoy else None,  # EV — $ operado en el día
        "ops": snap.trade_count if last_hoy else None,
        "vwap": vwap_evnv(snap, n) if last_hoy else None,
        "vencimiento": (hoy_ba() + timedelta(days=n)).isoformat(),
        "bids": levels(snap.bids), "offers": levels(snap.offers),
        "es_hoy": hoy,
    }


# Último pick o/n VÁLIDO visto HOY por moneda: {moneda: (fecha BA, pick)}. Lo
# alimenta rail_pick (corre en cada refresh del riel de todas las pestañas) y
# lo usa hist_row como red de seguridad: si a la hora del autosave el store ya
# no tiene la tasa como "de hoy" (feed que degrada a cierre, reinicio, símbolo
# que quedó sin tick), el histórico igual se lleva la última caución operada
# hoy en vez de un hueco. Sólo memoria del proceso; se descarta al cambiar el día.
_ULTIMO_HOY: Dict[str, tuple] = {}


def _pick_valido(pick: Dict[str, Any] | None) -> bool:
    # La serie es "caución o/n": si el fallback del riel cayó a un plazo
    # fuera de 1D-4D (p. ej. sólo operó la 7D), NO vale — mezclar tenors
    # haría las Δ día contra día incomparables.
    return bool(pick) and not pick.get("es_cierre") and pick.get("tasa") is not None \
        and pick.get("_n") in _RAIL_PLAZOS


def _memo_hoy(moneda: str, pick: Dict[str, Any] | None) -> None:
    if _pick_valido(pick):
        _ULTIMO_HOY[_moneda_tk(moneda)] = (hoy_ba(), dict(pick))


def reset_memo() -> None:
    """Olvida los picks memorizados (tests / reinicio lógico)."""
    _ULTIMO_HOY.clear()


def ultimo_hoy(moneda: str = "PESOS") -> Dict[str, Any] | None:
    """El último pick o/n válido de HOY (o None): diagnóstico y fallback."""
    m = _ULTIMO_HOY.get(_moneda_tk(moneda))
    return dict(m[1]) if m and m[0] == hoy_ba() else None


def hist_row(moneda: str = "PESOS") -> Dict[str, Any] | None:
    """Dato de caución overnight para el HISTÓRICO diario: el plazo o/n real
    del día (rail_pick: mayor volumen entre 1D-4D → un viernes cae solo al 3D
    y pre-feriado al 4D, así la serie no tiene huecos), con la tasa operada
    HOY (jamás el cierre de otra rueda) y el VWAP del día si el feed lo
    codifica en EV/NV (ver vwap_evnv — todo dato de API, nada grabado).
    Si el pick en vivo ya no vale (ver _ULTIMO_HOY), cae al último válido
    visto hoy; None sólo si hoy no se vio ninguna caución o/n operada."""
    pick = rail_pick(moneda, calendario=False)     # lo que OPERÓ (volumen), no el plazo del calendario
    if not _pick_valido(pick):
        pick = ultimo_hoy(moneda)
        if pick is None:
            return None
    snap = marketdata_store.get_store().get(
        f"MERV - XMEV - {_moneda_tk(moneda)} - {pick['_n']}D")
    return {"plazo_d": pick["_n"], "tna": pick["tasa"],
            "vwap": vwap_evnv(snap, pick["_n"]) if snap is not None else None,
            "monto": pick.get("volumen")}


def diagnostico(moneda: str = "PESOS") -> str:
    """Una línea para el log del autosave: por qué (no) hay caución o/n hoy."""
    try:
        pick = rail_pick(moneda)
        memo = ultimo_hoy(moneda)
        if pick is None:
            return "sin snapshots de caución en el store (¿símbolos no suscriptos?)"
        return (f"pick {pick.get('plazo')} tasa={pick.get('tasa')} cierre={bool(pick.get('es_cierre'))} "
                f"vol={pick.get('volumen')} · memo hoy={'sí' if memo else 'no'}")
    except Exception as exc:  # noqa: BLE001
        return f"diagnóstico falló: {exc}"
