"""Escenario multi-activo — comparador de retorno esperado EN PESOS por categoría.

Pantalla on-demand (no live). Para un horizonte y un escenario de salida (Exit
YTM por categoría + pendiente opcional por duration, override por bono) arma, por
cada categoría (Tasa fija / larga, CER corto/medio/largo, DLK, TAMAR, Globales,
Bonares), el total return en pesos descompuesto en Carry + Ganancia de capital,
con overlay de deva CCL/MEP para los hard-dollar. Núcleo en `services.escenario`
(→ `services.total_return._bond_tr` → `rentafija.calcula_total_return`). El cómputo
pesado corre en executor y se cachea por inputs.
"""
from __future__ import annotations

import asyncio
import logging
import hashlib
import json
import math
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, Request
from fastapi.responses import HTMLResponse, JSONResponse

from backend.cache import AsyncSingleFlight, LockedTTLCache
from backend.locale_ar import hoy_ba, parse_ar_num
from backend.routes.curves import _rows_for, _row_pool
from backend.services import bond_universe, escenario as esc, escenario_prefs, total_return as tr_svc

logger = logging.getLogger("backend.escenario")

router = APIRouter(tags=["escenario"])

_cache = LockedTTLCache(maxsize=32, ttl=20)
_vuelo = AsyncSingleFlight()      # un solo cómputo en vuelo por key (los demás esperan sin worker)


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(request, template, ctx)


def _num(s: Any) -> Optional[float]:
    return parse_ar_num(s)            # parser es-AR canónico (maneja miles + rechaza inf/nan)


def _parse_path(s: Any, scale: float = 0.01) -> Optional[tuple]:
    """Sendero mensual 'a;b;c' (es-AR, ';' separa meses) → tupla de valores
    (×scale; 0.01 = % → decimal, 1.0 = nivel TNA tal cual). Rellena huecos con el
    valor previo (los iniciales con el primero) y recorta los blancos finales —
    `total_return.compound_path` extiende el último igual. None si no hay ninguno."""
    if not s:
        return None
    raw = [_num(t) for t in str(s).split(";")]
    real = [i for i, v in enumerate(raw) if v is not None]
    if not real:
        return None
    cur = raw[real[0]]
    out = []
    for v in raw[: real[-1] + 1]:
        if v is not None:
            cur = v
        out.append(cur * scale)
    return tuple(out)


def _default_terminal() -> str:
    return (hoy_ba() + timedelta(days=120)).strftime("%d/%m/%Y")


def _parse_d(s: str) -> Optional[date]:
    try:
        return datetime.strptime(s, "%d/%m/%Y").date()
    except (TypeError, ValueError):
        return None


def _a3500_drift(settle: str, terminal: str) -> float:
    """Deva oficial implícita (A3500 proyectado, futuros ROFEX) entre settle y
    terminal — semilla editable para la deva CCL/MEP del escenario."""
    sd, td = _parse_d(settle), _parse_d(terminal)
    if not sd or not td:
        return 0.0

    class _O:
        ajuste_sobre_capital = "A3500"
        dias_lag_ajuste_base = -10

    try:
        return float(tr_svc._index_drift(_O(), sd, td))
    except Exception:  # noqa: BLE001
        # 0% es el default visible del input, pero un FALLO acá alimentaba
        # ccl/mep proyectados sin deva como si fuera dato bueno — que al
        # menos cante en el log.
        logger.warning("[escenario] drift A3500 falló — deva default 0%%", exc_info=True)
        return 0.0


def _cauc_al_plazo(tna: float, dias: int) -> float:
    """Caución 'al plazo' por capitalización diaria de la TNA (roll 1 día)."""
    if dias <= 0:
        return 0.0
    # Acotada a (−100 %, 10.000 %): una TNA absurda tipeada a mano desbordaba
    # la potencia (OverflowError → 500 en /escenario/table).
    tna = min(max(tna, -0.99), 100.0)
    try:
        return (1.0 + tna / 365.0) ** dias - 1.0
    except OverflowError:
        return float(1e12)


