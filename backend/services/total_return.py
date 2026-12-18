"""Total Return — núcleo apoyado en `rentafija.Bono.calcula_total_return`.

Por bono y para un horizonte (fecha terminal) con una TIR de salida y1:

    Carry      = calcula_total_return(y0, y0)        → cupón + roll-down (yield fijo)
    Compresión = calcula_total_return(y0, y1) − Carry → efecto del Δyield (y0→y1)
    TR real    = Carry + Compresión = calcula_total_return(y0, y1)  (sin inflación)
    Ajuste     = drift del índice proyectado (CER/UVA/A3500) sobre [settle, terminal]
    TR total   = (1+TR real)·(1+Ajuste) − 1   (nominal, con proyección BASE)

Columnas aditivas para mostrar: Carry + Compresión + Ajuste = TR total.
Real vs proyectado: TR real ignora la proyección (es la ficha base, que congela
el índice a hoy); TR total la incluye vía el drift. Réplica fiel de
`OMSweb_app.compute_total_return_table` + `_tr_compute_drifts`. El cálculo es
on-demand y se cachea por (curva, plazo, terminal, modo, params, día).
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional

import numpy as np

from backend.cache import LockedTTLCache

_cache = LockedTTLCache(maxsize=64, ttl=20)


# ── parseo / helpers ───────────────────────────────────────────────────────
def _pct(x: Any) -> float:
    """'12.345600%' → 0.12345 ; números pasan derecho."""
    if x is None:
        return float("nan")
    if isinstance(x, (int, float, np.floating)):
        return float(x)
    try:
        s = str(x).strip().replace(",", ".")
        return float(s[:-1]) / 100.0 if s.endswith("%") else float(s)
    except (TypeError, ValueError):
        return float("nan")


def _parse_d(s: str) -> Optional[date]:
    try:
        return datetime.strptime(s, "%d/%m/%Y").date()
    except (TypeError, ValueError):
        return None


def settle_str(plazo: str) -> str:
    """Fecha de liquidación concreta '%d/%m/%Y'. CI → hoy; 24hs → t+1 hábil.

    24hs debe liquidar a t+1, IGUAL que el default de compute_metrics
    (n_dias_laborales(today, 1)). El fallback anterior era
    siguiente_dia_habil_ar(today), que devuelve HOY cuando hoy es hábil → TR y
    Escenario liquidaban a CI (t+0), inconsistente con Curvas/YAS y sobrestimando
    el carry en un día."""
    from backend.locale_ar import hoy_ba
    from backend.services import pricing
    s = pricing.settlement_date_str(plazo)
    if s:
        return s
    # Fallback (plazo desconocido): t+1 hábil desde la fecha BA.
    try:
        import dias_habiles
        return dias_habiles.liquidacion(hoy_ba(), 1).strftime("%d/%m/%Y")
    except Exception:  # noqa: BLE001
        return hoy_ba().strftime("%d/%m/%Y")


def _nearest_prior(df, target, col) -> Optional[float]:
    """Último valor con índice ≤ target (nearest-prior). Como el legacy."""
    if df is None or target is None or getattr(df, "empty", True):
        return None
    try:
        import pandas as pd
        idx = pd.to_datetime(df.index)
        mask = idx <= pd.Timestamp(target)
        if not mask.any():
            v = df.iloc[0][col]
        else:
            v = df.loc[df.index[mask][-1], col]
        if isinstance(v, pd.Series):
            v = v.iloc[0]
        return float(v) if pd.notna(v) else None
    except Exception:  # noqa: BLE001
        return None


_drift_cache = LockedTTLCache(maxsize=512, ttl=20)
_DRIFT_SERIES = {"CER": ("cer_proyectado", "CER"), "UVA": ("uva_proyectado", "UVA"),
                 "A3500": ("a3500_proyectado", "tca3500")}


def compound_path(path, months: float) -> Optional[float]:
    """Crecimiento compuesto de un sendero MENSUAL sobre `months` (puede ser
    fraccional): ∏(1+mᵢ) − 1, extendiendo el ÚLTIMO valor del sendero para los
    meses que excedan su largo. `path` = secuencia de tasas mensuales (decimal).
    None si el sendero está vacío → el caller cae al comportamiento por defecto.

    Generaliza el viejo `(1+infl)^months − 1`: un sendero de UN elemento [m] da
    exactamente eso (m plano sobre todo el horizonte)."""
    if not path:
        return None
    months = max(0.0, float(months))
    full = int(months)
    frac = months - full
    n = len(path)
    prod = 1.0
    for i in range(full):
        prod *= 1.0 + float(path[i] if i < n else path[-1])
    if frac > 1e-9:
        prod *= (1.0 + float(path[full] if full < n else path[-1])) ** frac
    return prod - 1.0


def _drift_compute(kind: str, lag: int, settle_d: date, terminal_d: date,
                   infl_path: Optional[tuple], a3500_path: Optional[tuple]) -> float:
    months = max(0.0, (terminal_d - settle_d).days / 30.4375)
    # Senderos override (el lag corre ambos extremos igual → el span no cambia):
    # CER/UVA toman el sendero de inflación; A3500 (deva DLK) el suyo propio.
    if kind in ("CER", "UVA") and infl_path:
        return compound_path(infl_path, months)
    if kind == "A3500" and a3500_path:
        return compound_path(a3500_path, months)
    import rentafija
    sl = rentafija.n_dias_laborales(settle_d, lag)
    tl = rentafija.n_dias_laborales(terminal_d, lag)
    key, col = _DRIFT_SERIES[kind]
    inputs = rentafija.inputs
    cs = _nearest_prior(inputs.get(key), sl, col)
    ct = _nearest_prior(inputs.get(key), tl, col)
    return float(ct / cs - 1.0) if (cs and ct and cs > 0) else 0.0


def _drift_from_meta(ajuste_raw: Optional[str], lag: int, settle_d: date,
                     terminal_d: date, infl_path: Optional[tuple] = None,
                     a3500_path: Optional[tuple] = None) -> float:
    """Crecimiento del índice (CER/UVA/A3500) entre settle y terminal desde los
    METADATOS del bono (no del objeto) → se aplica sobre una base cacheada sin
    recopiar. Senderos mensuales (tuplas de decimales) override la proyección:
    `infl_path` pega en CER/UVA, `a3500_path` en la deva A3500 (DLK). Sin sendero,
    cada índice usa su serie proyectada. 0 sin ajuste de capital.

    Memoizado (TTL 20 s) por (kind, lag, settle, terminal, infl_path, a3500_path):
    el drift es el MISMO para todos los bonos del mismo índice/lag/horizonte →
    se computa 1 vez (los ~65 del escenario comparten ~3 drifts)."""
    ajuste = (ajuste_raw or "").upper()
    kind = ("CER" if "CER" in ajuste else "UVA" if "UVA" in ajuste
            else "A3500" if "A3500" in ajuste else "")
    if not kind:
        return 0.0
    return _drift_cache.get_or_compute(
        (kind, lag, settle_d, terminal_d, infl_path, a3500_path),
        lambda: _drift_compute(kind, lag, settle_d, terminal_d, infl_path, a3500_path))


def _index_drift(obj, settle_d: date, terminal_d: date,
                 infl_path: Optional[tuple] = None,
                 a3500_path: Optional[tuple] = None) -> float:
    """Wrapper de `_drift_from_meta` para llamadas que ya tienen el objeto bono."""
    return _drift_from_meta(getattr(obj, "ajuste_sobre_capital", None),
                            int(getattr(obj, "dias_lag_ajuste_base", -10) or -10),
                            settle_d, terminal_d, infl_path, a3500_path)


# ── curva de salida (3 modos) → y1 por duration ──────────────────────────────
def scenario_params(durations: np.ndarray, level_pct: float, slope_bps: float,
                    convex_bps: float, anchor: float = 1.0) -> np.ndarray:
    """y1 (decimal) por duration: parábola nivel + pendiente·dx + convexidad·dx²."""
    x = np.asarray(durations, dtype="float64")
    dx = x - float(anchor)
    y = float(level_pct) / 100.0 + float(slope_bps) / 10000.0 * dx + float(convex_bps) / 10000.0 * dx ** 2
    return np.clip(y, -0.99, 5.0)


def scenario_points(durations: np.ndarray, pts: List[tuple]) -> np.ndarray:
    """Interpolación lineal sobre puntos (duration, TIREA %). pts = [(d, y%), …]."""
    arr = [(float(d), float(y) / 100.0) for d, y in pts
           if d is not None and y is not None and d == d and y == y]
    if len(arr) < 2:
        return np.full(len(durations), np.nan)
    arr.sort()
    xs = np.array([a for a, _ in arr]); ys = np.array([b for _, b in arr])
    return np.interp(np.asarray(durations, dtype="float64"), xs, ys, left=ys[0], right=ys[-1])


def scenario_nss(durations: np.ndarray, popt: List[float]) -> np.ndarray:
    """y1 (decimal) evaluando el modelo NSS con params dados (β0..τ2)."""
    from backend.services import nss
    return np.asarray(nss.model(np.asarray(durations, dtype="float64"), *popt), dtype="float64") / 100.0


# ── total return por bono ────────────────────────────────────────────────────
def _tr_desde_memo(obj: Any, code: str, y0: float, y1: float, terminal_str: str,
                   settle_str: str) -> Optional[tuple]:
    """(carry, tr_real, px_target) con los flujos del MEMO de pricing, o None
    si para este bono no hay memo (el caller sigue por `calcula_total_return`).

    Es la cuenta de `Bono.calcula_total_return` hecha una sola vez: los mismos
    flujos, los mismos tiempos (ACT/365 a la fecha hábil de pago) y el mismo
    redondeo a 6 decimales del porcentaje, así que da los MISMOS números. La
    diferencia es el costo: el camino de siempre genera los cashflows dos veces
    por bono (~4,4 ms) y éste los lee del memo que ya llenó la TIR de la fila
    (~0,7 ms): un click de Escenario con el mercado movido rehacía todo (cache
    vencido 319 ms; con memo 53) y Total Return de una curva ancha, 896 → 224
    (medido 18/12). Los frames del memo son COMPARTIDOS: acá sólo se leen."""
    import rentafija
    from backend.services import pricing

    if not pricing._flujos_de(obj, code, settle_str, True):
        return None
    terminal_dt = datetime.strptime(terminal_str, "%d/%m/%Y").date()
    fs = obj.fecha_settlement
    full = obj.cashflow_cpn_full
    cobrados = (full["Fechas"] > fs) & (full["Fechas"] <= terminal_dt)
    cupones = full.loc[cobrados, "Total"].sum()
    cpn = obj.cashflow_cpn
    cf_f = cpn[cpn["Fechas"] > terminal_dt]
    tot_f = cf_f["Total"].to_numpy(dtype=np.float64)
    t_f = rentafija._cf_yearfracs(cf_f["FechaPago"], terminal_dt)
    cf_i = cpn[cpn["Fechas"] > fs]
    tot_i = cf_i["Total"].to_numpy(dtype=np.float64)
    t_i = rentafija._cf_yearfracs(cf_i["FechaPago"], fs)
    p_ini = rentafija._pv_vec(tot_i, t_i, y0)
    pf_carry = rentafija._pv_vec(tot_f, t_f, y0)
    pf_real = rentafija._pv_vec(tot_f, t_f, y1)
    # mismo redondeo que el camino de siempre: "{:.6%}" y de vuelta por _pct
    carry = _pct("{:.6%}".format((pf_carry - p_ini + cupones) / p_ini))
    tr_real = _pct("{:.6%}".format((pf_real - p_ini + cupones) / p_ini))
    return carry, tr_real, float(pf_real)


_SIN_MEMO = object()


def _dur_a_fecha(code: str, y1: float, terminal_str: str) -> Any:
    """Duration de Macaulay del bono con liquidación en la fecha objetivo y a
    la tasa de salida: la MISMA de `compute_metrics(code, "tir", y1,
    settle=terminal)` (mismos flujos del memo, misma función de duration) sin
    armar el resto de las métricas, que acá no se usan. Era lo que quedaba de
    costo en Total Return de una curva ancha (~1,8 ms por bono). `_SIN_MEMO` si
    no hay memo o el bono no valúa a esa fecha: el caller hace el cálculo
    completo (que dirá el motivo o dará lo mismo)."""
    from backend.services import pricing

    try:
        obj = pricing._bond_obj_copy(code)
        if obj is None:
            return _SIN_MEMO
        pricing.aplicar_fx_dlk(obj, code)
        if not pricing._flujos_de(obj, code, terminal_str, True):
            return _SIN_MEMO
        return pricing._duration_desde_cashflows(obj, float(y1))
    except Exception:  # noqa: BLE001
        return _SIN_MEMO


def _bond_tr_base(code: str, y0: float, y1: float, terminal_str: str, settle_str: str,
                  dur0: Optional[float], want_duration: bool = True,
                  tamar_path: Optional[tuple] = None, price: Optional[float] = None
                  ) -> Optional[Dict[str, Any]]:
    """Parte CARA y libre de inflación: los 2 `calcula_total_return` (carry/real —
    en términos REALES para CER/UVA) + dur_f, más los metadatos del ajuste. Para
    CER/UVA la inflación NO entra acá: entra después en el drift. Por eso se puede
    cachear por (code,y0,y1,terminal,settle) y reusar al cambiar la inflación.

    `tamar_path` (niveles TNA mensuales) recomputa el cupón del floater SOBRE LA
    COPIA (cero efecto en el singleton / YAS / Curvas). Con `price` (el de mercado)
    se RE-DERIVA la TIR de entrada bajo ese cupón → el carry refleja la TAMAR del
    escenario con el signo correcto (más TAMAR ⇒ más cupón ⇒ más TIR ⇒ más carry).
    Sin `tamar_path` el camino es byte-idéntico al de hoy."""
    from backend.services import pricing
    obj = pricing._bond_obj_copy(code)
    if obj is None or not hasattr(obj, "calcula_total_return"):
        return None
    pricing.aplicar_fx_dlk(obj, code)       # DLK: mismo FX (intradía / publicado) que la TIR de entrada
    y0_eff = float(y0)
    if tamar_path and hasattr(obj, "aplica_sendero_tamar"):
        try:
            obj.aplica_sendero_tamar(tamar_path, _parse_d(settle_str))
            if price is not None and price == price:     # re-derivar y0 del precio de mercado
                # px_calc viene en convención /100; calcula_tirea espera el settle
                # como STRING dd/mm/aaaa (igual que pricing.compute_metrics).
                yd = float(obj.calcula_tirea(float(price) / 100.0, settle_str))
                if yd == yd and -0.99 < yd < 5.0:
                    y0_eff = yd
        except Exception:  # noqa: BLE001 — si el override falla, vale más la base normal
            y0_eff = float(y0)
    try:
        rapido = None if tamar_path else _tr_desde_memo(obj, code, y0_eff, float(y1), terminal_str, settle_str)
        if rapido is not None:
            carry, tr_real, px_target = rapido
        else:
            # generate_cashflows se rearma en cada llamada → las dos son independientes.
            carry_df = obj.calcula_total_return(y0_eff, y0_eff, terminal_str, settle_str)
            real_df = obj.calcula_total_return(y0_eff, float(y1), terminal_str, settle_str)
            carry = _pct(carry_df.loc["Total Return", "Total Return Valores"])
            tr_real = _pct(real_df.loc["Total Return", "Total Return Valores"])
            px_target = float(real_df.loc["Px final", "Total Return Valores"])
    except Exception:  # noqa: BLE001
        return None
    # Finitud, no sólo NaN: si precio_inicial≈0 el TR sale ±inf y `inf != inf` es
    # False → antes se colaba 'inf%' a la tabla. isfinite lo corta.
    if not (np.isfinite(tr_real) and np.isfinite(carry) and np.isfinite(px_target)):
        return None
    # Duration a la fecha target. La ficha CER base NO puede calcular a un settle
    # futuro (sin CER observado futuro → KeyError), así que usamos la proyectada
    # `code+'j'` si existe.
    dur_f = None
    if want_duration:                               # el comparador no la usa → la saltea
        try:
            from backend.services import bond_universe, pricing as pr
            dcode = code + "j" if bond_universe.get(code + "j") is not None else code
            d = _dur_a_fecha(dcode, float(y1), terminal_str)
            if d is _SIN_MEMO:                      # sin memo de flujos: el cálculo completo de siempre
                m = pr.compute_metrics(dcode, mode="tir", value=float(y1), settle=terminal_str, include_cashflows=False)
                d = (m or {}).get("duration") if (m and not m.get("error")) else None
            if d is not None and d == d:
                dur_f = float(d)
        except Exception:  # noqa: BLE001
            dur_f = None
    return {
        "code": code, "dur0": dur0, "y0": y0_eff, "dur_f": dur_f, "y1": y1,
        "px_target": px_target, "carry": carry, "compresion": tr_real - carry,
        "tr_real": tr_real,
        "ajuste_meta": (getattr(obj, "ajuste_sobre_capital", None) or ""),
        "lag": int(getattr(obj, "dias_lag_ajuste_base", -10) or -10),
    }


_bond_tr_cache = LockedTTLCache(maxsize=8192, ttl=20)


def _bond_tr_key(code, y0, y1, terminal_str, settle_str, want_duration, tamar_path):
    """Clave del cache de la base. Incluye `tamar_path` porque recomputa el cupón
    del floater (cambia carry/real/y0); para no-floaters el sendero llega None →
    clave estable. Un solo lugar (lo comparten _bond_tr y _bond_tr_touch). El
    `price` NO entra: está determinado por y0 en el snapshot de mercado."""
    return (code, round(float(y0), 6), round(float(y1), 6), terminal_str, settle_str,
            want_duration, tamar_path)


def _bond_tr(code: str, y0: float, y1: float, terminal_str: str, settle_str: str,
             settle_d: date, terminal_d: date, dur0: Optional[float],
             want_duration: bool = True, infl_monthly: Optional[float] = None,
             infl_path: Optional[tuple] = None, a3500_path: Optional[tuple] = None,
             tamar_path: Optional[tuple] = None, price: Optional[float] = None
             ) -> Optional[Dict[str, Any]]:
    """TR por bono. La parte cara (carry/real/dur_f, libre de inflación) se cachea
    (TTL 20 s) por (code,y0,y1,terminal,settle,want_duration,tamar_path); el ajuste
    por índice —con los senderos override de inflación (CER/UVA) y deva A3500
    (DLK)— se aplica barato encima. Así tocar el Exit YTM de una categoría
    recalcula sólo esa, y tocar inflación/deva NO recalcula nada caro.

    `infl_monthly` (decimal, plano) se mantiene por compatibilidad = sendero de un
    elemento; `infl_path`/`a3500_path` (tuplas) ganan si se pasan. `tamar_path`
    (niveles TNA) + `price` recomputan el cupón del floater y re-derivan y0 (sólo
    floaters TAMAR; el resto no se toca)."""
    key = _bond_tr_key(code, y0, y1, terminal_str, settle_str, want_duration, tamar_path)
    base = _bond_tr_cache.get_or_compute(
        key, lambda: _bond_tr_base(code, y0, y1, terminal_str, settle_str, dur0,
                                   want_duration, tamar_path, price))
    if base is None:
        return None
    ip = infl_path if infl_path else ((float(infl_monthly),) if infl_monthly is not None else None)
    drift = _drift_from_meta(base["ajuste_meta"], base["lag"], settle_d, terminal_d, ip, a3500_path)
    tr_real = base["tr_real"]
    tr_total = (1.0 + tr_real) * (1.0 + drift) - 1.0
    return {
        "code": base["code"], "dur0": base["dur0"], "y0": base["y0"], "dur_f": base["dur_f"],
        "y1": base["y1"], "px_target": base["px_target"], "carry": base["carry"],
        "compresion": base["compresion"], "ajuste": tr_total - tr_real,
        "tr_real": tr_real, "tr_total": tr_total,
    }


def _bond_tr_touch(code: str, y0: float, y1: float, terminal_str: str, settle_str: str,
                   want_duration: bool = True, tamar_path: Optional[tuple] = None) -> bool:
    """Extiende el TTL de la base cacheada de este bono SIN recomputar (keep-warm
    gentil del daemon: no compite por el GIL). True si estaba caliente. Misma clave
    que `_bond_tr`, definida en un solo lugar."""
    return _bond_tr_cache.touch(
        _bond_tr_key(code, y0, y1, terminal_str, settle_str, want_duration, tamar_path))


def compute_rows(rows: List[Dict[str, Any]], terminal_str: str, settle_str: str,
                 y1_by_code: Dict[str, float]) -> tuple:
    """Una fila de TR por bono. `rows` = filas de `_rows_for` (code/duration/tirea).
    `y1_by_code` = TIR de salida (decimal) por código. Devuelve (filas, días)."""
    settle_d, terminal_d = _parse_d(settle_str), _parse_d(terminal_str)
    dias = (terminal_d - settle_d).days if (settle_d and terminal_d) else None
    out: List[Dict[str, Any]] = []
    for r in rows:
        code = r.get("code"); y0 = r.get("tirea")
        y1 = y1_by_code.get(code)
        if not code or y0 is None or y0 != y0 or y1 is None or y1 != y1:
            continue
        res = _bond_tr(code, y0, y1, terminal_str, settle_str, settle_d, terminal_d, r.get("duration"))
        if res:
            out.append(res)
    out.sort(key=lambda x: (x["dur0"] is None, x["dur0"] or 0.0))
    return out, dias


# ── gráfico de columnas apiladas (SVG server-side, sin JS) ────────────────────
def _nice_step(rough: float) -> float:
    """Paso de eje 'lindo' (1/2/2.5/5 × 10ᵏ) ≥ rough."""
    import math
    if not (rough > 0) or not math.isfinite(rough):
        return 1.0
    k = math.floor(math.log10(rough))
    base = 10.0 ** k
    for m in (1.0, 2.0, 2.5, 5.0):
        if base * m >= rough:
            return base * m
    return base * 10.0


def _ticks(lo: float, hi: float, n: int = 5) -> List[float]:
    """Hasta ~n cortes 'lindos' que cubren [lo, hi] (incluye el 0 si entra)."""
    import math
    if hi <= lo:
        hi = lo + 1.0
    step = _nice_step((hi - lo) / max(1, n))
    v = math.floor(lo / step) * step
    out: List[float] = []
    while v <= hi + step * 1e-9 and len(out) < 40:
        out.append(round(v, 10))
        v += step
    return out


def bar_chart(items: List[Dict[str, Any]], *, width: int = 860, height: int = 308,
              segments: tuple = (("carry", "carry"), ("capital", "capital"))
              ) -> Optional[Dict[str, Any]]:
    """Geometría SVG de columnas apiladas estilo Excel: los segmentos positivos
    se apilan hacia arriba desde 0 y los negativos hacia abajo; un punto marca el
    total. Todo se calcula acá (server-side) → el template sólo dibuja.

    `items` = [{"label": str, <segkey>: float, …, "total": float|None}].
    `segments` = orden/clase CSS de cada segmento. Reutilizable por el cuadro
    por-curva y por el comparador multi-activo (mismas clases, misma escala)."""
    items = [it for it in (items or []) if it]
    if not items:
        return None
    pad_l, pad_r, pad_t, pad_b = 48, 14, 14, 62
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    import math

    def _fin(x: Any) -> float:
        """float finito o 0.0 (descarta None/NaN/±inf antes de la geometría)."""
        try:
            x = float(x)
        except (TypeError, ValueError):
            return 0.0
        return x if math.isfinite(x) else 0.0

    def _fin_or_none(x: Any) -> Optional[float]:
        """float finito o None: un total no-finito no dibuja punto ni contamina la escala."""
        if x is None:
            return None
        try:
            x = float(x)
        except (TypeError, ValueError):
            return None
        return x if math.isfinite(x) else None

    tops: List[float] = [0.0]
    bots: List[float] = [0.0]
    for it in items:
        pos = sum(max(_fin(it.get(k)), 0.0) for k, _ in segments)
        neg = sum(min(_fin(it.get(k)), 0.0) for k, _ in segments)
        tot = _fin_or_none(it.get("total"))
        tops.append(pos)
        bots.append(neg)
        if tot is not None:
            tops.append(tot)
            bots.append(tot)
    ymax, ymin = max(tops), min(bots)
    span = (ymax - ymin) or 1.0
    ymax += span * 0.08
    ymin -= span * 0.08

    def Y(v: float) -> float:
        return round(pad_t + (ymax - v) / (ymax - ymin) * plot_h, 2)

    n = len(items)
    slot = plot_w / n
    bw = min(48.0, slot * 0.62)
    bars: List[Dict[str, Any]] = []
    for i, it in enumerate(items):
        cx = round(pad_l + slot * (i + 0.5), 2)
        x = round(cx - bw / 2.0, 2)
        run_pos = run_neg = 0.0
        segs: List[Dict[str, Any]] = []
        for key, cls in segments:
            val = _fin(it.get(key))
            if val == 0.0:
                continue
            if val > 0:
                a, b = run_pos, run_pos + val
                run_pos = b
            else:
                a, b = run_neg + val, run_neg
                run_neg = a
            segs.append({"x": x, "y": Y(b), "w": round(bw, 2),
                         "h": round(abs(Y(a) - Y(b)), 2), "cls": cls, "val": val})
        tot = _fin_or_none(it.get("total"))
        has_tot = tot is not None
        dot_y = Y(tot) if has_tot else None
        top_y = Y(run_pos)
        bars.append({
            "label": it.get("label") or "", "x": x, "cx": cx, "w": round(bw, 2),
            "segs": segs, "total": tot, "dot_y": dot_y,
            "label_y": min(top_y, dot_y) if dot_y is not None else top_y,
        })
    yticks = [{"v": v, "y": Y(v)} for v in _ticks(ymin, ymax, 5) if ymin <= v <= ymax]
    return {
        "w": width, "h": height, "zero_y": Y(0.0), "x0": pad_l, "x1": width - pad_r,
        "xlabel_y": height - pad_b + 16, "legend_y": height - 12,
        "bars": bars, "yticks": yticks,
    }


def chart_from_tr_rows(rows: List[Dict[str, Any]], **kw) -> Optional[Dict[str, Any]]:
    """Adaptador: filas de `compute_rows` → ítems del gráfico. La descomposición
    es la misma que ya verifica el test (carry+compresión+ajuste = tr_total):

        Carry (rosa)              = carry + ajuste     (cupón/rolldown + proyección)
        Ganancia de capital (azul)= compresión         (Δprecio por Δyield, ±)
        Retorno Total (punto)     = tr_total
    """
    items = [{
        "label": r.get("code"),
        "carry": (r.get("carry") or 0.0) + (r.get("ajuste") or 0.0),
        "capital": r.get("compresion") or 0.0,
        "total": r.get("tr_total"),
    } for r in rows]
    return bar_chart(items, **kw)


def curve_chart(rows: List[Dict[str, Any]], *, width: int = 860, height: int = 300
                ) -> Optional[Dict[str, Any]]:
    """Geometría SVG (sin JS) de la curva de tasas: TIR (eje y, %) vs Duration
    (eje x, años). Dos series por bono, ambas a su duration ACTUAL (`dur0`):

        · 'actual'   = TIR de hoy (`y0`)            → la curva de mercado
        · 'esperada' = TIR de salida imaginada (`y1`) → la curva que espera el inversor

    El salto vertical entre las dos es el shift de tasas que uno imagina; sirve de
    referencia visual del escenario. Reusa `_ticks`/`_nice_step` de este módulo."""
    import math

    def _f(x: Any) -> Optional[float]:
        try:
            x = float(x)
        except (TypeError, ValueError):
            return None
        return x if math.isfinite(x) else None

    actual: List[tuple] = []
    esper: List[tuple] = []
    for r in rows or []:
        d = _f(r.get("dur0"))
        if d is None:
            continue
        code = r.get("code") or ""
        y0, y1 = _f(r.get("y0")), _f(r.get("y1"))
        if y0 is not None:
            actual.append((d, y0, code))
        if y1 is not None:
            esper.append((d, y1, code))
    if not actual and not esper:
        return None

    allp = actual + esper
    xs = [p[0] for p in allp] + [0.0]
    ys = [p[1] for p in allp]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    yspan = (ymax - ymin) or 0.01
    ymin -= yspan * 0.10
    ymax += yspan * 0.10
    xspan = (xmax - xmin) or 1.0
    xmax += xspan * 0.04
    pad_l, pad_r, pad_t, pad_b = 46, 12, 12, 44
    plot_w, plot_h = width - pad_l - pad_r, height - pad_t - pad_b

    def X(d: float) -> float:
        return round(pad_l + (d - xmin) / (xmax - xmin) * plot_w, 2)

    def Y(y: float) -> float:
        return round(pad_t + (ymax - y) / (ymax - ymin) * plot_h, 2)

    def _series(pts: List[tuple], cls: str) -> Dict[str, Any]:
        pts = sorted(pts, key=lambda p: p[0])
        nodes = [{"cx": X(d), "cy": Y(y), "d": d, "y": y, "code": c} for d, y, c in pts]
        return {"cls": cls, "nodes": nodes,
                "poly": " ".join(f"{n['cx']},{n['cy']}" for n in nodes)}

    return {
        "w": width, "h": height, "x0": pad_l, "x1": width - pad_r,
        "yb": height - pad_b, "xlabel_y": height - pad_b + 15, "legend_y": height - 12,
        "actual": _series(actual, "act"), "esper": _series(esper, "esp"),
        "yticks": [{"v": v, "y": Y(v)} for v in _ticks(ymin, ymax, 5) if ymin <= v <= ymax],
        "xticks": [{"v": v, "x": X(v)} for v in _ticks(xmin, xmax, 6) if xmin <= v <= xmax],
    }
