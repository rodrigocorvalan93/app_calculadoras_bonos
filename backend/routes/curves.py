"""Curves routes — Phase 2 step 1.

For now the table is static metadata (Vto / Moneda / Cupón / TIPO TASA /
Index / Ajuste) for every bond in the chosen curve. Live prices and
the TIREA column land in step 2, once the broker session is in place.
"""
from __future__ import annotations

import asyncio
import functools
import gzip
import itertools
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, Dict, List
from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from backend.config import settings
from backend.locale_ar import fmt_num, fmt_pct, hoy_ba, parse_ar_num
from backend.cache_seq import seq_cached
from backend.services import auth as auth_svc, bond_universe, curves, fx as fx_svc, historico_byma, instruments, mae as mae_svc, marketdata_store, patas, positions, pricing, symbols as syms

# Shared pool — the per-bond TIR compute is CPU-bound and the cache
# hits keep the work small, but the first poll after a price tick still
# benefits from fan-out across cores.
_row_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="curve-rows")
_bg_tasks: set = set()      # refs vivas de tasks fire-and-forget (create_task guarda débil)
# (código, plazo, fuente, settle, ts MAE, versión 5D | pata + símbolo, libro,
# huella del índice) → (seq del símbolo, fila, FX usado o None, vence). Ver
# _rows_for. `vence` (monotonic) sólo en una fila SIN métricas, ver
# `_fila_sin_metricas`; None = vale mientras no cambie la seq.
_ROW_MEMO: Dict[tuple, tuple] = {}
_ROW_MEMO_MAX = 4096
# Una fila con precio pero sin TIR salió de un cálculo que falló (el cache de
# errores de pricing vence a los 120 s): se re-arma pasado este lapso aunque
# el bono no tickee. Con un margen por código para no re-armar todas juntas.
_ROW_SIN_METRICAS_S = 125.0
_ROW_SIN_METRICAS_JITTER = 40


def _fila_sin_metricas(r: dict | None) -> bool:
    """Fila con precio de referencia valuable pero sin TIREA (o, con libro, una
    punta con precio y sin su TIR): `compute_metrics` falló. No es un estado
    del bono — un fallo transitorio (índices a mitad de un refresh) quedaba
    memoizado hasta el próximo tick de ESE bono: TIR / TNA / Duration en "—"
    el resto del día para uno valuado a cierre (auditoría 09/12)."""
    if not r or r.get("px_calc") is None:
        return False
    if r.get("tirea") is None:
        return True
    if "tirea_bid" in r:                                   # filas con libro
        return ((r.get("bid") is not None and r.get("tirea_bid") is None)
                or (r.get("offer") is not None and r.get("tirea_offer") is None))
    return False


def _podar_row_memo() -> None:
    """Al tope, se va la mitad MÁS VIEJA (orden de inserción del dict; una fila
    re-armada se reasigna en su lugar, así que el frente es lo que nadie
    pidió hace más). Antes `clear()`: con ~4000 entradas vivas (Curvas +
    Mercado + Inicio × plazos) cada tope re-armaba TODAS las curvas en el
    tick siguiente — un pico de cientos de ms cada tanto (revisión 22/10)."""
    _podar_mitad(_ROW_MEMO)