def _implied_infl_monthly(settle: str, terminal: str) -> Optional[float]:
    """Inflación mensual implícita en la proyección CER actual (placeholder del
    input). = (crecimiento CER proyectado)^(1/meses) − 1."""
    sd, td = _parse_d(settle), _parse_d(terminal)
    if not sd or not td or td <= sd:
        return None

    class _O:
        ajuste_sobre_capital = "CER"
        dias_lag_ajuste_base = -10

    try:
        drift = float(tr_svc._index_drift(_O(), sd, td))   # sin override → serie real
    except Exception:  # noqa: BLE001
        return None
    months = (td - sd).days / 30.4375
    if months <= 0 or drift <= -1.0:
        return None
    return (1.0 + drift) ** (1.0 / months) - 1.0


async def _rows_by_curve(cats: List[esc.Cat], plazo: str) -> Dict[str, List[Dict[str, Any]]]:
    """Una build por curva ÚNICA y EN PARALELO. Las 12 categorías cubren 9
    curvas (cer ×3 buckets, lecap ×2): el loop anterior por categoría hacía
    12 _rows_for SERIALIZADOS con 5 repetidos. Recibe SOLO las categorías a
    procesar: las destildadas del comparativo no cuestan ni su curva."""
    curvas = sorted({cat.curve for cat in cats})
    res = await asyncio.gather(*(_rows_for(c, plazo) for c in curvas))
    return {c: r[0] for c, r in zip(curvas, res)}


