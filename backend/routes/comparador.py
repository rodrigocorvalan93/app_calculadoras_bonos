"""Comparador de bonos — A vs B por precio, TIREA, TNA o margen, métricas lado
a lado.

Reutiliza el motor de YAS (`pricing.compute_metrics`): cada bono se valúa al
precio / TIREA / TNA / margen dado y se muestran Precio / TIREA / TNA / TEM /
Duration / Paridad / Margen, con la diferencia B−A para las métricas
comparables. Si no se pasa precio y el modo es "precio", se autocompleta con el
last del store (igual que el autofill del comparador legacy de OMSweb_app). El
margen sólo aplica a tasa variable benchmarkeada (TAMAR/BADLAR); en los demás
bonos cae a valuar por el last y se marca "no aplica".
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from backend.services import auth as auth_svc, comparador_cf, curves as curves_svc, bond_universe, delta_especies, fx as fx_svc, positions, pricing

router = APIRouter(tags=["comparador"])

from backend.cache import LockedTTLCache  # noqa: E402
_cmp_cache = LockedTTLCache(maxsize=512, ttl=5)

# modo del comparador → modo de compute_metrics (mismos 4 que YAS)
_MODE = {"precio": "precio", "tir": "tir", "tna": "tna", "margen": "margen"}
# métricas (decimales) con diferencia B−A comparable
_DELTA_KEYS = ("tirea", "tna", "tem", "duration", "mduration", "convexity", "average_life",
               "paridad", "margen_tna")


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(request, template, ctx)


def _margen_aplica(meta: Dict[str, Any]) -> bool:
    """El margen TNA sólo tiene sentido en tasa variable con benchmark
    (TAMAR/BADLAR) — mismo criterio que pricing.index_applied / margen_tna."""
    return (
        (meta.get("tipo_tasa_interes") or "").upper() in ("VARIABLE", "VARIABLE_CAP")
        and (meta.get("index") or "").upper() in ("TAMAR", "BADLAR")
    )


def _to_float(v: Any) -> Optional[float]:
    """float o None. Los inputs de valor son type=text es-AR (Safari/Firefox
    rechazan la coma decimal en type=number y mandaban "" → se pisaba con el
    last): parse_ar_num primero ("78,5" / "1.234,5" / "0,25" / "98.5"), float de
    fallback (números ya parseados, "0.25")."""
    if isinstance(v, (int, float)):
        return float(v) if v == v else None
    try:
        from backend.locale_ar import parse_ar_num
        f = parse_ar_num(v)
        if f is not None:
            return float(f)
    except Exception:  # noqa: BLE001
        pass
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _market_last(code: str, plazo: str) -> Optional[float]:
    # Convertido al basis de la ficha: la especie pesos de un hard-dollar
    # (GD30/AL30/…O) divide por el FX de pago — el last ARS crudo entraba a
    # la ficha en dólares y el "margen no aplica → valúo al last" o el
    # autofill daban métricas 1500× corridas.
    return pricing.market_last_native(code, plazo)


def _is_num(x) -> bool:
    try:
        return x is not None and float(x) == float(x)  # descarta None y NaN
    except (TypeError, ValueError):
        return False


def _forward_implicit(ma: Dict[str, Any], mb: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Forward implícita en TIR entre los dos bonos (capitalización EA),
    usando Duration como eje temporal — misma convención que
    plotter.matriz_forwards_tir. Detecta el corto (t1) y el largo (t2):

        fwd = [ (1+y2)^t2 / (1+y1)^t1 ]^(1/(t2−t1)) − 1
    """
    ya, yb, ta, tb = ma.get("tirea"), mb.get("tirea"), ma.get("duration"), mb.get("duration")
    if not all(_is_num(v) for v in (ya, yb, ta, tb)):
        return None
    if ta <= 0 or tb <= 0 or ta == tb:
        return None
    if ta < tb:
        c1, y1, t1, c2, y2, t2 = ma["code"], ya, ta, mb["code"], yb, tb
    else:
        c1, y1, t1, c2, y2, t2 = mb["code"], yb, tb, ma["code"], ya, ta
    if (1.0 + y1) <= 0.0 or (1.0 + y2) <= 0.0:   # TIR ≤ −100% → potencia compleja, no float
        return None
    try:
        fwd = ((1.0 + y2) ** t2 / (1.0 + y1) ** t1) ** (1.0 / (t2 - t1)) - 1.0
    except (ValueError, ZeroDivisionError, OverflowError):
        return None
    if not isinstance(fwd, float) or fwd != fwd:  # descarta complejo/NaN
        return None
    return {"short": c1, "long": c2, "t1": t1, "t2": t2, "y1": y1, "y2": y2, "fwd": fwd}