def _podar_mitad(memo: dict) -> None:
    """Saca la mitad más vieja (orden de inserción). En los memos del HTML por
    fila la key lleva la seq del símbolo, así que lo viejo es, casi todo, HTML
    de ticks que ya pasaron; con `clear()` cada tope re-renderizaba TODAS las
    tablas abiertas en el tick siguiente (26/11)."""
    for k in list(itertools.islice(memo, len(memo) // 2)):
        memo.pop(k, None)

router = APIRouter(prefix="/curves", tags=["curves"])


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(request, template, ctx)


# ── Memo del HTML por fila de Curvas ──────────────────────────────────────────
# Jinja de la tabla completa de una curva corporativa (170 filas × 20 celdas
# con filtros) medía 22 ms por render, y se rehacía ENTERA en cada seq nueva
# aunque hubiera cambiado un solo bono (auditoría 30/09: p95 52 ms en tick).
# La fila sale idéntica mientras no cambie su dict (`_rk` = key + seq del
# símbolo en _ROW_MEMO) ni su fracción de volumen (relativa al máximo de la
# tabla): se cachea el <tr> ya renderizado y compactado, y un tick re-renderiza
# sólo las filas que cambiaron. Las filas sin `_rk` (especie pesos de un
# hard-dollar en la vista nativa, fuente MAE) se renderizan siempre; las de una
# vista por pata llevan `_rk` con el FX que usaron (26/11).
_CROW_MEMO: Dict[tuple, str] = {}
_CROW_MAX = 8192
_CROW_STATS: Dict[str, int] = {"render": 0, "hit": 0}


def _curve_rows_html(templates: Any, rows: list[dict], plazo: str) -> list[str]:
    env = templates.env
    fila = env.get_template("partials/curve_row.html").module.fila
    compact = env.filters["compact"]
    out: list[str] = []
    for r in rows:
        rk = r.get("_rk")
        k = (rk, plazo, round(float(r.get("volume_frac") or 0.0), 3)) if rk is not None else None
        h = _CROW_MEMO.get(k) if k is not None else None
        if h is None:
            h = str(compact(fila(r, plazo)))
            _CROW_STATS["render"] += 1
            if k is not None:
                if len(_CROW_MEMO) >= _CROW_MAX:
                    _podar_mitad(_CROW_MEMO)
                _CROW_MEMO[k] = h
        else:
            _CROW_STATS["hit"] += 1
        out.append(h)
    return out


# ── Memo del HTML por fila de Mercado ─────────────────────────────────────────
# Mismo patrón que Curvas: la tabla completa (`/mercado/table`, 163 filas × 26
# celdas con filtros) rehacía TODO el Jinja en cada tick aunque el delta por
# filas ya cubría el refresco — medido 07/10: 46 ms p50 por request con un solo
# símbolo cambiado (1,6 s de 2,5 s del perfil eran la macro de la fila), más
# dos regex `compact` sobre los 228 KB. La fila es idéntica mientras no cambie
# su dict (`_rk`), el plazo/leg/fuente/ym y su fracción de nominal (relativa al
# máximo de la tabla): se cachea el <tr> ya compactado y un tick re-renderiza
# sólo las filas que cambiaron. El delta (/mercado/rows) usa el mismo memo, así
# el markup de una fila sale IDÉNTICO por los dos caminos (y el delta deja
# cebada la fila para la próxima tabla completa).
_MROW_MEMO: Dict[tuple, str] = {}
_MROW_MAX = 8192
_MROW_STATS: Dict[str, int] = {"render": 0, "hit": 0}


def _mercado_rows_html(templates: Any, rows: list[dict], plazo: str, leg: str,
                       fuente: str, ym: str) -> list[str]:
    env = templates.env
    fila = env.get_template("partials/mercado_row.html").module.fila
    compact = env.filters["compact"]
    out: list[str] = []
    for r in rows:
        rk = r.get("_rk")
        k = ((rk, plazo, leg, fuente, ym, round(float(r.get("nominal_frac") or 0.0), 3))
             if rk is not None else None)
        h = _MROW_MEMO.get(k) if k is not None else None
        if h is None:
            h = str(compact(fila(r, plazo, leg, fuente, ym)))
            _MROW_STATS["render"] += 1
            if k is not None:
                if len(_MROW_MEMO) >= _MROW_MAX:
                    _podar_mitad(_MROW_MEMO)
                _MROW_MEMO[k] = h
        else:
            _MROW_STATS["hit"] += 1
        out.append(h)
    return out


def _def_or_mix(key: str | None):
    """CurveDef de una curva normal, o un def sintético para una combinada
    `mix:a,b,c` (para que el template muestre el label sin tocar nada más)."""
    if key and key.startswith("mix:"):
        ks = [k for k in key[4:].split(",") if k]
        return SimpleNamespace(key=key, label=curves.mix_label(ks), bond_type="_mix")
    return curves.curve_def(key) if key else None


# Leg → cable/MEP ticker suffix. ARS (pesos) is resolved separately because
# its ticker is base+"O" (corporates) or base (globales).
_LEG_SUFFIX = {"USD": "C", "USB": "D"}


def _pesos_de_dolar(code: str, meta: dict | None) -> bool:
    """¿`code` es la especie en PESOS (o la referencia clean) de un bono
    hard-dollar? Ficha con Moneda USD/USB pero ticker sin sufijo C/D (AL30,
    GD30, BPOC7): el store cotiza esa especie en ARS, así que el precio debe
    dividirse por el FX de la moneda de pago (MEP si USB, cable si USD) antes
    de cualquier cálculo. Crudo, el precio en pesos entraba a la calculadora
    del bono en dólares y la TIR daba -100% en todo el libro."""
    return bool(meta) and pricing.es_especie_pesos(code)


# ── TIR de la pata cruzada: reconvertida o al precio que entra (26/11) ───────
# Ver un global (ficha cable) en su pata MEP, o un bonar (ficha MEP) en su pata
# cable, admite dos lecturas de la TIR:
#   · RECONVERTIDA (default): el precio de la pata se lleva al dólar de la
#     ficha (× MEP ÷ CCL o × CCL ÷ MEP: se le saca / suma el canje) → es la
#     misma TIR del bono, se compare por la pata que se compare;
#   · DIRECTA (`leg=USB.dir` / `USD.dir`): el precio de la pata entra TAL CUAL
#     contra el flujo de la ficha → lo que rinde comprar por esa pata y cobrar
#     los dólares del bono (difiere de la otra en ≈ canje / duration). Es la
#     misma «TIR directa» que el histórico guarda para la pata cruzada.
# El modo viaja ADENTRO del valor de `leg` a propósito: todo lo que ya lleva la
# pata (keys de los memos, delta por filas, link del libro, what-if, gráfico)
# lleva el modo sin tocar nada → tabla, delta y libro no pueden quedar en modos
# distintos. La pata en PESOS no tiene lectura directa (pesos contra un flujo en
# dólares): siempre ÷ FX.
_LEG_DIR = ".dir"


def _leg_modo(leg: str) -> tuple[str, bool]:
    """('USB', True) para 'USB.dir'; (leg, False) para el resto. El modo
    directo sólo existe sobre una pata dólar (USD / USB)."""
    leg = leg or "native"
    if leg.endswith(_LEG_DIR):
        base = leg[: -len(_LEG_DIR)] or "native"
        return base, base in _LEG_SUFFIX
    return leg, False


def _leg_symbol(code: str, plazo: str, leg: str, store) -> tuple[str, str]:
    """(BYMA symbol, leg_basis) for the requested `leg` of a bond whose
    native ficha is `code` (`…C` cable / `…D` MEP).

    leg="native" (default) uses the code's own ticker — the FX-free path,
    EXCEPT when `code` itself is the pesos species of a hard-dollar bond
    (AL30 / GD30 / BPOC7): its ticker quotes in ARS → basis "ARS".
    "USD"/"USB" point at the cable/MEP ticker; "ARS" at the pesos ticker
    (ISIN sibling when the root differs — BPC7D → BPOC7 — else base+"O"
    for corps / base for globales, whichever the store knows).
    """
    leg = _leg_modo(leg)[0]                 # 'USB.dir' busca el mismo ticker que 'USB'
    base = code[:-1] if code[-1:] in ("C", "D") else code
    if leg in _LEG_SUFFIX:
        raiz = base
        # ON con la ficha cargada SÓLO en la especie "…O" (PLC4O, YMCJO; 9 en
        # el universo): su pata dólar es raíz + D / C (YMCJD), no "YMCJOD" —
        # con el sufijo pegado a la O el libro y la vista por pata pedían un
        # símbolo que no existe (revisión 09/12).
        if raiz is code and len(code) > 3 and code.endswith("O") \
                and _pesos_de_dolar(code, pricing.bond_meta(code)) \
                and bond_universe.get(code[:-1] + "D") is None and bond_universe.get(code[:-1] + "C") is None:
            raiz = code[:-1]
        return syms.md_symbol(raiz + _LEG_SUFFIX[leg], plazo), leg
    if leg == "ARS":
        sib = pricing.pesos_sibling_code(code)
        if sib and sib != code:
            sym_s = syms.md_symbol(sib, plazo)
            if store.get(sym_s) is not None:
                return sym_s, "ARS"
        sym_o = syms.md_symbol(base + "O", plazo)
        sym_b = syms.md_symbol(base, plazo)
        return (sym_o if store.get(sym_o) is not None else sym_b), "ARS"
    if _pesos_de_dolar(code, pricing.bond_meta(code)):
        return syms.md_symbol(code, plazo), "ARS"   # especie pesos de un hard-dollar
    return syms.md_symbol(code, plazo), ""  # native


def _convierte(leg_basis: str, native: str, directo: bool) -> bool:
    """¿El precio de la pata se lleva al dólar de la ficha antes de la TIR?
    Pesos → siempre (÷ FX). Otra pata dólar → sí (canje), salvo modo directo."""
    if not leg_basis or leg_basis == native:
        return False
    return not (directo and leg_basis in _LEG_SUFFIX)


def _px_convertido(px, leg_basis, native, fx):
    """Precio de una pata llevado al dólar de la ficha, a 2 decimales. El
    resultado hereda el ruido del FX implícito (que cambia cada pocos segundos
    y no es mejor que 1e-4), así que más decimales no son más precisión: sólo
    harían recalcular la TIR de toda la curva con cada movimiento del CCL / MEP.
    Un precio que NO se convierte llega exacto a `metrics_for_market_price`."""
    p = fx_svc.normalize_price(px, leg_basis, native, fx)
    return round(p, 2) if p is not None else None


def _depth_frac(levels):
    """Fracción del acumulado por nivel (vs el total de la punta) → degradé
    de profundidad estilo DOM en el book. O(niveles)≤5, costo ~ns."""
    if not levels:
        return levels
    total = levels[-1].get("cum") or 0.0
    for lvl in levels:
        lvl["frac"] = (lvl.get("cum") or 0.0) / total if total > 0 else 0.0
    return levels


def _tirea_at(code: str, price_pct, settle=None):
    """TIREA at an arbitrary price (cached). None if no/invalid price."""
    if price_pct is None:
        return None
    m = pricing.metrics_for_market_price(code, price_pct, settle)
    return (m or {}).get("tirea") if m else None


def _tirea_margen_at(code: str, price_pct, settle=None):
    """(TIREA, margen TNA) al precio dado — el MISMO dict de métricas cacheado
    que usa _tirea_at: el margen ya venía calculado adentro y se descartaba,
    devolverlo es gratis. (None, None) sin precio; margen NaN (bono sin
    benchmark TAMAR/BADLAR) pasa tal cual — ar_pct lo muestra '—'."""
    if price_pct is None:
        return None, None
    m = pricing.metrics_for_market_price(code, price_pct, settle) or {}
    return m.get("tirea"), m.get("margen_tna")


def _px_cls(px, close) -> str:
    """Color de letra de un precio vs el cierre previo: verde si sube, rojo
    si baja, gris si el movimiento es < 2 bps (o no hay cierre)."""
    if px is None or close in (None, 0):
        return ""
    try:
        bps = (px / close - 1.0) * 10000.0
    except (TypeError, ZeroDivisionError):
        return ""
    if bps > 2:
        return "px-up"
    if bps < -2:
        return "px-down"
    return "px-flat"


def _dur_sort_key(r: dict):
    """Orden por duration ascendente; los sin duration (None/NaN) al final."""
    d = r.get("duration")
    bad = d is None or d != d
    return (bad, d if not bad else 0.0)


def _row_for_code(code: str, plazo: str, leg: str = "native", fx=None, book: bool = False,
                  fuente: str = "byma", settle: str | None = None) -> dict | None:
    # `settle` = fecha de liquidación del plazo elegido (CI = hoy, 24hs = t+1,
    # ambos explícitos en fecha BA). SIN esto, un precio Contado-Inmediato se descontaba desde
    # t+1: un día de carry mal atribuido → hasta ~150-200 bps de sesgo de TIR en
    # letras cortas, y el mismo bono mostraba TIRs distintas entre YAS-CI (que sí
    # pasa settle) y Curvas-CI. La cache key incluye settle, así CI/24hs no se
    # pisan.
    meta = pricing.bond_meta(code)
    if not meta:
        # Ticker de una pata SIN ficha propia (GD30D de un global, AL30C de un
        # bonar, AEC3O de una ON con sólo la nativa cargada): es la fila de la
        # ficha nativa vista en esa pata — mismo símbolo, misma conversión.
        lg = patas.leg_de(code) if leg == "native" else None
        if lg is None or lg.propia or not lg.basis:
            return None
        r = _row_for_code(lg.calc, plazo, lg.basis, fx, book, fuente, settle)
        if r is not None:
            r["code"] = lg.ticker
        return r
    store = marketdata_store.get_store()
    symbol, leg_basis = _leg_symbol(code, plazo, leg, store)
    snap = store.get(symbol)

    last = snap.last if snap else None
    bid = snap.bid if snap else None
    offer = snap.offer if snap else None
    close = snap.close if snap else None
    open_ = snap.open if snap else None
    high = snap.high if snap else None
    low = snap.low if snap else None
    volume = snap.volume if snap else None       # EV — $ efectivo operado
    nominal = snap.nominal if snap else None      # NV — nominales operados
    bid_size = snap.bid_size if snap else None
    offer_size = snap.offer_size if snap else None
    last_size = snap.last_size if snap else None
    last_ts = snap.last_ts if snap else None
    close_ts = snap.close_ts if snap else None

    # Cualquier leg cuyo basis difiera de la moneda nativa necesita conversión:
    # ARS ÷ el FX nativo, y el CRUCE de dólares (ver un bonar MEP en leg=USD,
    # o un global cable en leg=USB) vía leg → ARS → nativo (× MEP/CCL o
    # × CCL/MEP — la matriz de CLAUDE.md). Antes cp() sólo convertía ARS y el
    # precio de la otra pata dólar entraba CRUDO a la ficha nativa: TIR sesgada
    # por el canje entero (~decenas de bps), plausible e invisible.
    native = (meta.get("moneda") or "USD")
    # Especie pesos de un hard-dollar (AL30/GD30/BPOC7): la ficha propia es la
    # referencia CLEAN — la TIR del precio de pantalla (DIRTY) sale de la ficha
    # NATIVA hermana (…D/…C), la misma que pricea la curva (cache compartido).
    calc = pricing.native_dollar_code(code) or code
    # ¿El precio se lleva al dólar de la ficha? Siempre que el basis difiera,
    # salvo la pata dólar cruzada pedida «al precio que entra» (`….dir`).
    convierte = _convierte(leg_basis, native, _leg_modo(leg)[1])
    if convierte and fx is None:
        fx = fx_svc.get_fx(plazo)        # cacheado — cubre también leg=native sobre especie pesos
    # Una ficha de cálculo CLEAN (referencia tipo Bloomberg SIN nativa cargada:
    # PLC4O, YMCJO) no puede recibir el precio de pantalla, que es DIRTY por
    # VN original: se pasa a su convención. Con nativa cargada (el caso normal)
    # `calc` es DIRTY y esto no corre.
    a_clean = bool(leg_basis) and str((pricing.bond_meta(calc) or {}).get("quote_price_cnv") or "").upper() == "CLEAN"

    def cp(px, exacto=True):
        if px is None:
            return None
        if convierte:
            px = (fx_svc.normalize_price if exacto else _px_convertido)(px, leg_basis, native, fx)
        if a_clean and px is not None:
            px = pricing.dirty_a_cotizacion(calc, px, settle)
        return px

    def cm(px):
        """El precio que entra a la MÉTRICA: el de `cp`, con lo convertido por
        FX a 2 decimales (ver `_px_convertido`). `px_calc` sigue exacto."""
        return cp(px, False)

    # Precio de referencia: last (LA) si operó hoy; si no, cierre previo (CL).
    if last is not None:
        ref_px, price_source, price_date = last, "LA", last_ts
    elif close is not None:
        ref_px, price_source, price_date = close, "CL", close_ts
    else:
        ref_px, price_source, price_date = None, None, None

    m = (pricing.metrics_for_market_price(calc, cm(ref_px), settle) or {}) if ref_px is not None else {}

    # VWAP = efectivo / nominales * 100 (misma escala que el precio cotizado).
    vwap = None
    try:
        if volume and nominal:
            vwap = volume / nominal * 100.0
    except (TypeError, ZeroDivisionError):
        vwap = None

    # Variación vs cierre previo.
    var_pct = var_px = None
    try:
        if last is not None and close not in (None, 0):
            var_px = last - close
            var_pct = (last / close - 1.0) * 100.0
    except (TypeError, ZeroDivisionError):
        var_pct = var_px = None

    # Δ yield (bps) = TIREA(last) − TIREA(close).
    delta_yield_bps = None
    if last is not None and close is not None and last != close:
        ty_last = m.get("tirea") if price_source == "LA" else _tirea_at(calc, cm(last), settle)
        ty_close = _tirea_at(calc, cm(close), settle)
        if ty_last is not None and ty_close is not None and ty_last == ty_last and ty_close == ty_close:
            delta_yield_bps = (ty_last - ty_close) * 10000.0

    # %5D: precio de referencia vs cierre de hace 5 ruedas. El feed no lo trae;
    # sale de la base diaria propia (historico_byma.ref_5d: mapa 1×/día, acá
    # un lookup ~ns). SÓLO en la pata nativa (leg_basis vacío): la base guarda
    # el precio de pantalla del ticker propio de cada código (build_rows), así
    # que en las vistas ARS/USD/USB se compararían monedas distintas (GD30C en
    # leg=ARS vs su cierre en cable → +130.000 %). Las 5 ruedas las cuenta
    # ref_5d desde el último día hábil (sábado/feriado: desde el viernes).
    ret_5d = ret_5d_fecha = None
    if ref_px is not None and not leg_basis:
        r5 = historico_byma.ref_5d()
        ref5 = r5.get(code) or (r5.get(calc) if calc != code else None)
        if ref5:
            try:
                ret_5d = (ref_px / ref5[0] - 1.0) * 100.0
                ret_5d_fecha = ref5[1]
            except (TypeError, ZeroDivisionError):
                ret_5d = ret_5d_fecha = None

    # Color por punta (vs cierre). La celda Var % (color fuerte + barrita de
    # magnitud, tope ±2 %) la arman los filtros var_cls / var_w en el template.
    last_cls = _px_cls(last, close)
    bid_cls = _px_cls(bid, close)
    offer_cls = _px_cls(offer, close)

    row = dict(meta)
    # Estreno: emitido hace ≤5 días (o liquida en estos días). Exime del filtro
    # "solo con cotización" — un bono nuevo no operó todavía y desaparecía de
    # Curvas/Mercado hasta su primer trade. Costo: una resta de fechas.
    emis = meta.get("emision")
    estreno = False
    try:
        estreno = emis is not None and (hoy_ba() - emis).days <= 5
    except TypeError:
        pass
    # Posición del Last dentro del rango del día (0=Low, 1=High) para la
    # barrita de rango — usa datos que ya están en la fila, costo ~ns.
    range_pos = None
    try:
        if last is not None and low is not None and high is not None and high > low:
            range_pos = max(0.0, min(1.0, (last - low) / (high - low)))
    except TypeError:
        pass
    # ⚠ Orden anormal en el book (mano oficial estilo BCRA): un nivel con VN
    # gigante, muchas veces profundo (por eso el WS suscribe depth 5). El snap
    # ya está en mano — son ≤10 comparaciones por fila, no toca el hot path.
    anom = marketdata_store.orden_anormal(
        snap, settings.anom_book_bid_vn, settings.anom_book_offer_vn, settings.anom_book_ratio)
    row.update(
        {
            "anom": anom,
            "estreno": estreno,
            "range_pos": range_pos,
            "code": code,                # ticker BYMA = nombre de variable
            "calc": calc,                # ficha NATIVA que valuó la fila (…D/…C)
            "symbol": symbol,
            "seq": int(getattr(snap, "seq", 0) or 0) if snap else 0,   # último update del símbolo
            "leg": leg,
            # TIR de la pata cruzada SIN reconvertir (modo `….dir`): a la vista en la fila
            "tir_directa": bool(leg_basis) and leg_basis != native and not convierte,
            "last": last, "bid": bid, "offer": offer,
            "close": close, "open": open_, "high": high, "low": low,
            "bid_size": bid_size, "offer_size": offer_size, "last_size": last_size,
            "volume": volume, "nominal": nominal, "vwap": vwap,
            "var_pct": var_pct, "var_px": var_px,
            "ret_5d": ret_5d, "ret_5d_fecha": ret_5d_fecha,
            "last_cls": last_cls, "bid_cls": bid_cls, "offer_cls": offer_cls,
            "last_ts": last_ts, "close_ts": close_ts,
            "price_source": price_source, "price_date": price_date,
            "px_calc": cp(ref_px) if ref_px is not None else None,
            "delta_yield_bps": delta_yield_bps,
            "tirea": m.get("tirea"),
            "tna": m.get("tna"),
            "tna_convention_label": m.get("tna_convention_label"),
            "tem": m.get("tem"),
            "duration": m.get("duration"),
            "paridad": m.get("paridad"),
            "margen_tna": m.get("margen_tna"),
        }
    )
    if book:
        row["tirea_bid"], row["margen_bid"] = _tirea_margen_at(calc, cm(bid), settle)
        row["tirea_offer"], row["margen_offer"] = _tirea_margen_at(calc, cm(offer), settle)
        if price_source == "LA":
            row["tirea_last"], row["margen_last"] = m.get("tirea"), m.get("margen_tna")
        else:
            row["tirea_last"], row["margen_last"] = _tirea_margen_at(calc, cm(last), settle)
        # tirea_low/high/close son sólo para el panel del libro (un bono), NO
        # para cada fila de la tabla — se calculan en la route /mercado/book.
        # Cross-venue MAE (OTC): último/volumen del mismo bono en MAE (cache).
        mae_q = mae_svc.match(code, _leg_modo(leg)[0])
        row["mae"] = mae_q
        # Volumen total nominal = BYMA (NV) + MAE (volumenAcumulado VN).
        vols = [v for v in (nominal, (mae_q or {}).get("volumen")) if v is not None]
        row["vol_total"] = sum(vols) if vols else None

    # Switch de fuente: en modo MAE los precios pasan a los de MAE (último/
    # cierre/var/mín/máx/volumen) con TIR recalculada; sin libro (MAE no informa
    # puntas). Si el bono no tiene dato MAE, cae a BYMA (marca "BYMA*").
    if fuente == "mae":
        mq = row.get("mae") if book else mae_svc.match(code, _leg_modo(leg)[0])
        if mq and mq.get("last") is not None:
            mlast, mclose = mq["last"], mq.get("close")
            try:
                mvar = (mlast / mclose - 1.0) * 100.0 if mclose else mq.get("var_pct")
            except (TypeError, ZeroDivisionError):
                mvar = mq.get("var_pct")
            row.update({
                "last": mlast, "close": mclose, "var_pct": mvar, "var_px": None,
                "ret_5d": None, "ret_5d_fecha": None,      # la base 5D es BYMA: no mezclar plazas
                "low": mq.get("min"), "high": mq.get("max"),
                "bid": None, "offer": None, "bid_size": None, "offer_size": None,
                "nominal": mq.get("volumen"), "volume": mq.get("monto"), "vwap": None,
                "price_source": "MAE", "src": "MAE", "last_cls": _px_cls(mlast, mclose),
            })
            if book:
                row["tirea_last"], row["margen_last"] = _tirea_margen_at(calc, cm(mlast), settle)
                row["tirea_bid"] = row["tirea_offer"] = None
                row["margen_bid"] = row["margen_offer"] = None
        else:
            row["src"] = "BYMA*"        # sin dato MAE → se muestra BYMA
    else:
        row["src"] = "BYMA"
    return row


def _has_quote(row: dict) -> bool:
    """True if the store gave us any tradeable price for this row."""
    return any(row.get(k) is not None for k in ("last", "bid", "offer"))


async def _rows_for(
    curve_key: str,
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
    book: bool = False,
    fuente: str = "byma",
) -> tuple[list[dict], dict]:
    """One row per bond. Live columns come from the in-process store;
    TIREA / Duration are cached so a 5 s poll hits the cache nearly
    always. Parallelized across `_row_pool` so the cold path (cache
    miss on a wide curve) stays under the 50 ms p95 target.

    `only_quoting` replaces the legacy `has(code)` BONDS guard: when the
    store has live data, hide rows with no bid/last/offer (the same
    "only what actually trades" filter, sourced from the WS instead of
    a REST ticker set). If the store is completely empty (broker
    offline / dev), we DON'T filter — otherwise the table would be
    blank and useless. Returns (rows, meta) where meta carries counts
    for the UI badge.
    """
    if curve_key and curve_key.startswith("mix:"):     # combinada ad-hoc de la UI
        codes = curves.mix_codes([k for k in curve_key[4:].split(",") if k])
    else:
        codes = curves.build_curve_codes().get(curve_key, [])
    if not codes:
        return [], {"total": 0, "quoting": 0, "filtered": False, "store_empty": True}

    # Todo leg NO nativo puede necesitar FX: ARS (pesos → basis nativo) y los
    # cruces de dólar (leg USD sobre ficha MEP o viceversa, × canje). El leg
    # native lo resuelve _row_for_code por fila (especies pesos de hard-dollar).
    fx = fx_svc.get_fx(plazo) if leg != "native" else None
    # Fecha de liquidación del plazo (CI = hoy, 24hs = t+1, fecha BA). Se computa UNA
    # vez y se pasa a cada fila para que la TIR se descuente desde el settlement
    # correcto (antes CI se valuaba a t+1, con hasta ~200 bps de sesgo).
    settle = pricing.settlement_date_str(plazo)
    loop = asyncio.get_running_loop()

    # El build de filas es GIL-bound (el calc legacy no libera el GIL), así que
    # abanicar en N chunks NO da paralelismo de CPU — sólo overhead de dispatch
    # y thrashing del GIL entre threads (medido: cold 8-chunks 2996 ms vs serial
    # 2594; warm 4,3 vs 2,9). Lo corremos como UNA tarea en el pool: queda fuera
    # del event loop (que sigue responsivo por el GIL-switch cada ~5 ms) y sin el
    # overhead del fan-out. El pool con varios workers da paralelismo a nivel
    # REQUEST (varios paneles a la vez), no intra-tabla.
    # Memo de filas por símbolo: con la MISMA seq del snapshot (y mismo día,
    # settle, MAE, 5D e índices) la fila sale idéntica, así un tick de un bono
    # no re-arma las 166 filas de la curva — sólo la que cambió. Sólo leg
    # nativa + fuente BYMA + especies FX-free (una especie pesos de un
    # hard-dollar depende del FX de OTROS símbolos). Devuelve copias: los
    # callers mutan las filas (fracciones de volumen, overrides).
    # También para Curvas (book=False; `book` va en la key): la fila memoizada
    # lleva `_rk` = (key, seq del símbolo), la identidad que usa el memo del
    # HTML por fila de la tabla de Curvas (_curve_rows_html).
    memo_ok = leg == "native" and fuente != "mae"
    # Vistas por PATA (leg ARS / USD / USB, 26/11): la fila depende del
    # snapshot del ticker de ESA pata y, si convierte, del FX implícito — que
    # cambia a lo sumo cada 5 s (TTL de `fx.get_fx`) y sólo si operó el par de
    # referencia. Hasta acá no se memoizaban: cada tick re-armaba y, sobre
    # todo, re-renderizaba las 135 filas de una curva corporativa (medido:
    # 20 ms por tick contra 5 de la vista nativa). El FX va como VALOR a
    # validar (no en la key: una entrada por fila, sin acumular una por cada
    # FX) y en `_rk`, la identidad que usan los memos del HTML por fila.
    memo_leg = leg != "native" and fuente != "mae"
    directo = _leg_modo(leg)[1]
    fxk = (fx.ccl, fx.usb) if (memo_leg and fx is not None) else None
    # El snapshot MAE sólo entra a la fila con book=True (`row["mae"]`): en la
    # key de Curvas (book=False) invalidaba TODAS las filas memoizadas cada vez
    # que el poller MAE refrescaba (~20 s) sin que ninguna cambiara (revisión 22/10).
    mae_ts = mae_svc.snapshot_ts() if ((memo_ok or memo_leg) and book) else None
    ref5 = historico_byma.ref_5d_version() if memo_ok else None
    store = marketdata_store.get_store()

    def _build_all() -> list[dict]:
        out: list[dict] = []
        ahora = time.monotonic()
        for c in codes:
            meta_c = pricing.bond_meta(c)
            sym = fx_fila = None
            if memo_ok:
                if not _pesos_de_dolar(c, meta_c):
                    sym = syms.md_symbol(c, plazo)
                    key = (c, plazo, fuente, settle, mae_ts, ref5, book,
                           pricing._index_fingerprint(pricing._bond_index_kind(c)))
            elif memo_leg and meta_c:
                sym, basis = _leg_symbol(c, plazo, leg, store)
                # sólo la fila que de verdad convierte depende del FX (la pata
                # propia y la cruzada en modo directo, no)
                if _convierte(basis, meta_c.get("moneda") or "USD", directo):
                    fx_fila = fxk
                key = (c, plazo, fuente, settle, mae_ts, leg, sym, book,
                       pricing._index_fingerprint(pricing._bond_index_kind(c)))
            if sym is not None:
                snap = store.get(sym)
                sseq = int(getattr(snap, "seq", 0) or 0) if snap is not None else -1
                ent = _ROW_MEMO.get(key)
                if (ent is not None and ent[0] == sseq and ent[2] == fx_fila
                        and (ent[3] is None or ahora < ent[3])):
                    r = dict(ent[1]) if ent[1] is not None else None
                    vence = ent[3]
                else:
                    r = _row_for_code(c, plazo, leg, fx, book, fuente, settle)
                    # sin métricas: vale un rato y se re-arma (no hasta el próximo tick)
                    vence = (ahora + _ROW_SIN_METRICAS_S + (hash(c) % _ROW_SIN_METRICAS_JITTER)
                             if _fila_sin_metricas(r) else None)
                    if len(_ROW_MEMO) >= _ROW_MEMO_MAX:
                        _podar_row_memo()
                    _ROW_MEMO[key] = (sseq, dict(r) if r is not None else None, fx_fila, vence)
                if r is not None:
                    r["_rk"] = (key, sseq) if fx_fila is None else (key, sseq, fx_fila)
                    if vence is not None:
                        # identidad propia por intento: el HTML memoizado de la
                        # fila sin métricas no puede servir a la re-armada
                        r["_rk"] = r["_rk"] + (("sin_metricas", vence),)
            else:
                r = _row_for_code(c, plazo, leg, fx, book, fuente, settle)
            if r is not None:
                out.append(r)
        return out

    rows = await loop.run_in_executor(_row_pool, _build_all)
    # Fracción de volumen vs el máximo de la tabla → barrita de fondo en la
    # celda (degradé). O(n) sobre filas ya construidas, costo ~µs.
    vmax = max((r.get("volume") or 0.0) for r in rows) if rows else 0.0
    nmax = max((r.get("nominal") or 0.0) for r in rows) if rows else 0.0
    for r in rows:
        r["volume_frac"] = (r.get("volume") or 0.0) / vmax if vmax > 0 else 0.0
        r["nominal_frac"] = (r.get("nominal") or 0.0) / nmax if nmax > 0 else 0.0
    quoting = sum(1 for r in rows if _has_quote(r))
    store_empty = quoting == 0

    # Filter only when the user asked AND there's at least one live
    # quote to filter against (avoid blanking the table in dev).
    do_filter = only_quoting and not store_empty
    visible = [r for r in rows if _has_quote(r) or r.get("estreno")] if do_filter else rows
    # Orden por defecto: por duration (los sin duration al final). La duration
    # ya se calcula sobre el precio de referencia (last si operó, si no cierre).
    visible.sort(key=_dur_sort_key)
    meta = {
        "total": len(rows),
        "quoting": quoting,
        "filtered": do_filter,
        "store_empty": store_empty,
    }
    return visible, meta


@router.get("", response_class=HTMLResponse)
async def curves_page(
    request: Request,
    curve: str | None = None,
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
) -> HTMLResponse:
    bond_universe.ensure_loaded()
    all_curves = curves.list_curves()
    table = curves.build_curve_codes()
    default_key = next((c.key for c in all_curves if table.get(c.key)), None)
    is_mix = bool(curve and curve.startswith("mix:"))
    selected_key = curve if (curve and (curve in table or is_mix)) else default_key
    rows, row_meta = await _rows_for(selected_key, plazo, only_quoting, leg) if selected_key else ([], {})
    # Render de la página en el pool (la tabla ancha va adentro): ~30 ms de
    # Jinja en el loop frenaban /market/seq de todos los clientes.
    tpls = request.app.state.templates
    return await asyncio.get_running_loop().run_in_executor(None, lambda: _render(
        request,
        "curves.html",
        all_curves=all_curves,
        table=table,
        selected_key=selected_key,
        selected_def=_def_or_mix(selected_key),
        rows=rows,
        rows_html=_curve_rows_html(tpls, rows, plazo),
        row_meta=row_meta,
        plazo=plazo,
        only_quoting=only_quoting,
        leg=leg,
    ))


@router.get("/table", response_class=HTMLResponse)
@seq_cached(ttl=2.0)
async def curve_table_partial(
    request: Request,
    curve: str = "",
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
) -> HTMLResponse:
    """HTMX partial: table body only for the requested curve."""
    rows, row_meta = await _rows_for(curve, plazo, only_quoting, leg)
    # Render Jinja de tabla ancha (5-8 ms @120-200 filas) al pool: en rueda esto
    # corre en cada tick y bloqueaba el event loop (misma razón que equities).
    # Las filas salen del memo de HTML (_curve_rows_html): un tick re-renderiza
    # sólo las que cambiaron.
    tpls = request.app.state.templates
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: _render(
            request,
            "partials/curve_table.html",
            selected_def=_def_or_mix(curve),
            rows=rows,
            rows_html=_curve_rows_html(tpls, rows, plazo),
            row_meta=row_meta,
            plazo=plazo,
            only_quoting=only_quoting,
            leg=leg,
        ))


# ── Curvas · what-if del Last (19/11) ────────────────────────────────────────
# El desk edita el Last de una fila y quiere ver qué rinde a ese precio. El
# precio se tipea en la unidad de la columna (el ticker de la pata elegida) y
# se valúa con la MISMA ficha, conversión y liquidación que la fila
# (`_row_for_code`): la TIR what-if es comparable con la de mercado. Las
# métricas salen del cache de `metrics_for_market_price` (un precio ya visto =
# µs); la tabla en vivo NO se toca en el server — el cliente pinta el what-if
# sobre las filas después de cada swap.
_WHATIF_MAX = 80


def _whatif_uno(code: str, plazo: str, leg: str, px: float, settle: str | None, fx=None) -> dict | None:
    meta = pricing.bond_meta(code)
    if not meta:
        return None
    store = marketdata_store.get_store()
    _sym, leg_basis = _leg_symbol(code, plazo, leg, store)
    native = meta.get("moneda") or "USD"
    calc = pricing.native_dollar_code(code) or code
    p = px
    if _convierte(leg_basis, native, _leg_modo(leg)[1]):     # misma regla que la fila
        p = _px_convertido(px, leg_basis, native, fx or fx_svc.get_fx(plazo))
        if p is None:
            return {"error": "sin FX para convertir el precio"}
    if leg_basis and str((pricing.bond_meta(calc) or {}).get("quote_price_cnv") or "").upper() == "CLEAN":
        p = pricing.dirty_a_cotizacion(calc, p, settle)
        if p is None:
            return {"error": "no pude llevar el precio a la convención de la ficha"}
    m = pricing.metrics_for_market_price(calc, p, settle) or {}
    tirea, dur = m.get("tirea"), m.get("duration")
    if tirea is None or tirea != tirea:
        return {"error": m.get("error") or "no valúa a ese precio"}
    par, mar = m.get("paridad"), m.get("margen_tna")
    ok_dur = dur is not None and dur == dur
    return {
        "px": fmt_num(px, 2), "pxn": px,
        "t": tirea * 100.0, "d": float(dur) if ok_dur else None,
        "tir": fmt_pct(tirea, 2), "tna": fmt_pct(m.get("tna"), 2),
        "tna_lbl": m.get("tna_convention_label") or "",
        "tem": fmt_pct(m.get("tem"), 2),
        "dur": fmt_num(dur, 2) if ok_dur else "—",
        "par": (fmt_num(par * 100.0, 1) + "%") if (par is not None and par == par) else "—",
        "mar": fmt_pct(mar, 2) if (mar is not None and mar == mar) else "—",
    }


@router.get("/whatif")
async def curve_whatif(
    request: Request,
    curve: str = "",
    plazo: str = "24hs",
    leg: str = "native",
) -> JSONResponse:
    """Métricas what-if por bono: `price_<CODE>=<precio>` (es-AR o con punto)
    → {rows: {CODE: {px, tir, tna, tem, dur, par, mar, t, d} | {error}}}.
    Sólo códigos de la curva pedida; tope `_WHATIF_MAX` por pedido."""
    plazo = "CI" if str(plazo).upper().startswith("CI") else "24hs"
    if curve.startswith("mix:"):
        validos = set(curves.mix_codes([k for k in curve[4:].split(",") if k]))
    else:
        validos = set(curves.build_curve_codes().get(curve, []))
    ovs = {c: p for c, p in _price_overrides(request).items() if c in validos}
    if len(ovs) > _WHATIF_MAX:
        ovs = dict(itertools.islice(ovs.items(), _WHATIF_MAX))
    settle = pricing.settlement_date_str(plazo)
    if not ovs:
        return JSONResponse({"settle": settle, "rows": {}})
    fx = fx_svc.get_fx(plazo) if leg != "native" else None

    def _calc() -> dict:
        out: dict = {}
        for code, px in ovs.items():
            try:
                r = _whatif_uno(code, plazo, leg, px, settle, fx)
            except Exception as exc:  # noqa: BLE001 — un bono roto no voltea el resto
                r = {"error": f"{type(exc).__name__}: {exc}"}
            if r is not None:
                out[code] = r
        return out

    rows = await asyncio.get_running_loop().run_in_executor(_row_pool, _calc)
    return JSONResponse({"settle": settle, "rows": rows})


# ── Regresión NSS de los gráficos (Curvas 09/12 · Gráficos 10/12) ────────────
# La línea de la regresión de Curvas y de Gráficos es la MISMA NSS (`nss.fit`
# sobre Duration → métrica del último de cada bono). El ajuste es scipy
# `curve_fit`: 4 a 15 ms de CPU cuando converge y 50 a 400 cuando no — y cuál
# es cuál depende del ruido del día, no de cuántos bonos tenga la curva
# (medido con dos siembras de precios: corporativos MEP, 158 bonos, 7 ms en
# una y 280 en la otra; TAMAR, 6 bonos, 55 y 6; globales, 6 bonos, 9 y 210).
# Así que:
#   · NINGÚN pedido lo hace. Curvas lo pide aparte (`/curves/regresion`);
#     Gráficos (`/graficos/data`, la tarjeta «Curva NSS ajustada», «Estimar @
#     Duration» y el SVG) lee el último ajuste de `_REG_MEMO` y evalúa la
#     fórmula (`nss.*_de`: µs, sin scipy). Si el que hay venció se re-ajusta DE
#     FONDO y el pedido siguiente lo encuentra listo: la curva puede ir hasta
#     una ventana atrás de los puntos, y todo lo que se calcula contra ella
#     (premio de las ★, estimación, tarjeta) usa la curva que se muestra.
#   · La primera vez de una clave nadie espera tampoco: Curvas responde
#     `pendiente` y Gráficos los puntos sin curva (`nss_pend`); el cliente la
#     vuelve a pedir en menos de un segundo. Se midió la alternativa de
#     ajustar en el pedido "cuando es barato": no hay cómo saberlo de antemano
#     (ver arriba) y esperar al de fondo hasta 40 ms traía la curva en la
#     primera respuesta sólo la mitad de las veces (de 2 en 40 a 40 en 40
#     según la curva), con esa primera respuesta en 40-68 ms en vez de 4-20.
#     En Gráficos, un ajuste que venció hace más de `_REG_VIEJA_S` (nadie lo
#     miraba) se trata igual que la primera vez: no se dibuja una curva de
#     hace rato sobre los puntos de ahora.
#   · El ajuste corre "pausado" (`nss.fit(pausado=True)`: cede el GIL cada
#     1 ms de cálculo, mismo resultado bit a bit) en el executor default (no
#     ocupa el pool de filas): los paneles en vivo no lo sienten.
#   · A lo sumo un ajuste cada `_REG_TTL_S` por clave, compartido por todas las
#     pestañas; nunca más de 1/`_REG_CARGA` del tiempo ajustando (uno de
#     250 ms de CPU se repite, como mucho, cada 25 s) ni más de `_REG_SIMULT`
#     a la vez. Sólo se ajusta mientras alguien tiene el gráfico en pantalla.
# La clave es lo que cambia los puntos: (curva, plazo, sólo con cotización,
# pata) y, si no son los de siempre, métrica, Dur mín / máx, excluidos y
# fuente — con los de siempre Curvas y Gráficos comparten el mismo ajuste.
# Para Curvas el payload son los 6 parámetros y el rango ajustado (~200
# bytes): el cliente evalúa la curva en cada píxel y en la duration de cada
# bono ("vs curva" del tooltip), sin grilla ni pedido por tick.
_REG_TTL_S = 10.0
_REG_CARGA = 100.0
_REG_SIMULT = 2
_REG_MAX = 256
_REG_VIEJA_S = 60.0      # Gráficos: vencido hace más que esto = nadie lo miraba: como la primera vez
# key → (vence [monotonic], cuerpo JSON, ajuste (popt, x0, x1) | None, bonos del ajuste)
_REG_MEMO: Dict[tuple, tuple] = {}
_REG_FONDO: Dict[tuple, "asyncio.Task"] = {}  # ajustes en curso (referencia fuerte a la tarea)
_REG_PENDIENTE = b'{"ok":false,"pendiente":true,"n":0}'


def _reg_clave(curve: str, plazo: str, only_quoting: bool, leg: str, metric: str = "tirea",
               dmin=None, dmax=None, excl=(), fuente: str = "byma") -> tuple:
    """Clave del ajuste: todo lo que cambia los puntos. Con la selección de
    siempre (TIREA, sin filtros, precios BYMA) es la de `/curves/regresion`."""
    plazo = "CI" if str(plazo).upper().startswith("CI") else "24hs"
    base = (curve, plazo, bool(only_quoting), leg)
    ex = tuple(sorted(excl)) if excl else ()
    fuente = (fuente or "byma").lower()
    if metric == "tirea" and dmin is None and dmax is None and not ex and fuente == "byma":
        return base
    return base + (metric, dmin, dmax, ex, fuente)


def _regresion_cuerpo(xs: list, ys: list) -> bytes:
    """JSON de la regresión de una curva: {ok, n, modelo, p[6], x0, x1} o
    {ok: false, n} si no hay con qué (menos de 4 bonos, una sola duration, el
    ajuste no converge o da parámetros no finitos). Nunca tira."""
    out: Dict[str, Any] = {"ok": False, "n": len(xs)}
    if len(xs) >= 4:
        try:
            from backend.services import nss as nss_svc

            f = nss_svc.fit(xs, ys, pausado=True)
            if f is not None:
                p = [float(v) for v in f[0]]
                x0, x1 = float(f[1]), float(f[2])
                if len(p) == 6 and x1 > x0 and all(math.isfinite(v) for v in (*p, x0, x1)):
                    out = {"ok": True, "n": len(xs), "modelo": "nss", "p": p, "x0": x0, "x1": x1}
        except Exception:  # noqa: BLE001 — sin regresión el gráfico sigue con sus puntos
            pass
    return json.dumps(out, separators=(",", ":")).encode("utf-8")


def _regresion_leida(cuerpo: bytes) -> tuple:
    """(ajuste, bonos) de un cuerpo de `_regresion_cuerpo`: el ajuste es
    (popt, x_min, x_max) — lo que reciben las `nss.*_de` — o None si no lo
    hubo. Los floats van y vuelven exactos por el JSON (`repr`)."""
    try:
        j = json.loads(cuerpo)
        f = (tuple(float(v) for v in j["p"]), float(j["x0"]), float(j["x1"])) if j.get("ok") else None
        return f, int(j.get("n") or 0)
    except (ValueError, TypeError, KeyError):
        return None, 0


# CPU del hilo, no reloj: el ajuste pausado duerme 2 ms por cada 1 de cálculo
# y con el reloj la ventana de un ajuste caro salía el triple de larga que la
# carga que de verdad puso (una curva de 6 bonos se re-ajustaba cada ~75 s).
_reg_reloj = getattr(time, "thread_time", time.perf_counter)


def _regresion_medida(xs: list, ys: list) -> tuple:
    """(cuerpo, segundos de CPU que llevó el ajuste) — corre en el executor."""
    t0 = _reg_reloj()
    cuerpo = _regresion_cuerpo(xs, ys)
    return cuerpo, _reg_reloj() - t0


async def _regresion_ajustar(key: tuple, xy: tuple | None = None) -> bytes:
    """Ajusta y deja la regresión en el memo con su vencimiento. `xy` = (xs,
    ys) si el que la pide ya tiene los puntos (Gráficos); si no se arman de
    las filas memoizadas de la tabla."""
    if xy is None:
        curve, plazo, only_quoting, leg = key[:4]
        metric, dmin, dmax, excl, fuente = key[4:] if len(key) > 4 else ("tirea", None, None, (), "byma")
        pts = _x_unicos(await _graf_pts_for(curve, plazo, only_quoting, leg, metric,
                                            dmin, dmax, set(excl), fuente))
        xy = ([p[1] for p in pts], [p[2] for p in pts])
    cuerpo, dt = await asyncio.get_running_loop().run_in_executor(None, _regresion_medida, xy[0], xy[1])
    if key not in _REG_MEMO and len(_REG_MEMO) >= _REG_MAX:
        _podar_mitad(_REG_MEMO)
    _REG_MEMO[key] = (time.monotonic() + max(_REG_TTL_S, _REG_CARGA * dt), cuerpo) + _regresion_leida(cuerpo)
    return cuerpo


def _reg_en_vuelo() -> Dict[tuple, "asyncio.Task"]:
    """Los ajustes que de verdad están corriendo en ESTE event loop. Una tarea
    que quedó de un loop que ya no existe (la suite arma uno por test) no
    cuenta ni ocupa lugar: sin esto, dos tareas huérfanas dejaban el tope de
    simultáneos lleno para siempre."""
    loop = asyncio.get_running_loop()
    for k, t in list(_REG_FONDO.items()):
        if t.done() or t.get_loop() is not loop:
            _REG_FONDO.pop(k, None)
    return _REG_FONDO


def _regresion_de_fondo(key: tuple, xy: tuple | None = None) -> bool:
    """Lanza el ajuste sin que nadie lo espere: una tarea por key y a lo sumo
    `_REG_SIMULT` a la vez (si no hay lugar, el próximo pedido lo reintenta)."""
    en_vuelo = _reg_en_vuelo()
    if key in en_vuelo:
        return True
    if len(en_vuelo) >= _REG_SIMULT:
        return False

    async def _run() -> None:
        try:
            await _regresion_ajustar(key, xy)
        except Exception:  # noqa: BLE001 — queda la regresión anterior; el próximo pedido reintenta
            pass

    tarea = asyncio.get_running_loop().create_task(_run())
    _REG_FONDO[key] = tarea
    tarea.add_done_callback(lambda t, k=key: _REG_FONDO.pop(k, None) if _REG_FONDO.get(k) is t else None)
    return True


async def regresiones_en_curso() -> None:
    """Espera los ajustes de fondo que estén corriendo (tests y mediciones:
    ningún pedido la llama)."""
    while _reg_en_vuelo():
        await asyncio.gather(*list(_REG_FONDO.values()))
        await asyncio.sleep(0)


def _regresiones(pedidos: list) -> list:
    """Para Gráficos. `pedidos` = [(key, xy | None)] → por cada uno la entrada
    del memo `(vence, cuerpo, ajuste | None, bonos)` o None si todavía no hay
    regresión para esa clave (pendiente: el cliente vuelve a pedir).

    Nunca espera a scipy: sale el ajuste que hay y, si venció, se lanza el
    re-ajuste de fondo (con `xy`, los puntos que el pedido ya armó, o desde
    las filas de la tabla). Sin ajuste previo —o con uno que venció hace más
    de `_REG_VIEJA_S`— devuelve None y el de fondo queda corriendo."""
    ahora = time.monotonic()
    out: list = []
    for key, xy in pedidos:
        hit = _REG_MEMO.get(key)
        if hit is None or hit[0] <= ahora:
            _regresion_de_fondo(key, xy)
            if hit is not None and ahora - hit[0] >= _REG_VIEJA_S:
                hit = None
        out.append(hit)
    return out


@router.get("/regresion")
async def curve_regresion(
    request: Request,
    curve: str = "",
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
) -> Response:
    """Regresión NSS (Duration → TIREA %) de la curva, para el gráfico de la
    pestaña Curvas. Mismos puntos que el gráfico: el último de cada bono.
    Nunca espera al ajuste: la última que hay, o `pendiente` la primera vez."""
    key = _reg_clave(curve, plazo, only_quoting, leg)
    hit = _REG_MEMO.get(key)
    if hit is None or hit[0] <= time.monotonic():
        _regresion_de_fondo(key)
    return Response(hit[1] if hit is not None else _REG_PENDIENTE, media_type="application/json")


# ── Mercado (monitor de book / blotter) ───────────────────────────────────
# Reusa la partición de curvas y el motor de filas, pero con columnas de
# mercado (book + sizes + VWAP + TIREA por punta + variación) y book=True
# para calcular las TIREA de bid/last/offer.
mercado_router = APIRouter(tags=["mercado"])

# Curvas corporativas en Mercado: como el panel CEDEARs. Por defecto sólo las
# CORP_TOP ONs con más VN operado hoy; el resto entra por búsqueda (`q`, en
# TODA la curva por ticker o nombre) o "ver todas" (`mas`). El costo por tick
# es proporcional a las filas (server ~0,2 ms/fila, browser ~3 ms/fila):
# corp_hdmep pasa de 166 filas / 285 KB / p95 152 ms a 30 filas.
CORP_TOP = 30


def _es_corp(curve_key: str | None) -> bool:
    return bool(curve_key) and str(curve_key).startswith("corp_")


def _vista_corp(rows: list[dict], meta: dict, q: str = "", mas: int = 0) -> tuple[list[dict], dict]:
    """Recorta las filas de una curva corporativa a las CORP_TOP más operadas
    (VN, después efectivo, después las que tienen punta). Las visibles conservan
    el orden por duration de _rows_for. `q` busca en toda la curva y no recorta."""
    meta = dict(meta, top_n=CORP_TOP, ocultas=0, buscado=False)
    qq = (q or "").strip().upper()
    if qq:
        meta["buscado"] = True
        return [r for r in rows
                if qq in str(r.get("code") or "").upper() or qq in str(r.get("nombre") or "").upper()], meta
    if mas or len(rows) <= CORP_TOP:
        return rows, meta
    top = sorted(rows, key=lambda r: (-(r.get("nominal") or 0.0), -(r.get("volume") or 0.0),
                                      0 if _has_quote(r) else 1, str(r.get("code") or "")))[:CORP_TOP]
    keep = {id(r) for r in top}
    vis = [r for r in rows if id(r) in keep]
    meta["ocultas"] = len(rows) - len(vis)
    return vis, meta


@mercado_router.get("/mercado", response_class=HTMLResponse)
async def mercado_page(
    request: Request,
    curve: str | None = None,
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
    fuente: str = "byma",
    ym: str = "tir",           # métrica de las 3 columnas de tasa: TIREA o margen s/benchmark
    book: str | None = None,   # deep-link: abre el libro de esta especie al cargar (⚠ de Curvas)
) -> HTMLResponse:
    ym = "margen" if ym == "margen" else "tir"
    bond_universe.ensure_loaded()
    all_curves = curves.list_curves()
    table = curves.build_curve_codes()
    default_key = next((c.key for c in all_curves if table.get(c.key)), None)
    selected_key = curve if (curve and curve in table) else default_key
    # Mismas filas (y misma seq/orden) que /mercado/table: la tabla inicial ya
    # sale con data-delta/seq/order y el primer tick pide sólo lo que cambió.
    seq, rows, row_meta, ohash = (
        await _rows_en_seq(selected_key, plazo, only_quoting, leg, fuente, "", 0)
        if selected_key else (0, [], {}, "")
    )
    delta_qs = urlencode({"curve": selected_key or "", "plazo": plazo,
                          "only_quoting": "true" if only_quoting else "false", "leg": leg,
                          "fuente": fuente, "ym": ym, "panel": "rf", "q": "", "mas": 0})
    return await asyncio.get_running_loop().run_in_executor(None, lambda: _render(
        request,
        "mercado.html",
        all_curves=all_curves,
        table=table,
        selected_key=selected_key,
        selected_def=curves.curve_def(selected_key) if selected_key else None,
        rows=rows,
        row_meta=row_meta,
        plazo=plazo,
        only_quoting=only_quoting,
        leg=leg,
        fuente=fuente,
        ym=ym,
        book_open=book,
        delta_url=("/mercado/rows?" + delta_qs) if (selected_key and fuente != "mae") else "",
        delta_seq=seq,
        delta_order=ohash,
    ))


# ── Mercado por filas: filas de la curva construidas UNA vez por (params, seq)
# y compartidas entre la tabla completa (/mercado/table, cada 30 s) y el delta
# (/mercado/rows, cada tick, N clientes): single-flight por key.
_ROWS_CACHE: Dict[tuple, tuple] = {}          # key → (seq, rows, meta, order_hash)
_ROWS_IDX: Dict[tuple, tuple] = {}            # key → _rows_token() con el que se armó
_ROWS_LOCKS: Dict[tuple, tuple] = {}          # key → (loop, asyncio.Lock)
_ROWS_MAX = 64


def _rows_token() -> tuple:
    """Lo que cambia las filas SIN un tick del feed: índices / proyecciones
    (`pricing.indices_token()`) y la referencia del 5D % (base cargada, día,
    cierres). El 5D entró el 09/12: las filas armadas antes de que el warmup
    cargara la base quedaban sin 5D con el mercado quieto (pre-apertura, fin
    de semana, broker sin login). µs: se pide en cada request."""
    return (pricing.indices_token(), historico_byma.ref_5d_version())


def _order_hash(codes, idx: Any = None) -> str:
    """Huella del conjunto/orden de filas Y de los índices con los que se
    valuaron (`pricing.indices_token()`): el cliente la manda en cada delta y
    si no coincide recibe X-Full=1 (swap completo). Así un refresh de índices
    sin tick del feed (proyección CER nueva, A3500 de la tarde) llega a la
    tabla aunque ningún símbolo haya cambiado de seq — el delta sólo manda
    filas cuyo símbolo tickeó (auditoría E01)."""
    import hashlib
    h = hashlib.blake2b(",".join(codes).encode("utf-8"), digest_size=6)
    if idx is not None:
        h.update(b"|" + repr(idx).encode("utf-8"))
    return h.hexdigest()


async def _rows_en_seq(curve: str, plazo: str, only_quoting: bool, leg: str, fuente: str,
                       q: str, mas: int) -> tuple:
    """(seq, rows, meta, order_hash) de la curva para la seq actual del store.
    La seq se toma ANTES de armar las filas: un tick que entre durante el
    build queda para el próximo delta (nunca se pierde)."""
    key = (curve, plazo, bool(only_quoting), leg, fuente, (q or "").strip(), int(mas or 0))
    store = marketdata_store.get_store()
    seq = store.seq()
    # Validez = seq del feed Y huella de índices/proyecciones (+ versión del
    # 5D, `_rows_token`): un refresh de
    # índices sin tick (rollover, ventana de la tarde del A3500) cambiaba la
    # TIR en el cache de métricas pero estas filas seguían viejas hasta el
    # próximo tick BYMA (auditoría R05). `_ROW_MEMO` ya lleva la huella por
    # bono: sólo se re-arman las filas cuyo índice cambió.
    idx = _rows_token()
    ent = _ROWS_CACHE.get(key)
    if ent is not None and ent[0] == seq and _ROWS_IDX.get(key) == idx:
        return ent
    # (loop, lock): un asyncio.Lock queda atado al loop en el que se disputó
    # por primera vez y con otro loop revienta ("bound to a different event
    # loop"). En producción el loop es uno solo; en la suite hay uno por test
    # y dos tests que disputan la misma key lo pisaban (CI 30/09).
    loop = asyncio.get_running_loop()
    par = _ROWS_LOCKS.get(key)
    if par is None or par[0] is not loop:
        par = (loop, asyncio.Lock())
        _ROWS_LOCKS[key] = par
    lock = par[1]
    async with lock:
        ent = _ROWS_CACHE.get(key)
        if ent is not None and ent[0] >= seq and _ROWS_IDX.get(key) == idx:
            return ent
        seq = store.seq()
        idx = _rows_token()
        rows, meta = await _rows_for(curve, plazo, only_quoting, leg, book=True, fuente=fuente)
        if _es_corp(curve):
            rows, meta = _vista_corp(rows, meta, q, mas)
        ent = (seq, rows, meta, _order_hash([r["code"] for r in rows], idx))
        if len(_ROWS_CACHE) >= _ROWS_MAX:
            viejo = next(iter(_ROWS_CACHE))
            _ROWS_CACHE.pop(viejo, None)
            _ROWS_IDX.pop(viejo, None)
            # El lock se va con su entrada (si nadie lo tiene tomado): antes
            # quedaba para siempre y cada búsqueda de texto distinta sumaba uno.
            lk = _ROWS_LOCKS.get(viejo)
            if lk is not None and not lk[1].locked():
                _ROWS_LOCKS.pop(viejo, None)
        _ROWS_CACHE[key] = ent
        _ROWS_IDX[key] = idx
        if len(_ROWS_LOCKS) > _ROWS_MAX * 2:          # red de seguridad
            for k in [k for k, lk in _ROWS_LOCKS.items() if k not in _ROWS_CACHE and not lk[1].locked()]:
                _ROWS_LOCKS.pop(k, None)
        return ent


@mercado_router.get("/mercado/rows", response_class=HTMLResponse)
async def mercado_rows(
    request: Request,
    curve: str = "",
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
    fuente: str = "byma",
    ym: str = "tir",
    panel: str = "rf",
    q: str = "",
    mas: int = 0,
    since: int = 0,
    order: str = "",
) -> HTMLResponse:
    """Delta de Mercado: sólo los `<tr>` cuyo símbolo cambió desde `since`
    (seq del store que la tabla del cliente ya tiene). Headers: X-Seq (la seq
    de estas filas → próximo `since`), X-Rows, o X-Full=1 (cuerpo vacío)
    cuando el cliente tiene que hacer el swap completo: cambió el conjunto u
    orden de filas (`order` ≠ hash actual), panel de acciones, fuente MAE.
    Costo por tick: filas compartidas con /mercado/table (1 build por seq) +
    Jinja de las pocas filas cambiadas (~1 ms)."""
    if panel in ("lideres", "cedears", "general", "todas") or fuente == "mae" or not curve:
        return HTMLResponse("", headers={"X-Full": "1", "Cache-Control": "no-store"})
    seq, rows, _meta, ohash = await _rows_en_seq(curve, plazo, only_quoting, leg, fuente, q, mas)
    hdr = {"X-Seq": str(seq), "Cache-Control": "no-store"}
    if order != ohash:
        hdr["X-Full"] = "1"
        return HTMLResponse("", headers=hdr)
    # Leg no nativa: el precio convertido depende del FX (otros símbolos) →
    # se mandan todas las filas (siguen siendo sólo <tr>, sin el card).
    cambiadas = rows if leg != "native" else [r for r in rows if int(r.get("seq") or 0) > since]
    hdr["X-Rows"] = str(len(cambiadas))
    if not cambiadas:
        return HTMLResponse("", headers=hdr)
    ym_k = "margen" if ym == "margen" else "tir"
    # Un render + un gzip por (query, since, seq): las filas ya se compartían
    # (1 build por seq) pero el HTML y la compresión se repetían por cliente —
    # 24 pestañas sobre la misma tabla en un tick de 30 filas: p95 261 ms;
    # compartiendo la respuesta ya comprimida, 48 ms (auditoría 30/09).
    key = (curve, plazo, only_quoting, leg, fuente, ym_k, q, mas, since, seq, ohash)
    ent = _DELTA_MEMO.get(key)
    if ent is None:
        ent = await _delta_render(key, request, dict(rows=cambiadas, plazo=plazo, leg=leg,
                                                     fuente=fuente, ym=ym_k))
    return _delta_response(ent, request, hdr)


# Memo de la respuesta del delta (body + gzip) por (query, since, seq). Cada
# tick es una key nueva y las viejas se van solas (tope chico); el single-flight
# hace que N clientes que reciben el mismo tick esperen UN render.
_DELTA_MEMO: Dict[tuple, Dict[str, Any]] = {}
_DELTA_MAX = 128
_DELTA_INFLIGHT: Dict[tuple, "asyncio.Future[Dict[str, Any]]"] = {}
_GZIP_LEVEL = 5


async def _delta_render(key: tuple, request: Request, ctx: Dict[str, Any]) -> Dict[str, Any]:
    fut = _DELTA_INFLIGHT.get(key)
    if fut is not None:
        try:
            return await asyncio.shield(fut)
        except Exception:  # noqa: BLE001 — el que rinde reporta; acá se reintenta
            pass
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    _DELTA_INFLIGHT[key] = fut

    tpls = request.app.state.templates

    def _build() -> Dict[str, Any]:
        # Mismo memo de HTML por fila que la tabla completa: markup idéntico por
        # los dos caminos y el delta deja cebadas las filas para el próximo swap.
        rows_html = _mercado_rows_html(tpls, ctx["rows"], ctx["plazo"], ctx["leg"], ctx["fuente"], ctx["ym"])
        body = bytes(_render(request, "partials/mercado_rows.html", rows_html=rows_html, **ctx).body)
        gz = gzip.compress(body, _GZIP_LEVEL) if len(body) >= 1024 else None
        return {"body": body, "gz": gz}

    try:
        ent = await loop.run_in_executor(None, _build)     # Jinja + zlib fuera del loop
    except BaseException as exc:
        if not fut.done():
            fut.set_exception(exc)
        raise
    finally:
        if _DELTA_INFLIGHT.get(key) is fut:
            _DELTA_INFLIGHT.pop(key, None)
    if len(_DELTA_MEMO) >= _DELTA_MAX:
        for k in list(_DELTA_MEMO)[: _DELTA_MAX // 4]:
            _DELTA_MEMO.pop(k, None)
    _DELTA_MEMO[key] = ent
    if not fut.done():
        fut.set_result(ent)
    return ent


def _delta_response(ent: Dict[str, Any], request: Request, hdr: Dict[str, str]) -> HTMLResponse:
    headers = dict(hdr)
    gz = ent.get("gz")
    if gz is not None and "gzip" in (request.headers.get("accept-encoding") or ""):
        # GZipMiddleware deja pasar lo que ya trae Content-Encoding (como cache_seq)
        headers["Content-Encoding"] = "gzip"
        headers["Vary"] = "Accept-Encoding"
        return HTMLResponse(gz, headers=headers)
    return HTMLResponse(ent["body"], headers=headers)


@mercado_router.get("/mercado/table", response_class=HTMLResponse)
@seq_cached(ttl=2.0)
async def mercado_table_partial(
    request: Request,
    curve: str = "",
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
    fuente: str = "byma",
    ym: str = "tir",
    panel: str = "rf",
    q: str = "",
    mas: int = 0,
) -> HTMLResponse:
    """HTMX partial: blotter body for the requested curve."""
    # Panel Acciones / CEDEARs: precio puro desde el store (sin TIR ni
    # calculadora) — cada fila es un lookup en memoria, sin pasar por pricing.
    if panel in ("lideres", "cedears", "general", "todas"):
        from backend.services import equities
        ctx: Dict[str, Any] = {}
        if panel == "cedears" and (q.strip() or mas > 0):
            # Vista extendida: buscador global / "ver 150 más". Los códigos
            # fuera del panel base se suscriben ON DEMAND (incremental — sólo
            # la primera vez por símbolo; corre en el miss del seq-cache).
            codes, nuevos = equities.cedears_view(q=q, mas=mas)
            if nuevos:
                from backend.services.primary_ws import get_ws_client
                # Fire-and-forget: subscribe manda por el WS en lotes con
                # pausas (~50 ms c/u) — un "+150" son 300 símbolos ≈ 300 ms
                # que ESTE request no tiene por qué esperar (las filas salen
                # como stub igual y se llenan cuando el feed contesta).
                t = asyncio.get_running_loop().create_task(get_ws_client().subscribe(
                    [syms.md_symbol(c, p) for c in nuevos for p in ("24hs", "CI")]))
                _bg_tasks.add(t)
                t.add_done_callback(_bg_tasks.discard)
            eq_rows = equities.rows_for_codes(codes, plazo)
            ctx["buscado"] = bool(q.strip())
        else:
            eq_rows = equities.panel_rows(panel, plazo)
        if panel == "cedears":
            ctx["total_univ"] = len(equities.cedears_universo())
        if len(eq_rows) > 200:
            # tandas grandes de "ver más" (450-750 filas): el render Jinja son
            # ~30-70 ms — al threadpool, que no bloquee el event loop en rueda
            # (el resultado igual queda en el seq-cache para los demás polls)
            return await asyncio.get_running_loop().run_in_executor(
                None, lambda: _render(request, "partials/equities_table.html",
                                      rows=eq_rows, panel=panel, plazo=plazo, **ctx))
        return _render(request, "partials/equities_table.html",
                       rows=eq_rows, panel=panel, plazo=plazo, **ctx)
    seq, rows, row_meta, ohash = await _rows_en_seq(curve, plazo, only_quoting, leg, fuente, q, mas)
    ym_k = "margen" if ym == "margen" else "tir"
    tpls = request.app.state.templates
    # Las filas salen del memo de HTML (_mercado_rows_html): un tick re-renderiza
    # sólo las que cambiaron. El card + lo que quede de Jinja va al pool.
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: _render(
            request,
            "partials/mercado_table.html",
            selected_def=curves.curve_def(curve),
            rows=rows,
            rows_html=_mercado_rows_html(tpls, rows, plazo, leg, fuente, ym_k),
            row_meta=row_meta,
            plazo=plazo,
            only_quoting=only_quoting,
            leg=leg,
            fuente=fuente,
            ym=ym_k,
            # tabla por filas: el cliente pide /mercado/rows?…&since=seq&order=hash
            # en cada tick y reemplaza sólo las filas cambiadas.
            delta_url=("/mercado/rows?" + request.url.query) if fuente != "mae" else "",
            delta_seq=seq,
            delta_order=ohash,
        ))


# Métrica por nivel del libro (?y=): etiqueta de cabecera. TNA lleva la
# convención del bono (la misma de la tabla de Mercado); Margen sólo si el
# bono tiene benchmark (TAMAR/BADLAR) — si no, se cae a TIREA.
_BOOK_Y = ("tirea", "tem", "tna", "margen")


def _finito(v) -> bool:
    try:
        return v is not None and float(v) == float(v)
    except (TypeError, ValueError):
        return False


@mercado_router.get("/mercado/book/{code}", response_class=HTMLResponse)
@seq_cached(ttl=2.0, per_user=True)   # el book trae TENENCIA filtrada por usuario
async def mercado_book(
    request: Request,
    code: str,
    plazo: str = "24hs",
    leg: str = "native",
    fuente: str = "byma",
    y: str = "tirea",
) -> HTMLResponse:
    """Libro (profundidad) de un instrumento — se carga al clickear su fila.
    `y` = métrica por nivel (tirea | tem | tna | margen): salen del MISMO dict
    de métricas cacheado que ya daba la TIREA por nivel, costo cero extra."""
    ctx = await book_context(request, code, plazo, leg, fuente, y)
    return _render(request, "partials/mercado_book.html", **ctx)


async def book_context(request: Request, code: str, plazo: str = "24hs", leg: str = "native",
                       fuente: str = "byma", y: str = "tirea") -> Dict[str, Any]:
    """Contexto del template del libro (`partials/mercado_book.html`): fila +
    profundidad con la métrica por nivel + tenencia visible del usuario +
    lámina. Lo usan la ruta del libro, el ticket de Órdenes y los cuadros
    "libro" de la pizarra de Inicio (que embebe N libros en UN render)."""
    bond_universe.ensure_loaded()
    y = y if y in _BOOK_Y else "tirea"
    store = marketdata_store.get_store()
    ticker, leg_pedido = code, leg                # lo que se pidió: título, refresh y tenencia
    # Ticker de una pata sin ficha propia (GD30D, AL30C, AEC3O): el libro es
    # el de ESE ticker y la TIR sale de la ficha nativa con el precio llevado
    # a su dólar (`patas.leg_de`) — antes el libro de Órdenes salía sin TIR.
    lg = patas.leg_de(code)
    if leg == "native" and lg is not None and not lg.propia and lg.basis:
        code, leg = lg.calc, lg.basis
    symbol, leg_basis = _leg_symbol(code, plazo, leg, store)
    snap = store.get(symbol)
    meta = pricing.bond_meta(code) or {}
    native = meta.get("moneda") or "USD"
    # Especie pesos de un hard-dollar → basis ARS aunque leg sea native, y las
    # TIRs se calculan con la ficha nativa (…D/…C) al precio ÷ FX de pago.
    calc = pricing.native_dollar_code(code) or code
    convierte = _convierte(leg_basis, native, _leg_modo(leg)[1])   # `….dir` = al precio de la pata
    fx = fx_svc.get_fx(plazo) if convierte else None
    settle = pricing.settlement_date_str(plazo)   # CI = hoy, 24hs = t+1 (fecha BA)
    a_clean = bool(leg_basis) and str((pricing.bond_meta(calc) or {}).get("quote_price_cnv") or "").upper() == "CLEAN"

    def cp(px, exacto=True):
        # Mismo criterio que _row_for_code: convertir SIEMPRE que el basis de la
        # leg difiera del nativo (ARS y también el cruce MEP↔cable, × canje).
        if px is None:
            return None
        if convierte:
            px = (fx_svc.normalize_price if exacto else _px_convertido)(px, leg_basis, native, fx)
        if a_clean and px is not None:
            px = pricing.dirty_a_cotizacion(calc, px, settle)
        return px

    def cm(px):                      # para la métrica: lo convertido por FX, a 2 decimales
        return cp(px, False)

    def with_yield(levels):
        out = []
        cum = 0.0
        for lvl in (levels or []):
            px, sz = lvl.get("price"), lvl.get("size")
            cum += (sz or 0.0)
            pxn = cm(px)
            m = (pricing.metrics_for_market_price(calc, pxn, settle) or {}) if pxn is not None else {}
            out.append({"price": px, "size": sz, "cum": cum, "tirea": m.get("tirea"),
                        "tem": m.get("tem"), "tna": m.get("tna"), "margen": m.get("margen_tna"),
                        "tna_conv": m.get("tna_convention_label")})
        # Fracción del acumulado (se normaliza después contra el máx de ambas
        # puntas) → degradé de profundidad estilo DOM en el template.
        return out

    # Todo el cálculo del book es GIL-bound (fila + TIR por nivel de profundidad +
    # TIRs low/high/close, casi siempre cache-miss porque el warmup no calienta la
    # profundidad). En el handler async bloqueaba el event loop hasta ~300 ms por
    # click, congelando /market/seq y los paneles de todos los usuarios. Lo
    # corremos en el pool, igual que _rows_for. `/ordenes/quote` reusa esta misma
    # función, así que el ticket de trading hereda el offload.
    loop = asyncio.get_running_loop()

    def _build_book():
        r = _row_for_code(code, plazo, leg, fx, book=True, fuente=fuente, settle=settle)   # fila (BYMA o MAE)
        if r:  # TIR de mín/máx/cierre — sólo para este bono; sobre la fuente activa
            r["tirea_low"] = _tirea_at(calc, cm(r.get("low")), settle)
            r["tirea_high"] = _tirea_at(calc, cm(r.get("high")), settle)
            r["tirea_close"] = _tirea_at(calc, cm(r.get("close")), settle)
        bids = _depth_frac(with_yield(snap.bids if snap else None))
        offers = _depth_frac(with_yield(snap.offers if snap else None))
        return r, bids, offers

    row, bids, offers = await loop.run_in_executor(_row_pool, _build_book)
    # Órdenes PROPIAS vivas en este símbolo → el nivel se resalta (negrita,
    # verde compra / rojo venta). SÓLO para quien puede ver el OMS: el tamaño
    # de las órdenes de la mesa es data confidencial (igual que /ordenes), y
    # este libro se reusa en Inicio/Mercado, accesibles a roles sin OMS (A05).
    from backend.services import oms as oms_svc
    _u = getattr(getattr(request, "state", None), "user", None)
    if _u is None or auth_svc.can_access_path(_u.get("role"), "/ordenes"):
        propias = oms_svc.own_levels(symbol)
        oms_svc.marcar_niveles(bids, propias["buy"])
        oms_svc.marcar_niveles(offers, propias["sell"])
        oms_svc.maybe_refresh_activas()
    niveles = bids + offers
    margen_ok = _finito((row or {}).get("margen_tna")) or any(_finito(lv.get("margen")) for lv in niveles)
    if y == "margen" and not margen_ok:
        y = "tirea"
    conv = next((lv.get("tna_conv") for lv in niveles if lv.get("tna_conv")), None) \
        or (row or {}).get("tna_convention_label") or ""
    y_label = {"tirea": "TIREA", "tem": "TEM", "margen": "Margen",
               "tna": f"TNA {conv}".strip() if conv and conv != "—" else "TNA"}[y]
    # Con qué ficha y qué conversión sale la TIR cuando el ticker no es el
    # nativo (pesos ÷ CCL / MEP, la otra pata dólar × / ÷ canje): a la vista.
    if leg_basis and leg_basis != native and not convierte:
        valua = f"TIR con la ficha {calc} al precio de la pata, sin reconvertir por el canje (TIR directa)"
    elif leg_basis and (leg_basis != native or calc != ticker):
        valua = patas.como_se_valua(patas.Leg(ticker, calc, leg_basis, native, True))
        if fx is not None and leg_basis != native:
            valua += " · " + " · ".join(f"{k} {fmt_num(v, 2)}" for k, v in (("CCL", fx.ccl), ("MEP", fx.usb)) if v)
    else:
        valua = ""
    return dict(
        code=ticker,
        calc=calc,
        valua=valua,
        nombre=meta.get("nombre") or code,
        symbol=symbol,
        snap=snap,
        row=row,
        # tenencia (desplegable) — filtrada por los fondos visibles del usuario
        position=positions.position_for(ticker, auth_svc.visible_fondos_for(request)),
        instr=await instruments.detail(symbol),                 # lámina mínima / tick / límites
        bids=bids,
        offers=offers,
        fuente=fuente,
        plazo=plazo,                                            # para el auto-refresh del book
        leg=leg_pedido,                                         # el refresh vuelve a resolver la pata
        y=y,                                                    # métrica por nivel elegida
        y_label=y_label,
        margen_ok=margen_ok,
    )


# ── Forwards implícitos (matriz triangular por curva) ─────────────────────
# Fila = bono corto (t1), columna = bono largo (t2). Celda = forward EA entre
# ambos usando Duration como eje temporal y TIREA como spot:
#   fwd = [(1+y2)^t2 / (1+y1)^t1]^(1/(t2−t1)) − 1   (igual que plotter).
forwards_router = APIRouter(tags=["forwards"])


# Gap mínimo de duration para un forward (años ≈ 11 días) — única fuente: el
# umbral del histórico, así la matriz viva y la serie histórica filtran igual.
from backend.services.forwards_hist import _MIN_GAP as _FWD_MIN_GAP  # noqa: E402


def _forwards_matrix(rows: list[dict], metric: str = "tirea") -> dict:
    """Matriz triangular de forwards. `metric`:
    - "tirea": forward de descuento clásico ((d1/d2)^(1/Δt) − 1).
    - "margen": forward del MARGEN TNA de los floaters (TAMAR/BADLAR), con la
      aproximación lineal (m₂·t₂ − m₁·t₁)/(t₂ − t₁) — el margen es un spread
      aditivo sobre el benchmark, así que el fwd implícito sale del promedio
      ponderado por tiempo (asume el benchmark flat entre t₁ y t₂). Sólo
      entran bonos con margen (los no-benchmarkeados quedan afuera)."""
    margen = (metric == "margen")
    if margen:
        pts = [
            (r["code"], r["margen_tna"], r["duration"])
            for r in rows
            if r.get("margen_tna") is not None and r["margen_tna"] == r["margen_tna"]
            and r.get("duration") is not None and r["duration"] == r["duration"] and r["duration"] > 0
        ]
    else:
        pts = [
            (r["code"], r["tirea"], r["duration"])
            for r in rows
            if r.get("tirea") is not None and r["tirea"] == r["tirea"] and (1.0 + r["tirea"]) > 0.0
            and r.get("duration") is not None and r["duration"] == r["duration"] and r["duration"] > 0
        ]
    pts.sort(key=lambda p: p[2])  # por Duration ascendente (TIR ≤ −100% excluida → sin (1+y)^t complejo)
    n = len(pts)
    codes = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    ts = [p[2] for p in pts]
    # Los N² pares en numpy (1.225 con N = 50): la doble iteración en Python con
    # un `**` por par costaba ~11 ms por tick; vectorizada, < 1 ms. Mismo umbral
    # que el histórico (forwards_hist._MIN_GAP): dos bonos con duration casi
    # igual dan 1/(t2−t1) enorme → un forward finito pero absurdo que envenena
    # vmin/vmax y lava el heatmap entero; con gap < ~11 días la celda queda "·",
    # igual que un resultado no finito (antes el except).
    import warnings

    import numpy as np
    t = np.asarray(ts, dtype=float)
    y = np.asarray(ys, dtype=float)
    gap = t[None, :] - t[:, None]                               # t_j − t_i
    ok = np.triu(np.ones((n, n), dtype=bool), k=1) & (gap >= _FWD_MIN_GAP)
    with np.errstate(all="ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore")
        g = np.where(gap == 0.0, np.nan, gap)
        if margen:
            f = (y[None, :] * t[None, :] - y[:, None] * t[:, None]) / g
        else:
            d = (1.0 + y) ** (-t)
            f = (d[:, None] / d[None, :]) ** (1.0 / g) - 1.0
        f = np.where(ok & np.isfinite(f), f, np.nan)
        finite = f[np.isfinite(f)]
        vmin = float(finite.min()) if finite.size else 0.0
        vmax = float(finite.max()) if finite.size else 1.0
        span = (vmax - vmin) or 1.0
        alpha = 0.08 + np.clip((f - vmin) / span, 0.0, 1.0) * 0.42

    from markupsafe import escape
    cod_html = [str(escape(c)) for c in codes]
    out_rows = []
    for i in range(n):
        fi, ai, ci = f[i], alpha[i], cod_html[i]
        cells = []
        parts = []
        for j in range(n):
            v = fi[j]
            if v != v:                                              # NaN = sin forward
                cells.append({"txt": "·", "bg": ""})
                parts.append("<td>·</td>")
            else:
                # Texto y fondo pre-formateados (memo por valor): el filtro
                # `ar_pct` y el dispatch de Jinja por celda eran el 60 % del
                # tick de la matriz en curvas anchas.
                txt, bg = _fwd_cell(float(v), float(ai[j]))
                cells.append({"txt": txt, "bg": bg})
                parts.append(f'<td style="{bg}" data-fwc="{ci}" data-fwl="{cod_html[j]}">{txt}</td>')
        # `cells` para los tests / consumidores viejos; `cells_html` es lo que
        # pinta _fwd_matrix.html (una fila = un string, sin loop de Jinja).
        out_rows.append({"code": codes[i], "t": ts[i], "tirea": ys[i], "cells": cells,
                         "cells_html": "".join(parts)})
    return {"header": [{"code": codes[j], "t": ts[j]} for j in range(n)], "rows": out_rows, "n": n}


_FWD_CELL: Dict[tuple, tuple] = {}
_FWD_CELL_MAX = 50_000


def _fwd_cell(f: float, alpha: float) -> tuple:
    """(texto, estilo de fondo) de una celda de la matriz, memoizado por valor:
    entre dos ticks cambian ~2N pares de N², el resto sale del dict."""
    k = (round(f, 9), round(alpha, 2))
    c = _FWD_CELL.get(k)
    if c is None:
        if len(_FWD_CELL) >= _FWD_CELL_MAX:
            _FWD_CELL.clear()
        c = (fmt_pct(f, 2), f"background-color: rgba(76,201,240,{alpha:.2f})")
        _FWD_CELL[k] = c
    return c


def _is_fwd_point(r: dict) -> bool:
    """El bono entra a la matriz si tiene TIREA y Duration finita y > 0."""
    t, d = r.get("tirea"), r.get("duration")
    return t is not None and t == t and d is not None and d == d and d > 0


# Tope de bonos en la matriz: una matriz triangular es O(N²) en cómputo Y en
# render (una corp curve tiene >130 bonos → 16k celdas, ilegible y lenta). Se
# muestran los MAX_FWD de mayor volumen; los checkboxes siguen permitiendo
# elegir cuáles. Mantiene el target sub-50 ms y la legibilidad.
MAX_FWD = 50


def _fwd_points(rows: list[dict]) -> tuple[list[dict], bool, int]:
    """Bonos válidos para la matriz, capados a los MAX_FWD de mayor volumen.
    Devuelve (rows_capados, truncado, total_válidos)."""
    pts = [r for r in rows if _is_fwd_point(r)]
    total = len(pts)
    if total > MAX_FWD:
        pts = sorted(pts, key=lambda r: -(r.get("volume") or 0.0))[:MAX_FWD]
    return pts, total > MAX_FWD, total


# Helpers PUROS sobre `rows` ya construidas — así la página y el body arman
# filtro + matriz + what-if con UNA sola pasada de `_rows_for` (no tres).
def _candidates_from_rows(rows: list[dict]) -> list[str]:
    pts = [(r["code"], r["duration"]) for r in rows if _is_fwd_point(r)]
    pts.sort(key=lambda p: p[1])
    return [c for c, _ in pts]


def _matrix_from_rows(rows: list[dict], include: set[str] | None = None,
                      metric: str = "tirea") -> dict:
    if include is not None:
        rows = [r for r in rows if r["code"] in include]
    capped, trunc, total = _fwd_points(rows)
    m = _forwards_matrix(capped, metric=metric)
    m["truncated"], m["total"] = trunc, total
    return m


def _whatif_from_rows(rows: list[dict], include: set[str] | None,
                      overrides: dict[str, float], settle: str | None = None,
                      mostrados: dict[str, float] | None = None):
    """(filas editables, matriz). Un bono SIN editar reusa la TIR/Duration ya
    calculada en su fila (cero pricing extra); sólo los editados recalculan —
    con el MISMO settle de la pestaña, así la TIR editada es comparable con
    las filas no editadas (y pega el cache de curvas, no una key aparte).
    `mostrados` = los precios de mercado que mostró el render anterior
    (`mkt_<CODE>`): "editado" se decide contra eso (`_precio_editado`)."""
    if include is not None:
        rows = [r for r in rows if r["code"] in include]
    capped, trunc, total = _fwd_points(rows)   # mismo tope/criterio que la matriz
    mostrados = mostrados or {}
    out = []
    for r in capped:
        code = r["code"]
        mkt = r.get("px_calc")            # precio nativo de mercado (el que valuó la fila)
        ov = overrides.get(code)
        if _precio_editado(ov, mkt, mostrados.get(code)):
            # Pricear con la MISMA ficha que valuó la fila (calc = nativa …D/…C
            # para especies pesos/clean de hard-dollar): antes el override iba
            # a `code` y la fila editada se comparaba con otra ficha.
            m = pricing.metrics_for_market_price(r.get("calc") or code, ov, settle) or {}
            tirea, duration, price, edited = m.get("tirea"), m.get("duration"), ov, True
        else:                              # reusa lo ya calculado en la fila
            tirea, duration, price, edited = r.get("tirea"), r.get("duration"), mkt, False
        out.append({"code": code, "market": mkt, "price": price,
                    "tirea": tirea, "duration": duration, "edited": edited})
    matrix = _forwards_matrix(out)
    matrix["truncated"], matrix["total"] = trunc, total
    return out, matrix


def _precio_editado(ov: float | None, mkt: float | None,
                    mostrado: float | None = None) -> bool:
    """¿El precio del what-if es una EDICIÓN? Los inputs vienen pre-cargados
    con el precio de mercado a 2 decimales (`ar_num(2)`), así que a partir del
    primer cambio TODOS viajan con valor: un valor igual al que el input
    MOSTRABA (`mostrado` = hidden `mkt_<CODE>` del mismo render; sin él, el
    mercado vivo `mkt`) no es edición. Contra el mercado vivo no alcanza: el
    panel no se redibuja con cada tick y el precio pre-cargado queda viejo
    apenas el bono opera (parecía editado con Δ de pocos bps). Antes las 22
    filas quedaban resaltadas y re-valuadas al precio redondeado tras tocar
    una sola, y así seguían al borrarla."""
    if ov is None:
        return False
    ref = mostrado if mostrado is not None else mkt
    if ref is None:
        return True
    return fmt_num(ov, 2) != fmt_num(ref, 2)


def _fwd_whatif(a: dict, b: dict, overrides: dict[str, float], settle: str | None,
                mostrados: dict[str, float] | None = None) -> float | None:
    """Forward corto→largo del par con los precios editados en el what-if: sólo
    el bono editado se re-valúa (misma ficha `calc` y mismo settle que su fila,
    como `_whatif_from_rows`); el otro reusa la TIR/Duration ya calculada.
    Pricing sincrónico (~ms por cache miss): llamar desde el pool. None si
    ninguno de los dos está editado (precio distinto del que mostraba el
    input: `mostrados`, hidden `mkt_<CODE>`)."""
    from backend.services import forwards_hist as fh

    mostrados = mostrados or {}

    def _editado(r: dict) -> bool:
        return _precio_editado(overrides.get(r["code"]), r.get("px_calc"), mostrados.get(r["code"]))

    if not (_editado(a) or _editado(b)):
        return None

    def _yd(r: dict) -> tuple:
        ov = overrides.get(r["code"])
        if not _editado(r):
            return r.get("tirea"), r.get("duration")
        m = pricing.metrics_for_market_price(r.get("calc") or r["code"], ov, settle) or {}
        return m.get("tirea"), m.get("duration")

    y1, t1 = _yd(a)
    y2, t2 = _yd(b)
    return fh.fwd_rate(y1, t1, y2, t2)


async def _forwards_for(curve_key: str, plazo: str, only_quoting: bool, leg: str,
                        include: set[str] | None = None, metric: str = "tirea") -> dict:
    rows, _meta = await _rows_for(curve_key, plazo, only_quoting, leg)
    return await _matrix_async(rows, include, metric)


async def _matrix_async(rows: list[dict], include: set[str] | None = None,
                        metric: str = "tirea") -> dict:
    """La matriz N² de forwards (hasta 50×50 pares; ~30 ms en corp_hdmep) al
    pool: con la pestaña abierta se rearma en cada miss del seq-cache, o sea
    en cada tick, y en el event loop frenaba el libro / Mercado de todos."""
    return await asyncio.get_running_loop().run_in_executor(
        _row_pool, _matrix_from_rows, rows, include, metric)


def _price_overrides(request: Request, prefix: str = "price_") -> dict[str, float]:
    """Lee los `price_<CODE>` del query (what-if): precio nativo % VN > 0.
    Con `prefix="mkt_"`, los precios de mercado que MOSTRÓ el último render del
    what-if (hidden por fila): contra eso se decide si un precio está editado.

    Los inputs del what-if son <input type="text" inputmode="decimal"> en es-AR
    (antes type=number: Safari/Firefox rechazan la coma decimal y mandaban ""),
    con value/placeholder formateados por ar_num. Se parsean con parse_ar_num,
    el único parser de entrada de la app: "1.250,5" → 1250,5 · "98,5" → 98,5 ·
    "1.250" → 1250 (un precio % VN de 1,25 no existe; una LECAP a 1.250 sí) ·
    "98.5" → 98,5. float() queda de fallback.
    """
    out: dict[str, float] = {}
    for k, v in request.query_params.multi_items():
        if not k.startswith(prefix):
            continue
        s = (v or "").strip()
        if not s:
            continue
        f = parse_ar_num(s)
        if f is None:
            try:
                f = float(s)
            except ValueError:
                continue
        if f is not None and math.isfinite(f) and f > 0:
            out[k[len(prefix):]] = f
    return out


async def _whatif_rows(curve_key: str, plazo: str, only_quoting: bool, leg: str,
                       include: set[str] | None, overrides: dict[str, float],
                       mostrados: dict[str, float] | None = None):
    rows, _meta = await _rows_for(curve_key, plazo, only_quoting, leg)
    # El loop de overrides recalcula (metrics_for_market_price) por bono editado:
    # con precios editados/stale son cache-misses (~27 ms c/u, hasta ~1,35 s en el
    # peor caso). Fuera del event loop, como todo el resto del pricing de curvas.
    loop = asyncio.get_running_loop()
    settle = pricing.settlement_date_str(plazo)
    return await loop.run_in_executor(_row_pool, _whatif_from_rows, rows, include, overrides, settle, mostrados)


@forwards_router.get("/forwards", response_class=HTMLResponse)
async def forwards_page(
    request: Request,
    curve: str | None = None,
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
) -> HTMLResponse:
    bond_universe.ensure_loaded()
    all_curves = curves.list_curves()
    table = curves.build_curve_codes()
    default_key = next((c.key for c in all_curves if table.get(c.key)), None)
    selected_key = curve if (curve and curve in table) else default_key
    if selected_key:
        rows, _meta = await _rows_for(selected_key, plazo, only_quoting, leg)   # 1 sola pasada
        candidates = _candidates_from_rows(rows)
        fwd = await _matrix_async(rows)
    else:
        candidates, fwd = [], {"header": [], "rows": [], "n": 0}
    # El what-if NO se computa acá: se difiere al partial /forwards/whatif
    # (hx-trigger="revealed") — media página de HTML + cómputo que sólo se
    # paga si el usuario scrollea hasta él.
    return _render(
        request, "forwards.html",
        all_curves=all_curves, table=table, selected_key=selected_key,
        selected_def=curves.curve_def(selected_key) if selected_key else None,
        candidates=candidates, selected_codes=set(candidates),
        fwd=fwd,
        curve=selected_key, plazo=plazo, only_quoting=only_quoting, leg=leg,
    )


@forwards_router.get("/forwards/body", response_class=HTMLResponse)
async def forwards_body(
    request: Request,
    curve: str = "",
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
) -> HTMLResponse:
    """Curva/plazo/leg cambió → reconstruye filtro + matriz (estado fresco:
    todos los bonos tildados, precios a mercado). El what-if se difiere al
    partial /forwards/whatif (revealed), igual que en la carga de página."""
    rows, _meta = await _rows_for(curve, plazo, only_quoting, leg)   # 1 sola pasada
    candidates = _candidates_from_rows(rows)
    fwd = await _matrix_async(rows)
    return _render(
        request, "partials/forwards_body.html",
        selected_def=curves.curve_def(curve),
        candidates=candidates, selected_codes=set(candidates),
        fwd=fwd,
        curve=curve, plazo=plazo, only_quoting=only_quoting, leg=leg,
    )


@forwards_router.get("/forwards/table", response_class=HTMLResponse)
@seq_cached(ttl=2.0)
async def forwards_table_partial(
    request: Request,
    curve: str = "",
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
    code: list[str] = Query(default=None),
    filtered: int = 0,
    metric: str = Query("tirea", alias="fw-metric"),
) -> HTMLResponse:
    include = set(code or []) if filtered else None
    metric = "margen" if str(metric).lower().startswith("m") else "tirea"
    fwd = await _forwards_for(curve, plazo, only_quoting, leg, include=include,
                              metric=metric)
    # Render de la matriz (hasta 2.500 celdas) al pool, como la tabla de Curvas.
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: _render(
            request, "partials/forwards_table.html",
            fwd=fwd, selected_def=curves.curve_def(curve),
            plazo=plazo, only_quoting=only_quoting, leg=leg, fw_metric=metric,
        ))


