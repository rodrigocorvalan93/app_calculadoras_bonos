"""YAS pricing service.

Ported from `OMSweb_app._ticket_numeric` and extended with:

- Per-tipo TNA convention table (returned alongside the value so the UI
  can render it next to the metric, e.g. "TNA (32/365)").
- Convention override: when the user supplies `freq_days` / `base_days`,
  those win over the auto-detected pair. Lets you sanity-check a number
  against a custom convention without touching `rentafija`.
- Applicable index value: CER / UVA / A3500 / TAMAR / BADLAR — whatever
  index drives the bond. Shown in a sidebar card so dollar-linked, UVA
  and dual TAMAR bonds tell you which series they're being scored
  against.
- Cashflow table (CPN dates + intereses + amortización + ajuste + total)
  returned as a list of plain rows so the template can render it 1816-style.

Thread-safety: `rentafija.Bono` instances in `especies` are singletons,
and `calcula_tirea` mutates `self.tirea`, `self.cashflow_cpn`,
`self.fecha_settlement`, etc. With 4-5 tabs computing different prices
for the same code in parallel they would clobber each other. We follow
the legacy pattern: per-code lock + `copy.copy()` of the bond object
before mutating it.

Convention table — first match wins. `cap32` is a non-linear formula
typical of dual TAMAR; the others use the standard `tir_a_tna`.

  VARIABLE_CAP + TAMAR             → 32/365  (cap32)
  VARIABLE  (BADLAR, TAMAR puro)   → 90/365  (linear)   ← user-requested
  ajuste contains "CER"            → 180/360 (linear)
  ajuste contains "A3500" (DLK)    → 90/360 corporativo · 90/365 soberano (linear)
  moneda == USD (hard-dollar)      → 180/360 (linear)
  default (LECAP / bullets ARS)    → días_remanentes/365 (linear)

Margen TNA: VARIABLE_CAP uses cap32 fórmula, VARIABLE uses TNA − bench/100
(both ported verbatim from rentafija.genera_ticket / commit 0106d25).
"""
from __future__ import annotations

import copy
import logging
import math
import threading
from collections import defaultdict
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from backend.locale_ar import hoy_ba
from . import bond_universe

logger = logging.getLogger("backend.pricing")

_bond_locks: Dict[str, threading.Lock] = defaultdict(threading.Lock)

NAN_METRICS: Dict[str, float] = {
    "tirea": float("nan"),
    "tna": float("nan"),
    "tna_1816": float("nan"),
    "tna_raw": float("nan"),
    "tem": float("nan"),
    "duration": float("nan"),
    "mduration": float("nan"),
    "convexity": float("nan"),
    "average_life": float("nan"),
    "paridad": float("nan"),
    "margen_tna": float("nan"),
    "precio_pct": float("nan"),
    "precio_clean_pct": float("nan"),
    "precio_mercado_pct": float("nan"),
    "precio": float("nan"),
    "precio_clean": float("nan"),
    "intereses_corridos": float("nan"),
    "dias_corridos": float("nan"),
    "dias_remanentes": float("nan"),
    "valor_residual": float("nan"),
    "valor_tecnico": float("nan"),
    # Spreads vs UST (sólo hard-dollar; NaN = no aplica / sin curva). Van acá
    # para que TODA salida de compute_metrics tenga la key (el template testea
    # NaN por x == x; una key ausente sería Undefined y "igual a sí misma").
    "g_spread_bps": float("nan"),
    "z_spread_bps": float("nan"),
}


def market_last_native(code: str, plazo: str = "24hs", usar_cierre: bool = False):
    """Last de pantalla convertido al basis PROPIO de la ficha `code`: el
    número que hay que tipear en ESA ficha para valuar al precio de mercado.

    Para un bono común es el last tal cual. Para la especie en PESOS (o la
    referencia clean) de un hard-dollar — AL30, GD30, BPOC7, los …O
    corporativos, CO32D — el ticker cotiza en ARS y el last crudo NO sirve
    como input de la ficha en dólares: se divide por el FX de la moneda de
    pago (MEP si USB, cable si USD). Y si la ficha cotiza CLEAN (GD30 y los
    …O con precio de Bloomberg: % del residual, sin intereses corridos) ese
    precio en dólares —DIRTY por 100 VN original, como todo ticker de BYMA—
    se pasa a su convención (`dirty_a_cotizacion`): hasta el 26/11 entraba
    crudo y GD30 a 62 daba TIR −35 % en vez del 3,4 % de GD30C. Sin FX vivo →
    None (mejor autofill vacío que un precio 1500× que el usuario no nota).
    `usar_cierre`: sin último, el cierre previo (add-in de Excel, alertas).
    Único punto compartido por los autofills de YAS y Comparador, el add-in
    y las alertas; la vista de Curvas hace la misma conversión por su lado
    (routes/curves.cp) y valúa con la ficha nativa."""
    from backend.services import fx as fx_svc
    from backend.services import marketdata_store
    from backend.services import symbols as syms

    snap = marketdata_store.get_store().get(syms.md_symbol(code, plazo))
    last = getattr(snap, "last", None) if snap is not None else None
    if last is None and usar_cierre and snap is not None:
        last = getattr(snap, "close", None)
    if last is None:
        return None
    if not es_especie_pesos(code):
        return float(last)
    meta = bond_meta(code) or {}
    px = fx_svc.normalize_price(last, "ARS", meta.get("moneda"), fx_svc.get_fx(plazo))
    if px is None:
        return None
    return dirty_a_cotizacion(code, px, settlement_date_str(plazo))


def es_especie_pesos(code: str) -> bool:
    """¿`code` es la especie en PESOS (o la referencia clean) de un bono
    hard-dollar? Ficha con Moneda USD/USB cuyo ticker BYMA cotiza en ARS: sin
    sufijo de pata (AL30, GD30, BPOC7, YM34O) o una RAÍZ que termina en C / D y
    tiene su pata con sufijo cargada (CO32D ↔ CO32DC: el ticker CO32D es el de
    pesos). Única definición: Curvas, el libro, el histórico, el autofill de
    YAS y el resolver de patas la usan."""
    meta = bond_meta(code)
    if not meta or meta.get("moneda") not in ("USD", "USB"):
        return False
    if code[-1:] not in ("C", "D"):
        return True
    return bond_universe.get(code + "C") is not None or bond_universe.get(code + "D") is not None


def dirty_a_cotizacion(code: str, px_dirty: Optional[float], settle: Optional[str] = None) -> Optional[float]:
    """Precio DIRTY por 100 VN ORIGINAL (como cotiza todo ticker de BYMA, ya en
    el dólar de la ficha) → precio en la convención de cotización de `code`.
    Una ficha DIRTY lo deja igual; una CLEAN (referencia tipo Bloomberg: % del
    valor residual, sin intereses corridos) = (dirty − corridos) ÷ residual.
    Corridos y residual no dependen del precio: salen del cache de métricas."""
    if px_dirty is None:
        return None
    if str((bond_meta(code) or {}).get("quote_price_cnv") or "").upper() != "CLEAN":
        return float(px_dirty)
    m = metrics_for_market_price(code, 100.0, settle) or {}
    ic, vr = m.get("intereses_corridos"), m.get("valor_residual")
    try:
        if ic is None or vr is None or not (ic == ic and vr == vr) or vr <= 0:
            return None
        return (float(px_dirty) - float(ic) * 100.0) / (float(vr) / 100.0)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _bond_obj_copy(code: str):
    obj = bond_universe.get(code)
    if obj is None:
        return None
    with _bond_locks[code]:
        return copy.copy(obj)


def refresh_floater_coupons() -> int:
    """Recomputa el cupón de TODOS los floaters (TAMAR/BADLAR) del universo
    desde `rentafija.inputs` fresco. El cupón se congela en `Bono.__init__` al
    importar especies; sin esto, tras `inputs.refresh()` un server de varios
    días seguía priceando floaters con la proyección del boot (ALTA de la
    auditoría). Muta el SINGLETON bajo el mismo lock per-code que usa
    `_bond_obj_copy`, así ninguna copia en vuelo se lleva un objeto a medio
    escribir. Llamar desde un thread (hace pandas), nunca en el event loop.
    Devuelve cuántos bonos recomputó."""
    n = 0
    for code in bond_universe.all_codes():
        meta = bond_meta(code) or {}
        if (meta.get("tipo_tasa_interes") or "").upper() not in ("VARIABLE", "VARIABLE_CAP"):
            continue
        obj = bond_universe.get(code)
        if obj is None or not hasattr(obj, "recalcula_cupon_variable"):
            continue
        try:
            with _bond_locks[code]:
                obj.recalcula_cupon_variable()
            n += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("[pricing] recalcula_cupon_variable(%s) falló: %s", code, exc)
    return n


def _safe_settle(settle: Optional[str]) -> Optional[str]:
    """Normaliza la fecha de liquidación a DD/MM/AAAA. Tolerante — doble red
    del add-in v15: DD/MM/AAAA, ISO, guiones, año corto (26 → 2026) y el
    SERIAL de Excel en texto ("46249": una celda con fecha real llega así
    desde Office). None si no parsea (el caller lo hace error VISIBLE — jamás
    valuar a otra fecha en silencio)."""
    if settle is None:
        return None
    s = str(settle).strip()
    if not s:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y"):
        try:
            return datetime.strptime(s, fmt).strftime("%d/%m/%Y")
        except ValueError:
            continue
    try:                                    # serial de Excel (base 30/12/1899)
        n = float(s.replace(",", "."))
        if 20000 <= n <= 80000:             # ~1954 … ~2119
            from datetime import timedelta
            return (date(1899, 12, 30) + timedelta(days=int(n))).strftime("%d/%m/%Y")
    except (TypeError, ValueError):
        pass
    return None


def settlement_date_str(plazo: str) -> Optional[str]:
    """Fecha de liquidación EXPLÍCITA de la pestaña: CI → hoy hábil, 24hs → t+1
    hábil (fecha BA). Antes 24hs devolvía None y compute_metrics caía al default
    de la ficha (`plazo_habitual_liquidacion`): para una ficha con habitual ≠ 1,
    la TIR de la tabla (y0) y el carry de TR/Escenario (que fuerzan t+1) usaban
    fechas de liquidación DISTINTAS → descomposición carry/compresión
    internamente inconsistente. Ahora 24hs es t+1 para todos, igual que opera
    BYMA. Plazos desconocidos siguen devolviendo None (default de la ficha)."""
    import dias_habiles

    # `liquidacion` y no `n_dias_laborales`: en una rueda sin liquidación (24/12)
    # nada liquida ese día, y el 24 hs de la rueda anterior tampoco (18/12).
    p = str(plazo).upper()
    if p == "CI":
        return dias_habiles.liquidacion(hoy_ba(), 0).strftime("%d/%m/%Y")
    if p == "24HS":
        return dias_habiles.liquidacion(hoy_ba(), 1).strftime("%d/%m/%Y")
    return None


# ── Index applicable values ──────────────────────────────────────────────


def _bench_pct(idx_name: Optional[str]) -> float:
    """Avg of the last 5 BCRA observations for TAMAR / BADLAR (in %)."""
    if not idx_name:
        return float("nan")
    import rentafija

    inp = rentafija.inputs
    try:
        if idx_name == "BADLAR":
            return float(inp.get("badlar", pd.DataFrame()).tail(5).get("BADLAR", pd.Series()).mean())
        if idx_name == "TAMAR":
            return float(inp.get("tamar", pd.DataFrame()).tail(5).get("TAMAR", pd.Series()).mean())
    except Exception:  # noqa: BLE001
        return float("nan")
    return float("nan")


def _bench_for(obj, idx_name: Optional[str]) -> float:
    """Benchmark (%) que pricea ESTA copia del bono: el override del usuario
    (`_bench_override`, YAS "TAMAR/BADLAR custom") si lo hay, si no el promedio
    de las últimas 5 observaciones del BCRA."""
    ov = getattr(obj, "_bench_override", None)
    if ov is not None:
        try:
            return float(ov)
        except (TypeError, ValueError):
            pass
    return _bench_pct(idx_name)


