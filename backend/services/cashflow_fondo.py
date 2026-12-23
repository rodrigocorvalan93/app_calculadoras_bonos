"""Cashflow combinado de un fondo (Posiciones · experimental, 11/12).

Pedido del desk: tratar al fondo como si fuera UN bono. Se toma la tenencia de
cada bono (VN × lo que paga cada cupón y cada amortización) y se suma por
fecha de pago: ese flujo agregado tiene una TIR y una duration "puras" (las
del flujo, no el promedio ponderado de las TIR de cada papel). Dos lecturas:

- **Sin proyectar** (a índices de hoy): cada bono con los flujos de su ficha
  tal como los valúa la app — CER / UVA al índice de la liquidación, dollar
  linked al A3500 aplicable de hoy, tasa variable a la tasa aplicable.
- **Proyectado**: los mismos flujos llevados con las series de la pestaña
  Proyecciones. UNA regla para todos: flujo proyectado = flujo a índices de
  hoy × índice proyectado a la fecha del cupón ÷ índice que usó el flujo de
  hoy (`cer_proyectado`, `uva_proyectado`, `a3500_proyectado`). No se usa la
  ficha hermana "j": son fichas cargadas aparte y difieren de la base en algo
  más que el índice (fecha de emisión, base de días; 0,1 a 0,3 % del flujo).
  Después del final de una serie proyectada el índice queda en su último
  valor (rentafija, para CER / UVA, vuelve al índice de la liquidación: un
  escalón hacia abajo) y se avisa qué parte del flujo cae ahí.

Y por MONEDA (pedido del mismo día): el flujo de cada bono va en la moneda en
que paga — ARS, USB (dólar MEP) o USD (dólar cable) — y hay un sub-cashflow
por moneda, cada uno con su TIR y su duration, además del **consolidado** en
la moneda del fondo. Consolidar necesita un tipo de cambio: el CCL / MEP
implícito de hoy (o el que tipee el usuario); en la lectura proyectada el
dólar sigue al A3500 proyectado con la brecha de hoy constante.

**La TIR en cada dólar** (23/12, `combinar(dolares=True)` → `_en_cada_dolar`):
el consolidado pasa el flujo del otro dólar con el canje de hoy en TODAS las
fechas (canje constante), así que un bono MEP rinde lo mismo adentro de un
fondo cable. La otra lectura del desk aplica el canje sólo al VALOR de hoy y
deja el flujo igual (un dólar cobrado es un dólar): es la TIR de comprar hoy
por la otra pata. Un bono MEP al 1 % en MEP con 5 % de canje y un año de
duration rinde ~6 % en cable; uno cable al 6 % rinde ~1 % en MEP. La
diferencia es ≈ canje ÷ duration: no es pareja entre bonos, por eso se
recalcula la raíz sobre cada flujo y nunca se suma un spread.

Valor de cada tenencia ("precio" del bono-fondo): VN × Σ flujo·(1 + TIR)^(−t)
con la TIR de mercado de la fila de Posiciones, es decir el precio sucio de
mercado sin depender de la unidad del precio (clean / dirty, residual / VN
original). Sin TIR de mercado, el valor de la cartera de ESCO, y se dice.

Tiempos ACT/365 desde la liquidación hasta la fecha HÁBIL de pago (los de la
TIR de rentafija). Todo numpy; los flujos por ficha se memoizan (µs en hit).
"""
from __future__ import annotations

import logging
import threading
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

logger = logging.getLogger("backend.cashflow_fondo")

MONEDAS = ("ARS", "USB", "USD")
DOLARES = ("USB", "USD")
MON_TXT = {"ARS": "pesos", "USB": "dólar MEP", "USD": "dólar cable"}
MODOS = ("base", "proy")

# kind de pricing._bond_index_kind → (serie proyectada, columna, serie observada, nombre)
_SERIES = {
    "cer": ("cer_proyectado", "CER", "CER", "CER"),
    "uva": ("uva_proyectado", "UVA", "UVA", "UVA"),
    "a3500": ("a3500_proyectado", "tca3500", "a3500", "A3500"),
}


def mon(m: Any) -> str:
    """Moneda en que PAGA una ficha: USD (cable), USB (MEP) o ARS (todo lo
    demás: tasa fija, CER, UVA, dollar linked — paga pesos —, tasa variable)."""
    s = str(m or "").upper()
    return s if s in ("USD", "USB") else "ARS"


def _d(x: Any) -> Optional[date]:
    if x is None:
        return None
    if isinstance(x, datetime):
        return x.date()
    if isinstance(x, date):
        return x
    f = getattr(x, "date", None)
    if callable(f):
        try:
            return f()
        except Exception:  # noqa: BLE001
            return None
    return None


# ── series proyectadas: último valor con fecha ≤ la pedida ───────────────────
_serie_memo: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}
_serie_lock = threading.Lock()


def _serie(clave: str, col: str) -> Optional[Tuple[np.ndarray, np.ndarray]]:
    """(ordinales ordenados, valores) de `rentafija.inputs[clave][col]`; memo
    por identidad del frame (cambia con Proyecciones y con el refresh)."""
    try:
        import rentafija
        df = rentafija.inputs.get(clave)
    except Exception:  # noqa: BLE001
        return None
    if df is None or len(df) == 0 or col not in getattr(df, "columns", ()):
        return None
    k = id(df)
    hit = _serie_memo.get(k)
    if hit is None:
        idx = np.fromiter(((_d(x) or date.min).toordinal() for x in df.index), dtype=np.int64, count=len(df))
        vals = df[col].to_numpy(dtype=float)
        orden = np.argsort(idx, kind="stable")
        hit = (idx[orden], vals[orden])
        with _serie_lock:
            if len(_serie_memo) > 16:
                _serie_memo.clear()
            _serie_memo[k] = hit
    return hit