@forwards_router.get("/forwards/hist", response_class=HTMLResponse)
@seq_cached(ttl=2.0)
async def forwards_hist_partial(
    request: Request,
    curve: str = "",
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
    corto: str = Query("", alias="fw-corto"),
    largo: str = Query("", alias="fw-largo"),
    ventana: int = Query(60, alias="fw-ventana"),
) -> HTMLResponse:
    """Histórico del forward de un par: media/desvío/percentil/z de la serie
    reconstruida de la base diaria + el fwd de HOY desde las filas cacheadas
    de la curva (cero pricing extra: reusa _rows_for). Si el request trae los
    precios del what-if (`price_<CODE>`, el `#wi-prices` que el panel incluye)
    y alguno de los dos bonos del par está editado, también el forward
    what-if (`fwd_wi`: segundo punto del gráfico + línea en la tarjeta)."""
    from backend.services import forwards_hist as fh, historico_byma

    st = ch = None
    wi_delta_bps = None
    if corto and largo and corto != largo:
        rows, _meta = await _rows_for(curve, plazo, only_quoting, leg)
        by = {r["code"]: r for r in rows}
        a, b = by.get(corto), by.get(largo)
        fwd_hoy = fwd_wi = None
        if a and b:
            fwd_hoy = fh.fwd_rate(a.get("tirea"), a.get("duration"),
                                  b.get("tirea"), b.get("duration"))
            overrides = _price_overrides(request)
            if corto in overrides or largo in overrides:
                # Sólo con un precio del par en el request: 1-2 valuaciones, en el
                # pool (None si ninguno está realmente editado: _precio_editado).
                mostrados = _price_overrides(request, "mkt_")
                fwd_wi = await asyncio.get_running_loop().run_in_executor(
                    _row_pool, _fwd_whatif, a, b, overrides, pricing.settlement_date_str(plazo), mostrados)
        st = fh.stats(corto, largo, ventana=ventana, fwd_hoy=fwd_hoy, fwd_whatif=fwd_wi)
        ch = fh.chart(st)
        if fwd_wi is not None and fwd_hoy is not None:
            wi_delta_bps = (fwd_wi - fwd_hoy) * 1e4
    return _render(request, "partials/forwards_hist.html",
                   st=st, ch=ch, corto=corto, largo=largo, ventana=ventana,
                   wi_delta_bps=wi_delta_bps, hb_ok=historico_byma.available())