def _filter_cat(cat: esc.Cat, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Filas de la categoría: bucket de duration + TIREA/duration válidas."""
    return [r for r in rows
            if r.get("tirea") is not None and r["tirea"] == r["tirea"]
            and esc.in_bucket(cat, r.get("duration"))]


@router.get("/escenario", response_class=HTMLResponse)
async def escenario_page(request: Request, plazo: str = "24hs") -> HTMLResponse:
    bond_universe.ensure_loaded()
    terminal = _default_terminal()
    settle = tr_svc.settle_str(plazo)
    dias = ((_parse_d(terminal) - _parse_d(settle)).days
            if (_parse_d(terminal) and _parse_d(settle)) else 0)
    deva = _a3500_drift(settle, terminal)
    cauc_tna = 0.20
    cats: List[Dict[str, Any]] = []
    rows_map = await _rows_by_curve(esc.CATEGORIES, plazo)
    for cat in esc.CATEGORIES:
        rows = _filter_cat(cat, rows_map.get(cat.curve) or [])
        ytm = esc._avg([r.get("tirea") for r in rows])
        cats.append({"key": cat.key, "label": cat.label, "fx": cat.fx,
                     "n": len(rows), "ytm": ytm})
    infl_pct = _implied_infl_monthly(settle, terminal)  # mensual implícita (placeholder)
    # Deva A3500 mensual implícita (placeholder de los senderos CCL/MEP/A3500).
    months = max(dias / 30.4375, 1e-9)
    # dias>0 evita el OverflowError de (1+deva)**(1/months) con months→0 (horizonte nulo).
    deva_mens = ((1.0 + deva) ** (1.0 / months) - 1.0) if (deva > -1.0 and dias > 0) else 0.0
    # Columnas del grid de senderos: meses del horizonte (con headroom), 3..18.
    n_months = min(18, max(3, math.ceil(months) + 1))
    # TAMAR spot (nivel TNA actual) — placeholder de la fila TAMAR del grid.
    try:
        import rentafija
        tamar_now = float(rentafija.inputs["tamar"].tail(5)["TAMAR"].mean())
    except Exception:  # noqa: BLE001
        tamar_now = None

    # Senderos: defaults VIVOS (inflación de la economista, deva ROFEX
    # interpolada, CCL/MEP = oficial, TAMAR flat) + lo que el usuario dejó
    # FIJO en prefs (sólo las filas que tocó — el resto sigue vivo). Todo
    # lectura de memoria/archivo chico: el render no paga nada.
    # Archivo de preferencias (lectura chica pero de disco, OneDrive/AV en
    # Windows): al executor con la lista de presets, en una sola pasada.
    _u = _pref_user(request)
    prefs, presets = await asyncio.get_running_loop().run_in_executor(
        None, lambda: (escenario_prefs.load_user(_u), escenario_prefs.preset_names()))
    saved = prefs.get("senderos") or {}
    defaults = escenario_prefs.defaults(_parse_d(settle) or hoy_ba(), n_months,
                                        tamar_now, deva_mens)
    senderos = {**defaults, **saved}
    cats_off = prefs.get("cats_off") or []
    # Config inicial del grid como JSON en un <script type="application/json">:
    # dentro de un atributo x-data las comillas del JSON rompen el HTML. El
    # replace de "</" blinda contra un cierre de script inyectado en un valor.
    esc_init = json.dumps({
        "n_months": n_months, "senderos": senderos,
        "saved_keys": sorted(saved.keys()), "cats_off": cats_off,
        # Etiquetas de los 18 slots posibles (cap del resize client-side): el
        # grid puede crecer al cambiar `terminal` sin volver al server.
        "slots": escenario_prefs.slot_meses(_parse_d(settle) or hoy_ba(), 18),
    }).replace("</", "<\\/")
    return _render(request, "escenario.html", cats=cats, terminal=terminal, plazo=plazo,
                   settle=settle, dias=dias, deva_pct=deva * 100.0,
                   cauc_tna_pct=cauc_tna * 100.0, anchor=1.0, n_months=n_months,
                   infl_pct=(infl_pct * 100.0) if infl_pct is not None else None,
                   deva_mens_pct=deva_mens * 100.0, tamar_now=tamar_now,
                   esc_init_json=esc_init, cats_off=cats_off,
                   presets=presets)


def _per_cat_params(request: Request) -> Tuple[Dict[str, float], Dict[str, float]]:
    """Lee ytm_<key> (TIREA %) y slope_<key> (bps/año) por categoría del query."""
    ytm: Dict[str, float] = {}
    slope: Dict[str, float] = {}
    for k, v in request.query_params.items():
        if k.startswith("ytm_"):
            n = _num(v)
            if n is not None:
                ytm[k[4:]] = n / 100.0
        elif k.startswith("slope_"):
            n = _num(v)
            if n is not None:
                slope[k[6:]] = n
    return ytm, slope


@router.get("/escenario/table", response_class=HTMLResponse)
async def escenario_table(
    request: Request,
    plazo: str = "24hs", terminal: str = "",
    cauc_tna: str = "", cauc_plazo: str = "",
    ccl_deva: str = "", mep_deva: str = "",
    anchor: str = "", use_manual: str = "", infl: str = "",
    infl_path: str = "", a3500_path: str = "", ccl_path: str = "", mep_path: str = "",
    tamar_path: str = "", cats_off: str = "",
) -> HTMLResponse:
    bond_universe.ensure_loaded()
    terminal = (terminal or "").strip() or _default_terminal()
    settle = tr_svc.settle_str(plazo)
    sd, td = _parse_d(settle), _parse_d(terminal)
    dias = (td - sd).days if (sd and td) else 0
    months = dias / 30.4375

    # Senderos mensuales (%/mes → decimal). Vacío = comportamiento por defecto.
    ccl_seq = _parse_path(ccl_path)
    mep_seq = _parse_path(mep_path)
    infl_seq = _parse_path(infl_path)
    a3500_seq = _parse_path(a3500_path)
    tamar_seq = _parse_path(tamar_path, scale=1.0)   # niveles TNA (%), NO /100
    # Inflación: sendero > input plano `infl` (compat) → sendero de un elemento.
    if infl_seq is None and _num(infl) is not None:
        infl_seq = (_num(infl) / 100.0,)

    deva_default = _a3500_drift(settle, terminal)
    # CCL/MEP: sendero compuesto > input plano `*_deva` (compat) > default A3500.
    ccl_proy = tr_svc.compound_path(ccl_seq, months) if ccl_seq is not None else (
        (_num(ccl_deva) / 100.0) if _num(ccl_deva) is not None else deva_default)
    mep_proy = tr_svc.compound_path(mep_seq, months) if mep_seq is not None else (
        (_num(mep_deva) / 100.0) if _num(mep_deva) is not None else deva_default)
    # Caución 'al plazo': directa si la editan, si no derivada de la TNA.
    tna = (_num(cauc_tna) / 100.0) if _num(cauc_tna) is not None else 0.20
    cauc = (_num(cauc_plazo) / 100.0) if _num(cauc_plazo) is not None \
        else _cauc_al_plazo(tna, dias)
    anchor_f = _num(anchor) if _num(anchor) is not None else 1.0

    ytm_by_cat, slope_by_cat = _per_cat_params(request)
    overrides: Dict[str, float] = {}
    if use_manual == "1":
        for k, v in request.query_params.items():
            if k.startswith("y1__"):
                n = _num(v)
                if n is not None:
                    overrides[k[4:]] = n / 100.0

    # Categorías destildadas del comparativo: se saltean ENTERAS (ni filas ni
    # TIRs — analizar 2 asset class cuesta lo que 2, no lo que todas).
    off = {c.strip() for c in cats_off.split(",") if c.strip()}

    # Reúno filas + TIR de salida por categoría (async, fuera del executor).
    prepared: List[Tuple[esc.Cat, List[Dict[str, Any]], Dict[str, float], float]] = []
    cats_on = [cat for cat in esc.CATEGORIES if cat.key not in off]
    rows_map = await _rows_by_curve(cats_on, plazo)
    for cat in cats_on:
        rows = _filter_cat(cat, rows_map.get(cat.curve) or [])
        level = ytm_by_cat.get(cat.key)
        if level is None:                      # sin input → mantiene la TIR actual (carry puro)
            level = esc._avg([r.get("tirea") for r in rows]) or 0.0
        slope = slope_by_cat.get(cat.key, 0.0)
        y1_map: Dict[str, float] = {}
        for r in rows:
            code, dur = r.get("code"), r.get("duration")
            if not code:
                continue
            if code in overrides:
                y1_map[code] = overrides[code]
            elif dur is not None and dur == dur:
                y1_map[code] = esc.exit_ytm(level, slope, dur, anchor_f)
        prepared.append((cat, rows, y1_map, esc.fx_of(cat, ccl_proy, mep_proy)))

    sig = {c.key: {r["code"]: [round(r.get("tirea") or 0, 6), round(y1m.get(r["code"], 0), 6)]
                   for r in rows if r.get("code")}
           for (c, rows, y1m, _fx) in prepared}
    key = (plazo, terminal, settle, round(ccl_proy, 6), round(mep_proy, 6), round(cauc, 6),
           infl_seq, a3500_seq, tamar_seq,
           hashlib.md5(json.dumps(sig, sort_keys=True).encode()).hexdigest())

    def _compute() -> List[Dict[str, Any]]:
        return [esc.compute_category(cat, rows, y1m, fx, ccl_proy, cauc, terminal, settle,
                                     infl_path=infl_seq, a3500_path=a3500_seq, tamar_path=tamar_seq)
                for (cat, rows, y1m, fx) in prepared]

    # Pre-chequeo del cache ANTES de ocupar un worker y, en el miss, UN solo
    # Future por key en el loop (`_vuelo`): N requests con la misma key entraban
    # todos al pool y N−1 quedaban DURMIENDO sobre el compute-lock de
    # LockedTTLCache adentro de _row_pool (8 workers compartidos con
    # Curvas/Mercado/book) — con ≥8 Escenarios concurrentes los paneles live
    # dejaban de renderizar hasta que terminara el cómputo (auditoría E02).
    cats = _cache.get(key)
    if cats is None:
        cats = await _vuelo.run(key, _row_pool, lambda: _cache.get_or_compute(key, _compute))
    chart = esc.chart_from_categories(cats)

    tea = (1.0 + tna / 365.0) ** 365 - 1.0
    return _render(request, "partials/escenario_table.html",
                   cats=cats, chart=chart, terminal=terminal, settle=settle, dias=dias,
                   ccl_proy=ccl_proy, mep_proy=mep_proy, cauc=cauc, tna=tna, tea=tea,
                   infl_monthly=(infl_seq[0] if infl_seq else None),
                   infl_seq=infl_seq, a3500_seq=a3500_seq, ccl_seq=ccl_seq, mep_seq=mep_seq,
                   months=months)


def _pref_user(request: Request) -> str:
    """Username para las prefs POR USUARIO del escenario. Con el muro apagado
    (dev local) no hay sesión → un bucket único "_local"."""
    u = getattr(request.state, "user", None) or {}
    return str(u.get("username") or "_local")


@router.post("/escenario/prefs")
async def escenario_prefs_save(request: Request,
                               payload: Dict[str, Any] = Body(...)) -> JSONResponse:
    """Persiste las filas TOCADAS de los senderos (quedan fijas entre
    reinicios y compartidas entre dispositivos DEL MISMO USUARIO) y/o las
    categorías destildadas. El cliente manda sólo lo editado; lo no tocado
    sigue siendo default vivo (ROFEX/inflación/TAMAR del día)."""
    senderos = payload.get("senderos")
    cats_off = payload.get("cats_off")
    # leer + escribir el JSON de prefs (disco, OneDrive/AV): fuera del event loop
    cur = await asyncio.get_running_loop().run_in_executor(
        None, escenario_prefs.save,
        senderos if isinstance(senderos, dict) else None,
        cats_off if isinstance(cats_off, list) else None,
        _pref_user(request),
    )
    return JSONResponse({"ok": True, "saved_keys": sorted((cur.get("senderos") or {}).keys())})


@router.post("/escenario/prefs/reset")
async def escenario_prefs_reset(request: Request) -> JSONResponse:
    """Borra lo activo DEL USUARIO → defaults vivos (los presets nombrados,
    compartidos, sobreviven — y el estado de los demás también)."""
    await asyncio.get_running_loop().run_in_executor(None, escenario_prefs.reset, _pref_user(request))
    return JSONResponse({"ok": True})


@router.post("/escenario/prefs/preset")
async def escenario_preset(request: Request,
                           payload: Dict[str, Any] = Body(...)) -> JSONResponse:
    """Presets nombrados del escenario ("base", "estrés deva", …) —
    COMPARTIDOS entre el equipo (biblioteca): save = fotografía MI estado ·
    apply = lo carga como MI activo · delete = lo borra para todos."""
    action = str(payload.get("action") or "")
    name = str(payload.get("name") or "")
    user = _pref_user(request)

    def _op() -> tuple:
        if action == "save":
            ok = escenario_prefs.preset_save(name, user=user)
        elif action == "apply":
            ok = escenario_prefs.preset_apply(name, user=user)
        elif action == "delete":
            ok = escenario_prefs.preset_delete(name)
        else:
            ok = False
        return ok, escenario_prefs.preset_names()

    ok, presets = await asyncio.get_running_loop().run_in_executor(None, _op)
    return JSONResponse({"ok": bool(ok), "presets": presets})


async def warm_escenario_default(plazo: str = "24hs", refresh_only: bool = False) -> int:
    """Mantiene caliente el `_bond_tr_base` del escenario DEFAULT (terminal default,
    Exit YTM = TIR actual por categoría) → el click del usuario pega cache en la
    parte cara y baja de ~700 ms a ~render.

    `refresh_only=True` (uso intradía del daemon): SÓLO extiende el TTL de lo que ya
    estaba caliente (touch, sin recalcular) → no compite por el GIL ni roza los
    paneles live. `refresh_only=False` (UNA vez, al boot): hace el cálculo frío
    —spike aceptable en el período de warm-up, igual que el warm de curvas."""
    bond_universe.ensure_loaded()
    terminal = _default_terminal()
    settle = tr_svc.settle_str(plazo)
    sd, td = _parse_d(settle), _parse_d(terminal)
    loop = asyncio.get_running_loop()
    warmed = 0
    rows_map = await _rows_by_curve(esc.CATEGORIES, plazo)
    for cat in esc.CATEGORIES:
        rows = _filter_cat(cat, rows_map.get(cat.curve) or [])
        level = esc._avg([r.get("tirea") for r in rows]) or 0.0

        def _warm(rows=rows, level=level) -> int:
            import time as _t
            c = 0
            for i, r in enumerate(rows):
                code, dur, y0 = r.get("code"), r.get("duration"), r.get("tirea")
                if not code or dur is None or dur != dur or y0 is None or y0 != y0:
                    continue
                y1 = esc.exit_ytm(level, 0.0, dur, 1.0)
                if refresh_only:                # touch barato, no recalcula
                    if tr_svc._bond_tr_touch(code, y0, y1, terminal, settle, want_duration=False):
                        c += 1
                    continue
                if tr_svc._bond_tr(code, y0, y1, terminal, settle, sd, td, dur,
                                   want_duration=False) is not None:
                    c += 1
                if i % 3 == 2:                  # soltá el GIL en el warm frío (boot)
                    _t.sleep(0.0015)
            return c

        warmed += await loop.run_in_executor(_row_pool, _warm)
    return warmed