def _asof(serie: Tuple[np.ndarray, np.ndarray], ordinales: Any) -> np.ndarray:
    """Valor de la serie a cada fecha: el último publicado / proyectado con
    fecha ≤ la pedida; antes del principio el primero, después del final el
    último (la serie queda plana)."""
    idx, vals = serie
    pos = np.searchsorted(idx, np.asarray(ordinales, dtype=np.int64), side="right") - 1
    return vals[np.clip(pos, 0, len(vals) - 1)]


def crecimiento_fx(ordinales: Any, settle_ord: int) -> Tuple[np.ndarray, Optional[date]]:
    """A3500 proyectado a cada fecha ÷ A3500 proyectado a la liquidación (el
    camino del dólar en la lectura proyectada, con la brecha de hoy constante)
    y la fecha en que termina la proyección. Sin serie: todo 1."""
    o = np.asarray(ordinales, dtype=np.int64)
    s = _serie("a3500_proyectado", "tca3500")
    if s is None:
        return np.ones(len(o)), None
    den = float(_asof(s, [settle_ord])[0])
    if not (den > 0):
        return np.ones(len(o)), None
    return _asof(s, o) / den, date.fromordinal(int(s[0][-1]))


def _crec_de(fl: Dict[str, Any], s_ord: int) -> Tuple[np.ndarray, Optional[date]]:
    """`crecimiento_fx` a las fechas de pago de UNA ficha, guardado en su
    propio dict de flujos (que ya está memoizado por ficha, liquidación e
    índices): en un fondo con pesos y dólares era una búsqueda por tenencia en
    cada pedido (~1 ms con 60). Vale mientras sean la misma liquidación, la
    misma serie proyectada y la misma función (los tests la reemplazan)."""
    serie = _serie("a3500_proyectado", "tca3500")
    hit = fl.get("_crec")
    if hit is not None and hit[0] == s_ord and hit[1] is serie and hit[2] is crecimiento_fx:
        return hit[3], hit[4]
    g, fin = crecimiento_fx(fl["pago"], s_ord)
    fl["_crec"] = (s_ord, serie, crecimiento_fx, g, fin)
    return g, fin


# ── flujos de UNA ficha, por 1 VN, en la moneda en que paga ──────────────────
_FL_MEMO: Dict[tuple, Dict[str, Any]] = {}
_FL_MAX = 3000
_fl_lock = threading.Lock()


def _dias_laborales(fecha: date, lag: int) -> date:
    import rentafija
    return _d(rentafija.n_dias_laborales(fecha, lag)) or fecha


def huella() -> tuple:
    """Lo que invalida los flujos memoizados: el día (BA) y los índices /
    proyecciones instalados. Se calcula una vez por pedido y se le pasa a
    `flujos_ficha` (calcularla por tenencia eran ~15 µs cada una)."""
    from backend.locale_ar import hoy_ba
    from backend.services import pricing, proyecciones
    return (hoy_ba().toordinal(), pricing.indices_token(), proyecciones.token())