@forwards_router.get("/forwards/whatif", response_class=HTMLResponse)
async def forwards_whatif(
    request: Request,
    curve: str = "",
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
    code: list[str] = Query(default=None),
    filtered: int = 0,
) -> HTMLResponse:
    include = set(code or []) if filtered else None
    overrides = _price_overrides(request)
    mostrados = _price_overrides(request, "mkt_")      # lo que mostró el render anterior
    wi_rows, wi_fwd = await _whatif_rows(curve, plazo, only_quoting, leg, include, overrides, mostrados)
    return _render(
        request, "partials/forwards_whatif.html",
        wi_rows=wi_rows, wi_fwd=wi_fwd, selected_def=curves.curve_def(curve),
        curve=curve, plazo=plazo, only_quoting=only_quoting, leg=leg,
    )


# ── Gráficos (scatter TIREA vs Duration, SVG server-side) ──────────────────
graficos_router = APIRouter(tags=["graficos"])


def _chart_data(rows: list[dict], width: int = 940, height: int = 480, ajuste=None) -> dict:
    """Geometría del SVG. `ajuste` = (popt, x_min, x_max) de la regresión ya
    hecha (`_REG_MEMO`) o None: acá no se ajusta nada."""
    pts = [
        (r["code"], r["duration"], r["tirea"] * 100.0, (r.get("moneda") or ""))
        for r in rows
        if r.get("duration") is not None and r["duration"] == r["duration"]
        and r.get("tirea") is not None and r["tirea"] == r["tirea"]
    ]
    if not pts:
        return {"points": [], "n": 0}
    xs = [p[1] for p in pts]
    ys = [p[2] for p in pts]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    if xmax == xmin:
        xmax = xmin + 1.0
    if ymax == ymin:
        ymax = ymin + 1.0
    padx, pady = (xmax - xmin) * 0.08, (ymax - ymin) * 0.10
    xmin -= padx; xmax += padx; ymin -= pady; ymax += pady
    ml, mr, mt, mb = 56, 16, 14, 42
    pw, ph = width - ml - mr, height - mt - mb

    def sx(x): return round(ml + (x - xmin) / (xmax - xmin) * pw, 1)
    def sy(y): return round(mt + (1 - (y - ymin) / (ymax - ymin)) * ph, 1)

    points = []
    for code, d, t, mon in pts:
        color = "var(--cyan)" if mon.upper() in ("USD", "USB") else "var(--accent)"
        points.append({"code": code, "cx": sx(d), "cy": sy(t), "dur": d, "tirea": t, "color": color})
    points.sort(key=lambda p: p["cx"])

    # Overlay de la regresión Nelson-Siegel-Svensson (Duration → TIREA), si ya
    # está ajustada. Se mapea con el mismo sx/sy que el scatter.
    nss_path = None
    if ajuste is not None:
        try:
            from backend.services import nss as nss_svc
            sm = [(x, y) for x, y in (nss_svc.sample_de(ajuste) or []) if math.isfinite(y)]
            if sm:
                nss_path = "M " + " L ".join(f"{sx(x)},{sy(y)}" for x, y in sm)
        except Exception:  # noqa: BLE001
            nss_path = None

    def ticks(lo, hi, n=5):
        return [lo + (hi - lo) / n * i for i in range(n + 1)]

    xticks = [{"x": sx(v), "v": round(v, 1)} for v in ticks(xmin, xmax)]
    yticks = [{"y": sy(v), "v": round(v, 1)} for v in ticks(ymin, ymax)]
    return {
        "points": points, "xticks": xticks, "yticks": yticks, "nss_path": nss_path,
        "width": width, "height": height, "ml": ml, "mt": mt, "pw": pw, "ph": ph,
        "x0": ml, "x1": ml + pw, "y0": mt, "y1": mt + ph, "n": len(pts),
    }