def _last_series_value(key: str, colname: str) -> Tuple[Optional[Any], float]:
    """Return (fecha, valor) of the most recent row of rentafija.inputs[key].

    Used to expose the CER, UVA and A3500 daily values right at the top
    of the YAS panel so the user can see what number is being applied
    behind a CER/UVA/DLK bond.
    """
    import rentafija

    df = rentafija.inputs.get(key)
    if df is None or len(df) == 0:
        return None, float("nan")
    try:
        last_idx = df.index[-1]
        last_val = float(df.iloc[-1][colname])
        return last_idx, last_val
    except Exception:  # noqa: BLE001
        return None, float("nan")


# ── FX aplicable a DLK (A3500 cierre vs mayorista intradía) ─────────────────
# Durante la rueda, el BCRA todavía no publicó el A3500 del día (sale a la
# tarde) y el mercado valúa los DLK contra el mayorista del día (SIOPEL).
# Regla: A3500 de HOY ya PUBLICADO por el BCRA → manda el cierre; si no, el
# intradía de HOY si existe; si no, el último publicado. Cacheado 2 s — las
# tablas de curvas lo consultan por fila. (El cache se instancia más abajo,
# junto a los otros: LockedTTLCache se importa diferido por un ciclo.)
#
# "Publicado" se decide con el backup BCRA en memoria (`historico`, lo que
# escribió indices.main()), NO con `rentafija.inputs['a3500']`: especies.py
# le inyecta al importarse una fila con la fecha de HOY (el SIOPEL del
# arranque, o el último cierre relabelado si MAE no responde — mecanismo del
# Streamlit legacy) y con eso la regla creía que el cierre del día ya estaba y
# los DLK se valuaban TODO el día contra ese número (desk 19/10). La fila
# inyectada se saca al cargar el universo (bond_universe._sanear_inyeccion_a3500).


def _coerce_date(x: Any) -> Optional[date]:
    """date / Timestamp / 'AAAA-MM-DD' → date (None si no se puede; NaT → None)."""
    if x is None:
        return None
    try:
        if x != x:                                 # pd.NaT / NaN: isinstance(NaT, datetime) es True
            return None
    except Exception:  # noqa: BLE001
        pass
    if isinstance(x, date) and not isinstance(x, datetime):
        return x
    if hasattr(x, "date"):
        try:
            return x.date()
        except Exception:  # noqa: BLE001
            return None
    try:
        return date.fromisoformat(str(x)[:10])
    except (TypeError, ValueError):
        return None


def _a3500_bcra() -> Tuple[Optional[date], float]:
    """(fecha, valor) del ÚLTIMO A3500 publicado por el BCRA según el backup
    en memoria (`historico.series_points`). Fuente de verdad para "¿ya está el
    A3500 de hoy?". Sin backup cargado → (None, nan) y el llamador cae a la
    serie de rentafija."""
    try:
        from backend.services import historico
        pts = historico.series_points("a3500").get("points") or []
        if pts:
            f, v = pts[-1]
            return _coerce_date(f), float(v)
    except Exception:  # noqa: BLE001
        pass
    return None, float("nan")


def a3500_aplicable() -> Dict[str, Any]:
    """{'value', 'fuente' ('A3500'|'SIOPEL'|'DLR/SPOT'), 'fecha', 'intradia'}."""
    def _compute() -> Dict[str, Any]:
        fecha, valor = _a3500_bcra()
        if fecha is None or not np.isfinite(valor):
            f_raw, valor = _last_series_value("a3500", "tca3500")     # sin backup: la serie
            fecha = _coerce_date(f_raw)
        out = {"value": valor if np.isfinite(valor) else float("nan"),
               "fuente": "A3500", "fecha": fecha, "intradia": False}
        from backend.config import settings
        if not settings.dlk_fx_intradia:
            return out
        # ¿El BCRA ya publicó el A3500 de HOY? → es el cierre oficial, manda.
        if fecha is not None and fecha >= hoy_ba():
            return out
        # Sábado / domingo / feriado: no hay rueda del mayorista ni A3500 del
        # día — el último publicado ES el aplicable. Sin esto el poller MAE
        # (corre 24×7) dejaba el SIOPEL del viernes como "intradía de hoy".
        if not _es_rueda_hoy():
            return out
        from backend.services import dolares
        intra = dolares.oficial_intradia_hoy()
        if intra is not None:
            return {"value": intra["last"], "fuente": intra["source"],
                    "fecha": None, "intradia": True}
        return out

    return _a3500_aplicable_cache.get_or_compute("v", _compute)


def _es_rueda_hoy() -> bool:
    """¿Hoy (BA) es día hábil en Argentina? Mismo calendario que rentafija
    (`dias_habiles`, con los feriados agregados a mano). Ante cualquier
    problema con el calendario, True (se comporta como siempre)."""
    try:
        import dias_habiles as dh
        hoy = hoy_ba()
        return dh.siguiente_dia_habil_ar(hoy) == hoy
    except Exception:  # noqa: BLE001
        return True


def aplicar_fx_dlk(obj: Any, code: str) -> Optional[float]:
    """Pone el override automático de FX (`_a3500_override`) en la COPIA de
    un DLK que no lo tiene todavía — lo mismo que hace compute_metrics — para
    los caminos que toman `_bond_obj_copy` a secas (Total Return / Escenario,
    TR realizado, perfil de vencimientos): sin esto priceaban los flujos
    contra la serie mientras la TIR de entrada venía del SIOPEL. Devuelve el
    FX aplicado o None (no es DLK, ya tenía override, o no corresponde)."""
    if obj is None or getattr(obj, "_a3500_override", None) is not None:
        return None
    if _bond_index_kind(code) != "a3500":
        return None
    auto = _dlk_fx_auto()
    if auto is not None:
        obj._a3500_override = auto
    return auto


def _dlk_fx_auto() -> Optional[float]:
    """Override automático para un DLK sin TC custom: el FX que corresponde
    aplicar HOY cuando difiere del último de `rentafija.inputs['a3500']` —
    el mayorista intradía mientras el A3500 del día no está publicado, o el
    publicado cuando la serie de rentafija todavía no lo tiene (inyección de
    especies al arrancar; el BCRA publicó y `inputs.refresh()` aún no corrió).
    None = la serie ya coincide: sin override, el comportamiento de siempre."""
    a = a3500_aplicable()
    v = a.get("value")
    if v is None or v != v:
        return None
    if a.get("intradia"):
        return float(v)
    _, serie = _last_series_value("a3500", "tca3500")
    if not np.isfinite(serie) or abs(float(serie) - float(v)) > 1e-9:
        return float(v)
    return None


def _indice_de_liquidacion(obj, key_obs: str, key_proy: str, proyectado: bool):
    """(fecha, valor, lag, estimado) del CER / UVA que rentafija aplica a los flujos
    futuros: el de la liquidación corrida por el lag de la ficha (días
    hábiles). Misma búsqueda que `generate_cashflows`: serie observada y, si
    la fecha todavía no está (o la ficha es PROYECTADO), la completa;
    `estimado` = el BCRA todavía no publicó esa fecha. None si
    el bono todavía no se valuó o falta el dato. Sólo lectura, µs."""
    import rentafija

    settle = getattr(obj, "fecha_settlement", None)
    lag = getattr(obj, "dias_lag_ajuste", None)
    if settle is None or lag is None:
        return None
    try:
        f = rentafija.n_dias_laborales(settle, int(lag))
        col = "CER" if "CER" in key_obs.upper() else "UVA"
        obs = rentafija.inputs.get(key_obs)
        publicado = obs is not None and f in obs.index
        # UVA sin publicar: el MISMO número que usó generate_cashflows
        # (`rentafija.uva_sin_publicar`, lo deja en la copia).
        if col == "UVA" and not proyectado and not publicado:
            if getattr(obj, "_indice_override", None) is not None:
                # Con UVA a mano la copia guarda el override en
                # `ajuste_liquidacion`: el valor "de la app" se recalcula.
                v = float(rentafija.uva_sin_publicar(f))
                if np.isfinite(v):
                    return f, v, int(lag), True
            elif getattr(obj, "fecha_ajuste_liquidacion", None) == f:
                v = float(getattr(obj, "ajuste_liquidacion", float("nan")))
                if np.isfinite(v):
                    return f, v, int(lag), True
        for key in ((key_proy,) if proyectado else (key_obs, key_proy)):
            df = rentafija.inputs.get(key)
            if df is not None and f in df.index:
                v = float(df.loc[f, col])
                if np.isfinite(v):
                    return f, v, int(lag), not publicado
    except Exception:  # noqa: BLE001
        return None
    return None


def index_applied(obj) -> Dict[str, Any]:
    """Identifies the index that prices this bond and returns its current value.

    Output schema:
      kind: "CER" | "UVA" | "FX" | "BENCH" | None
      label: human-readable label for the value card
      value: numeric (CER index, UVA, FX in ARS/USD, or rate in %)
      value_fmt_hint: "decimal" or "percent" (controls template formatter)
      fecha: date of the observation (None if N/A)
    """
    ajuste = (getattr(obj, "ajuste_sobre_capital", "") or "").upper()
    moneda = (getattr(obj, "moneda", "") or "").upper()
    tipo = (getattr(obj, "tipo_tasa_interes", "") or "").upper()
    idx = (getattr(obj, "index", "") or "").upper()

    out = {"kind": None, "label": "", "value": float("nan"), "value_fmt_hint": "decimal", "fecha": None}

    if "CER" in ajuste or "UVA" in ajuste:
        kind = "CER" if "CER" in ajuste else "UVA"
        proy = "cer_proyectado" if kind == "CER" else "uva_proyectado"
        # Último publicado (lo de siempre) …
        fecha, val = _last_series_value(kind, kind)
        if not np.isfinite(val) or fecha is None:
            fecha, val = _last_series_value(proy, kind)
        out.update({"kind": kind, "label": f"{kind} aplicable", "value": val,
                    "value_fmt_hint": "decimal", "fecha": fecha})
        # … pero el card muestra el índice que REALMENTE valuó el bono: el de
        # la liquidación con el lag de la ficha (NZC3O: el card decía el UVA
        # de hoy y el cashflow usaba el de 5 ruedas atrás). Y al lado el
        # índice INICIAL (emisión con su lag), el denominador del ajuste.
        apl = _indice_de_liquidacion(obj, kind, proy, "PROYECTADO" in ajuste)
        if apl is not None:
            out.update({"value": apl[1], "fecha": apl[0], "lag": apl[2], "estimado": apl[3],
                        "ultimo": val, "ultimo_fecha": fecha})
        # Índice a mano (YAS): el card muestra el nivel que REALMENTE ajustó
        # los flujos (`_indice_override`, sólo fichas no proyectadas) y `auto`
        # guarda el que habría usado la app. `editable` / `param` le dicen al
        # editor de YAS qué override manda esta ficha.
        proyectado = "PROYECTADO" in ajuste
        out.update({"editable": not proyectado, "param": "idx", "custom": False})
        ov = getattr(obj, "_indice_override", None)
        if ov is not None and not proyectado:
            # `auto_estimado`: el valor "de la app" no está publicado para esa
            # fecha (en CER rentafija no valúa sin el dato: es la proyección).
            out.update({"auto": out["value"] if apl is not None else float("nan"),
                        "auto_estimado": bool(apl[3]) if apl is not None else True,
                        "value": float(ov), "custom": True,
                        "estimado": False, "label": f"{kind} aplicable (custom)"})
            # En las ~10 ruedas antes de un pago, el próximo cupón ya tiene su
            # índice PUBLICADO: el valor a mano no lo toca, ni a los intereses
            # corridos ni al valor técnico (rentafija los ajusta con el índice
            # de ese cupón). El precio se mueve sólo por los flujos de después.
            try:
                import rentafija
                prox, lag_cpn = getattr(obj, "proximo_cupon", None), getattr(obj, "dias_lag_ajuste", None)
                obs = rentafija.inputs.get(kind)
                if prox is not None and lag_cpn is not None and obs is not None:
                    out["prox_publicado"] = bool(rentafija.n_dias_laborales(prox, int(lag_cpn)) in obs.index)
            except Exception:  # noqa: BLE001 — sólo informa
                pass
        base = getattr(obj, "ajuste_base", None)
        f_base = getattr(obj, "fecha_cer_base" if kind == "CER" else "fecha_uva_base", None)
        try:
            base = float(base)
        except (TypeError, ValueError):
            base = float("nan")
        if np.isfinite(base) and f_base is not None:
            out.update({"base": base, "base_fecha": f_base, "base_label": f"{kind} inicial",
                        "base_lag": getattr(obj, "dias_lag_ajuste_base", None)})
        return out

    if "A3500" in ajuste or moneda == "DLK":
        # TC custom del usuario (YAS): el card debe mostrar el FX que REALMENTE
        # priceó los flujos, no el último de la serie — antes las cuentas
        # usaban el override pero el card seguía mostrando el cierre oficial.
        # El override sólo entra a los flujos de las fichas "A3500" a secas
        # (rentafija no lo lee en "A3500 PROYECTADO"): ahí no es editable.
        editable = ajuste == "A3500"
        ov = getattr(obj, "_a3500_override", None)
        if ov is not None and getattr(obj, "_a3500_custom", False):
            out.update({"kind": "FX", "label": "FX A3500 aplicable (TC custom)",
                        "value": float(ov), "value_fmt_hint": "decimal", "fecha": None,
                        "editable": editable, "param": "fx", "custom": True,
                        "auto": a3500_aplicable().get("value")})
            return out
        a = a3500_aplicable()
        label = ("FX aplicable — mayorista intradía (" + a["fuente"] + ")"
                 if a.get("intradia") else "FX A3500 aplicable (cierre)")
        out.update({"kind": "FX", "label": label, "value": a["value"],
                    "value_fmt_hint": "decimal", "fecha": a.get("fecha"),
                    "editable": editable, "param": "fx", "custom": False,
                    "intradia": bool(a.get("intradia")), "fuente": a.get("fuente")})
        return out

    if tipo in ("VARIABLE", "VARIABLE_CAP") and idx in ("TAMAR", "BADLAR"):
        # Tasa custom del usuario (YAS): el card muestra el nivel que REALMENTE
        # priceó el cupón y el margen, no el promedio de la serie.
        ov = getattr(obj, "_bench_override", None)
        if ov is not None:
            out.update({"kind": "BENCH", "label": f"{idx} aplicable (custom)", "value": float(ov),
                        "value_fmt_hint": "percent_pp", "fecha": None,
                        "editable": True, "param": "bench", "custom": True,
                        "auto": _bench_pct(idx)})
            return out
        bench = _bench_pct(idx)
        out.update({"kind": "BENCH", "label": f"{idx} aplicable (avg 5d)", "value": bench, "value_fmt_hint": "percent_pp", "fecha": None,
                    "editable": True, "param": "bench", "custom": False})
        return out

    return out


