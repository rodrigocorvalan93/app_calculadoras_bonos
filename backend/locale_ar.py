"""es-AR formatting helpers (decimal coma, fechas DD/MM/YYYY).

All template-facing formatters live here so the UI is consistent across
panels. Each helper returns the empty-state token "—" for NaN/None to
match the look of the legacy Streamlit app.
"""
from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

# Zona canónica de la app: TODO lo fecha-sensible (settlement, días al vto,
# rollover de caches) usa la fecha de Buenos Aires, no la del server. Con el
# proceso en UTC, `date.today()` naive ya es "mañana" a las 21:00 BA → el
# settlement saltaba un día hábil y la TIR de letras cortas se sesgaba.
TZ_BA = ZoneInfo("America/Argentina/Buenos_Aires")


def hoy_ba() -> date:
    """La fecha de HOY en Buenos Aires (no la del reloj del server)."""
    return datetime.now(TZ_BA).date()

try:
    import numpy as np
except ImportError:  # pragma: no cover - numpy always present at runtime
    np = None  # type: ignore[assignment]

try:
    from jinja2 import Undefined
except ImportError:  # pragma: no cover - jinja2 always present at runtime
    Undefined = ()  # type: ignore[assignment]


DASH = "—"


def _is_missing(x: Any) -> bool:
    """None o un `Undefined` de Jinja (clave inexistente en el contexto).

    Clave: `float(Undefined)` lanza `UndefinedError` (NO TypeError/ValueError),
    así que sin este chequeo un `{{ obj.campo_que_no_existe | ar_num }}` tira
    500 en el render. Tratarlo como vacío blinda todos los filtros."""
    return x is None or isinstance(x, Undefined)


def _is_nan(x: Any) -> bool:
    # Fast path: los filtros de las tablas reciben floats/ints de Python (miles
    # por render); np.isnan cuesta ~1 µs por celda, `x != x` ~50 ns.
    if type(x) is float:
        return x != x
    if type(x) is int:
        return False
    if _is_missing(x):
        return True
    if isinstance(x, str):
        return False
    if np is not None:
        try:
            return bool(np.isnan(x))
        except (TypeError, ValueError):
            return False
    try:
        return x != x  # NaN trick
    except Exception:  # noqa: BLE001
        return False


def _swap_sep(s: str) -> str:
    # 1,234.5678 → 1.234,5678 (US → es-AR)
    return s.replace(",", "\x00").replace(".", ",").replace("\x00", ".")


def _miles_ok(ent: str) -> bool:
    """¿`ent` es un entero es-AR con puntos de miles bien formado? Primer grupo
    de 1 a 3 dígitos que no arranca en 0, los demás de exactamente 3."""
    g = ent.split(".")
    if not (1 <= len(g[0]) <= 3 and g[0].isdigit()) or g[0].startswith("0"):
        return False
    return all(len(x) == 3 and x.isdigit() for x in g[1:])