async def _chart_for(curve_key: str, plazo: str, only_quoting: bool, leg: str) -> dict:
    rows, _meta = await _rows_for(curve_key, plazo, only_quoting, leg)
    # La regresión es la del memo compartido (mismos puntos que la de Curvas):
    # `_chart_data` ya no ajusta nada. Sigue en el pool de filas (fuera del
    # event loop) como desde el 29/09.
    reg = _regresiones([(_reg_clave(curve_key, plazo, only_quoting, leg), None)])[0]
    return await asyncio.get_running_loop().run_in_executor(
        _row_pool, functools.partial(_chart_data, rows, ajuste=reg[2] if reg else None))


@graficos_router.get("/graficos", response_class=HTMLResponse)
async def graficos_page(
    request: Request,
    curve: str | None = None,
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
    metric: str = "tirea",
    dmin: str = "",
    dmax: str = "",
    exclude: str = "",
    fuente: str = "byma",
    curve2: str = "",
) -> HTMLResponse:
    bond_universe.ensure_loaded()
    all_curves = curves.list_curves()
    table = curves.build_curve_codes()
    default_key = next((c.key for c in all_curves if table.get(c.key)), None)
    selected_key = curve if (curve and curve in table) else default_key
    # El gráfico lo dibuja charts.js con /graficos/data (uPlot): la página NO
    # usa `chart`. Antes igual se armaba el SVG server-side (pricing de la
    # curva + fit NSS con scipy) en cada carga, para tirarlo.
    chart = {"points": [], "n": 0}
    return _render(
        request, "graficos.html",
        all_curves=all_curves, table=table, selected_key=selected_key,
        selected_def=curves.curve_def(selected_key) if selected_key else None,
        chart=chart, plazo=plazo, only_quoting=only_quoting, leg=leg,
        metric=_graf_metric(metric), dmin=dmin, dmax=dmax, exclude=exclude,
        fuente=(fuente or "byma").lower(), curve2=curve2,
    )