# ── TNA convention table ─────────────────────────────────────────────────


def _is_hard_dollar(obj) -> bool:
    """A bond whose cashflows are in hard USD → 180/360 TNA, *regardless of
    which dollar leg it's quoted/settled in*.

    `Moneda` now encodes the FX quote leg (USD = cable, USB = MEP), so we
    can't key hard-dollar off `moneda == "USD"` alone — a USB (MEP) bond,
    or a hard-dollar bond quoted in pesos, is still USD-cashflow and must
    keep 180/360. Detect from the leg currency OR the classification /
    industria. Safe to be broad: the CER / UVA / A3500 / VARIABLE branches
    run *before* this one, so DLK and ARS-rate bonds never reach it.
    """
    moneda = (getattr(obj, "moneda", "") or "").upper()
    if moneda in ("USD", "USB"):
        return True
    clas = (getattr(obj, "clasificacion", "") or "").upper()
    ind = (getattr(obj, "industria", "") or "").upper()
    return "HARD DOLAR" in clas or "USD" in ind


def tna_convention(
    obj,
    freq_override: Optional[int] = None,
    base_override: Optional[int] = None,
) -> Tuple[str, Optional[int], Optional[int], str]:
    """Returns (label, freq_days, base_days, formula).

    `formula` is "cap32" for VARIABLE_CAP+TAMAR (capitalized every 32 days)
    and "linear" for the regular `tir_a_tna(tirea, freq, base)` family.
    When the user passes `freq_override` and `base_override` we always
    use `linear` with those values (lets you sanity-check vs an
    alternative convention without touching rentafija).
    """
    if freq_override and base_override:
        return f"{int(freq_override)}/{int(base_override)} custom", int(freq_override), int(base_override), "linear"

    tipo = (getattr(obj, "tipo_tasa_interes", "") or "").upper()
    idx = (getattr(obj, "index", "") or "").upper()
    ajuste = (getattr(obj, "ajuste_sobre_capital", "") or "").upper()

    if tipo == "VARIABLE_CAP" and idx == "TAMAR":
        return "32/365 cap", 32, 365, "cap32"
    if tipo == "VARIABLE":
        return "90/365", 90, 365, "linear"
    # Pedido del desk (08/09): la reexpresión TIR→TNA de CER y UVA va en
    # base 360 (como los DLK corporativos y el hard-dollar). El devengamiento
    # del cashflow del bono NO cambia — sólo la reexpresión/label de TNA.
    if "CER" in ajuste:
        return "180/360", 180, 360, "linear"
    if "UVA" in ajuste:
        return "180/360", 180, 360, "linear"
    if "A3500" in ajuste:
        # El mercado cotiza los DLK corporativos en 90/360 (aunque el cupón
        # devengue actual/360); los soberanos se mantienen en 90/365.
        clas = (getattr(obj, "clasificacion", "") or "").upper()
        if "CORPORATIVO" in clas:
            return "90/360", 90, 360, "linear"
        return "90/365", 90, 365, "linear"
    if _is_hard_dollar(obj):
        return "180/360", 180, 360, "linear"

    dias = getattr(obj, "dias_remanentes", None)
    if dias and dias > 0:
        return f"{int(dias)}/365", int(dias), 365, "linear"
    return "—", None, None, "linear"


def tna_from_tirea(
    obj,
    tirea: float,
    freq_override: Optional[int] = None,
    base_override: Optional[int] = None,
) -> Tuple[float, str]:
    """Apply the convention from `tna_convention` to convert TIREA → TNA.

    Returns (tna, label). The label is meant to live next to the metric
    title in the UI ("TNA (32/365)" etc.).
    """
    if not np.isfinite(tirea):
        return float("nan"), "—"
    label, freq, base, formula = tna_convention(obj, freq_override, base_override)
    if formula == "cap32":
        return ((1.0 + tirea) ** (32.0 / 365.0) - 1.0) * (365.0 / 32.0), label
    if freq and base:
        try:
            return ((1.0 + tirea) ** (freq / base) - 1.0) * (base / freq), label
        except Exception:  # noqa: BLE001
            return float("nan"), label
    return float(getattr(obj, "tna", np.nan)), label


# Convención 1816 (string de su API) → (freq_días, base_días, fórmula). Es una
# REEXPRESIÓN de la TEA/TIR (no recalcula el bono): la TEA es invariante a la
# convención, sólo cambia cómo se anualiza linealmente. Se usa para mostrar,
# al lado de NUESTRA TNA, la que reportaría 1816 — puro contraste, no toca
# nada del cálculo ni del default del desk.
_CONV_1816_PARSE: Dict[str, Tuple[int, int, str]] = {
    "30-360": (30, 360, "linear"), "90-360": (90, 360, "linear"),
    "180-360": (180, 360, "linear"), "90-365": (90, 365, "linear"),
    "180-365": (180, 365, "linear"), "32-365": (32, 365, "cap32"),
}


def _sens_desde_cashflows(obj, tirea: float, completo: bool = True) -> tuple:
    """(Macaulay, modificada, convexidad, average life) con `obj.cashflow_cpn`
    YA generado (por calcula_tirea o calcula_precio, con el mismo settle): UNA
    pasada (`rentafija.sensibilidades_de_flujos`), sin volver a generar los
    flujos. La duration sale bit a bit igual a rentafija.Bono.calcula_duration;
    MD y convexidad son respecto de la TIREA (ΔP/P ≈ −MD·Δy + ½·C·Δy²). Sólo
    LEE el frame (lo comparten las copias del memo de flujos). `completo=False`
    = sólo duration y MD (convexidad y average life en NaN): el camino de las
    filas de Curvas / Mercado, que no las muestran."""
    import rentafija

    cf = obj.cashflow_cpn[obj.cashflow_cpn["Fechas"] > obj.fecha_settlement]
    d, md, cx, al = rentafija.sensibilidades_de_flujos(cf, obj.fecha_settlement, tirea, completo)
    obj.duration, obj.modified_duration = d, md
    if completo:
        obj.convexity, obj.average_life = cx, al
    return d, md, cx, al


def _duration_desde_cashflows(obj, tirea: float) -> float:
    """Duration de Macaulay con los flujos ya generados (ver `_sens_desde_cashflows`)."""
    return _sens_desde_cashflows(obj, tirea, completo=False)[0]


def tna_bajo_conv_1816(obj, tirea: float, conv: Optional[str]) -> float:
    """TNA que 1816 reportaría para `obj` bajo su convención `conv` (string de
    su API: "180-360", "plazo-rem", …), reexpresando NUESTRA TIREA. NaN si no
    hay convención o TIREA. No recalcula el bono — sólo anualiza."""
    if not conv or not np.isfinite(tirea):
        return float("nan")
    if conv == "plazo-rem":                       # días remanentes / 365
        d = getattr(obj, "dias_remanentes", None)
        if not d or d <= 0:
            return float("nan")
        return ((1.0 + tirea) ** (d / 365.0) - 1.0) * (365.0 / d)
    fb = _CONV_1816_PARSE.get(conv)
    if not fb:
        return float("nan")
    freq, base, formula = fb
    if formula == "cap32":                         # TAMAR/duales: capitalizada c/32d
        return ((1.0 + tirea) ** (32.0 / 365.0) - 1.0) * (365.0 / 32.0)
    return ((1.0 + tirea) ** (freq / base) - 1.0) * (base / freq)


def _tna_fuera_de_rango(periodos: float) -> str:
    from backend.locale_ar import fmt_num
    return ("La TNA no puede ser menor o igual a -" + fmt_num(periodos * 100.0, 2)
            + " % con esta convención: no hay TIREA que la represente.")


def tirea_from_tna(
    obj,
    tna: float,
    freq_override: Optional[int] = None,
    base_override: Optional[int] = None,
) -> float:
    """Inverse of `tna_from_tirea` for use in mode=tna / mode=margen."""
    if not np.isfinite(tna):
        return float("nan")
    _label, freq, base, formula = tna_convention(obj, freq_override, base_override)
    # Una TNA por debajo de −(períodos por año) × 100 % deja el factor por
    # período en cero o negativo: no existe TIREA para eso. Antes el cuadrado de
    # un factor negativo daba una TIREA POSITIVA (180/360 con TNA −500 %:
    # (1 − 2,5)² − 1 = +125 %) y la pantalla mostraba un precio (18/12).
    if formula == "cap32":
        if tna * (32.0 / 365.0) + 1.0 <= 0:
            raise ValueError(_tna_fuera_de_rango(365.0 / 32.0))
        return (tna * (32.0 / 365.0) + 1.0) ** (365.0 / 32.0) - 1.0
    if freq and base:
        try:
            m = base / freq
            if 1.0 + tna / m <= 0:
                raise ValueError(_tna_fuera_de_rango(m))
            return (1.0 + tna / m) ** m - 1.0
        except ValueError:
            raise
        except Exception:  # noqa: BLE001
            return float("nan")
    # Fall back to rentafija convention if we can't pin freq/base.
    from utils import tna_a_tir

    cnv = (
        (obj.vencimiento - obj.fecha_settlement).days
        if getattr(obj, "cnv_tna", None) == "plazo remanente"
        else getattr(obj, "cnv_tna", 365)
    )
    return float(tna_a_tir(tna, int(cnv), int(getattr(obj, "convencion_base", 365))))


# ── Bond meta + cashflows ────────────────────────────────────────────────