def parse_ar_num(s: Any, *, allow_negative: bool = True) -> "float | None":
    """Parsea un número es-AR a float (o None). Único parser de entrada de la app
    — reemplaza los ~5 `_num`/`_num_px` divergentes que parseaban distinto.

    Reglas es-AR (punto = miles, coma = decimal) con heurística para el caso
    ambiguo de sólo-puntos (decidir por la cantidad de dígitos tras el último):

        "1.234,56"  → 1234.56     "98,50" → 98.5        "20"    → 20.0
        "204.600"   → 204600.0    "11.75" → 11.75       "1.5"   → 1.5
        "1.000.000" → 1000000.0   "1.000" → 1000.0      "0.085" → 0.085

    Rechaza vacío, inf y nan. NO usar para fechas. El caso crítico es el precio
    OMS "204.600": antes `float("204.600")`=204,6 (sub-precio 1000×); acá → 204600.

    Lo mal formado se RECHAZA en vez de adivinarse (18/12): "1,234.5" (punto
    después de la coma: formato de EE.UU.) daba 1,2345; "1.234.56" (grupos que
    no son de 3) daba 123456; "+-5" daba 5. Y un entero que arranca en 0 no
    lleva puntos de miles: "0.085" es 0,085 (daba 85) y "0.500" es 0,5.
    """
    if _is_missing(s):
        return None
    s = str(s).strip().replace(" ", "").replace("\u00a0", "")
    neg = s.startswith("-")
    if s[:1] in ("+", "-"):
        s = s[1:]                                  # UN signo: "+-5" / "--5" no valen
    if not s or s[0] in "+-":
        return None
    if "," in s:                                   # coma decimal → puntos son miles
        ent, _, dec = s.partition(",")
        if "." in dec or ("." in ent and not _miles_ok(ent)):
            return None
        s = ent.replace(".", "") + "." + dec
    elif "." in s:                                 # sólo puntos: ¿miles o decimal?
        head, _, tail = s.rpartition(".")
        if s.count(".") > 1:
            if not _miles_ok(s):
                return None
            s = s.replace(".", "")                 # 1.000.000
        elif len(tail) == 3 and head.isdigit() and not head.startswith("0"):
            s = s.replace(".", "")                 # grupos de 3 → miles (204.600, 1.000)
        # si no, el punto queda como decimal (11.75, 1.5, 98.50, 0.085)
    try:
        v = float(s)
    except ValueError:
        return None
    if not math.isfinite(v):                       # rechaza inf/nan/1e999
        return None
    v = -v if neg else v
    return None if (not allow_negative and v < 0) else v


def fmt_pct(x: Any, decimals: int = 4) -> str:
    """0.4231 → '42,3100%'."""
    if _is_nan(x):
        return DASH
    try:
        return _swap_sep(f"{float(x) * 100:,.{decimals}f}") + "%"
    except (TypeError, ValueError):
        return DASH


def fmt_pct_pp(x: Any, decimals: int = 2) -> str:
    """100.0 → '100,00%' (the value is already a percentage point)."""
    if _is_nan(x):
        return DASH
    try:
        return _swap_sep(f"{float(x):,.{decimals}f}") + "%"
    except (TypeError, ValueError):
        return DASH


def fmt_num(x: Any, decimals: int = 4) -> str:
    """1234.5678 → '1.234,5678'."""
    if _is_nan(x):
        return DASH
    try:
        return _swap_sep(f"{float(x):,.{decimals}f}")
    except (TypeError, ValueError):
        return DASH


def fmt_px(x: Any, min_dec: int = 2, max_dec: int = 4) -> str:
    """Precio OPERADO (último, puntas, niveles del libro, precio de una orden)
    con los decimales que trae: `min_dec` como mínimo y hasta `max_dec` si el
    precio los tiene. 87.3 → '87,30'; 118.945 → '118,945'; 0.1234 → '0,1234'.

    Con 2 decimales fijos un precio en tick de 0,001 se mostraba redondeado
    (118,945 como 118,94 o 118,95) y el click en una punta del libro cargaba
    ESE redondeo en el ticket. Sólo para precios que vienen en su tick: un
    promedio (VWAP) o un precio convertido por FX siguen con `ar_num(2)`."""
    if _is_nan(x):
        return DASH
    try:
        v = round(float(x), max_dec)
    except (TypeError, ValueError):
        return DASH
    d = min_dec
    while d < max_dec and round(v, d) != v:
        d += 1
    return _swap_sep(f"{v:,.{d}f}")


def fmt_int(x: Any) -> str:
    if _is_nan(x):
        return DASH
    try:
        return _swap_sep(f"{int(x):,d}")
    except (TypeError, ValueError):
        return DASH


def fmt_money(x: Any, decimals: int = 2) -> str:
    """Same as fmt_num but with fewer decimals by default."""
    return fmt_num(x, decimals=decimals)


def fmt_date(d: Any) -> str:
    if _is_missing(d):
        return DASH
    if isinstance(d, datetime):
        return d.strftime("%d/%m/%Y")
    if isinstance(d, date):
        return d.strftime("%d/%m/%Y")
    if isinstance(d, str) and len(d) >= 10:           # ISO 'AAAA-MM-DD…' → DD/MM/AAAA
        try:
            return date.fromisoformat(d[:10]).strftime("%d/%m/%Y")
        except ValueError:
            pass
    return str(d)