@graficos_router.get("/graficos/svg", response_class=HTMLResponse)
async def graficos_svg(
    request: Request,
    curve: str = "",
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
) -> HTMLResponse:
    chart = await _chart_for(curve, plazo, only_quoting, leg)
    return _render(
        request, "partials/graficos_svg.html",
        chart=chart, selected_def=curves.curve_def(curve),
        plazo=plazo, only_quoting=only_quoting, leg=leg,
    )


# ── Gráficos: métrica (TIREA/TEM/Margen) y filtros de la regresión NSS ─────────
_GRAF_METRICS = ("tirea", "tem", "margen")


def _graf_metric(metric: str) -> str:
    """Normaliza el query param a 'tirea' | 'tem' | 'margen' (default tirea)."""
    m = str(metric).strip().lower()
    return m if m in _GRAF_METRICS else "tirea"


def _metric_label(metric: str) -> str:
    return {"tem": "TEM", "margen": "Margen TNA"}.get(metric, "TIREA")


def _graf_y(tirea_frac, metric: str):
    """y del bono en % para la métrica elegida, desde la TIREA (fracción).
    TEM = (1+TIREA)^(30/360) − 1. None si la entrada no es finita o la base es
    ≤ 0 (TIR ≤ −100% → TEM no representable)."""
    if tirea_frac is None or tirea_frac != tirea_frac:        # None / NaN
        return None
    f = float(tirea_frac)
    if metric == "tem":
        base = 1.0 + f
        return (base ** (30.0 / 360.0) - 1.0) * 100.0 if base > 0.0 else None
    return f * 100.0