_meta_cache: Dict[str, Dict[str, Any]] = {}

# Especies hermanas del mismo bono hard-dollar. Los tickers no siempre
# comparten raíz (BPOC7 ↔ BPC7D), así que el join es por datos de la ficha:
# ISIN + vencimiento + cupón — el ISIN solo NO alcanza porque especies.py
# arrastra ISINs copy-pasteados entre series (GD29/GD30, BPOA8/BPOB8,
# VISTAA 33/38 comparten ISIN en la data); vencimiento y cupón separan a las
# series reales sin separar jamás a las especies del mismo bono. El único
# grupo que sigue pegado (BPOA8/BPOB8: todo idéntico) se desempata por
# similitud de ticker (BPOA8 ↔ BPA8D comparten el "A8").
_siblings_map: Optional[Dict[tuple, List[str]]] = None
_siblings_lock = threading.Lock()


def _dollar_group_key(obj) -> Optional[tuple]:
    isin = getattr(obj, "isin", None)
    if not isin:
        return None
    return (str(isin), str(getattr(obj, "vencimiento", None)),
            str(getattr(obj, "cupon_spread", None)))


def _dollar_siblings_map() -> Dict[tuple, List[str]]:
    """(isin, vto, cupón) → códigos de las especies hard-dollar (Moneda
    USD/USB) de ese bono. Se arma una vez (el universo es estático)."""
    global _siblings_map
    if _siblings_map is not None:
        return _siblings_map
    with _siblings_lock:
        if _siblings_map is not None:
            return _siblings_map
        bond_universe.ensure_loaded()
        grupos: Dict[tuple, List[str]] = {}
        for c in bond_universe.all_codes():
            obj = bond_universe.get(c)
            if obj is None or getattr(obj, "moneda", "") not in ("USD", "USB"):
                continue
            key = _dollar_group_key(obj)
            if key is not None:
                grupos.setdefault(key, []).append(c)
        _siblings_map = grupos
        return grupos


def dollar_siblings(code: str) -> List[str]:
    """Códigos de las OTRAS especies del mismo bono hard-dollar (join por
    ISIN+vto+cupón); [] si no es hard-dollar o no tiene ISIN."""
    obj = bond_universe.get(code)
    key = _dollar_group_key(obj) if obj is not None else None
    if key is None:
        return []
    return [c for c in _dollar_siblings_map().get(key, []) if c != code]


def _mas_parecido(code: str, cands: List[str]) -> str:
    """Entre especies candidatas, la de ticker más parecido a `code` (resuelve
    BPOA8 → BPA8D vs BPB8D cuando la ficha no distingue). Determinístico."""
    from difflib import SequenceMatcher
    return max(cands, key=lambda c: (SequenceMatcher(None, code, c).ratio(), -len(c), c))


def native_dollar_code(code: str) -> Optional[str]:
    """Especie NATIVA en dólares (…D MEP / …C cable, ficha DIRTY) del mismo
    bono, para la especie en pesos / referencia clean de un hard-dollar:
    AL30 → AL30D, GD30 → GD30C, BPOC7 → BPC7D. La preferencia sigue la
    moneda de pago de la ficha (USB → MEP primero, USD → cable primero).
    None si `code` ya es la nativa, no es hard-dollar, o no hay hermana."""
    meta = bond_meta(code)
    if not es_especie_pesos(code):
        return None
    sib = dollar_siblings(code)
    pref = ("D", "C") if meta.get("moneda") == "USB" else ("C", "D")
    for suf in pref:
        cands = [c for c in sib if c.endswith(suf)]
        if cands:
            return _mas_parecido(code, cands)
    return None


def pesos_sibling_code(code: str) -> Optional[str]:
    """Especie en PESOS (sin sufijo C/D, ticker BYMA real — sin espacios) del
    mismo bono hard-dollar: AL30D → AL30, BPC7D → BPOC7. Para resolver la
    pata ARS cuando la raíz del ticker difiere. None si no hay."""
    cands = [c for c in dollar_siblings(code)
             if es_especie_pesos(c) and " " not in c]
    if not cands:
        return None
    return _mas_parecido(code[:-1] if code[-1:] in ("C", "D") else code, cands)


def bond_meta(code: str) -> Dict[str, Any]:
    """Metadata estática del bono (no cambia en runtime). Memoizada: en curvas
    anchas se llama 1×/fila/refresh y rearmar 16 getattr cada vez era puro
    overhead. Los callers NO deben mutar el dict — el hot path copia con
    `dict(meta)`; si hace falta modificar, copiar primero."""
    cached = _meta_cache.get(code)
    if cached is not None:
        return cached
    obj = bond_universe.get(code)
    if obj is None:
        return {}
    meta = {
        "codigo": getattr(obj, "codigo", code),
        "nombre": getattr(obj, "nombre_security", code),
        "moneda": getattr(obj, "moneda", ""),
        "vencimiento": getattr(obj, "vencimiento", None),
        "emision": getattr(obj, "emision", None),
        "tipo_tasa_interes": getattr(obj, "tipo_tasa_interes", ""),
        "index": getattr(obj, "index", "") or "",
        "ajuste_sobre_capital": getattr(obj, "ajuste_sobre_capital", "") or "",
        "callable": getattr(obj, "callable", False),
        "calificacion": getattr(obj, "calificacion", ""),
        "industria": getattr(obj, "industria", "") or "",
        "clasificacion": getattr(obj, "clasificacion", "") or "",
        "frecuencia": getattr(obj, "frecuencia_pago_cupon", ""),
        "convencion_base": getattr(obj, "convencion_base", ""),
        "quote_price_cnv": getattr(obj, "quote_price_cnv", ""),
        "cupon_spread": getattr(obj, "cupon_spread", ""),
        "tipo_amortizacion": getattr(obj, "tipo_amortizacion", ""),
        "legislacion": getattr(obj, "legislacion", ""),
        # Ficha del instrumento de YAS (22/10): todo estático, se arma UNA vez
        # por código (este dict es memoizado) — cero costo en el recompute.
        "convencion_devengamiento": getattr(obj, "convencion_devengamiento", "") or "",
        "cupon_label": _cupon_label(obj),
        "amort_cuotas": 0,
        "amort_desde": None,
        "tipo_call": getattr(obj, "tipo_call", None) or None,
        "fecha_call": _fecha_call(obj),
        "call_rows": _call_rows(getattr(obj, "precio_call", None)),
    }
    try:
        am = getattr(obj, "amortizacion", None)
        fc = getattr(obj, "fechas_cupon", None) or []
        if am is not None and len(am) == len(fc):
            idx = [i for i, a in enumerate(am) if float(a) > 0]
            meta["amort_cuotas"] = len(idx)
            meta["amort_desde"] = fc[idx[0]] if idx else None
    except Exception:  # noqa: BLE001 — ficha rara: la celda queda sin detalle
        pass
    _meta_cache[code] = meta
    return meta


def _cupon_label(obj) -> str:
    """Cupón de la ficha en una línea: '7,75 %', '0,125 → 5,00 % step-up',
    'TAMAR + 2,00 %' (floater). Vacío si la ficha no lo trae."""
    from backend.locale_ar import fmt_num

    cs = getattr(obj, "cupon_spread", None)
    tipo = (getattr(obj, "tipo_tasa_interes", "") or "").upper()
    idx = getattr(obj, "index", None) or ""
    try:
        if cs is None:
            return ""
        if isinstance(cs, (list, tuple)):
            vals = [float(v) for v in cs if v is not None]
            if not vals:
                return ""
            if len(set(vals)) == 1:
                return f"{fmt_num(vals[0], 3).rstrip('0').rstrip(',')} %"
            lo, hi = vals[0], vals[-1]
            return f"{fmt_num(lo, 3).rstrip('0').rstrip(',')} → {fmt_num(hi, 2)} % step-up"
        v = float(cs)
        if tipo in ("VARIABLE", "VARIABLE_CAP") and idx:
            return f"{idx} + {fmt_num(v, 2)} %"
        return f"{fmt_num(v, 3).rstrip('0').rstrip(',')} %"
    except (TypeError, ValueError):
        return str(cs)


def _fecha_call(obj):
    f = getattr(obj, "fecha_call", None)
    if f is None:
        return None
    try:
        return f.date() if isinstance(f, datetime) else f
    except Exception:  # noqa: BLE001
        return None


def _call_rows(precio_call) -> List[Dict[str, Any]]:
    """Cronograma de rescate tal como está cargado en la ficha (`Precio Call`):
    un dict {ventana: precio} → filas {ventana, precio (fracción → % VN) |
    texto}. Un número solo → una fila sin ventana. No se derivan fechas ni se
    asume 100: lo que la ficha no trae queda como 'No disponible' (desk 30/10)."""
    rows: List[Dict[str, Any]] = []
    if precio_call is None:
        return rows
    items = precio_call.items() if isinstance(precio_call, dict) else [("", precio_call)]
    for ventana, v in items:
        row: Dict[str, Any] = {"ventana": str(ventana), "precio": None, "texto": ""}
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            row["precio"] = float(v) * 100.0 if float(v) < 5 else float(v)   # 1.03875 → 103,875 % VN
        elif v is not None:
            row["texto"] = str(v)
        rows.append(row)
    return rows


def _cashflows_from_obj(obj, limit: int = 40) -> List[Dict[str, Any]]:
    """Return the per-coupon cashflow as a list of dicts.

    Uses `obj.cashflow_cpn` (post-settlement), capped at `limit` rows so
    we don't dump 100 lines for high-coupon-count bonds. We also expose
    the payment date (`cashflow_pmt`) so the template can show both.
    """
    cpn = getattr(obj, "cashflow_cpn", None)
    pmt = getattr(obj, "cashflow_pmt", None)
    if cpn is None or len(cpn) == 0:
        return []
    rows: List[Dict[str, Any]] = []
    try:
        cpn_iter = cpn.head(limit).reset_index(drop=True)
        pmt_iter = pmt.head(limit).reset_index(drop=True) if pmt is not None else None
        for i, row in cpn_iter.iterrows():
            pmt_date = None
            if pmt_iter is not None and i < len(pmt_iter):
                try:
                    pmt_date = pmt_iter.iloc[i]["Fechas"]
                except Exception:  # noqa: BLE001
                    pmt_date = None
            rows.append(
                {
                    "fecha_cpn": row.get("Fechas"),
                    "fecha_pmt": pmt_date,
                    "intereses": float(row.get("Intereses", float("nan"))),
                    "amortizacion": float(row.get("Amortización", float("nan"))),
                    "ajuste": float(row.get("Ajuste", float("nan"))),
                    "total": float(row.get("Total", float("nan"))),
                }
            )
    except Exception:  # noqa: BLE001
        logger.exception("[pricing] cashflow extraction failed")
        return []
    return rows