def _ts_to_dt(ts: Any) -> Any:
    """Epoch-ms, epoch-s, ISO 'AAAA-MM-DDTHH:MM:SS[.fff][+tz]' o datetime →
    datetime en hora BA; None si no se puede interpretar."""
    if isinstance(ts, datetime):
        return ts.astimezone(TZ_BA) if ts.tzinfo else ts
    try:
        n = float(ts)
    except (TypeError, ValueError):
        s = str(ts).strip()
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        return d.astimezone(TZ_BA) if d.tzinfo else d
    if n <= 0:
        return None
    try:
        if n > 1e11:                                   # epoch en milisegundos
            n = n / 1000.0
        # tz-aware: con el server en UTC el naive mostraba la hora UTC (+3 h)
        return datetime.fromtimestamp(n, TZ_BA)
    except (OverflowError, OSError, ValueError):
        return None


def fmt_ts(ts: Any) -> str:
    """Epoch-ms / ISO / datetime → 'DD/MM HH:MM:SS'. Para Price Date (LA/CL)
    y los timestamps del audit del OMS."""
    if _is_missing(ts) or ts == "":
        return DASH
    d = _ts_to_dt(ts)
    if d is None:
        return str(ts)
    return d.strftime("%d/%m %H:%M:%S")


def fmt_hora(ts: Any) -> str:
    """Como ar_ts pero corto: 'HH:MM:SS' si es de HOY (BA), si no
    'DD/MM HH:MM'. Para columnas de hora angostas (blotter, 'last @')."""
    if _is_missing(ts) or ts == "":
        return DASH
    d = _ts_to_dt(ts)
    if d is None:
        return str(ts)
    if d.date() == hoy_ba():
        return d.strftime("%H:%M:%S")
    return d.strftime("%d/%m %H:%M")


def fmt_hum(x: Any) -> str:
    """1234567 → '1,2M'. Para volúmenes ($ efectivo / nominales)."""
    if _is_nan(x):
        return DASH
    try:
        n = float(x)
    except (TypeError, ValueError):
        return DASH
    a = abs(n)
    for div, suf in ((1e12, "B"), (1e9, "MM"), (1e6, "M"), (1e3, "k")):
        if a >= div:
            return _swap_sep(f"{n / div:,.1f}") + suf
    return _swap_sep(f"{n:,.0f}")


def var_cls(x: Any, eps: float = 0.005) -> str:
    """Clase de color de una variación en PUNTOS porcentuales: 'var-up' /
    'var-down' / '' (cero, ±medio centésimo, None, NaN). Para la celda Var % de
    Curvas / Mercado / Acciones (`.var-cell`)."""
    if _is_nan(x):
        return ""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return ""
    return "var-up" if v > eps else ("var-down" if v < -eps else "")


def var_w(x: Any, cap: float = 2.0) -> int:
    """Ancho (0-100, entero) de la barrita de magnitud de la celda Var %:
    |x| / `cap` con tope 100. `cap` en puntos porcentuales: 2 = un ±2 % llena
    la barra (bonos); 5 para acciones / CEDEARs. None / NaN / texto → 0."""
    if _is_nan(x) or cap <= 0:
        return 0
    try:
        v = abs(float(x))
    except (TypeError, ValueError):
        return 0
    return int(min(v / cap, 1.0) * 100.0 + 0.5)


JINJA_FILTERS = {
    "ar_pct": fmt_pct,
    "ar_pct_pp": fmt_pct_pp,
    "var_cls": var_cls,
    "var_w": var_w,
    "ar_num": fmt_num,
    "ar_px": fmt_px,
    "ar_int": fmt_int,
    "ar_money": fmt_money,
    "ar_date": fmt_date,
    "ar_ts": fmt_ts,
    "ar_hora": fmt_hora,
    "ar_hum": fmt_hum,
}