def _parse_exclude(s: str) -> set:
    """'T30J6, AL30 tx26' → {'T30J6','AL30','TX26'} (upper, sin vacíos)."""
    return {tok for tok in (s or "").upper().replace(",", " ").split() if tok}


def _parse_dmin(s: str):
    """Duration mínima para descartar bonos near-maturity (outliers). None si
    vacío/inválido. T30J6 a punto de vencer → duration ~0 y TIR exagerada."""
    try:
        v = float(str(s).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None
    return v if (v == v and v > 0.0) else None


# ── Meta por punto para el tooltip del gráfico ──────────────────────────────
# Todo sale de la fila ya construida por `_row_for_code` (cero recomputo): el
# tooltip muestra precio/fecha/tipo/TNA/TIR/TEM/Duration al hacer hover. Las
# tasas van en % (× 100) para no convertir en el cliente.
_SRC_LABEL = {"LA": "últ", "CL": "cierre", "MAE": "MAE"}


def _pct(x):
    return x * 100.0 if (x is not None and x == x) else None


def _graf_ficha(code: str) -> dict:
    """Ficha estática del bono para la tabla de Gráficos (vencimiento
    DD/MM/AAAA, calificación, industria). Sale de `pricing.bond_meta`
    (memoizada): µs por código, ~40 bytes más por punto en el payload."""
    m = pricing.bond_meta(code or "") or {}
    v = m.get("vencimiento")
    return {
        "vto": v.strftime("%d/%m/%Y") if hasattr(v, "strftime") else (str(v) if v else None),
        "cal": (m.get("calificacion") or None),
        "ind": (m.get("industria") or None),
    }


def _graf_meta(r) -> dict:
    from backend.locale_ar import fmt_ts
    dt = r.get("price_date")
    out = {
        "p": r.get("px_calc"),
        "src": _SRC_LABEL.get(r.get("price_source") or "", r.get("price_source") or ""),
        "dt": (fmt_ts(dt) if dt else None),
        "tir": _pct(r.get("tirea")),
        "tna": _pct(r.get("tna")),
        "tem": _pct(r.get("tem")),
        "dur": r.get("duration"),
        "mon": (r.get("moneda") or "").upper(),
        "bp": r.get("bid"), "bt": _pct(r.get("tirea_bid")),
        "op": r.get("offer"), "ot": _pct(r.get("tirea_offer")),
    }
    out.update(_graf_ficha(r.get("code") or ""))
    return out


def _graf_pts(rows, metric: str, dmin, exclude: set, dmax=None):
    """[(code, duration, y%, MONEDA, bid%|None, offer%|None, meta)] en la métrica
    elegida, con los filtros (duration mínima + códigos excluidos) aplicados.
    `meta` alimenta el tooltip (precio/fecha/tipo/TNA/TIR/TEM/Dur), independiente
    de la métrica graficada.

    - tirea/tem: y desde la TIREA (con TEM = (1+TIREA)^(30/360)−1); incluye
      las puntas bid/offer.
    - margen: y = `margen_tna` (spread TNA sobre TAMAR/BADLAR, pp). Sólo aplica a
      tasa variable benchmarkeada → descarta los bonos sin margen (NaN/None) y no
      tiene puntas (re-pricear bid/offer sería caro y de poco valor)."""
    out = []
    for r in rows:
        d = r.get("duration")
        if d is None or d != d:
            continue
        if dmin is not None and float(d) < dmin:
            continue
        if dmax is not None and float(d) > dmax:
            continue
        code = r.get("code") or ""
        if exclude and code.upper() in exclude:
            continue
        if metric == "margen":
            mv = r.get("margen_tna")
            if mv is None or mv != mv:            # no es floater benchmarkeado
                continue
            y, yb, yo = float(mv) * 100.0, None, None
        else:
            y = _graf_y(r.get("tirea"), metric)
            if y is None:
                continue
            yb = _graf_y(r.get("tirea_bid"), metric)
            yo = _graf_y(r.get("tirea_offer"), metric)
        out.append((code, float(d), y, (r.get("moneda") or "").upper(), yb, yo, _graf_meta(r)))
    return out



# ── Fuente CAFCI para los gráficos de corporativos ───────────────────────────
# Con pocos precios operados en BYMA la "curva" corporativa da cualquier cosa;
# el vector diario de CAFCI trae TIR + Mod. Duration por especie y sirve de
# fuente alternativa de puntos (sin margen ni puntas — el vector no los trae).
_CAFCI_IDX: tuple | None = None      # ((path, fecha), {BYMA_ticker: row})


def _cafci_idx():
    from backend.services import cafci

    global _CAFCI_IDX
    c = cafci.ensure_loaded()
    if not c.get("loaded"):
        return {}
    ver = (c.get("path"), c.get("fecha"))
    if _CAFCI_IDX and _CAFCI_IDX[0] == ver:
        return _CAFCI_IDX[1]
    idx: dict = {}
    for r in c.get("rows") or []:
        t = (r.get("byma") or "").strip().upper()
        if t and r.get("tir") is not None and r.get("mod_dur") is not None:
            idx.setdefault(t, r)
    _CAFCI_IDX = (ver, idx)
    return idx


def _graf_pts_cafci(curve_key: str, metric: str, dmin, dmax, exclude: set):
    """Puntos (code, dur, y%, MON, None, None, meta) desde el vector CAFCI. La TIR
    viene en % y la duration es Mod. Duration. Margen no aplica (vector sin
    benchmark) → lista vacía. El vector no trae precio/puntas → meta acotado."""
    if metric == "margen":
        return []
    idx = _cafci_idx()
    if not idx:
        return []
    if curve_key.startswith("mix:"):
        codes = curves.mix_codes([k for k in curve_key[4:].split(",") if k])
    else:
        codes = curves.build_curve_codes().get(curve_key) or []
    out = []
    for code in codes:
        r = idx.get(code.upper())
        if not r:
            continue
        d, tir = r.get("mod_dur"), r.get("tir")
        if d is None or d <= 0 or tir is None:
            continue
        if dmin is not None and d < dmin:
            continue
        if dmax is not None and d > dmax:
            continue
        if exclude and code.upper() in exclude:
            continue
        y = _graf_y(tir / 100.0, metric)
        if y is None:
            continue
        mon = (r.get("moneda") or "").strip().upper()
        leg_mon = "USD" if mon.startswith("U") else "ARS"
        meta = {"p": None, "src": "CAFCI", "dt": None, "tir": tir, "tna": None,
                "tem": None, "dur": float(d), "mon": leg_mon,
                "bp": None, "bt": None, "op": None, "ot": None}
        meta.update(_graf_ficha(code))
        out.append((code, float(d), y, leg_mon, None, None, meta))
    return out


def _x_unicos(pts: list) -> list:
    """Misma lista de puntos con la duration (x) ÚNICA dentro de la curva.

    El payload del gráfico alinea las series por x (`ars_at[d]`, `code_at[d]`):
    dos bonos con la MISMA duration — dos bullets que vencen el mismo día,
    M30A7 (TAMAR) y la LECAP del 30/04/2027 en "Todos ARS" — se pisaban y uno
    desaparecía del gráfico, de la tabla y del hover (desk 19/11). Al repetido
    se le corre la x al float siguiente (`math.nextafter`: ~1e-16 años, el
    mismo píxel), así cada bono conserva su punto, su código y sus puntas.
    El orden de entrada se respeta; sin repetidos devuelve la misma lista."""
    vistos: set = set()
    out = None
    for i, p in enumerate(pts):
        d = p[1]
        if d in vistos:
            if out is None:
                out = list(pts[:i])
            while d in vistos:
                d = math.nextafter(d, math.inf)
            p = (p[0], d) + tuple(p[2:])
        vistos.add(d)
        if out is not None:
            out.append(p)
    return pts if out is None else out


async def _graf_pts_for(curve_key: str, plazo: str, only_quoting: bool, leg: str,
                        metric: str, dmin, dmax, exclude: set,
                        fuente: str = "byma", book: bool = False):
    """Puntos del gráfico según la fuente: filas vivas (BYMA) o vector CAFCI.
    El path CAFCI ni siquiera toca _rows_for; la carga fría del Excel (~1 s,
    1 vez/día) va al threadpool."""
    if (fuente or "").lower() == "cafci":
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, _graf_pts_cafci, curve_key, metric, dmin, dmax, exclude)
    rows, _meta = await _rows_for(curve_key, plazo, only_quoting, leg, book=book)
    return _graf_pts(rows, metric, dmin, exclude, dmax)


_GRAF_REINTENTOS = 8      # tarjetas de Gráficos: cuántas veces se re-pide sola una regresión pendiente
_GRAF_REINTENTO_MS = (300, 700)   # espera del primer reintento (un ajuste que converge ya está) y de los demás


def _graf_ajuste(curve: str, plazo: str, only_quoting: bool, leg: str, metric: str,
                 dmin, dmax, excl: set, fuente: str) -> tuple:
    """(ajuste | None, bonos del ajuste, pendiente) de la regresión de una
    selección de Gráficos, para las tarjetas: el último ajuste del memo (la
    MISMA curva que dibuja el gráfico), sin armar puntos ni tocar scipy."""
    reg = _regresiones([(_reg_clave(curve, plazo, only_quoting, leg, metric,
                                    dmin, dmax, excl, fuente), None)])[0]
    if reg is None:
        return None, 0, True
    return reg[2], reg[3], False


def _graf_reintentos(request: Request, intento: int) -> dict:
    """Para la tarjeta de una regresión pendiente: `reintento` = la URL con la
    que se vuelve a pedir sola (mismos parámetros + el número de intento), o
    None cuando ya probó `_GRAF_REINTENTOS` veces — ahí queda el cartel con
    «Reintentar» a mano (`reintento_manual`, la cuenta arranca de cero)."""
    q = [(k, v) for k, v in request.query_params.multi_items() if k != "intento"]
    ruta = request.scope.get("path") or request.url.path
    auto = (ruta + "?" + urlencode(q + [("intento", str(intento + 1))])
            if 0 <= intento < _GRAF_REINTENTOS else None)
    return {"pend": True, "reintento": auto, "reintento_manual": ruta + "?" + urlencode(q),
            "reintento_ms": _GRAF_REINTENTO_MS[0 if intento <= 0 else 1]}