def cashflow_table(code: str, settle: Optional[str] = None,
                   alcance: str = "pendientes") -> Dict[str, Any]:
    """Cuadro de flujos de la ficha (add-in `=OMS.CASHFLOW`): las MISMAS filas
    y unidades que el Cashflows del YAS, sin pricear (no hace falta precio).

    `alcance`: "pendientes" = flujos con fecha de cupón posterior a la
    liquidación (`cashflow_cpn`, lo que queda por cobrar); "todos" = el
    cronograma completo, pagados incluidos (`cashflow_cpn_full`). Cada fila
    trae la fecha de cupón y la fecha hábil de pago (`FechaPago`, la misma
    fila de `cashflow_pmt`): el add-in elige cuál va primero. Unidades por
    100 VN: Intereses y Amortización nominales, Ajuste = factor del índice
    (1,0 sin ajuste; CER/UVA/A3500 aplicable al cupón), Total = (int + amort)
    × ajuste / 100 = fracción del VN que entra (0,0824 = 8,24 % VN). Flujos
    memoizados por `_flujos_de` (µs en hit); los frames se LEEN, nunca se
    mutan (están compartidos entre copias). DLK: mismo FX aplicable que
    compute_metrics (`aplicar_fx_dlk`)."""
    out: Dict[str, Any] = {"codigo": code, "error": None, "settle": None, "alcance": alcance, "rows": []}
    obj = _bond_obj_copy(code)
    if obj is None:
        out["error"] = f"Bono '{code}' no encontrado."
        return out
    canonical = _safe_settle(settle)
    if settle and str(settle).strip() and canonical is None:
        out["error"] = f"Fecha de liquidación inválida: {settle!r}. Usá DD/MM/AAAA."
        return out
    if alcance not in ("pendientes", "todos"):
        out["error"] = f"Alcance inválido: {alcance!r} (pendientes | todos)"
        return out
    try:
        aplicar_fx_dlk(obj, code)
        if not _flujos_de(obj, code, canonical, memo=True):
            obj.generate_cashflows(canonical)
        out["settle"] = getattr(obj, "fecha_settlement", None)      # datetime: el caller formatea
        cf = obj.cashflow_cpn_full if alcance == "todos" else obj.cashflow_cpn
        cols = ("Fechas", "FechaPago", "Intereses", "Amortización", "Ajuste", "Total")
        rows: List[Dict[str, Any]] = []
        for f_cpn, f_pmt, i, a, aj, t in zip(*(cf[c].tolist() for c in cols)):
            rows.append({"fecha_cpn": f_cpn, "fecha_pmt": f_pmt,
                         "intereses": float(i), "amortizacion": float(a),
                         "ajuste": float(aj), "total": float(t)})
        out["rows"] = rows
    except Exception as exc:  # noqa: BLE001 — bono vencido / ficha rara: error visible
        logger.debug("[pricing] cashflow_table(%s) falló: %s", code, exc)
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


# ── Main entry point ─────────────────────────────────────────────────────


def _aplicar_overrides(obj: Any, code: str, fx_override: Optional[float] = None,
                       bench_override: Optional[float] = None,
                       idx_override: Optional[float] = None,
                       auto_fx: bool = True) -> Tuple[bool, bool, bool]:
    """Pone sobre la COPIA per-request los what-if de la ficha y devuelve
    (fx_custom, bench_custom, idx_custom). Único punto: `compute_metrics`,
    `tr_puntual` y `contexto_valuacion` tienen que valuar con LOS MISMOS
    overrides. Nunca muta `rentafija.inputs` ni el singleton.

    - FX (DLK / A3500): `fx_override` del usuario (`_a3500_custom` hace que el
      card muestre ESE valor); sin él, el automático del día (`_dlk_fx_auto`:
      mayorista intradía mientras el A3500 de hoy no está publicado) si
      `auto_fx`. `rentafija` lee `_a3500_override`.
    - TAMAR / BADLAR: `bench_override` (TNA %) reemplaza la proyección plana
      del cupón desde la última observación y es el benchmark del margen. En
      un bono que no es floater no hace nada.
    - CER / UVA: `idx_override` reemplaza el índice de la liquidación en las
      fichas no proyectadas (`_indice_override`); en el resto no hace nada."""
    fx_custom = bench_custom = idx_custom = False
    # Un dólar a mano que no es un número positivo no se aplica (antes un 0 o
    # un negativo entraban y daban precio cero o negativo; el CER / UVA ya los
    # descartaba): queda el automático, como sin override.
    try:
        fx_val = float(fx_override) if fx_override is not None else None
    except (TypeError, ValueError):
        fx_val = None
    if fx_val is not None and not (math.isfinite(fx_val) and fx_val > 0):
        fx_val = None
    if fx_val is not None:
        obj._a3500_override = fx_val
        # Marca "TC custom del usuario": index_applied muestra ESTE valor
        # en el card de FX (antes las cuentas usaban el override pero el
        # card seguía mostrando el cierre de la serie). El auto-override
        # DLK intradía no la lleva: su card ya muestra el intradía.
        obj._a3500_custom = True
        fx_custom = True
    elif auto_fx and _bond_index_kind(code) == "a3500":
        # DLK sin TC custom: durante la rueda el mercado valúa contra el
        # mayorista del día (SIOPEL), no contra el A3500 de ayer. El auto-
        # override sólo aplica mientras el A3500 de HOY no está publicado;
        # después manda la serie (cierre). Costo: dict lookup + cache 2 s.
        auto = _dlk_fx_auto()
        if auto is not None:
            obj._a3500_override = auto

    # What-if de TAMAR / BADLAR (YAS): la serie proyectada es plana en el
    # promedio 5 ruedas desde la última observación (indices.py); acá se
    # reemplaza por `bench_override` de ahí en adelante SOBRE LA COPIA — los
    # períodos ya devengados con dato observado no cambian — y el mismo nivel
    # es el benchmark del margen.
    if bench_override is not None:
        try:
            if obj.aplica_nivel_variable(float(bench_override)):
                obj._bench_override = float(bench_override)
                bench_custom = True
        except Exception as exc:  # noqa: BLE001 — ficha rara: se pricea sin override
            logger.debug("[pricing] bench_override(%s) no aplicó: %s", code, exc)

    # What-if del CER / UVA de la liquidación (YAS).
    if idx_override is not None:
        try:
            v = float(idx_override)
            aj = (getattr(obj, "ajuste_sobre_capital", "") or "").upper()
            if aj in ("CER", "UVA") and math.isfinite(v) and v > 0:
                obj._indice_override = v
                idx_custom = True
        except (TypeError, ValueError):
            pass
    return fx_custom, bench_custom, idx_custom


def contexto_valuacion(code: str, settle: Optional[str] = None,
                       fx_override: Optional[float] = None,
                       bench_override: Optional[float] = None,
                       idx_override: Optional[float] = None,
                       freq_override: Optional[int] = None,
                       base_override: Optional[int] = None) -> Dict[str, Any]:
    """Lo que la ficha sabe SIN precio a una liquidación: el índice / FX /
    tasa que la valúa (`index_applied`), intereses corridos, residual, valor
    técnico y la convención de la TNA. YAS lo usa para pintar «Valores para
    la valuación» antes de que haya un valor. Los flujos salen del memo de
    `_flujos_de` (µs en hit). {} si la ficha no existe o no valúa a esa fecha."""
    obj = _bond_obj_copy(code)
    if obj is None:
        return {}
    cs = _safe_settle(settle)
    if settle and str(settle).strip() and cs is None:
        return {}
    try:
        fx_c, bench_c, idx_c = _aplicar_overrides(obj, code, fx_override, bench_override, idx_override)
        if not _flujos_de(obj, code, cs, memo=fx_override is None and not bench_c and not idx_c):
            obj.generate_cashflows(cs)
            obj.calcula_intereses_corridos(cs, _flujos_generados=True)
        label = tna_convention(obj, freq_override, base_override)[0]
        tipo = getattr(obj, "tipo_tasa_interes", None) or ""
        return {
            "index_applied": index_applied(obj),
            "intereses_corridos": float(obj.intereses_corridos),
            "valor_residual": float(obj.valor_residual),
            "valor_tecnico": float(obj.valor_tecnico),
            "tna_convention_label": label,
            "tipo_tasa_interes": tipo,
            "index": getattr(obj, "index", None) or "",
            "fecha_settlement": getattr(obj, "fecha_settlement", None),
            "bench_custom": bench_c, "idx_custom": idx_c,
        }
    except Exception as exc:  # noqa: BLE001 — vencido / índice faltante: sin contexto
        logger.debug("[pricing] contexto_valuacion(%s) falló: %s", code, exc)
        return {}