def flujos_ficha(ficha: str, settle: Optional[str], tok: Optional[tuple] = None) -> Dict[str, Any]:
    """Flujos pendientes de la ficha por 1 VN: `{error, moneda, kind, pago
    (ordinales de la fecha hábil de pago), cupon, rb, ab (renta y amortización
    a índices de hoy), rp, ap (proyectados), fuera (cupones que caen después
    del final de la serie proyectada), fin (fecha de ese final)}`. Los arrays
    se comparten entre pedidos: sólo se leen."""
    from backend.services import bond_universe, pricing

    key = (ficha, settle, tok if tok is not None else huella())
    hit = _FL_MEMO.get(key)
    if hit is not None:
        return hit
    out = _flujos_ficha(ficha, settle, bond_universe, pricing)
    with _fl_lock:
        if len(_FL_MEMO) >= _FL_MAX:
            for k in list(_FL_MEMO)[: _FL_MAX // 2]:
                _FL_MEMO.pop(k, None)
        _FL_MEMO[key] = out
    return out


def _flujos_ficha(ficha: str, settle: Optional[str], bond_universe: Any, pricing: Any) -> Dict[str, Any]:
    meta = pricing.bond_meta(ficha) or {}
    out: Dict[str, Any] = {"error": None, "moneda": mon(meta.get("moneda")), "kind": "", "fin": None, "indice": ""}
    tabla = pricing.cashflow_table(ficha, settle, "pendientes")
    if tabla.get("error"):
        out["error"] = str(tabla["error"])
        return out
    rows = tabla.get("rows") or []
    if not rows:
        out["error"] = "sin flujos pendientes a esa liquidación (vencido)"
        return out
    cup = [_d(r.get("fecha_cpn")) for r in rows]
    pag = [_d(r.get("fecha_pmt")) or c for r, c in zip(rows, cup)]
    if any(c is None for c in cup) or any(p is None for p in pag):
        out["error"] = "fechas de pago ilegibles en la ficha"
        return out
    ints = np.array([r["intereses"] for r in rows], dtype=float)
    amor = np.array([r["amortizacion"] for r in rows], dtype=float)
    ajus = np.array([r["ajuste"] for r in rows], dtype=float)
    tot = np.array([r["total"] for r in rows], dtype=float)
    if not np.all(np.isfinite(tot)):
        out["error"] = "flujos no numéricos en la ficha"
        return out
    bruto = ints + amor
    with np.errstate(divide="ignore", invalid="ignore"):
        share = np.where(bruto > 0, ints / bruto, 0.0)
    share = np.clip(np.nan_to_num(share, nan=0.0), 0.0, 1.0)
    rb = tot * share
    ab = tot - rb
    n = len(rows)
    ratio = np.ones(n)
    fuera = np.zeros(n, dtype=bool)
    kind = pricing._bond_index_kind(ficha)
    aj_txt = str(meta.get("ajuste_sobre_capital") or "").upper()
    if kind in _SERIES and "PROYECTADO" not in aj_txt:
        clave, col, obs, nombre = _SERIES[kind]
        serie = _serie(clave, col)
        obj = bond_universe.get(ficha)
        if serie is not None and obj is not None:
            try:
                ratio, fuera = _ratio_proyectado(kind, obj, cup, ajus, settle, serie, obs)
                out["fin"] = date.fromordinal(int(serie[0][-1]))
                out["indice"] = nombre
            except Exception as exc:  # noqa: BLE001 — sin proyección: queda como a índices de hoy, avisado
                logger.debug("[cashflow_fondo] proyección de %s falló: %s", ficha, exc)
                ratio, fuera = np.ones(n), np.zeros(n, dtype=bool)
                out["sin_proy"] = f"{type(exc).__name__}: {exc}"
    out.update(kind=kind or "", pago=np.array([p.toordinal() for p in pag], dtype=np.int64),
               cupon=np.array([c.toordinal() for c in cup], dtype=np.int64),
               rb=rb, ab=ab, rp=rb * ratio, ap=ab * ratio, fuera=fuera)
    return out


def _ratio_proyectado(kind: str, obj: Any, cup: List[date], ajuste: np.ndarray, settle: Optional[str],
                      serie: Tuple[np.ndarray, np.ndarray], obs: str) -> Tuple[np.ndarray, np.ndarray]:
    """Índice proyectado a la fecha de ajuste de cada cupón ÷ índice que usó
    el flujo a índices de hoy. Un cupón cuyo índice YA está publicado no
    cambia (cociente 1). `fuera` = la fecha de ajuste cae después del final de
    la serie proyectada (el índice queda en su último valor)."""
    import rentafija

    lag = int(getattr(obj, "dias_lag_ajuste", 0) or 0)
    adj = np.array([_dias_laborales(c, lag).toordinal() for c in cup], dtype=np.int64)
    df_obs = rentafija.inputs.get(obs)
    obs_fin = max((_d(x) or date.min) for x in (df_obs.index[-1], df_obs.index[0])).toordinal() if df_obs is not None and len(df_obs) else 0
    proy = _asof(serie, adj)
    if kind == "a3500":
        factor = float(getattr(obj, "factor_capitalizacion", 1.0) or 1.0)
        usado = ajuste / factor                       # el A3500 con el que se armó el flujo de hoy
    else:
        s_date = datetime.strptime(settle, "%d/%m/%Y").date() if settle else getattr(obj, "fecha_settlement", None)
        if s_date is None:
            raise ValueError("sin fecha de liquidación")
        t0 = _dias_laborales(_d(s_date), lag).toordinal()
        usado = np.full(len(cup), float(_asof(serie, [t0])[0]))
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = np.where(usado > 0, proy / usado, 1.0)
    ratio = np.where(adj <= obs_fin, 1.0, np.nan_to_num(ratio, nan=1.0, posinf=1.0, neginf=1.0))
    return ratio, adj > int(serie[0][-1])


def reset() -> None:
    with _fl_lock:
        _FL_MEMO.clear()
    with _serie_lock:
        _serie_memo.clear()


# ── TIR y medidas de un flujo agregado ───────────────────────────────────────
def tir(t: np.ndarray, cf: np.ndarray, valor: Optional[float], y0: Optional[float] = None) -> Optional[float]:
    """TIR efectiva anual del flujo `cf` (≥ 0) a los plazos `t` (años) contra
    `valor` hoy. Con flujos no negativos el valor presente baja con la tasa:
    hay una sola raíz. Newton acotado por un intervalo que siempre la contiene
    (si un paso se sale, bisección). None si no hay con qué (sin valor, sin
    flujos, o ni al −99 % el flujo alcanza el valor). `y0` = por dónde
    empezar (una TIR aproximada ya conocida ahorra iteraciones; la raíz es la
    misma)."""
    if valor is None or not np.isfinite(valor) or valor <= 0 or len(cf) == 0:
        return None
    t = np.asarray(t, dtype=float)
    cf = np.asarray(cf, dtype=float)
    if not np.any(cf > 0):
        return None

    def vp(y: float) -> float:
        return float(np.sum(cf * np.power(1.0 + y, -t)))

    lo, hi = -0.99, 1.0
    if vp(lo) < valor:
        return None
    while vp(hi) > valor:
        lo, hi = hi, hi * 2.0 + 1.0
        if hi > 1e6:
            return None
    tcf = t * cf
    y = min(max(float(y0) if (y0 is not None and np.isfinite(y0)) else 0.10, lo), hi)
    for _ in range(80):
        base = np.power(1.0 + y, -t)
        f = float(np.sum(cf * base)) - valor
        if f > 0:
            lo = y
        else:
            hi = y
        if hi - lo < 1e-12:
            break
        d = -float(np.sum(tcf * base)) / (1.0 + y)         # dVP/dy
        paso = (y - f / d) if d < 0 else None
        if paso is None or not (lo < paso < hi):
            paso = 0.5 * (lo + hi)
        if abs(paso - y) < 1e-13:
            y = paso
            break
        y = paso
    return y


def medidas(t: np.ndarray, renta: np.ndarray, amort: np.ndarray, valor: Optional[float]) -> Dict[str, Any]:
    """TIR, duration de Macaulay, modificada, convexidad y average life del
    flujo agregado — las mismas definiciones que `rentafija.sensibilidades_de_flujos`."""
    t = np.asarray(t, dtype=float)
    cf = np.asarray(renta, dtype=float) + np.asarray(amort, dtype=float)
    out: Dict[str, Any] = {"tir": None, "dur": None, "md": None, "conv": None, "al": None,
                           "total": float(np.sum(cf)) if len(cf) else 0.0,
                           "renta": float(np.sum(renta)) if len(cf) else 0.0,
                           "amort": float(np.sum(amort)) if len(cf) else 0.0}
    k = float(np.sum(amort)) if len(cf) else 0.0
    if k > 0:
        out["al"] = float(np.sum(t * amort) / k)
    y = tir(t, cf, valor)
    if y is None:
        return out
    pv = cf * np.power(1.0 + y, -t)
    p = float(np.sum(pv))
    if p > 0:
        d = float(np.sum(t * pv) / p)
        out.update(tir=y, dur=d, md=d / (1.0 + y),
                   conv=float(np.sum(t * (t + 1.0) * pv) / (p * (1.0 + y) ** 2)))
    return out


# ── tipo de cambio para consolidar ───────────────────────────────────────────
def tabla_fx(ccl: Optional[float], mep: Optional[float]) -> Dict[str, Any]:
    """Pesos por unidad de cada moneda. Con uno solo de los dos dólares se usa
    ése para los dos (sin canje); sin ninguno no se puede cruzar pesos con
    dólares, y cable y MEP se toman 1 a 1."""
    def ok(v: Any) -> Optional[float]:
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
        return v if np.isfinite(v) and v > 0 else None

    c, m = ok(ccl), ok(mep)
    # CCL ÷ MEP − 1, sólo con los DOS como dato: con uno solo no hay canje que aplicar
    canje = (c / m - 1.0) if (c and m) else None
    nota = ""
    if c and not m:
        m, nota = c, "Sin MEP: se usa el CCL para los dos dólares (sin canje)."
    elif m and not c:
        c, nota = m, "Sin CCL: se usa el MEP para los dos dólares (sin canje)."
    elif not c and not m:
        nota = "Sin CCL ni MEP: no se puede consolidar pesos con dólares; cable y MEP se toman 1 a 1."
    return {"ARS": 1.0, "USD": c, "USB": m, "nota": nota, "canje": canje}


def tasa(de: str, a: str, fx: Dict[str, Any]) -> Optional[float]:
    """Unidades de `a` por unidad de `de`, o None si falta el tipo de cambio."""
    if de == a:
        return 1.0
    x, y = fx.get(de), fx.get(a)
    if x and y:
        return float(x) / float(y)
    if de != "ARS" and a != "ARS":
        return 1.0                      # cable ↔ MEP sin dato: 1 a 1 (lo dice la nota)
    return None


# ── el flujo combinado ───────────────────────────────────────────────────────
def _bucket(d: date, hoy: date) -> str:
    """Trimestral hasta fin del año que viene, anual después (el mismo corte
    del perfil de vencimientos)."""
    if d.year <= hoy.year + 1:
        return f"{(d.month - 1) // 3 + 1}Q{d.year}"
    return str(d.year)


def _bucket_orden(label: str) -> Tuple[int, int]:
    try:
        if "Q" in label:
            q, y = label.split("Q")
            return (int(y), int(q))
        return (int(label), 0)
    except ValueError:
        return (9999, 9)


class _Vista:
    """Acumulador de un sub-cashflow (una moneda, o el consolidado)."""

    __slots__ = ("key", "moneda", "valor", "n", "por_fecha", "tir_num", "tir_den", "valor_mercado", "_arr")

    def __init__(self, key: str, moneda: str) -> None:
        self.key, self.moneda = key, moneda
        self.valor = 0.0
        self.valor_mercado = 0.0
        self.n = 0
        # ordinal de pago → [rb, ab, rp, ap, {código: [total sin proyectar, total proyectado]}]
        self.por_fecha: Dict[int, list] = {}
        self.tir_num = 0.0
        self.tir_den = 0.0
        self._arr: Optional[tuple] = None

    def arrays(self) -> Tuple[List[int], List[np.ndarray]]:
        """(ordinales de pago ordenados, [rb, ab, rp, ap]) del flujo sumado.
        Se arma una vez, cuando ya no entra nada más (lo usan `cerrar` y el
        cuadro de la TIR en cada dólar)."""
        if self._arr is None:
            ords = sorted(self.por_fecha)
            self._arr = (ords, [np.array([self.por_fecha[o][i] for o in ords], dtype=float) for i in range(4)])
        return self._arr

    def sumar(self, it: Dict[str, Any], valor: float, escala: float, crec: Optional[np.ndarray]) -> None:
        """`escala` = VN × tipo de cambio de hoy; `crec` = camino del tipo de
        cambio para la lectura proyectada (None = constante)."""
        fl = it["fl"]
        self.valor += valor
        self.n += 1
        if it.get("fuente") == "mercado":
            self.valor_mercado += valor
            self.tir_num += valor * float(it["tir"])
            self.tir_den += valor
        rb, ab = fl["rb"] * escala, fl["ab"] * escala
        rp, ap = fl["rp"] * escala, fl["ap"] * escala
        if crec is not None:
            rp, ap = rp * crec, ap * crec
        code = it.get("code") or it.get("ficha") or "?"
        for o, a, b, c, d in zip(fl["pago"].tolist(), rb.tolist(), ab.tolist(), rp.tolist(), ap.tolist()):
            cel = self.por_fecha.get(o)
            if cel is None:
                cel = self.por_fecha[o] = [0.0, 0.0, 0.0, 0.0, {}]
            cel[0] += a
            cel[1] += b
            cel[2] += c
            cel[3] += d
            quien = cel[4].get(code)
            if quien is None:
                cel[4][code] = [a + b, c + d]
            else:
                quien[0] += a + b
                quien[1] += c + d

    def cerrar(self, settle: date, hoy: date, con_filas: bool = True) -> Dict[str, Any]:
        ords, cols = self.arrays()
        s_ord = settle.toordinal()
        t = np.maximum(np.array([o - s_ord for o in ords], dtype=float) / 365.0, 0.0)
        rb, ab, rp, ap = cols
        v = self.valor if self.valor > 0 else None
        out: Dict[str, Any] = {
            "key": self.key, "moneda": self.moneda, "valor": self.valor, "n": self.n,
            "pct_mercado": (self.valor_mercado / self.valor) if self.valor > 0 else None,
            # promedio ponderado de las TIR de mercado de cada papel (lo que muestra el
            # chip de Posiciones): referencia para ver cuánto difiere de la TIR del flujo
            "tir_pp": (self.tir_num / self.tir_den) if self.tir_den > 0 else None,
            "base": medidas(t, rb, ab, v), "proy": medidas(t, rp, ap, v),
        }
        tb, tp = rb + ab, rp + ap
        sb = float(np.sum(tb)) or None
        filas = []
        out["n_fechas"] = len(ords)
        for i, o in enumerate(ords if con_filas else ()):
            # quién paga ese día, del que más paga al que menos (empate: por código)
            pagan = sorted(((c, x[0], x[1]) for c, x in self.por_fecha[o][4].items()),
                           key=lambda p: (-p[1], p[0]))
            filas.append({"fecha": date.fromordinal(o), "t": float(t[i]),
                          "rb": float(rb[i]), "ab": float(ab[i]), "tb": float(tb[i]),
                          "rp": float(rp[i]), "ap": float(ap[i]), "tp": float(tp[i]),
                          "pct": (float(tb[i]) / sb) if sb else None,
                          "n": len(pagan), "pagan": pagan, "codes": ", ".join(p[0] for p in pagan)})
        out["filas"] = filas
        for modo, (r, a) in (("base", (rb, ab)), ("proy", (rp, ap))):
            out[modo]["bars"] = _barras(ords, r, a, hoy, v)
        return out


def _barras(ords: List[int], renta: np.ndarray, amort: np.ndarray, hoy: date,
            denom: Optional[float]) -> List[Dict[str, Any]]:
    """Barras por trimestre / año con el mismo contrato que el partial del
    perfil de vencimientos (`posiciones_vencimientos.html`)."""
    acum: Dict[str, List[float]] = {}
    for o, r, a in zip(ords, renta.tolist(), amort.tolist()):
        cel = acum.setdefault(_bucket(date.fromordinal(o), hoy), [0.0, 0.0])
        cel[0] += r
        cel[1] += a
    mx = max((r + a for r, a in acum.values()), default=0.0)
    bars = []
    for k, (r, a) in sorted(acum.items(), key=lambda kv: _bucket_orden(kv[0])):
        v = r + a
        bars.append({"label": k, "ars": v, "renta_ars": r, "amort_ars": a,
                     "pct": (v / denom) if denom else None,
                     "alto": (v / mx * 100.0) if mx > 0 else 0.0,
                     "renta_share": (r / v * 100.0) if v > 0 else 0.0})
    return bars


# ── la TIR en cada dólar: el canje sobre el valor de hoy ─────────────────────
def _tir_desde(t: np.ndarray, cf: np.ndarray, valor: Optional[float], y0: Optional[float]) -> Optional[float]:
    """La misma raíz que `tir`, buscada con Newton a secas desde una semilla
    cercana (tres o cuatro pasadas de tres operaciones). Con flujos ≥ 0 el
    valor presente es decreciente y convexo en la tasa: desde cualquier punto
    el primer paso cae del lado de la raíz donde Newton ya no se pasa. Es para
    las TIR «en el otro dólar» (una por tenencia): con `tir`, que acota y
    verifica el intervalo en cada llamada, eran 35 µs cada una. Si algo no
    cierra (sin semilla, paso fuera de rango, no converge) decide `tir`."""
    if y0 is None or valor is None or not (valor > 0) or not np.isfinite(y0) or len(cf) == 0:
        return tir(t, cf, valor, y0)
    y = float(y0)
    tcf = t * cf
    for _ in range(12):
        if not (-0.99 < y < 1e5):
            break
        base = np.power(1.0 + y, -t)
        f = float(cf.dot(base)) - valor
        d = -float(tcf.dot(base)) / (1.0 + y)
        if not (d < 0.0):
            break
        paso = y - f / d
        if abs(paso - y) < 1e-9:                   # convergencia cuadrática: el error que queda es < 1e-15
            # una raíz absurda (o fuera del rango en que `tir` busca) la decide `tir`
            return paso if (-0.99 < paso < 1e5) else tir(t, cf, valor, y0)
        y = paso
    return tir(t, cf, valor, y0)


def _tir_dur(t: np.ndarray, cf: np.ndarray, valor: Optional[float], y0: Optional[float] = None) -> Dict[str, Any]:
    """TIR y duration (Macaulay y modificada) del flujo contra `valor`."""
    y = _tir_desde(t, cf, valor, y0)
    if y is None:
        return {"tir": None, "dur": None, "md": None}
    pv = cf * np.power(1.0 + y, -t)
    p = float(pv.sum())
    if not (p > 0):
        return {"tir": y, "dur": None, "md": None}
    d = float(t.dot(pv)) / p
    return {"tir": y, "dur": d, "md": d / (1.0 + y)}


def _semilla(y: Optional[float], dur: Optional[float], k: float) -> Optional[float]:
    """Por dónde empezar a buscar la TIR cuando el valor se multiplica por `k`
    (exacta en un bono de un solo pago; la raíz no depende de la semilla)."""
    if y is None or not dur or dur <= 0 or not (k > 0):
        return y
    return (1.0 + y) * k ** (-1.0 / max(dur, 0.02)) - 1.0


def _en_cada_dolar(por_mon: Dict[str, "_Vista"], fx: Dict[str, Any], s_ord: int,
                   mon_fondo: str = "") -> Optional[Dict[str, Any]]:
    """El cuadro «la TIR en cada dólar». Tres lecturas por fila:

    - `propia`: cada bono contra su precio en el dólar en que paga. En una
      fila que suma monedas es el canje de hoy en TODAS las fechas (canje
      constante): la del consolidado, y no depende de en qué dólar se mire.
    - `USB` / `USD`: todo en MEP / todo en cable. El VALOR de hoy de lo que
      paga en el otro dólar se pasa con el canje y su flujo queda igual (un
      dólar cobrado es un dólar): la TIR de comprar hoy por esa pata.

    Filas: cada dólar que tenga el fondo, los dos juntos y, en un fondo en
    DÓLARES que además tiene flujos en pesos, todo el flujo (los pesos van a
    cada dólar como en su consolidado: tipo de cambio de hoy, y en la lectura
    proyectada el camino del A3500 proyectado). En un fondo en pesos el cuadro
    es sólo de su parte en dólares: «todo el fondo en dólares» ahí sería otra
    cuenta (la TIR en pesos con un camino del dólar), no la del canje. None
    sin flujos en dólares; `{"sin_canje": True}` si hay dólares y falta alguno
    de los dos tipos de cambio."""
    dols = [m for m in DOLARES if m in por_mon]
    if not dols:
        return None
    if fx.get("canje") is None:                    # hay dólares pero falta el CCL o el MEP: se dice
        return {"sin_canje": True, "filas": []}
    ccl, mep = float(fx["USD"]), float(fx["USB"])
    k = {"USB": {"USB": 1.0, "USD": mep / ccl}, "USD": {"USB": ccl / mep, "USD": 1.0},
         "ARS": {"USB": 1.0 / mep, "USD": 1.0 / ccl}}
    arr: Dict[str, tuple] = {}
    for m, v in por_mon.items():
        ords, (rb, ab, rp, ap) = v.arrays()
        o = np.array(ords, dtype=np.int64)
        arr[m] = (np.maximum((o - s_ord).astype(float) / 365.0, 0.0), rb + ab, rp + ap, o)
    con_pesos = "ARS" in por_mon and mon_fondo in DOLARES
    g = crecimiento_fx(arr["ARS"][3], s_ord)[0] if con_pesos else None

    def flujo(m: str, x: str, modo: str, fijo: bool) -> np.ndarray:
        """El flujo de la moneda `m` visto en el dólar `x`. `fijo` = canje
        constante: el flujo del otro dólar también se pasa con el canje de hoy."""
        cf = arr[m][1 if modo == "base" else 2]
        if m == "ARS":
            cf = cf * k["ARS"][x]
            return (cf / g) if modo == "proy" else cf
        return (cf * k[m][x]) if (fijo and m != x) else cf

    def lectura(mons: List[str], modo: str) -> Dict[str, Any]:
        t = np.concatenate([arr[m][0] for m in mons]) if len(mons) > 1 else arr[mons[0]][0]

        def una(x: str, fijo: bool, y0: Optional[float]) -> Dict[str, Any]:
            cf = [flujo(m, x, modo, fijo) for m in mons]
            valor = sum(por_mon[m].valor * k[m][x] for m in mons)
            return _tir_dur(t, np.concatenate(cf) if len(cf) > 1 else cf[0], valor, y0)

        if len(mons) == 1:                         # un solo dólar: su TIR, y la misma plata vista en el otro
            m = mons[0]
            otro = "USD" if m == "USB" else "USB"
            v = por_mon[m]
            prop = una(m, False, (v.tir_num / v.tir_den) if v.tir_den > 0 else None)
            out = {"propia": prop, m: prop, otro: una(otro, False, _semilla(prop["tir"], prop["dur"], k[m][otro]))}
        else:
            prop = una("USD", True, None)          # canje constante: da lo mismo en qué dólar se mire
            out = {"propia": prop}
            for x in DOLARES:
                out[x] = una(x, False, prop["tir"])
        a, b = out["USB"]["tir"], out["USD"]["tir"]
        out["dif"] = (b - a) if (a is not None and b is not None) else None
        return out

    def fila(key: str, mons: List[str]) -> Dict[str, Any]:
        igual = all(np.array_equal(arr[m][1], arr[m][2]) for m in mons) and \
            ("ARS" not in mons or g is None or bool(np.all(g == 1.0)))
        base = lectura(mons, "base")
        return {"key": key, "monedas": mons, "n": sum(por_mon[m].n for m in mons),
                "valor": {x: sum(por_mon[m].valor * k[m][x] for m in mons) for x in DOLARES},
                "base": base, "proy": base if igual else lectura(mons, "proy"), "proy_igual": igual}

    filas = [fila(m, [m]) for m in dols]
    if len(dols) == 2:
        filas.append(fila("dol", dols))
    if con_pesos:
        filas.append(fila("todo", ["ARS"] + dols))
    return {"canje": float(fx["canje"]), "ccl": ccl, "mep": mep, "usb_en_usd": mep / ccl, "usd_en_usb": ccl / mep,
            "filas": filas, "con_pesos": con_pesos, "dos": len(dols) == 2,
            "proy_distinta": any(not f["proy_igual"] for f in filas)}


def combinar(items: List[Dict[str, Any]], settle: date, mon_fondo: str, fx: Dict[str, Any],
             hoy: Optional[date] = None, ver: Optional[str] = None, con_filas: bool = True,
             dolares: bool = False) -> Dict[str, Any]:
    """Arma el cashflow combinado.

    `con_filas=False` no arma el flujo por fecha de ninguna vista (medidas y
    barras sí): lo usa Diseño de Portafolio cuando la tabla no está a la vista.

    `ver` = de qué vista se arman las FILAS por fecha ("cons", "ARS", "USB",
    "USD"; None = de todas). Las medidas y las barras van siempre para todas:
    con 120 tenencias en tres monedas las filas de las cuatro vistas eran la
    mitad del trabajo, y la pantalla muestra una tabla a la vez.

    `dolares=True` suma el cuadro «la TIR en cada dólar» (`res["dolares"]`,
    ver `_en_cada_dolar`) y, por tenencia en dólares, su TIR en MEP y en
    cable (`tir_usb` / `tir_usd` del detalle). Sin el flag no se calcula nada
    de eso (Diseño de Portafolio llama a esta función en cada tecla).

    `items`: una entrada por tenencia CON flujos — `{code, ficha, nombre,
    cantidad, valor_cartera (en la moneda del fondo), tir (de mercado o None),
    fl (flujos_ficha)}`. Devuelve las vistas (consolidado + una por moneda), el
    detalle por tenencia, lo que quedó sin valuar / sin consolidar y las notas
    (tipo de cambio, final de las proyecciones)."""
    hoy = hoy or settle
    mf = mon(mon_fondo)
    s_ord = settle.toordinal()
    cons = _Vista("cons", mf)
    por_mon: Dict[str, _Vista] = {}
    detalle: List[Dict[str, Any]] = []
    sin_valor: List[Dict[str, Any]] = []
    sin_fx: List[Dict[str, Any]] = []
    fuera: Dict[str, Dict[str, Any]] = {}          # índice → {fin, monto (flujo proyectado fuera, moneda del fondo)}
    usa_fx_proy = False
    fx_fin: Optional[date] = None
    fx_fuera = 0.0
    con_canje = bool(dolares) and fx.get("canje") is not None
    k_dol = {"USB": tasa("USB", "USD", fx) or 1.0, "USD": tasa("USD", "USB", fx) or 1.0}   # al otro dólar

    for it in items:
        fl = it["fl"]
        m = fl["moneda"]
        cant = float(it.get("cantidad") or 0.0)
        t = np.maximum((fl["pago"] - s_ord).astype(float) / 365.0, 0.0)
        y = it.get("tir")
        a_fondo = tasa(m, mf, fx)                 # moneda del bono → moneda del fondo
        valor = None
        fuente = None
        dsc = None
        if y is not None and np.isfinite(y) and y > -0.99:
            dsc = (fl["rb"] + fl["ab"]) * np.power(1.0 + float(y), -t)
            pv = float(np.sum(dsc))
            if pv > 0:
                valor, fuente = cant * pv, "mercado"
        if valor is None:
            vc = it.get("valor_cartera")
            de_fondo = tasa(mf, m, fx)
            if vc and vc > 0 and de_fondo:
                valor, fuente = float(vc) * de_fondo, "cartera"
        if valor is None or not (valor > 0):
            sin_valor.append(it)
            continue
        it = dict(it, fuente=fuente, tir=(float(y) if fuente == "mercado" else None))
        tir_en: Dict[str, Optional[float]] = {}
        if con_canje and m in DOLARES and cant > 0:
            # la misma plata contra el valor de hoy en cada dólar (el canje sólo sobre el valor)
            cf1 = fl["rb"] + fl["ab"]
            v1 = valor / cant
            if fuente == "mercado":                # su TIR ya es la del valor: sólo falta la duration
                y_p = float(y)
                d_p = float(t.dot(dsc)) / v1
            else:                                  # valuado a la cartera: la TIR que da ese valor
                prop = _tir_dur(t, cf1, v1)
                y_p, d_p = prop["tir"], prop["dur"]
            otro = "USD" if m == "USB" else "USB"
            k_otro = k_dol[m]
            tir_en = {m: y_p, otro: _tir_desde(t, cf1, v1 * k_otro, _semilla(y_p, d_p, k_otro))}
        vista = por_mon.get(m)
        if vista is None:
            vista = por_mon[m] = _Vista(m, m)
        vista.sumar(it, valor, cant, None)
        valor_fondo = None
        if a_fondo:
            crec = None
            if m != mf and (m == "ARS" or mf == "ARS"):
                g, fin = _crec_de(fl, s_ord)
                crec = g if mf == "ARS" else 1.0 / g
                usa_fx_proy, fx_fin = True, fin
                if fin is not None:
                    tarde = fl["pago"] > fin.toordinal()
                    fx_fuera += float(np.sum((fl["rp"] + fl["ap"])[tarde] * crec[tarde])) * cant * a_fondo
            valor_fondo = valor * a_fondo
            cons.sumar(it, valor_fondo, cant * a_fondo, crec)
            if fl.get("fin") is not None and np.any(fl["fuera"]):
                reg = fuera.setdefault(fl["indice"], {"fin": fl["fin"], "monto": 0.0})
                extra = (fl["rp"] + fl["ap"])[fl["fuera"]] * cant * a_fondo
                reg["monto"] += float(np.sum(extra * (crec[fl["fuera"]] if crec is not None else 1.0)))
        else:
            sin_fx.append(it)
        vc = it.get("valor_cartera")
        detalle.append({
            "code": it.get("code"), "ficha": it.get("ficha"), "nombre": it.get("nombre") or "",
            "moneda": m, "cantidad": cant, "valor_cartera": vc, "valor": valor, "valor_fondo": valor_fondo,
            "fuente": fuente, "tir": it["tir"], "n": int(len(fl["pago"])),
            "proximo": date.fromordinal(int(fl["pago"][0])) if len(fl["pago"]) else None,
            "ultimo": date.fromordinal(int(fl["pago"][-1])) if len(fl["pago"]) else None,
            "total_base": float(np.sum(fl["rb"] + fl["ab"])) * cant,
            "total_proy": float(np.sum(fl["rp"] + fl["ap"])) * cant,
            "indice": fl.get("indice") or "", "sin_proy": fl.get("sin_proy"),
            # el valor a mercado contra el de la cartera de ESCO: un desvío grande suele ser
            # la unidad del VN (residual vs original) o un precio viejo
            "desvio": ((valor_fondo / vc - 1.0) if (valor_fondo and vc and vc > 0) else None),
            "tir_usb": tir_en.get("USB"), "tir_usd": tir_en.get("USD"),
        })

    vistas = []
    total_cons = cons.valor if cons.valor > 0 else None
    # Una sola moneda y es la del fondo (lo más común en un fondo en pesos): el
    # consolidado ES ese flujo. No se arma dos veces ni se muestra duplicado.
    unica = bool(cons.n) and len(por_mon) == 1 and mf in por_mon and not sin_fx
    claves = (["cons"] if cons.n else []) + ([] if unica else [m for m in MONEDAS if m in por_mon])
    ver = ver if (ver is None or ver in claves) else (claves[0] if claves else None)
    if cons.n:
        vistas.append(cons.cerrar(settle, hoy, con_filas and ver in (None, "cons")))
    for m in (() if unica else MONEDAS):
        vm = por_mon.get(m)
        if vm is None:
            continue
        v = vm.cerrar(settle, hoy, con_filas and ver in (None, m))
        r = tasa(m, mf, fx)
        v["valor_fondo"] = (vm.valor * r) if r else None
        v["pct"] = (v["valor_fondo"] / total_cons) if (v["valor_fondo"] and total_cons) else None
        vistas.append(v)
    if vistas and vistas[0]["key"] == "cons":
        vistas[0]["valor_fondo"] = cons.valor
        vistas[0]["pct"] = 1.0 if total_cons else None
        vistas[0]["unica"] = unica

    for d in detalle:
        d["pct"] = (d["valor_fondo"] / total_cons) if (d["valor_fondo"] and total_cons) else None
    detalle.sort(key=lambda d: -(d["valor_fondo"] or 0.0))

    total_proy = vistas[0]["proy"]["total"] if (vistas and vistas[0]["key"] == "cons") else 0.0
    notas: List[Dict[str, Any]] = []
    for nombre, reg in sorted(fuera.items()):
        if reg["monto"] > 0:
            notas.append({"tipo": "indice", "indice": nombre, "fin": reg["fin"], "monto": reg["monto"],
                          "pct": (reg["monto"] / total_proy) if total_proy > 0 else None})
    if usa_fx_proy and fx_fin is not None and fx_fuera > 0:
        notas.append({"tipo": "fx", "indice": "A3500", "fin": fx_fin, "monto": fx_fuera,
                      "pct": (fx_fuera / total_proy) if total_proy > 0 else None})
    return {"settle": settle, "mon_fondo": mf, "vistas": vistas, "detalle": detalle, "unica": unica, "ver": ver,
            "dolares": _en_cada_dolar(por_mon, fx, s_ord, mf) if dolares else None,
            "monedas": [m for m in MONEDAS if m in por_mon],
            "sin_valor": sin_valor, "sin_fx": sin_fx, "notas": notas,
            "usa_fx": any(d["moneda"] != mf for d in detalle), "usa_fx_proy": usa_fx_proy,
            "valor_cons": cons.valor}