@router.get("/comparador", response_class=HTMLResponse)
async def comparador_page(
    request: Request,
    a: str = "",
    b: str = "",
    mode: str = "precio",
    plazo: str = "24hs",
) -> HTMLResponse:
    bond_universe.ensure_loaded()
    return _render(
        request,
        "comparador.html",
        codes=bond_universe.all_codes(),
        a=a, b=b, mode=mode, plazo=plazo,
    )


@router.get("/comparador/result", response_class=HTMLResponse)
async def comparador_result(
    request: Request,
    a: str = "",
    b: str = "",
    mode: str = "precio",
    val_a: str = "",
    val_b: str = "",
    vn: float = 1_000_000.0,
    plazo: str = "24hs",
) -> HTMLResponse:
    bond_universe.ensure_loaded()
    settle = pricing.settlement_date_str(plazo)
    cm_mode = _MODE.get(mode, "precio")

    def metrics(code: str, val: str) -> Optional[Dict[str, Any]]:
        if not code:
            return None
        meta = pricing.bond_meta(code) or {}
        v = _to_float(val)
        eff_mode = cm_mode
        margen_na = False
        if cm_mode == "margen" and not _margen_aplica(meta):
            # tasa fija/CER/HD: el margen no aplica → valúo al last para igual
            # mostrar las métricas, y marco "no aplica".
            margen_na = True
            eff_mode = "precio"
            v = _market_last(code, plazo)
        elif v is None and cm_mode == "precio":
            v = _market_last(code, plazo)   # autofill desde el mercado
        if v is None:
            return {
                "code": code, "nombre": meta.get("nombre"), "moneda": meta.get("moneda"),
                "vencimiento": meta.get("vencimiento"), "margen_na": margen_na,
                "error": "margen no aplica y sin last de mercado" if margen_na
                else ("sin last de mercado" if cm_mode == "precio" else "ingresá un valor"),
            }
        m = pricing.compute_metrics(code, eff_mode, v, settle=settle, include_cashflows=False,
                                    sens=True)        # convexidad y average life en la tabla
        m["code"] = code
        m["nombre"] = meta.get("nombre")
        m["moneda"] = meta.get("moneda")
        m["vencimiento"] = meta.get("vencimiento")
        m["input_value"] = v
        m["margen_na"] = margen_na
        return m

    # Cache TTL corto sobre el par (código, modo, valor): el cálculo legacy es
    # GIL-bound (paralelizar en threads NO ayuda — medido), pero el comparador
    # re-renderiza con los mismos inputs en cada retoque → los repeats pasan de
    # ~27 ms a ~1 ms. 5 s de TTL = mismo criterio que el resto de la app.
    def _cached(code: str, val: str):
        key = (code, cm_mode, (val or "").strip(), plazo)
        return _cmp_cache.get_or_compute(key, lambda: metrics(code, val))

    # Los dos pricings (cache-miss ~27 ms c/u, hasta ~101 ms en DICP/CUAP) fuera
    # del event loop, como el resto del pricing de la app.
    ma, mb = await asyncio.get_running_loop().run_in_executor(
        None, lambda: (_cached(a, val_a), _cached(b, val_b)))

    deltas: Dict[str, float] = {}
    swap: Optional[Dict[str, Any]] = None
    fwd: Optional[Dict[str, Any]] = None
    if ma and mb and not ma.get("error") and not mb.get("error"):
        for k in _DELTA_KEYS:
            va, vb = ma.get(k), mb.get(k)
            try:
                if va is not None and vb is not None and va == va and vb == vb:
                    deltas[k] = float(vb) - float(va)
            except (TypeError, ValueError):
                pass

        # VN equivalente a mismo efectivo: monto_A = VN_A × precio_A;
        # VN_B equivalente = monto_A→(moneda B) / precio_B. Con monedas
        # DISTINTAS el efectivo se convierte con los FX implícitos
        # (ARS↔USD↔USB) — antes se dividían montos en monedas diferentes y
        # el VN salía corrido por el CCL/canje entero. Sin FX vivo (o moneda
        # no mapeable, p. ej. DLK) → sin tarjeta, no un número mentiroso.
        pa, pb = ma.get("precio"), mb.get("precio")
        if _is_num(pa) and _is_num(pb) and float(pb) != 0:
            try:
                monto_a = float(vn) * float(pa)
                mon_a, mon_b = ma.get("moneda"), mb.get("moneda")
                monto_en_b = monto_a
                if (mon_a or "") != (mon_b or ""):
                    monto_en_b = fx_svc.normalize_price(
                        monto_a, mon_a, mon_b, fx_svc.get_fx(plazo))
                swap = None if monto_en_b is None else {
                    "vn_a": float(vn), "monto_a": monto_a,
                    "vn_b": monto_en_b / float(pb), "monto_b": monto_en_b,
                    "moneda_a": mon_a, "moneda_b": mon_b,
                }
            except (TypeError, ValueError, ZeroDivisionError):
                swap = None

        fwd = _forward_implicit(ma, mb)

    # Cashflows A vs B (barras por pago, mismo efectivo): flujos del memo de
    # `_flujos_de` que los dos pricings acaban de cebar (µs), pero en el pool
    # igual — un miss (bono sin pricear) arma el cronograma con pandas.
    cf = None
    if ma and mb and not ma.get("error") and not mb.get("error"):
        cf = await asyncio.get_running_loop().run_in_executor(
            None, lambda: comparador_cf.chart_for(
                (a or "").strip(), (b or "").strip(), settle, vn, swap, plazo,
                ma.get("moneda"), mb.get("moneda")))

    return _render(
        request,
        "partials/comparador_result.html",
        ma=ma, mb=mb, deltas=deltas, swap=swap, fwd=fwd, cf=cf,
        locate_curve=(lambda ca, cb: ca if (ca and ca == cb) else None)(
            curves_svc.curve_key_for((a or "").strip()), curves_svc.curve_key_for((b or "").strip())),
        locate_label=(lambda k: curves_svc.curve_def(k).label if k and curves_svc.curve_def(k) else None)(
            (lambda ca, cb: ca if (ca and ca == cb) else None)(
                curves_svc.curve_key_for((a or "").strip()), curves_svc.curve_key_for((b or "").strip()))),
        # tenencias filtradas por los fondos visibles del usuario (None = todos)
        pos_a=positions.position_for(a, auth_svc.visible_fondos_for(request)),
        pos_b=positions.position_for(b, auth_svc.visible_fondos_for(request)),
        esp_a=delta_especies.info(a), esp_b=delta_especies.info(b),
        a=a, b=b, mode=mode, plazo=plazo, vn=vn,
    )


@router.get("/comparador/valfield", response_class=HTMLResponse)
async def comparador_valfield(
    request: Request,
    which: str = "a",
    a: str = "",
    b: str = "",
    mode: str = "precio",
    plazo: str = "24hs",
) -> HTMLResponse:
    """Re-renderiza el input de Valor A/B prellenado con el last del mercado
    (modo precio). Se dispara al cambiar el bono."""
    code = a if which == "a" else b
    val = ""
    if mode == "precio" and code:
        last = _market_last(code, plazo)
        if last is not None:
            val = repr(float(last))  # número plano para <input type=number>
    return _render(request, "partials/comparador_valfield.html", which=which, val=val)