def compute_metrics(
    code: str,
    mode: str,
    value: float,
    settle: Optional[str] = None,
    fx_override: Optional[float] = None,
    freq_override: Optional[int] = None,
    base_override: Optional[int] = None,
    include_cashflows: bool = True,
    obj_override: Optional[Any] = None,
    bench_override: Optional[float] = None,
    sens: bool = False,
    idx_override: Optional[float] = None,
) -> Dict[str, Any]:
    """Run a YAS calc end-to-end and return numerics + ticket + cashflow.

    `sens=True` (YAS, Comparador): además de `duration` (Macaulay) y
    `mduration` (modificada = D / (1 + TIREA), siempre presentes) calcula
    `convexity` y `average_life` en la misma pasada sobre los flujos ya
    generados. Sin el flag quedan en NaN: las filas de Curvas / Mercado piden
    una métrica por precio y por tick y no las muestran (~40 µs por cálculo).

    `bench_override` (TNA en %): TAMAR / BADLAR aplicable a mano para un
    floater — reemplaza la proyección plana del cupón desde la última
    observación Y el benchmark del margen (modo margen, Margen TNA, card),
    sobre la copia per-request. Ignorado en bonos que no son floaters.

    `idx_override`: CER / UVA de la liquidación a mano (YAS). Reemplaza, sobre
    la copia, el índice que ajusta los flujos cuya fecha todavía no está
    publicada (`rentafija` lee `_indice_override`); sólo fichas CER / UVA no
    proyectadas, en el resto no hace nada.

    Modes:
      precio  → value is price as % of par (e.g. 87.30), en la convención de
                cotización de la ficha (clean o dirty)
      dirty   → precio DIRTY por 100 VN original, cotice como cotice la ficha
      clean   → precio CLEAN en % del valor residual, sin intereses corridos
      paridad → paridad (fracción: 0.5786 = 57,86 %): precio = paridad × valor técnico
      tir     → value is TIREA in decimal (e.g. 0.42)
      tna     → value is TNA in decimal, inverted with `tirea_from_tna`
      margen  → spread over benchmark; TNA target = bench/100 + margen

    `obj_override`: price an *ad-hoc* `rentafija.Bono` that is NOT in the
    universe (especie ad-hoc: ficha pegada / generada). We `copy.copy` it so
    the caller's instance is never mutated, mirroring `_bond_obj_copy`. The
    whole downstream pipeline (TNA, duration, cashflows, index_applied) is
    reused unchanged — zero coupling to `especies.py`.
    """
    base = dict(NAN_METRICS)
    base["codigo"] = code
    base["mode"] = mode
    base["mode_value"] = value
    base["error"] = None
    base["freq_override"] = freq_override
    base["base_override"] = base_override

    obj = copy.copy(obj_override) if obj_override is not None else _bond_obj_copy(code)
    if obj is None:
        base["error"] = f"Bono '{code}' no encontrado."
        return base

    canonical_settle = _safe_settle(settle)
    # Fecha de liquidación EXPLÍCITA pero no parseable (p. ej. settle_custom de YAS
    # mal tipeado): antes se descartaba en silencio y se valuaba a la fecha default,
    # mostrando métricas creíbles pero a otra fecha. Ahora avisamos en vez de
    # engañar. `settle=None`/"" es el default legítimo y NO entra acá.
    if settle and str(settle).strip() and canonical_settle is None:
        base["error"] = f"Fecha de liquidación inválida: {settle!r}. Usá DD/MM/AAAA."
        return base
    base["fecha_settlement_input"] = canonical_settle

    # What-if de FX (DLK/A3500), de TAMAR / BADLAR y del CER / UVA: overrides
    # POR-OBJETO sobre la copia per-request (ver `_aplicar_overrides`); nunca se
    # muta el global `rentafija.inputs` ni el singleton.
    _fx_custom, bench_custom, idx_custom = _aplicar_overrides(
        obj, code, fx_override, bench_override, idx_override, auto_fx=obj_override is None)
    base["bench_custom"] = bench_custom
    base["idx_custom"] = idx_custom

    # `calcula_tirea` / `calcula_precio` ya corren `generate_cashflows` +
    # `calcula_intereses_corridos` ADENTRO (rentafija), así que acá no se repiten:
    # cada llamada extra reconstruía los cashflows completos (sin memo) y era puro
    # costo en el hot path. En tna/margen la inversión TNA→TIR necesita
    # `dias_remanentes` ANTES de `tirea_from_tna` (la convención del bucket default
    # es días_remanentes/365 y sólo lo puebla `calcula_intereses_corridos`; con
    # `generate_cashflows` la inversión caía al fallback `cnv_tna` con OTRA base y
    # el round-trip TNA→precio→TNA no era inverso en LECAP/bullets ARS).
    try:
        # Flujos memoizados por (código, liquidación, índices, día): no dependen
        # del precio y eran ~60 % de cada valuación (ver _flujos_de).
        flujos = _flujos_de(obj, code, canonical_settle,
                            memo=(obj_override is None and fx_override is None
                                  and not bench_custom and not idx_custom))
        if mode == "precio":
            obj.calcula_tirea(float(value) / 100.0, canonical_settle, _flujos_generados=flujos)
        elif mode in ("dirty", "clean", "paridad"):
            # Precio en una convención EXPLÍCITA (celdas de YAS) o paridad. Los
            # intereses corridos, el residual y el valor técnico no dependen del
            # precio: salen de los flujos ya generados; de ahí el precio DIRTY
            # por 1 VN y, si la ficha cotiza CLEAN, su precio de cotización
            # (lo que `calcula_tirea` espera).
            if not flujos:
                obj.generate_cashflows(canonical_settle)
                obj.calcula_intereses_corridos(canonical_settle, _flujos_generados=True)
            vr_frac = float(obj.valor_residual) / float(obj.valor_nominal)
            ic_ = float(obj.intereses_corridos)
            v = float(value)
            if mode == "paridad":
                dirty = v * float(obj.valor_tecnico)
            elif mode == "clean":
                dirty = v / 100.0 * vr_frac + ic_
            else:
                dirty = v / 100.0
            if not (math.isfinite(dirty) and dirty > 0):
                raise ValueError("No se ingresó un precio válido")
            px_in = (dirty - ic_) / vr_frac if obj.quote_price_cnv == "CLEAN" else dirty
            obj.calcula_tirea(px_in, canonical_settle, _flujos_generados=True)
        elif mode == "tir":
            obj.calcula_precio(float(value), canonical_settle, _flujos_generados=flujos)
        elif mode == "tna":
            if not flujos:
                obj.calcula_intereses_corridos(canonical_settle)
            tir = tirea_from_tna(obj, float(value), freq_override, base_override)
            obj.calcula_precio(tir, canonical_settle, _flujos_generados=True)
        elif mode == "margen":
            idx_name = getattr(obj, "index", None)
            bench_pct = _bench_for(obj, idx_name)
            if not np.isfinite(bench_pct):
                # Sin serie del benchmark (BCRA caído / índice desconocido) el
                # fallback ajuste=0 produciría un precio/TIR plausible pero
                # errado — mejor un error visible que un número mentiroso.
                base["error"] = (f"Benchmark {idx_name or '?'} sin datos: "
                                 "no se puede pricear por margen.")
                return base
            tna_target = (bench_pct / 100.0) + float(value)
            if not flujos:
                obj.calcula_intereses_corridos(canonical_settle)
            tir = tirea_from_tna(obj, tna_target, freq_override, base_override)
            obj.calcula_precio(tir, canonical_settle, _flujos_generados=True)
        else:
            base["error"] = f"Modo desconocido: {mode!r}"
            return base
    except Exception as exc:  # noqa: BLE001
        # debug-level: a single matured or quirky bond on a 100+ row
        # curve must not flood the logs with stack traces every poll.
        # YAS callers that need the full trace can re-enable DEBUG.
        logger.debug("[pricing] %s mode=%s value=%s failed: %s", code, mode, value, exc)
        base["error"] = f"{type(exc).__name__}: {exc}"
        return base

    tirea = float(getattr(obj, "tirea", np.nan))
    tna_raw = float(getattr(obj, "tna", np.nan))
    tna, tna_label = tna_from_tirea(obj, tirea, freq_override, base_override)
    # TNA de REFERENCIA bajo la convención que publica 1816 para la curva del
    # bono — para contrastar contra nuestra TNA sin cambiar nuestro default ni
    # llamar a ninguna API. Sólo reexpresa la TIREA (arit., µs) y se cachea con
    # el resto de las métricas. Un freq/base custom del usuario manda: en ese
    # caso no mostramos la 1816 (comparás contra TU override, no contra ellos).
    tna_1816 = float("nan")
    conv_1816: Optional[str] = None
    if not (freq_override and base_override) and np.isfinite(tirea):
        try:
            from backend.services import curves as _curves
            conv_1816 = _curves.conv_1816_for(code)
            # La especie pesos/clean de un hard-dollar (GD30/AL30 sin sufijo) no
            # cae en la partición de curvas, pero 1816 usa 180-360 para TODO el
            # hard-dollar (globales/bonares/corp/prov/BCRA USD) → fallback.
            if conv_1816 is None and _is_hard_dollar(obj):
                conv_1816 = "180-360"
            tna_1816 = tna_bajo_conv_1816(obj, tirea, conv_1816)
        except Exception:  # noqa: BLE001
            conv_1816, tna_1816 = None, float("nan")
    tem = (1 + tirea) ** (30 / 360) - 1 if np.isfinite(tirea) else float("nan")
    try:
        # Duration con los flujos que calcula_tirea/calcula_precio acaban de
        # generar para este mismo settle: misma fórmula que Bono.calcula_duration
        # sin la 3ª generación de cashflows por cálculo (−27 % del costo frío).
        # En la MISMA pasada sale la duration modificada (una división) y, con
        # `sens`, la convexidad y la average life (04/12): cero flujos nuevos.
        if np.isfinite(tirea):
            duration, mduration, convexity, average_life = _sens_desde_cashflows(obj, tirea, sens)
        else:
            duration = mduration = convexity = average_life = float("nan")
    except Exception:  # noqa: BLE001 — ficha rara: el camino de siempre
        mduration = convexity = average_life = float("nan")
        try:
            duration = float(obj.calcula_duration(tirea, canonical_settle)) if np.isfinite(tirea) else float("nan")
            if np.isfinite(duration):
                mduration = duration / (1.0 + float(np.real(tirea)))
        except Exception:  # noqa: BLE001
            duration = float("nan")
    paridad = float(getattr(obj, "paridad", np.nan))
    precio = float(getattr(obj, "precio", np.nan))
    precio_clean = float(getattr(obj, "precio_clean", np.nan))
    ic = float(getattr(obj, "intereses_corridos", np.nan))
    dd = getattr(obj, "dias_corridos", np.nan)
    drem = getattr(obj, "dias_remanentes", np.nan)
    vr = float(getattr(obj, "valor_residual", np.nan))
    vt = float(getattr(obj, "valor_tecnico", np.nan))
    fl = getattr(obj, "fecha_settlement", None)

    idx_name = getattr(obj, "index", None)
    tipo = getattr(obj, "tipo_tasa_interes", None)
    margen_tna = float("nan")
    bench_pct = float("nan")
    if tipo in ("VARIABLE", "VARIABLE_CAP") and idx_name:
        bench_pct = _bench_for(obj, idx_name)
        if np.isfinite(bench_pct):
            if tipo == "VARIABLE_CAP" and np.isfinite(tirea):
                tna_eq = ((1.0 + tirea) ** (32.0 / 365.0) - 1.0) * (365.0 / 32.0)
                margen_tna = tna_eq - bench_pct / 100.0
            elif tipo == "VARIABLE" and np.isfinite(tna):
                margen_tna = tna - bench_pct / 100.0

    precio_pct = precio * 100.0 if np.isfinite(precio) else float("nan")
    precio_clean_pct = precio_clean * 100.0 if np.isfinite(precio_clean) else float("nan")
    # Precio en la CONVENCIÓN DE MERCADO del bono — exactamente lo que
    # calcula_tirea acepta como input: clean %-del-residual para los
    # CLEAN-quoted (GD30/AL30…), dirty %-del-nominal para los DIRTY (CER,
    # lecaps, DLK…). Es el campo que hace INVERSO el round-trip
    # precio→TIR→precio (=OMS.PRECIO): en un DIRTY amortizado (TX26, VR 20%)
    # el clean-por-residual da ~5× el precio de pantalla y no sirve de inverso.
    precio_mercado_pct = (precio_clean_pct
                          if getattr(obj, "quote_price_cnv", None) == "CLEAN"
                          else precio_pct)

    idx_info = index_applied(obj)
    cashflows = _cashflows_from_obj(obj) if include_cashflows else []

    # Spreads vs Treasuries — sólo bonos de flujos USD (globales / bonares /
    # ONs hard-dollar; los CER/DLK/ARS nunca entran). Costo ~µs por bono:
    # bisección stdlib sobre LOS MISMOS flujos que usó la TIR. La curva la
    # mantiene ust.py (1×/día en thread de fondo, backup commiteado sin red),
    # así que acá no hay red ni I/O — y los callers cacheados (curvas, YAS
    # warm) ni siquiera recomputan esto.
    g_spread = z_spread = float("nan")
    ust_fecha = None
    if np.isfinite(tirea) and _is_hard_dollar(obj):
        try:
            from backend.services import ust
            g_spread, z_spread, ust_fecha = ust.spreads_bono(obj, tirea, duration)
        except Exception:  # noqa: BLE001
            logger.debug("[pricing] spreads UST fallaron para %s", code, exc_info=True)

    base.update(
        {
            "tirea": tirea,
            "tna": tna,
            "tna_raw": tna_raw,
            "tna_convention_label": tna_label,
            "tna_1816": tna_1816,
            "conv_1816": conv_1816,
            "tem": tem,
            "duration": duration,                 # Macaulay (años) — eje de las curvas
            "mduration": mduration,               # modificada = D / (1 + TIREA)
            "convexity": convexity,               # (1/P)·d²P/dy², y = TIREA
            "average_life": average_life,         # vida promedio del capital (años)
            "paridad": paridad,
            "margen_tna": margen_tna,
            "precio_pct": precio_pct,
            "precio_clean_pct": precio_clean_pct,
            "precio_mercado_pct": precio_mercado_pct,
            "precio": precio,
            "precio_clean": precio_clean,
            "intereses_corridos": ic,
            "dias_corridos": dd,
            "dias_remanentes": drem,
            "valor_residual": vr,
            "valor_tecnico": vt,
            "fecha_settlement": fl,
            "tipo_tasa_interes": tipo or "",
            "index": idx_name or "",
            "benchmark_pct": bench_pct,
            "index_applied": idx_info,
            "cashflows": cashflows,
            "g_spread_bps": g_spread,
            "z_spread_bps": z_spread,
            "ust_fecha": ust_fecha,
        }
    )
    return base


# ── Curve-row helper (cached) ────────────────────────────────────────────

from backend.cache import LockedTTLCache  # noqa: E402  (avoid top circular)

# Curve rows poll ~1×/s (md-update). La key ya identifica TODO lo que mueve la
# TIR a un precio dado: el bono, el precio (a 4 decimales, ver `_market_key`), el settle y
# el fingerprint del índice (A3500/CER/UVA) — más el día (ordinal), que captura
# el rollover de fecha (cambia días_corridos / settlement cuando el proceso cruza
# medianoche). Como la key es exacta, el TTL puede ser LARGO sin servir números
# viejos: con 20 s la entrada expiraba y se recomputaba en ciclo (los hits NO
# refrescan el TTL en LockedTTLCache), y un poll de 1 s pegaba la ventana fría
# antes que el warmup → spike de ~1,26 s por curva ancha cada ~20 s. Con 1 h el
# warmup deja todo caliente de sobra y sólo el 1er cómputo de cada (precio,día)
# paga; un cambio de índice o de bucket entra por la key, no por expiración.
_curve_metrics_cache = LockedTTLCache(maxsize=16384, ttl=3600)
# Cache APARTE para los bonos indexados (DLK/CER/UVA/floaters): su key lleva el
# fingerprint del índice, y el del A3500 rota cada ~20 s con el SIOPEL intradía
# → ~165 keys nuevas por rotación. Compartiendo cache, ese churn desbordaba el
# maxsize y las evicciones (que sacan del FRENTE = las más viejas) se llevaban
# las entradas CALIENTES y aún vigentes de LECAP/globales — que el warmup
# recalentaba a ~20 ms por bono, en ciclo. Separado, el churn indexado sólo
# evicta indexados y el cache estable no se toca.
_curve_metrics_cache_idx = LockedTTLCache(maxsize=8192, ttl=3600)