@graficos_router.get("/graficos/estimate", response_class=HTMLResponse)
async def graficos_estimate(
    request: Request,
    curve: str = "",
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
    duration: str = "",
    metric: str = "tirea",
    dmin: str = "",
    dmax: str = "",
    exclude: str = "",
    fuente: str = "byma",
    intento: int = 0,
) -> HTMLResponse:
    """Estima a una `duration` dada con la regresión NSS de la curva (Duration →
    métrica). En TIREA/TEM devuelve TIR/TEM/TNAs; en Margen, sólo el margen
    interpolado (no es un yield). Lee el último ajuste del memo — la curva que
    muestra el gráfico —; si todavía no hay, la tarjeta se vuelve a pedir sola."""
    from backend.services import nss as nss_svc

    metric = _graf_metric(metric)
    try:
        d = float(str(duration).strip().replace(",", "."))
    except (TypeError, ValueError):
        d = None
    est = None
    n = 0
    pend = False
    if d is not None:
        f, n, pend = _graf_ajuste(curve, plazo, only_quoting, leg, metric,
                                  _parse_dmin(dmin), _parse_dmin(dmax),
                                  _parse_exclude(exclude), fuente)
        if f is not None:
            est = (nss_svc.eval_clamped_de(f, d) if metric == "margen"
                   else nss_svc.estimate_de(f, d, metric=metric))
    return _render(request, "partials/graficos_estimate.html",
                   est=est, duration=duration, n=n, metric=metric,
                   metric_label=_metric_label(metric),
                   **(_graf_reintentos(request, intento) if pend else {"pend": False}))


@graficos_router.get("/graficos/nss", response_class=HTMLResponse)
async def graficos_nss(request: Request, curve: str = "", plazo: str = "24hs",
                       only_quoting: bool = True, leg: str = "native",
                       metric: str = "tirea", dmin: str = "", dmax: str = "",
                       exclude: str = "", fuente: str = "byma", intento: int = 0) -> HTMLResponse:
    """Parámetros de la curva NSS ajustada (β0..β3, τ1, τ2 + nivel/pendiente/
    convexidad): los del último ajuste del memo (la curva que muestra el
    gráfico). Si todavía no hay, la tarjeta se vuelve a pedir sola."""
    from backend.services import nss as nss_svc

    metric = _graf_metric(metric)
    f, n, pend = _graf_ajuste(curve, plazo, only_quoting, leg, metric,
                              _parse_dmin(dmin), _parse_dmin(dmax),
                              _parse_exclude(exclude), fuente)
    p = nss_svc.params_de(f, n) if f is not None else None
    return _render(request, "partials/graficos_nss.html", p=p, n=n,
                   metric=metric, metric_label=_metric_label(metric),
                   **(_graf_reintentos(request, intento) if pend else {"pend": False}))


@graficos_router.get("/graficos/data")
@seq_cached(ttl=2.0)      # lo piden N clientes en cada md-update (6-34 ms por render)
async def graficos_data(
    request: Request,
    curve: str = "",
    plazo: str = "24hs",
    only_quoting: bool = True,
    leg: str = "native",
    metric: str = "tirea",
    dmin: str = "",
    dmax: str = "",
    exclude: str = "",
    fuente: str = "byma",
    curve2: str = "",
    nss: bool = True,
) -> JSONResponse:
    """Datos JSON para el chart de Gráficos (uPlot): scatter ARS/USD por leg +
    la curva NSS evaluada en un grid fino. Eje x = Duration (años); eje y según
    `metric` (TIREA % o TEM %). `dmin`/`dmax` cortan el tramo (outliers /
    cambios de tendencia), `exclude` saca códigos, `fuente` elige precios BYMA
    o el vector CAFCI (corporativos poco operados), y `curve2` superpone una
    segunda curva (scatter + su propia NSS) en el mismo gráfico. `nss=0` (el
    chart de la pestaña Curvas: sólo puntas y último) saltea la regresión y la
    grilla fina: un payload de sólo los bonos — la regresión de ese gráfico
    sale de `/curves/regresion`.

    La regresión NO se ajusta en este pedido (10/12): cada curva lleva la
    última del memo compartido (`_regresiones`) evaluada en la grilla de
    AHORA, y el re-ajuste corre de fondo. Si de alguna curva todavía no hay
    (primera vez de esa selección), la respuesta lleva `nss_pend: true`, esa
    curva va sin línea y el cliente vuelve a pedir enseguida; esa respuesta
    no queda en el cache por seq."""
    import numpy as np

    from backend.services import nss as nss_svc

    con_nss = bool(nss)
    metric = _graf_metric(metric)
    dminv, dmaxv = _parse_dmin(dmin), _parse_dmin(dmax)
    excl = _parse_exclude(exclude)

    # `curve2` es multi-select (coma-separado): comparar contra varias curvas.
    # Dedup, sin la principal, tope 3 (cada una es un _rows_for; acotamos el
    # costo). Los puntos de TODAS las curvas se piden EN PARALELO.
    comp_keys: List[str] = []
    seen = {curve}
    for k in (curve2 or "").split(","):
        k = k.strip()
        if k and k not in seen:
            comp_keys.append(k)
            seen.add(k)
    comp_keys = comp_keys[:3]

    tasks = [_graf_pts_for(curve, plazo, only_quoting, leg, metric,
                           dminv, dmaxv, excl, fuente, book=True)]
    tasks += [_graf_pts_for(k, plazo, only_quoting, leg, metric,
                            dminv, dmaxv, excl, fuente) for k in comp_keys]
    all_pts = await asyncio.gather(*tasks)
    # x única por curva: dos bonos con la misma duration no se pisan (M30A7).
    pts, comp_pts = _x_unicos(all_pts[0]), [_x_unicos(cp) for cp in all_pts[1:]]

    if not pts and not any(comp_pts):
        return JSONResponse({"n": 0, "xs": [], "ars": [], "usd": [], "nss": [], "codes": [],
                             "bid": [], "off": [], "cmps": [], "meta": {},
                             "metric": metric, "ylabel": _metric_label(metric)})

    # La regresión NSS es SIEMPRE sobre el last (los bid/offer son series
    # visuales extra) y sale del memo: acá no corre scipy. `ajustes[i]` = el
    # ajuste de la curva i (0 = principal) o None (menos de 4 bonos, no
    # convergió o todavía pendiente).
    todas = [pts] + comp_pts
    ajustes: List[Any] = [None] * len(todas)
    nss_pend = False
    if con_nss:
        claves = [curve] + comp_keys
        cuales = [i for i, ps in enumerate(todas) if len(ps) >= 4]
        regs = _regresiones([
            (_reg_clave(claves[i], plazo, only_quoting, leg, metric, dminv, dmaxv, excl, fuente),
             ([p[1] for p in todas[i]], [p[2] for p in todas[i]])) for i in cuales])
        for i, reg in zip(cuales, regs):
            if reg is None:
                nss_pend = True
            else:
                ajustes[i] = reg[2]

    def _grid(ps, f):
        bx = sorted({p[1] for p in ps})
        out = set(bx)
        if f is not None and bx and bx[-1] > bx[0]:      # grilla fina sólo si hay curva que dibujar
            out |= {float(v) for v in np.linspace(bx[0], bx[-1], 80)}
        return out

    xs = sorted(set().union(*[_grid(ps, f) for ps, f in zip(todas, ajustes)]))
    # La curva del memo evaluada en la grilla de ahora (numpy, µs); fuera del
    # rango ajustado va None: no extrapola.
    nss_all = [nss_svc.eval_de(f, xs) if f is not None else None for f in ajustes]

    # Curva principal: ARS/USD/bid/offer separados (naranja/cyan/verde/rojo).
    bid_at: Dict[float, float] = {}
    off_at: Dict[float, float] = {}
    ars_at: Dict[float, float] = {}
    usd_at: Dict[float, float] = {}
    code_at: Dict[float, str] = {}
    meta: Dict[str, Any] = {}
    for code, d, t, mon, tb, to, mt in pts:
        (usd_at if mon in ("USD", "USB") else ars_at)[d] = t
        code_at[d] = code
        meta[code] = mt
        if tb is not None:
            bid_at[d] = tb
        if to is not None:
            off_at[d] = to

    # Comparaciones: cada una un color propio (puntos + NSS punteada) con sus
    # tickers etiquetados. ARS/USD se funden en una serie por curva (el valor de
    # una comparación es la forma, no la pata).
    cmps: List[Dict[str, Any]] = []
    for ci, cp in enumerate(comp_pts):
        if not cp:
            continue
        vals_at: Dict[float, float] = {}
        code2_at: Dict[float, str] = {}
        for code, d, t, _mon, _tb, _to, mt in cp:
            vals_at[d] = t
            code2_at[d] = code
            meta.setdefault(code, mt)          # main gana en colisión de código
        cmps.append({
            "label": getattr(_def_or_mix(comp_keys[ci]), "label", comp_keys[ci]),
            "vals": [vals_at.get(x) for x in xs],
            "codes": [code2_at.get(x) for x in xs],
            "nss": nss_all[ci + 1] or [],
        })

    out: Dict[str, Any] = {
        "n": len(pts), "xs": xs,
        "ars": [ars_at.get(x) for x in xs],
        "usd": [usd_at.get(x) for x in xs],
        "bid": [bid_at.get(x) for x in xs],
        "off": [off_at.get(x) for x in xs],
        "codes": [code_at.get(x) for x in xs],
        "nss": nss_all[0] or [],
        "metric": metric, "ylabel": _metric_label(metric),
        "fuente": (fuente or "byma").lower(),
        "meta": meta,
        "cmps": cmps,
    }
    if nss_pend:
        out["nss_pend"] = True
        resp = JSONResponse(out)
        resp.sin_cache_seq = True          # el reintento del cliente tiene que volver a armarla
        return resp
    return JSONResponse(out)


# ── Gráficos · todas las curvas en un cuadro (superuser, 19/11) ──────────────
# UN pedido arma los puntos de TODAS las curvas: las filas salen del mismo
# memo por símbolo que la tabla de Curvas (`_rows_for`, book=False: sin las
# TIR de las puntas), en serie para no ocupar el pool. La línea de cada
# gráfico chico es una TENDENCIA barata (cuadrática en ln(1 + duration) por
# mínimos cuadrados, una pasada robusta por MAD: ~50 µs por curva), NO el
# ajuste NSS: scipy re-ajustando 19 curvas en cada tick costaba 280 ms p50 /
# 650 ms p95 con datos difíciles (medido) y tomaba el GIL del proceso que
# sirve los paneles live. La NSS exacta queda en el gráfico grande (click en
# el título). Payload compacto: sin meta por punto, números redondeados.
_MULTI_GRID = 40


def _multi_curva(c, rows: list, metric: str, dmin, dmax, exclude: set) -> dict | None:
    xs: list = []
    ys: list = []
    cds: list = []
    usd: list = []
    for r in rows:
        d = r.get("duration")
        if d is None or d != d:
            continue
        d = float(d)
        if (dmin is not None and d < dmin) or (dmax is not None and d > dmax):
            continue
        code = r.get("code") or ""
        if exclude and code.upper() in exclude:
            continue
        if metric == "margen":
            mv = r.get("margen_tna")
            y = float(mv) * 100.0 if (mv is not None and mv == mv) else None
        else:
            y = _graf_y(r.get("tirea"), metric)
        if y is None or not math.isfinite(y):
            continue
        xs.append(d)
        ys.append(y)
        cds.append(code)
        usd.append(1 if (r.get("moneda") or "").upper() in ("USD", "USB") else 0)
    if not xs:
        return None
    return {"k": c.key, "l": c.label, "n": len(xs), "_x": xs, "_y": ys, "c": cds, "u": usd}


def _multi_tendencia(xs: list, ys: list, n: int = _MULTI_GRID) -> tuple:
    """(gx, gy) de la tendencia de la curva en `n` puntos (sobre el rango de
    duration de los bonos que entran al ajuste), o ([], []) si no hay con qué
    (menos de 4 bonos, una sola duration, valores no finitos). Grado 2 con 6
    bonos o más, recta con 4-5. `lstsq` a mano (no `polyfit`: su
    RankWarning es un RuntimeWarning y rentafija los sube a error)."""
    import numpy as np

    try:
        X = np.asarray(xs, dtype=np.float64)
        Y = np.asarray(ys, dtype=np.float64)
        ok = np.isfinite(X) & np.isfinite(Y) & (X > -1.0)
        X, Y = X[ok], Y[ok]
        if X.size < 4 or float(X.max()) <= float(X.min()):
            return [], []
        with np.errstate(all="ignore"):
            # Los bonos "fuera de escala" (misma regla que el cliente: cuartiles
            # ± 2,5 rangos intercuartiles) no entran al ajuste: un bono por
            # vencer con una TIR disparatada, en la punta del eje, tiene tanta
            # palanca que la curva pasaba por él y el MAD no lo veía.
            if X.size >= 5:
                q1, q3 = (float(v) for v in np.percentile(Y, [25.0, 75.0]))
                iqr = q3 - q1
                if iqr > 0.0:
                    dentro = (Y >= q1 - 2.5 * iqr) & (Y <= q3 + 2.5 * iqr)
                    if int(dentro.sum()) >= 4 and float(X[dentro].max()) > float(X[dentro].min()):
                        X, Y = X[dentro], Y[dentro]
            z = np.log1p(X)
            grado = 2 if X.size >= 6 else 1

            def _fit(zz, yy):
                A = np.vander(zz, grado + 1)
                return np.linalg.lstsq(A, yy, rcond=None)[0]

            coef = _fit(z, Y)
            res = Y - np.polyval(coef, z)
            med = float(np.median(res))
            mad = float(np.median(np.abs(res - med)))
            if mad > 0.0:                               # una pasada robusta: fuera los outliers
                m = np.abs(res - med) <= 3.0 * 1.4826 * mad
                if int(m.sum()) >= max(4, grado + 2) and not bool(m.all()) and float(z[m].max()) > float(z[m].min()):
                    coef = _fit(z[m], Y[m])
            gx = np.linspace(float(X.min()), float(X.max()), n)
            gy = np.polyval(coef, np.log1p(gx))
        if not bool(np.all(np.isfinite(gy))):
            return [], []
        return [round(float(v), 4) for v in gx], [round(float(v), 3) for v in gy]
    except Exception:  # noqa: BLE001 — una curva sin tendencia no voltea el cuadro
        return [], []


def _multi_cerrar(curvas: list) -> None:
    """Tendencia + redondeo del payload de cada curva (in place)."""
    for cv in curvas:
        cv["gx"], cv["gy"] = _multi_tendencia(cv["_x"], cv["_y"])
        cv["x"] = [round(x, 5) for x in cv.pop("_x")]
        cv["y"] = [round(y, 3) for y in cv.pop("_y")]


@seq_cached(ttl=5.0)
async def _graficos_multi(request: Request, plazo: str, metric: str, only_quoting: bool,
                          dminv, dmaxv, excl: set) -> JSONResponse:
    table = curves.build_curve_codes()
    filas: list = []
    for c in curves.list_curves():
        if not table.get(c.key):
            continue
        rows, _m = await _rows_for(c.key, plazo, only_quoting, "native")
        filas.append((c, rows))

    def _armar() -> JSONResponse:
        # Puntos, tendencia y JSON de las ~19 curvas: 8-12 ms seguidos. En el
        # event loop frenaban a todos los demás pedidos (medido 18/12: el "~1
        # ms" del comentario anterior eran 4-5,5 sólo de tendencias); en el
        # pool la respuesta tarda lo mismo y el loop queda libre.
        curvas: list = []
        for c, rows in filas:
            cv = _multi_curva(c, rows, metric, dminv, dmaxv, excl)
            if cv is not None:
                curvas.append(cv)
        _multi_cerrar(curvas)
        return JSONResponse({"metric": metric, "ylabel": _metric_label(metric), "curvas": curvas})

    return await asyncio.get_running_loop().run_in_executor(_row_pool, _armar)


@graficos_router.get("/graficos/multi")
async def graficos_multi(
    request: Request,
    plazo: str = "24hs",
    metric: str = "tirea",
    only_quoting: bool = True,
    dmin: str = "",
    dmax: str = "",
    exclude: str = "",
) -> JSONResponse:
    """Puntos de TODAS las curvas para el cuadro de gráficos chicos (2-3
    columnas) de la pestaña Gráficos. Sólo superuser: el chequeo va ANTES del
    cache por seq (la key del cache no lleva el usuario)."""
    if not getattr(request.state, "is_superuser", False):
        return JSONResponse({"error": "sólo superuser"}, status_code=403)
    plazo = "CI" if str(plazo).upper().startswith("CI") else "24hs"
    return await _graficos_multi(request, plazo, _graf_metric(metric), bool(only_quoting),
                                 _parse_dmin(dmin), _parse_dmin(dmax), _parse_exclude(exclude))