# Bonos ajustados (DLK/CER/UVA): su TIR a un precio dado depende del índice
# (A3500/CER/UVA), no sólo del precio. Si la key del cache no lo incluye, al
# cambiar el índice la TIR queda vieja hasta el TTL (20 s). Metemos el valor del
# índice en la key — leído con un cache corto para que sea barato — así el cambio
# se refleja en ~2 s sin perder el cacheo cuando el índice está quieto.
_index_kind: Dict[str, str] = {}                       # code → "a3500"/"cer"/"uva"/"tamar"/"badlar"/"" (estático)
_index_val_cache = LockedTTLCache(maxsize=8, ttl=2)    # valor actual del índice (lectura barata)
_a3500_aplicable_cache = LockedTTLCache(maxsize=2, ttl=2)   # FX aplicable a DLK (cierre vs intradía)
# Errores transitorios de compute_metrics: cache CORTO y separado. Si fueran al
# cache grande (TTL 1 h), un fallo puntual sobre un bono no-indexado (fingerprint
# constante) quedaba "pegado" en guiones hasta el rollover de día; sin cachearlos,
# un bono roto permanente se recomputaría (~20 ms) en cada render.
_curve_metrics_err_cache = LockedTTLCache(maxsize=1024, ttl=120)
_INDEX_COLS = {"a3500": ("a3500", "tca3500"), "cer": ("CER", "CER"), "uva": ("UVA", "UVA")}

# Memo de FLUJOS por (código, liquidación, día, huella del índice, FX override
# del DLK, cupón del floater): lo que dejan `generate_cashflows` +
# `calcula_intereses_corridos` sobre la copia per-request NO depende del precio
# y era ~60 % de cada `calcula_tirea` (profiling 22/10: 4,85 de 7,90 s en
# 1.435 valuaciones; el Newton, 3 %). Cada precio distinto del mismo bono
# (last / bid / offer / cierre, cada tick) regeneraba los mismos DataFrames.
# La entrada es el diff de atributos que esas dos funciones setean (por
# identidad: todo lo que `generate_cashflows` asigna es un objeto nuevo), y
# se repone con `obj.__dict__.update` sobre la copia siguiente: sus
# consumidores (TIR, precio, duration, spreads UST, ticket, TR) sólo LEEN los
# frames, así que compartirlos entre copias es seguro. Maxsize acotado: el
# add-in puede mandar liquidaciones arbitrarias.
_flujos_cache = LockedTTLCache(maxsize=3072, ttl=3600)


def _flujos_de(obj: Any, code: str, settle: Optional[str], memo: bool) -> bool:
    """Deja sobre `obj` los flujos + intereses corridos de `settle` (memo).
    True → el caller pasa `_flujos_generados=True` a calcula_tirea /
    calcula_precio. False (memo apagado: ficha ad-hoc, FX custom, benchmark
    custom) → el camino de siempre, que los genera adentro."""
    if not memo:
        return False
    try:
        kind = _bond_index_kind(code)
        key = (code, settle or "", hoy_ba().toordinal(), _index_fingerprint(kind),
               getattr(obj, "_a3500_override", None), id(getattr(obj, "intereses", None)))
    except Exception:  # noqa: BLE001 — sin key no hay memo, nunca sin valuación
        return False
    snap = _flujos_cache.get(key)
    if snap is None:
        before = dict(obj.__dict__)
        obj.generate_cashflows(settle)
        obj.calcula_intereses_corridos(settle, _flujos_generados=True)
        snap = {k: v for k, v in obj.__dict__.items() if k not in before or before[k] is not v}
        _flujos_cache.get_or_compute(key, lambda: snap)
    else:
        obj.__dict__.update(snap)
    return True


def _market_key(code: str, last_price_pct: Any, settle: Optional[str]):
    """(key, kind, bucket) del cache de métricas a precio de mercado, o None si
    el precio no sirve. Compartida por `metrics_for_market_price` (lee /
    computa) y `warm_market_price` (toca / computa, daemon de warmup)."""
    if last_price_pct is None:
        return None
    try:
        v = float(last_price_pct)
    except (TypeError, ValueError):
        return None
    # Sanity: descarta sizes/garbage, pero los CER viejos (DICP/PARP/CUAP)
    # cotizan en decenas de miles de pesos por lámina, así que el techo
    # tiene que ser alto. Solo filtramos no-positivos y valores absurdos.
    if not (v > 0 and v < 10_000_000):
        return None
    # El precio entra a 4 decimales (18/12): con 2, una LECAP a 118,945 se
    # valuaba a 118,94 / 118,95 y la TIR de Curvas / Mercado / histórico quedaba
    # hasta ±6 bps corrida en una letra a un mes (±65 en una ON por vencer),
    # distinta de la de YAS para el mismo precio. Un precio del feed viene en su
    # tick, así que no hay más claves que antes; un precio CONVERTIDO por FX lo
    # redondea a 2 quien lo convierte (`curves._px_convertido`) para que un
    # movimiento del CCL / MEP en el cuarto decimal no recalcule toda la curva.
    bucket = round(v, 4)
    # La key incluye el valor del índice (DLK/CER/UVA/floater → un cambio del
    # A3500/CER/UVA/benchmark la invalida) y el día ordinal BA (rollover de fecha
    # con settle=None → recomputa con el settlement del día nuevo, no el de ayer).
    kind = _bond_index_kind(code)
    key = (code, bucket, settle or "", _index_fingerprint(kind),
           hoy_ba().toordinal())
    return key, kind, bucket


def warm_market_price(code: str, last_price_pct: Any, settle: Optional[str]) -> Optional[bool]:
    """Para el daemon de warmup: si la métrica ya está caliente, extiende su
    TTL (`touch`, µs, sin recalcular) y devuelve False; si no, la computa y
    devuelve True. None = precio inservible. Antes el sweep sólo leía: con el
    TTL de 1 h y los hits sin refresco, cada hora TODO el universo vencía y se
    recalculaba en un mismo barrido (GIL tomado segundos)."""
    k = _market_key(code, last_price_pct, settle)
    if k is None:
        return None
    key, kind, _ = k
    cache = _curve_metrics_cache_idx if kind else _curve_metrics_cache
    if cache.touch(key):
        return False
    metrics_for_market_price(code, last_price_pct, settle)
    return True


def _bond_index_kind(code: str) -> str:
    k = _index_kind.get(code)
    if k is None:
        m = bond_meta(code) or {}
        aj = (m.get("ajuste_sobre_capital") or "").upper()
        mon = (m.get("moneda") or "").upper()
        tipo = (m.get("tipo_tasa_interes") or "").upper()
        if "A3500" in aj or mon == "DLK":
            k = "a3500"
        elif "CER" in aj:
            k = "cer"
        elif "UVA" in aj:
            k = "uva"
        elif tipo in ("VARIABLE", "VARIABLE_CAP"):
            # Floaters: la TIR/margen a un precio dado depende del benchmark
            # vivo (últimas obs. BCRA) y de la proyección del cupón. Sin kind,
            # el fingerprint era 0.0 y una TAMAR/BADLAR nueva dejaba margen_tna
            # stale hasta 1 h (TTL) en bonos cuyo precio no se movía.
            k = "tamar" if (m.get("index") or "").upper() == "TAMAR" else "badlar"
        else:
            k = ""
        # NO cachear el miss (m vacío = código fuera del universo): el batch de
        # Excel manda codes arbitrarios tipeados por el usuario y este dict no
        # tiene evicción — cachearlos era un leak monótono. Mismo criterio que
        # bond_meta, que tampoco cachea el miss.
        if m:
            _index_kind[code] = k
    return k


_INDEX_KINDS = ("a3500", "cer", "uva", "tamar", "badlar")


def indices_token() -> tuple:
    """Huella conjunta de TODOS los índices/proyecciones que mueven una TIR
    (A3500 aplicable, último CER/UVA + token de su proyección, benchmark y
    proyección TAMAR/BADLAR). Cambia cuando un refresh de índices cambia algo
    aunque el feed BYMA esté quieto: es lo que invalida las filas cacheadas de
    Mercado/Curvas (auditoría R05: una proyección nueva sin tick dejaba la
    tabla con la TIR vieja hasta el próximo tick). Cada huella viene de
    `_index_val_cache` (TTL 2 s) → sub-µs en caliente."""
    return tuple(_index_fingerprint(k) for k in _INDEX_KINDS)


def _index_fingerprint(kind: str) -> Any:
    if not kind:
        return 0.0
    if kind == "a3500":
        # DLK: el fingerprint es el FX que se APLICA (intradía o serie) — si el
        # SIOPEL tickea, la key del cache de métricas cambia y la TIR se
        # recalcula con el dólar nuevo. SIN memoización extra acá:
        # a3500_aplicable() ya cachea 2 s; el doble cache (esto dentro de
        # _index_val_cache) encadenaba la staleness hasta ~4 s y limpiar un
        # solo cache no invalidaba (bug destapado por la auditoría).
        v = a3500_aplicable().get("value")
        try:
            return round(float(v), 6) if v == v else 0.0
        except (TypeError, ValueError):
            return 0.0

    def _f() -> Any:
        if kind in ("tamar", "badlar"):
            # Huella del floater: benchmark (tail-5 mean, mueve margen_tna) +
            # token de la proyección (mueve el cupón → TIR). Cualquiera
            # de los dos cambia tras un refresh de índices → key nueva.
            bench = _bench_pct(kind.upper())
            return (round(bench, 6) if bench == bench else 0.0,
                    _proyeccion_token(f"{kind}_proyectado", kind.upper()))
        cols = _INDEX_COLS.get(kind)
        if not cols:
            return 0.0
        _, val = _last_series_value(*cols)
        last = round(float(val), 6) if np.isfinite(val) else 0.0
        if kind in ("cer", "uva"):
            # La TIR de un CER/UVA a un precio dado se calcula con la
            # PROYECCIÓN (cer_proyectado / uva_proyectado), no sólo con el
            # último observado: si un refresh de índices cambia la proyección
            # con el mismo último CER (rollover, ventana de la tarde), sin
            # esto la métrica cacheada seguía hasta 1 h con la curva vieja.
            return (last, _proyeccion_token(f"{kind}_proyectado", cols[1]))
        return last

    return _index_val_cache.get_or_compute(kind, _f)


def _proyeccion_token(key: str, col: str) -> Any:
    """Token barato de la serie proyectada `rentafija.inputs[key]`: cambia si
    el refresh reasignó el DataFrame (id), si creció (len) o si movió el
    último valor — sin hashear la serie entera en cada key de cache."""
    import rentafija

    try:
        proy = rentafija.inputs.get(key)
        if proy is None or not len(proy):
            return 0
        pv = float(proy[col].iloc[-1])
        return (len(proy), round(pv, 6) if pv == pv else 0.0, id(proy))
    except Exception:  # noqa: BLE001
        return 0


def metrics_for_market_price(
    code: str,
    last_price_pct: Optional[float],
    settle: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Cheap variant for curve tables: returns the same shape as
    `compute_metrics` for a market price, cached with a short TTL.

    Returns None when there's no usable price (no live data, broker
    offline, etc.) or when the calc raised — the template renders
    dashes. A matured / non-quoted bond should never bring the page
    down because of one bad row.
    """
    k = _market_key(code, last_price_pct, settle)
    if k is None:
        return None
    key, kind, bucket = k

    # ¿Falló hace <120 s con esta misma key? → guiones sin recomputar (evita
    # martillar un calc roto en cada poll) pero SIN pegar el error 1 h/1 día.
    if _curve_metrics_err_cache.get(key) is not None:
        return None

    def _factory() -> Optional[Dict[str, Any]]:
        try:
            res = compute_metrics(
                code=code,
                mode="precio",
                value=bucket,
                settle=settle,
                include_cashflows=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[pricing] metrics_for_market_price(%s, %s) failed: %s", code, bucket, exc)
            res = {"error": str(exc)}
        if res.get("error"):
            # Al cache corto de errores; devolver None evita que el cache
            # grande (TTL 1 h) lo retenga.
            _curve_metrics_err_cache.get_or_compute(key, lambda: res)
            return None
        return res

    cache = _curve_metrics_cache_idx if kind else _curve_metrics_cache
    return cache.get_or_compute(key, _factory)


_CENTAVO = Decimal("0.01")
_MEDIO_CENTAVO = Decimal("0.005")


def _dec(x: Any, nd: int = 12) -> Optional[Decimal]:
    """float → Decimal sin el ruido binario (redondeo a `nd` decimales antes
    de pasar por `repr`): 70.63 / 100 = 0.7062999999999999 vuelve a ser
    0.7063. None si no es un número finito."""
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return Decimal(repr(round(f, nd)))


def _centavos(d: Decimal) -> Optional[Decimal]:
    """Redondeo comercial a 2 decimales (el medio centavo va para arriba).
    None si el monto no entra en la precisión de `Decimal` (28 dígitos: un
    nominal de 1e30 tipeado por error): el ticket queda sin monto en vez de
    tirar `InvalidOperation`."""
    try:
        return d.quantize(_CENTAVO, rounding=ROUND_HALF_UP)
    except ArithmeticError:
        return None


def ticket_rows(metrics: Dict[str, Any], nominales: float = 1_000_000.0,
                importe: Optional[float] = None) -> Dict[str, Any]:
    """Ticket de la operación AL CENTAVO, en la moneda en que cotiza la ficha.

    Monto total = VN × precio DIRTY por 1 VN; interés corrido = VN × corridos
    por 1 VN; principal = monto − interés, así las tres líneas SUMAN exacto
    (por separado, `VN × clean × residual` podía quedar a un centavo). Las
    cuentas van en `Decimal` y el redondeo es comercial (medio centavo para
    arriba): con floats, 50 VN a 70,63 daban 35,31 y son 35,32.

    `importe` (monto a gastar): el VN pasa a ser el mayor ENTERO de nominales
    cuyo monto AL CENTAVO entra en ese importe; `importe_objetivo` y `resto`
    (lo que sobra, nunca negativo) acompañan el resultado. Sin precio válido,
    todo NaN como siempre."""
    nan = float("nan")
    precio = _dec(metrics.get("precio", nan))
    ic = _dec(metrics.get("intereses_corridos", nan))
    out: Dict[str, Any] = {"vn_ticket": nominales, "monto_total": nan,
                           "principal": nan, "interes": nan}
    vn = _dec(nominales, 6)
    if importe is not None:
        obj_imp = _dec(importe, 2)
        if obj_imp is not None and precio is not None and precio > 0:
            # El mayor entero cuyo monto REDONDEADO al centavo entra en el
            # importe: VN × precio < importe + medio centavo. Con el piso de
            # importe ÷ precio (hasta el 18/12), tipear como importe el monto que
            # la pantalla acababa de mostrar para N nominales (N × precio =
            # X,004 se muestra X,00) devolvía N − 1.
            try:
                tope = (obj_imp + _MEDIO_CENTAVO) / precio
                vn = tope.to_integral_value(rounding=ROUND_CEILING) - 1
                if vn < 0:
                    vn = Decimal(0)
                m_vn = _centavos(vn * precio)
                if m_vn is not None and m_vn > obj_imp and vn > 0:
                    vn = vn - 1                # por si el cociente se redondeó
            except ArithmeticError:            # importe fuera de escala
                out["vn_ticket"] = nan
                return out
            out["vn_ticket"] = float(vn)
            out["importe_objetivo"] = float(obj_imp)
        else:
            obj_imp = None
    else:
        obj_imp = None
    if vn is None:
        return out
    monto = _centavos(vn * precio) if precio is not None else None
    interes = _centavos(vn * ic) if ic is not None else None
    if monto is not None:
        out["monto_total"] = float(monto)
    if interes is not None:
        out["interes"] = float(interes)
    if monto is not None and interes is not None:
        out["principal"] = float(monto - interes)
    if obj_imp is not None and monto is not None:
        out["resto"] = float(obj_imp - monto)
    return out


# ── Total return puntual (ficha YAS) ─────────────────────────────────────────


def tr_puntual(
    code: str,
    mode: str,
    value: float,
    settle: Optional[str] = None,
    tir_salida: Optional[float] = None,
    fecha_salida: Optional[str] = None,
    nominales: float = 1_000_000.0,
    fx_override: Optional[float] = None,
    freq_override: Optional[int] = None,
    base_override: Optional[int] = None,
    bench_override: Optional[float] = None,
    idx_override: Optional[float] = None,
) -> Dict[str, Any]:
    """Total return puntual de la ficha YAS, vía `Bono.calcula_total_return`.

    Entrada = el estado actual de la ficha (mode/value/settle, con los mismos
    overrides de FX/convención); salida = `tir_salida` (TIREA decimal, default
    flat: la misma TIR de entrada) en `fecha_salida` (DD/MM/AAAA, default
    settle + 90 días corridos; puede ser ≥ vencimiento → hold to maturity,
    donde la tasa de salida no juega). Devuelve el desglose del período:
    px inicial/final, P&L de capital, interés y amortización cobrados (con
    ajuste de capital aplicado), TR directo / TEA / TNA y montos en $ por
    `nominales`. Cupones SIN reinversión (metodología del legacy). GIL-bound
    (~2 calcs completos): SIEMPRE correr en un executor, nunca en el loop."""
    out: Dict[str, Any] = {"error": None, "codigo": code}

    m = compute_metrics(code=code, mode=mode, value=value, settle=settle,
                        fx_override=fx_override, freq_override=freq_override,
                        base_override=base_override, include_cashflows=False,
                        bench_override=bench_override, idx_override=idx_override)
    if m.get("error"):
        out["error"] = m["error"]
        return out
    tir_ini = m.get("tirea")
    if tir_ini is None or not np.isfinite(tir_ini):
        out["error"] = "La ficha no produce una TIREA finita — no se puede proyectar el total return."
        return out

    f_settle = m.get("fecha_settlement")            # date (del calc de entrada)
    if f_settle is None:
        out["error"] = "Sin fecha de liquidación en la ficha."
        return out

    salida_flat = tir_salida is None or not np.isfinite(tir_salida)
    tir_fin = float(tir_ini) if salida_flat else float(tir_salida)

    from datetime import timedelta
    canonical_salida = _safe_settle(fecha_salida)
    if fecha_salida and str(fecha_salida).strip() and canonical_salida is None:
        out["error"] = f"Fecha de salida inválida: {fecha_salida!r}. Usá DD/MM/AAAA."
        return out
    if canonical_salida is None:
        canonical_salida = (f_settle + timedelta(days=90)).strftime("%d/%m/%Y")
    terminal_dt = datetime.strptime(canonical_salida, "%d/%m/%Y").date()
    if terminal_dt <= f_settle:
        out["error"] = (f"La fecha de salida ({canonical_salida}) debe ser posterior "
                        f"a la liquidación ({f_settle.strftime('%d/%m/%Y')}).")
        return out

    obj = _bond_obj_copy(code)
    if obj is None:
        out["error"] = f"Bono '{code}' no encontrado."
        return out
    # Mismos overrides que la ficha (FX custom o auto-DLK intradía, TAMAR /
    # BADLAR y CER / UVA a mano): la entrada del TR tiene que pricear
    # EXACTAMENTE como el ticket de arriba y los cupones del período tienen
    # que ser los que priceó la ficha.
    _aplicar_overrides(obj, code, fx_override, bench_override, idx_override)

    canonical_settle = _safe_settle(settle)
    try:
        df = obj.calcula_total_return(float(tir_ini), tir_fin, canonical_salida, canonical_settle)
        vals = df["Total Return Valores"]
        px_ini = float(vals["Px inicial"])
        px_fin = float(vals["Px final"])
        pnl_cap = float(vals["P&L Capital"])
        cobrado = float(vals["Cupones Cobrados"])
    except Exception as exc:  # noqa: BLE001
        logger.debug("[pricing] tr_puntual(%s) failed: %s", code, exc)
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    if not (np.isfinite(px_ini) and px_ini > 0):
        out["error"] = "El precio inicial del período no es finito."
        return out

    # Desglose interés vs capital de los flujos cobrados (mismo filtro que usa
    # calcula_total_return sobre cashflow_cpn_full; Total = (int+amort)·ajuste/VN).
    full = obj.cashflow_cpn_full
    mask = (full["Fechas"] > obj.fecha_settlement) & (full["Fechas"] <= terminal_dt)
    rows = full.loc[mask]
    vn = float(obj.valor_nominal) or 100.0
    interes = float((rows["Intereses"] * rows["Ajuste"]).sum()) / vn
    capital = float((rows["Amortización"] * rows["Ajuste"]).sum()) / vn
    flujos = [{
        "fecha": f.strftime("%d/%m/%Y") if hasattr(f, "strftime") else str(f),
        "interes_pct": float(i) * float(a) / vn * 100.0,
        "capital_pct": float(am) * float(a) / vn * 100.0,
        "total_pct": float(t) * 100.0,
        "total_m": float(t) * nominales,
    } for f, i, am, a, t in zip(rows["Fechas"], rows["Intereses"], rows["Amortización"],
                                rows["Ajuste"], rows["Total"])]

    dias_salida = (terminal_dt - obj.fecha_settlement).days
    venc = getattr(obj, "vencimiento", None)
    if isinstance(venc, datetime):                  # Timestamp/datetime → date
        venc = venc.date()
    a_vencimiento = bool(isinstance(venc, date) and terminal_dt >= venc)
    # A vencimiento el período termina cuando ENTRA el último pago (su fecha
    # hábil, la misma a la que descuenta la TIR), no en la fecha de salida que
    # se eligió: con la salida a 90 días y una letra que vence en 60, la TEA se
    # anualizaba sobre 90 (S16F7: 20,93 % contra el 35 % de su TIR; 18/12).
    dias = dias_salida
    ultimo_pago = None
    if a_vencimiento and len(rows):
        col = "FechaPago" if "FechaPago" in rows.columns else "Fechas"
        ultimo_pago = max(rows[col])
        if isinstance(ultimo_pago, datetime):
            ultimo_pago = ultimo_pago.date()
        d_pago = (ultimo_pago - obj.fecha_settlement).days
        if d_pago > 0:
            dias = d_pago
    tr = (pnl_cap + cobrado) / px_ini
    tea = (1.0 + tr) ** (365.0 / dias) - 1.0 if dias > 0 and tr > -1.0 else float("nan")
    tna = tr * 365.0 / dias if dias > 0 else float("nan")
    # CER / UVA / dólar linked a secas: precio de salida y cobros van al índice
    # de HOY, así que el resultado es en términos del índice (real / en dólar
    # oficial), sin lo que ajuste durante el período. Las patas PROYECTADO sí lo
    # llevan (sus flujos ya vienen con el índice proyectado). La pantalla lo dice.
    aj = str(getattr(obj, "ajuste_sobre_capital", "") or "").upper()
    sin_ajuste = next((k for k in ("CER", "UVA", "A3500") if k in aj), None) if "PROY" not in aj else None

    out.update({
        "sin_ajuste": sin_ajuste,
        "fecha_entrada": obj.fecha_settlement.strftime("%d/%m/%Y"),
        "fecha_salida": canonical_salida,
        "dias": dias,
        "dias_salida": dias_salida,
        "ultimo_pago": ultimo_pago.strftime("%d/%m/%Y") if ultimo_pago is not None else None,
        "tir_entrada": float(tir_ini),
        "tir_salida": tir_fin,
        "salida_flat": salida_flat,
        "a_vencimiento": a_vencimiento,
        "px_ini_pct": px_ini * 100.0,
        "px_fin_pct": px_fin * 100.0,
        "pnl_capital_pct": pnl_cap * 100.0,
        "interes_pct": interes * 100.0,
        "capital_pct": capital * 100.0,
        "cobrado_pct": cobrado * 100.0,
        "n_flujos": int(len(flujos)),
        "flujos": flujos,
        "tr": tr,
        "tea": tea,
        "tna": tna,
        "nominales": nominales,
        "monto_ini": px_ini * nominales,
        "monto_fin": px_fin * nominales,
        "interes_m": interes * nominales,
        "capital_m": capital * nominales,
        "cobrado_m": cobrado * nominales,
        "pnl_capital_m": pnl_cap * nominales,
        "pnl_total_m": (pnl_cap + cobrado) * nominales,
    })
    return out
