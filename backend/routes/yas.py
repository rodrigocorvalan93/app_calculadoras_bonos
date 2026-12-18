"""YAS routes — Análisis de Yields.

Layout:
- GET  /yas                      → full page (selectbox + form + result panel)
- POST /yas/recompute            → HTML partial with metrics + ticket + cashflows
- GET  /yas/ficha                → ficha estática del instrumento (sin precio)
- GET  /yas/market               → panel de mercado (bid / last / offer / OHLC)

Estados del resultado (rediseño 30/10): `vacio` (sin valor: ficha y mercado
visibles, zona de resultados neutra, sin rojos), `invalido` (aviso pegado al
campo vía OOB, resultados neutros: nunca quedan números de un valor anterior)
y `ok`. El valor crudo del autofill viaja en `value_raw` (precisión completa
del mercado) mientras el input muestra 4 decimales; en cuanto el usuario
edita, Alpine lo vacía y vale lo tipeado.

Celdas editables (16/12): la pantalla ya no tiene selector de modo. Hay una
celda por magnitud (precio dirty, precio clean, paridad, TIREA, TNA, margen)
y la ÚLTIMA que tocó el usuario es la que manda (`mode` = esa celda, `value`
= su texto); el server calcula y devuelve el texto de todas en un JSON
(`#yas-cells`) que el cliente vuelca en las demás. Con `u=pct` las tasas y
la paridad viajan en % (43,45), como se leen en la celda; sin `u` el
contrato es el de siempre (tasas en decimal). «Simulación»: `sim=importe`
invierte el ticket (monto a gastar → nominales). «Valores para la
valuación»: `fx_override` / `idx_override` / `bench_override`.
"""
from __future__ import annotations

import asyncio
import math
from decimal import Decimal
from typing import Any, Optional, Tuple

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from backend.cache import AsyncSingleFlight
from backend.config import settings
from backend.locale_ar import fmt_date, fmt_int, fmt_money, fmt_num, parse_ar_num
from backend.services import auth as auth_svc, bond_universe, curves as curves_svc, delta_especies, marketdata_store, positions, pricing, symbols as syms
from backend.cache_seq import seq_cached

router = APIRouter(prefix="/yas", tags=["yas"])


def _parse_ar_number(raw: Optional[str]) -> Optional[float]:
    """Parser es-AR canónico (puntos = miles, coma = decimal). Antes era una copia
    propia que sólo sacaba los puntos si había coma → un VN/precio con miles
    ('2.000.000', '500.000') daba None y caía al default 1.000.000 sin avisar."""
    return parse_ar_num(raw)


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    templates = request.app.state.templates
    return templates.TemplateResponse(request, template, ctx)


# Single-flight de recálculos IDÉNTICOS en vuelo (auditoría R10): N usuarios
# pidiendo el mismo bono / modo / valor / settle / VN al mismo tiempo → UN
# cálculo en el pool; los demás esperan ese mismo Future (cache.AsyncSingleFlight,
# el mismo helper de Escenario / Total Return). Sólo se comparte el cálculo
# (métricas + ticket, de sólo lectura en el template); la tenencia por fondos
# visibles y el render siguen por request. Costo: un lookup de dict.
_INFLIGHT = AsyncSingleFlight()


def _single_flight(key: tuple, fn) -> "asyncio.Future":
    return _INFLIGHT.run(key, None, fn)


@router.get("", response_class=HTMLResponse)
async def yas_page(request: Request, code: Optional[str] = None) -> HTMLResponse:
    codes = bond_universe.all_codes()
    if not codes:
        return _render(
            request,
            "yas.html",
            codes=[],
            selected=None,
            meta={},
            plazo=settings.default_plazo,
            default_value="",
            default_raw="",
            quote0="DIRTY",
            drv0="dirty",
            margen0=False,
        )

    selected = code if code in codes else codes[0]
    # Autofill por defecto: último precio del activo seleccionado (modo precio),
    # convertido al basis de la ficha (una especie pesos de hard-dollar — GD30,
    # AL30, …O — divide por el FX de pago; antes el last ARS crudo entraba a la
    # ficha en dólares y el autofill precargaba un precio 1500×). El input
    # muestra 4 decimales; el crudo viaja en `value_raw` (precisión completa).
    last = pricing.market_last_native(selected, settings.default_plazo)
    default_value = "" if last is None else _fmt_input(last)
    default_raw = "" if last is None else repr(float(last))
    meta = pricing.bond_meta(selected)
    # Celda que arranca mandando: la de la convención de cotización de la ficha
    # (ahí va el último de mercado). `margen0`: si el bono tiene tasa variable
    # con índice, la celda de margen arranca habilitada (sin saltos al cargar).
    quote0 = str(meta.get("quote_price_cnv") or "DIRTY").upper()
    return _render(
        request,
        "yas.html",
        codes=codes,
        selected=selected,
        meta=meta,
        plazo=settings.default_plazo,
        settle=pricing.settlement_date_str(settings.default_plazo),
        default_value=default_value,
        default_raw=default_raw,
        quote0=quote0,
        drv0="clean" if quote0 == "CLEAN" else "dirty",
        margen0=(meta.get("tipo_tasa_interes") in ("VARIABLE", "VARIABLE_CAP") and bool(meta.get("index"))),
    )


def _fmt_input(v: float) -> str:
    """Valor para MOSTRAR en el input: es-AR, hasta 4 decimales sin ceros de
    más (70.633307 → '70,6333'; 100.0 → '100'; 0.14 → '0,14')."""
    txt = f"{float(v):.4f}".rstrip("0").rstrip(".")
    return txt.replace(".", ",")


def _valor_efectivo(value: str, value_raw: str) -> tuple[Optional[float], str]:
    """(valor numérico, estado) del form: `value_raw` (crudo del autofill, lo
    vacía Alpine al editar) gana sobre `value` si ambos parsean y coinciden a
    4 decimales — así el cálculo conserva la precisión del mercado sin mostrar
    un número de 6-8 decimales. Estados: 'vacio' | 'invalido' | 'ok'."""
    v = _parse_ar_number(value)
    if v is None:
        return None, ("vacio" if not (value or "").strip() else "invalido")
    raw = _parse_ar_number(value_raw) if (value_raw or "").strip() else None
    if raw is not None and abs(round(raw, 4) - round(v, 4)) < 1e-9:
        return raw, "ok"
    return v, "ok"


# Celdas de la pantalla. Las de precio aceptan el crudo del autofill
# (`value_raw`); las de tasa y la paridad viajan en % cuando el form manda
# `u=pct` (así se leen en la celda) y en decimal en el contrato de siempre.
_MODOS_PRECIO = ("precio", "dirty", "clean")
_MODOS_PCT = ("tir", "tna", "margen", "paridad")
CELDAS = ("dirty", "clean", "paridad", "tir", "tna", "margen")


def _entrada(mode: str, value: str, value_raw: str, u: str = "") -> tuple[str, Optional[float], str]:
    """(modo, valor para `compute_metrics`, estado) de lo que mandó el form.
    El valor de una celda en % se pasa a fracción dividiendo en DECIMAL
    (43,45 → 0,4345 exacto, no 0,43450000000000005)."""
    mode = (mode or "precio").strip().lower()
    v, estado = _valor_efectivo(value, value_raw if mode in _MODOS_PRECIO else "")
    if v is not None and u == "pct" and mode in _MODOS_PCT:
        v = float(Decimal(repr(v)) / Decimal(100))
    return mode, v, estado


def _txt(x: Any, nd: int = 4) -> str:
    """Texto de una celda: es-AR con `nd` decimales; '' si no hay número."""
    try:
        f = float(x)
    except (TypeError, ValueError):
        return ""
    return fmt_num(f, nd) if math.isfinite(f) else ""


def _canon(x: Any) -> str:
    """Lo que tipeó el usuario, prolijo: separador de miles y TODOS sus
    decimales (82500 → '82.500'; 43.45 → '43,45'). Vuelve a parsear al mismo
    número: la celda que manda se puede reescribir así sin cambiar el cálculo."""
    try:
        f = float(x)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(f):
        return ""
    d = Decimal(repr(f))
    txt = f"{d:,f}"
    if "." in txt:
        txt = txt.rstrip("0").rstrip(".")
    ent, _, dec = txt.partition(".")
    return ent.replace(",", ".") + ("," + dec if dec else "")


def _val_bloque(idx: Optional[dict]) -> Optional[dict]:
    """Bloque «Valores para la valuación» desde `index_applied`: qué índice /
    tipo de cambio / tasa valúa al bono, su valor como texto de celda, de
    dónde sale y qué override lo cambia (`param`). None = este bono no ajusta
    por nada editable."""
    if not idx or not idx.get("kind"):
        return None
    kind = idx["kind"]
    v = idx.get("value")
    custom = bool(idx.get("custom"))
    sub = ""
    if kind in ("CER", "UVA"):
        titulo = f"{kind} de la liquidación"
        if idx.get("fecha"):
            sub = fmt_date(idx["fecha"])
            if idx.get("lag") is not None:
                sub += f" · lag {int(idx['lag'])}"
        if idx.get("estimado"):
            sub += " · estimado"
        if not idx.get("editable"):
            sub = (sub + " · " if sub else "") + "proyectado: se cambia en Proyecciones"
    elif kind == "FX":
        titulo = "Dólar A3500 aplicable"
        if idx.get("intradia"):
            sub = f"mayorista intradía ({idx.get('fuente') or 'SIOPEL'})"
        elif idx.get("fecha"):
            sub = f"cierre del {fmt_date(idx['fecha'])}"
    else:
        nombre = (idx.get("label") or "").split(" ")[0] or "Tasa"
        titulo = f"{nombre} aplicable (TNA %)"
        sub = "promedio de las últimas 5 ruedas"
    if custom:
        auto = idx.get("auto")
        if auto is None or auto != auto:
            sub = "valor a mano"
        elif kind == "CER" and idx.get("auto_estimado"):
            # Sin el CER publicado para esa fecha la app no valúa: la
            # referencia es el proyectado.
            sub = f"sin publicar para esa fecha · proyectado {_txt(auto)}"
        else:
            sub = f"la app usaría {_txt(auto)}"
        if idx.get("prox_publicado"):
            # ~10 ruedas antes de un pago: ese cupón, los corridos y el valor
            # técnico ya tienen su índice publicado y no siguen al valor a mano.
            sub += f" · el próximo cupón ya tiene su {kind} publicado: no cambia (tampoco el valor técnico)"
    return {"kind": kind, "param": idx.get("param") or "", "titulo": titulo,
            "txt": _txt(v), "sub": sub, "custom": custom,
            "editable": bool(idx.get("editable"))}


def _val_de_meta(meta: dict) -> Optional[dict]:
    """Respaldo del bloque de valuación cuando la ficha NO pudo valuar a esa
    liquidación (lo típico: falta el CER / UVA de esa fecha porque el BCRA no
    respondió): se arma con la ficha, vacío y editable, así el usuario puede
    escribir el índice a mano y valuar igual. None = la ficha no ajusta."""
    aj = str(meta.get("ajuste_sobre_capital") or "").upper()
    tipo = str(meta.get("tipo_tasa_interes") or "").upper()
    idx = str(meta.get("index") or "").upper()
    base = {"txt": "", "custom": False}
    if "CER" in aj or "UVA" in aj:
        kind = "CER" if "CER" in aj else "UVA"
        proy = "PROYECTADO" in aj
        return {**base, "kind": kind, "param": "idx", "titulo": f"{kind} de la liquidación",
                "sub": ("proyectado: se cambia en Proyecciones" if proy
                        else "sin dato para esa liquidación · escribilo para valuar"),
                "editable": not proy}
    if "A3500" in aj:
        return {**base, "kind": "FX", "param": "fx", "titulo": "Dólar A3500 aplicable",
                "sub": "sin dato · escribilo para valuar", "editable": aj == "A3500"}
    if tipo in ("VARIABLE", "VARIABLE_CAP") and idx in ("TAMAR", "BADLAR"):
        return {**base, "kind": "BENCH", "param": "bench", "titulo": f"{idx} aplicable (TNA %)",
                "sub": "sin dato · escribila para valuar", "editable": True}
    return None


# Valor de valuación a mano que NO se aplica: qué se le dice al usuario. El
# dólar y el CER / UVA tienen que ser positivos; la tasa (TNA %) puede ser 0.
_RECHAZO = {"fx": "tiene que ser un número mayor que cero",
            "idx": "tiene que ser un número mayor que cero",
            "bench": "tiene que ser un número, cero o más"}


def _override(txt: str, param: str) -> Tuple[Optional[float], bool]:
    """(valor, rechazado) de un valor de valuación tipeado. Vacío = sin
    override. Algo que no es un número, o que no vale para ese parámetro (un
    dólar o un índice en 0 o negativo, una tasa negativa), NO se aplica y se
    avisa: antes el dólar en 0 daba precio cero, el índice en 0 se ignoraba
    en silencio y la pantalla seguía diciendo «a mano»."""
    if not (txt or "").strip():
        return None, False
    v = _parse_ar_number(txt)
    if v is None or not math.isfinite(v):
        return None, True
    if v < 0 or (v == 0 and param != "bench"):
        return None, True
    return v, False


# Una tasa de más de ±1.000.000 % es un precio fuera de escala (p. ej. un
# precio por 1 VN en una ficha que cotiza por 100): la celda queda vacía en
# vez de mostrar 22 dígitos.
_TASA_MAX = 1e6


def _pct_txt(x: Any) -> str:
    try:
        f = float(x) * 100.0
    except (TypeError, ValueError):
        return ""
    return _txt(f) if math.isfinite(f) and abs(f) <= _TASA_MAX else ""


def _error_legible(metrics: dict, meta: dict) -> dict:
    """El error de un cálculo, en palabras cuando se sabe qué pasó. Hoy un
    caso: a un bono CER le falta el índice de la liquidación (el BCRA no
    respondió y la serie quedó atrás) y rentafija tira `KeyError:
    datetime.date(…)`. Se puede valuar igual escribiendo el CER a mano."""
    err = str(metrics.get("error") or "")
    aj = str(meta.get("ajuste_sobre_capital") or "").upper()
    if err.startswith("KeyError: datetime.date(") and aj in ("CER", "UVA"):
        try:
            y, m, d = (int(x) for x in err[err.index("(") + 1:err.index(")")].split(","))
            cuando = f" del {d:02d}/{m:02d}/{y}"
        except ValueError:
            cuando = " de esa fecha"
        return {**metrics, "error": (f"Falta el {aj}{cuando}: la serie del BCRA no llega hasta ahí. "
                                     f"Escribí el {aj} de la liquidación en «Valores para la valuación» "
                                     "para valuar igual.")}
    if err.startswith("ValueError: La TNA no puede"):
        return {**metrics, "error": err[len("ValueError: "):]}   # ya está en palabras
    return metrics


def _cells(metrics: dict, ticket: dict, mode: str, estado: str, meta: dict,
           sim_importe: bool, ctx: Optional[dict] = None, eco: Optional[dict] = None,
           rechazados: Optional[set] = None) -> dict:
    """Lo que el cliente vuelca en las celdas después de cada cálculo (JSON
    en `#yas-cells`): texto es-AR de cada celda, el bloque de valuación, la
    simulación al centavo y los rótulos que dependen del bono. `eco` =
    {campo: [texto recibido, texto prolijo]} de lo que tipeó el usuario: el
    cliente reescribe su celda con el prolijo sólo si sigue diciendo lo que
    el server recibió (y no la está editando)."""
    ok = estado == "ok" and not metrics.get("error")
    src = metrics if ok else (ctx or {})
    tipo = (src.get("tipo_tasa_interes") or meta.get("tipo_tasa_interes") or "")
    index = src.get("index") or meta.get("index") or ""
    has_margen = tipo in ("VARIABLE", "VARIABLE_CAP") and bool(index)
    out: dict = {
        "estado": estado if not metrics.get("error") else "error",
        "mode": mode,
        "quote": str(meta.get("quote_price_cnv") or "DIRTY").upper(),
        "moneda": meta.get("moneda") or "",
        "tna_label": src.get("tna_convention_label") or "",
        "has_margen": has_margen,
        "index": index,
        "val": _val_bloque(src.get("index_applied")) or _val_de_meta(meta),
        "c": {k: "" for k in CELDAS},
        "sim": {"nominales": "", "importe": "", "principal": "", "interes": "", "nota": ""},
        "eco": eco or {},
    }
    val = out["val"]
    if val and val.get("param") in (rechazados or ()):
        # Lo que tipeó no vale: se valuó con el de la app y la pantalla lo dice
        # (el cliente conserva el texto para que lo corrija).
        usa = f" Se usa {val['txt']}." if val.get("txt") else ""
        val.update(rechazado=True, custom=False,
                   sub=f"No vale ({_RECHAZO.get(val['param'], 'no es un número')}).{usa}")
    if not ok:
        return out
    out["c"] = {
        "dirty": _txt(metrics.get("precio_pct")),
        "clean": _txt(metrics.get("precio_clean_pct")),
        "paridad": _pct_txt(metrics.get("paridad")),
        "tir": _pct_txt(metrics.get("tirea")),
        "tna": _pct_txt(metrics.get("tna")),
        "margen": _pct_txt(metrics.get("margen_tna")) if has_margen else "",
    }
    vn = ticket.get("vn_ticket")
    if vn is not None and not math.isfinite(float(vn)):
        vn = None                      # sin cantidad válida: la simulación queda vacía
    nota = ""
    if sim_importe and ticket.get("resto") is not None:
        if not vn:
            nota = "El importe no alcanza para 1 nominal."
        elif ticket["resto"] >= 0.005:
            nota = f"Entran {fmt_int(vn)} nominales · sobran {fmt_money(ticket['resto'], 2)}"
        else:
            nota = f"Entran {fmt_int(vn)} nominales, justo."
    if vn is not None and metrics.get("precio") and not _txt(ticket.get("monto_total"), 2):
        # nominales o importe absurdos (más de lo que entra en un monto al
        # centavo): sin números, con el motivo
        vn, nota = None, "Cantidad fuera de escala."
    out["sim"] = {
        "nominales": "" if vn is None else (fmt_int(vn) if float(vn).is_integer() else _txt(vn, 2)),
        "importe": _txt(ticket.get("monto_total"), 2),
        "principal": _txt(ticket.get("principal"), 2),
        "interes": _txt(ticket.get("interes"), 2),
        "nota": nota,
    }
    return out


@router.get("/ficha", response_class=HTMLResponse)
async def yas_ficha(request: Request, code: str = "", plazo: str = "24hs") -> HTMLResponse:
    """Ficha estática del instrumento (identificación, convenciones, rescate
    anticipado). Sólo `bond_meta` (memoizado) + la fecha de liquidación del
    plazo: no depende del precio, así que se ve aunque no haya valor ni
    cotización. La pide el form al cambiar de bono o de plazo (no en cada
    tecleo: el recompute ya no la re-renderiza por OOB como el strip viejo)."""
    code = bond_universe.resolve(code) or code
    return _render(request, "partials/yas_ficha.html",
                   meta=pricing.bond_meta(code), plazo=plazo,
                   settle=pricing.settlement_date_str(plazo))


# Más allá de esto un float ya no guarda el número tipeado (1e30 se
# "emprolijaba" a 31 dígitos de ruido): no se reescribe la celda.
_ECO_MAX = 1e15


def _eco(value: Optional[str] = None, nominales: Optional[str] = None,
         importe: Optional[str] = None, overrides: Optional[dict] = None) -> dict:
    """{campo: [texto recibido, texto prolijo]} de cada cosa que tipeó el
    usuario y parsea (ver `_cells`). El importe va con dos decimales."""
    out: dict = {}
    for campo, txt in (("value", value), ("nominales", nominales)):
        v = _parse_ar_number(txt) if txt else None
        if v is not None and abs(v) < _ECO_MAX:
            out[campo] = [txt, _canon(v)]
    v = _parse_ar_number(importe) if importe else None
    if v is not None and abs(v) < _ECO_MAX:
        out["importe"] = [importe, fmt_money(round(v, 2), 2)]
    for param, (txt, v) in (overrides or {}).items():
        if txt and v is not None:
            out[param] = [txt, _canon(v)]
    return out


@router.post("/recompute", response_class=HTMLResponse)
async def yas_recompute(
    request: Request,
    code: str = Form(...),
    mode: str = Form("precio"),
    value: str = Form(""),
    nominales: str = Form(""),
    plazo: str = Form("24hs"),
    settle_custom: str = Form(""),
    fx_override: str = Form(""),
    freq_override: str = Form(""),
    base_override: str = Form(""),
    bench_override: str = Form(""),
    value_raw: str = Form(""),
    u: str = Form(""),
    idx_override: str = Form(""),
    importe: str = Form(""),
    sim: str = Form(""),
) -> HTMLResponse:
    mode, parsed_value, estado = _entrada(mode, value, value_raw, u)
    celdas = u == "pct"
    parsed_freq = _parse_ar_number(freq_override)
    parsed_base = _parse_ar_number(base_override)
    # Valores de valuación a mano: dólar, TAMAR / BADLAR (TNA %) y CER / UVA
    # de la liquidación. Lo que no vale no se aplica y se avisa (`rechazados`).
    parsed_fx, mal_fx = _override(fx_override, "fx")
    parsed_bench, mal_bench = _override(bench_override, "bench")
    parsed_idx, mal_idx = _override(idx_override, "idx")
    rechazados = {p for p, mal in (("fx", mal_fx), ("bench", mal_bench), ("idx", mal_idx)) if mal}
    # «Monto a gastar»: el importe manda y los nominales salen del precio.
    sim_importe = sim == "importe"
    parsed_imp = _parse_ar_number(importe) if sim_importe else None
    parsed_nom = _parse_ar_number(nominales)
    if not celdas:
        # Contrato de siempre (Nueva especie, pedidos viejos): sin cantidad
        # válida, 1.000.000; un importe que no vale vuelve a los nominales.
        parsed_nom = parsed_nom or 1_000_000.0
        sim_importe = sim_importe and parsed_imp is not None and parsed_imp > 0
        parsed_imp = parsed_imp if sim_importe else None
    elif sim_importe:
        # Celdas: lo que el usuario ve es lo que se calcula. Un importe vacío,
        # en cero o inválido deja la simulación vacía (antes caía en silencio a
        # los nominales anteriores).
        if not (parsed_imp is not None and math.isfinite(parsed_imp) and parsed_imp > 0):
            parsed_imp, parsed_nom = None, None
            sim_importe = False
    elif not (parsed_nom is not None and math.isfinite(parsed_nom) and parsed_nom > 0):
        # Nominales vacíos, en cero o negativos: sin monto (antes se calculaba
        # con 1.000.000 mientras la celda decía 0).
        parsed_nom = None
    settle = settle_custom.strip() or pricing.settlement_date_str(plazo)
    meta = pricing.bond_meta(code)
    freq = int(parsed_freq) if parsed_freq else None
    base = int(parsed_base) if parsed_base else None
    ovs = {"fx": (fx_override, parsed_fx), "idx": (idx_override, parsed_idx),
           "bench": (bench_override, parsed_bench)}

    if parsed_value is None:
        # Sin valor / inválido: zona de resultados neutra (sin rojos ni tarjetas
        # vacías) + aviso pegado al campo (OOB). Sin cálculo ni ticket; sólo el
        # contexto de la ficha a esa liquidación (qué índice la valúa), que
        # sale del memo de flujos, para que el bloque de valuación no quede
        # con los datos del bono anterior.
        ctx = await asyncio.get_running_loop().run_in_executor(
            None, lambda: pricing.contexto_valuacion(code, settle, parsed_fx, parsed_bench,
                                                     parsed_idx, freq, base))
        return _render(
            request,
            "partials/yas_result.html",
            estado=estado,
            metrics={},
            ticket={},
            meta=meta,
            mode=mode,
            hint=_hint(mode, estado, None, value_raw, pct=u == "pct"),
            cells=_cells({}, {}, mode, estado, meta, False, ctx, _eco(overrides=ovs), rechazados),
        )

    # compute_metrics + ticket_rows son GIL-bound (el calc legacy no libera el
    # GIL); un CER pesado llega a ~64-76 ms. En el handler async bloquearían el
    # event loop y con él /market/seq y los paneles live de todos. Al pool.
    def _calc():
        m = pricing.compute_metrics(
            code=code,
            mode=mode,
            value=parsed_value,
            settle=settle,
            fx_override=parsed_fx,
            freq_override=freq,
            base_override=base,
            bench_override=parsed_bench,
            sens=True,                    # convexidad y average life: la ficha las muestra
            idx_override=parsed_idx,
        )
        return m, pricing.ticket_rows(m, nominales=parsed_nom if parsed_nom is not None else float("nan"),
                                      importe=parsed_imp if sim_importe else None)

    key = (code, mode, parsed_value, settle, parsed_nom, parsed_fx, parsed_freq, parsed_base,
           parsed_bench, parsed_idx, parsed_imp if sim_importe else None)
    metrics, ticket = await _single_flight(key, _calc)
    ctx = None
    if metrics.get("error"):
        metrics = _error_legible(metrics, meta)
        # El cálculo falló (precio en cero, bono vencido…) pero la ficha puede
        # saber igual qué índice la valúa: el bloque de valuación no tiene que
        # decir «sin dato» cuando el dato está. Si de verdad falta el índice,
        # `contexto_valuacion` devuelve {} y queda el respaldo de la ficha.
        ctx = await asyncio.get_running_loop().run_in_executor(
            None, lambda: pricing.contexto_valuacion(code, settle, parsed_fx, parsed_bench,
                                                     parsed_idx, freq, base))
    # Eco de lo tipeado. La celda de precio con el crudo del autofill no se
    # reescribe (muestra 4 decimales a propósito; el crudo viaja aparte).
    eco = _eco(value=None if (value_raw or "").strip() else value,
               nominales=None if (sim_importe or parsed_nom is None) else nominales,
               importe=importe if sim_importe else None, overrides=ovs)
    ck = curves_svc.curve_key_for(code)
    cdef = curves_svc.curve_def(ck or "") if ck else None
    return _render(
        request,
        "partials/yas_result.html",
        estado="ok",
        metrics=metrics,
        curve_key=ck,
        curve_label=cdef.label if cdef else None,
        ticket=ticket,
        meta=meta,
        mode=mode,
        plazo=plazo,
        hint=_hint(mode, "ok", parsed_value, value_raw, metrics, pct=u == "pct"),
        cells=_cells(metrics, ticket, mode, "ok", meta, sim_importe, ctx, eco, rechazados),
        # tenencia filtrada por los fondos visibles del usuario (None = todos)
        position=positions.position_for(code, auth_svc.visible_fondos_for(request)),
        especie=delta_especies.info(code),
    )


def _hint(mode: str, estado: str, value: Optional[float], value_raw: str,
          metrics: Optional[dict] = None, pct: bool = False) -> dict:
    """Línea de ayuda del valor ingresado (OOB en cada recompute): qué valor
    entró y de dónde. `cls` = '' | 'is-invalid' | 'is-empty'. `pct` = la
    pantalla de celdas (tasas en %): dice qué celda manda."""
    if estado == "invalido":
        return {"cls": "is-invalid", "text": "No es un número · usá coma decimal, ej. 87,30"}
    if estado == "vacio":
        return {"cls": "is-empty", "text": "sin valor · ingresá uno a mano o elegí un bono con cotización"}
    raw = (value_raw or "").strip()
    if mode in _MODOS_PRECIO:
        if raw and value is not None and abs(value - round(value, 4)) > 1e-9:
            return {"cls": "", "text": f"del mercado · precisión interna {str(value).replace('.', ',')}"}
        if pct:
            return {"cls": "", "text": "precio: último de mercado" if raw else "precio a mano: las tasas salen de ahí"}
        return {"cls": "", "text": "del mercado" if raw else "manual"}
    if value is None:
        return {"cls": "", "text": ""}
    from backend.locale_ar import fmt_pct
    if pct:
        nombre = {"tir": "TIREA", "tna": "TNA", "margen": "margen", "paridad": "paridad"}.get(mode, "")
        return {"cls": "", "text": f"{nombre} a mano: el precio sale de ahí" if nombre else ""}
    if mode == "tir":
        return {"cls": "", "text": f"= {fmt_pct(value, 2)} efectiva anual"}
    if mode == "tna":
        return {"cls": "", "text": f"= {fmt_pct(value, 2)} nominal anual"}
    if mode == "margen":
        return {"cls": "", "text": f"= {fmt_pct(value, 2)} sobre el benchmark"}
    if mode == "paridad":
        return {"cls": "", "text": f"= {fmt_pct(value, 2)} del valor técnico"}
    return {"cls": "", "text": ""}


@router.post("/tr", response_class=HTMLResponse)
async def yas_tr(
    request: Request,
    code: str = Form(...),
    mode: str = Form("precio"),
    value: str = Form(""),
    nominales: str = Form("1000000"),
    plazo: str = Form("24hs"),
    settle_custom: str = Form(""),
    fx_override: str = Form(""),
    freq_override: str = Form(""),
    base_override: str = Form(""),
    bench_override: str = Form(""),
    tasa_salida: str = Form(""),
    fecha_salida: str = Form(""),
    value_raw: str = Form(""),
    u: str = Form(""),
    idx_override: str = Form(""),
) -> HTMLResponse:
    """Total return puntual de la ficha: entrada al estado actual del form YAS
    (hx-include), salida a `tasa_salida` (TIREA decimal; vacío = flat) en
    `fecha_salida` (DD/MM/AAAA; vacío = settle + 90 días). GIL-bound → pool."""
    mode, parsed_value, estado = _entrada(mode, value, value_raw, u)
    parsed_nom = _parse_ar_number(nominales) or 1_000_000.0
    # Mismos valores de valuación que el cálculo de arriba: lo que `_override`
    # rechaza ahí tampoco entra acá.
    parsed_fx = _override(fx_override, "fx")[0]
    parsed_freq = _parse_ar_number(freq_override)
    parsed_base = _parse_ar_number(base_override)
    parsed_bench = _override(bench_override, "bench")[0]
    parsed_idx = _override(idx_override, "idx")[0]
    parsed_salida = _parse_ar_number(tasa_salida)
    if parsed_salida is not None and u == "pct":
        # La pantalla de celdas muestra todo en %: la tasa de salida también.
        parsed_salida = float(Decimal(repr(parsed_salida)) / Decimal(100))

    if parsed_value is None:
        # Sin valor en la ficha: estado neutro (no es un error del TR).
        return _render(request, "partials/yas_tr.html",
                       tr={"vacio": True, "estado": estado},
                       tasa_salida=tasa_salida, fecha_salida=fecha_salida)

    settle = settle_custom.strip() or pricing.settlement_date_str(plazo)

    def _calc():
        return pricing.tr_puntual(
            code=code, mode=mode, value=parsed_value, settle=settle,
            tir_salida=parsed_salida, fecha_salida=fecha_salida.strip() or None,
            nominales=parsed_nom, fx_override=parsed_fx,
            freq_override=int(parsed_freq) if parsed_freq else None,
            base_override=int(parsed_base) if parsed_base else None,
            bench_override=parsed_bench,
            idx_override=parsed_idx,
        )

    tr = await asyncio.get_running_loop().run_in_executor(None, _calc)
    return _render(request, "partials/yas_tr.html", tr=tr,
                   tasa_salida=tasa_salida, fecha_salida=fecha_salida)


@router.get("/market", response_class=HTMLResponse)
@seq_cached(ttl=2.0)
async def yas_market_card(
    request: Request,
    code: str = "",
    plazo: str = "24hs",
    mode: str = "precio",
    value: str = "",
    value_raw: str = "",
) -> HTMLResponse:
    """HTMX partial — bid / offer / last / OHLC for a bond from the store.

    El `code` viene por query (hx-include del form), no en la URL — así el
    panel sigue al bono seleccionado en vez de quedar fijo al inicial. `mode`
    / `value` sólo deciden el tag «en uso» del Last (modo precio y el valor de
    la ficha = el último convertido al basis de la ficha).
    """
    store = marketdata_store.get_store()
    symbol = syms.md_symbol(code, plazo) if code else ""
    snap = store.get(symbol) if symbol else None
    en_uso = False
    # «en uso»: la celda de precio que manda es la de la convención de la ficha
    # (el autofill pone el último ahí) y su valor es el último de mercado.
    quote = str((pricing.bond_meta(code) or {}).get("quote_price_cnv") or "DIRTY").upper()
    es_precio = mode == "precio" or mode == ("clean" if quote == "CLEAN" else "dirty")
    if snap is not None and es_precio and getattr(snap, "last", None) is not None:
        v, _ = _valor_efectivo(value, value_raw)
        nat = pricing.market_last_native(code, plazo) if v is not None else None
        en_uso = nat is not None and abs(round(nat, 4) - round(v, 4)) < 1e-9
    snap_d = snap.to_dict() if snap else None
    if snap_d and snap_d.get("vwap") is not None:
        # Efectivo / nominales es precio por 1 VN: ×100 para la escala del
        # Last (igual que la columna VWAP de Mercado y el libro). Sin esto la
        # tarjeta mostraba 0,5677 al lado de un último de 56,77.
        snap_d["vwap"] = snap_d["vwap"] * 100.0
    return _render(
        request,
        "partials/yas_market_card.html",
        snap=snap_d,
        symbol=symbol,
        code=code,
        plazo=plazo,
        en_uso=en_uso,
    )


# ── Mini-histórico de la ficha (precio + TIR desde la base BYMA) ────────────
def _spark(pairs, scale=1.0, w=300, h=64):
    """Sparkline SVG de una serie [(iso_date, val)] ya filtrada de Nones.
    Devuelve dict para el template (path + último punto + rango) o None."""
    if len(pairs) < 2:
        return None
    vals = [v * scale for _, v in pairs]
    vmin, vmax = min(vals), max(vals)
    span = (vmax - vmin) or (abs(vmax) * 0.01 or 1.0)
    pad = span * 0.08
    lo, hi = vmin - pad, vmax + pad
    n = len(vals)
    pts = [(round(4 + i * (w - 8) / (n - 1), 1),
            round(4 + (1 - (v - lo) / (hi - lo)) * (h - 8), 1)) for i, v in enumerate(vals)]
    return {
        "w": w, "h": h,
        "path": "M " + " L ".join(f"{x},{y}" for x, y in pts),
        "x1": pts[-1][0], "y1": pts[-1][1],
        "vmin": vmin, "vmax": vmax,
        "first": vals[0], "last": vals[-1],
        "d0": pairs[0][0], "d1": pairs[-1][0], "n": n,
    }


def _hist_ctx(code: str, dias: int) -> dict:
    """Series del bono desde la base histórica (cacheada en memoria): lookup
    O(1) por código + slicing de ≤250 puntos + armado de 2 SVGs (~µs). Si el
    código exacto no está (p. ej. ficha hermana), matchea por base md."""
    from backend.services import historico_byma

    c = historico_byma.ensure_loaded()
    entry = c["by_code"].get(code) if c["loaded"] else None
    if entry is None and c["loaded"] and code:
        base = syms.calc_to_md_code(code)
        cands = sorted((e for e in c["by_code"].values() if e.get("base") == base),
                       key=lambda e: e.get("proy", 0))
        entry = cands[0] if cands else None
    charts = []
    if entry is not None:
        for metric, label, scale, unit in (("Last Price", "Precio", 1.0, ""),
                                           ("TIREA", "TIREA", 100.0, "%")):
            vals = (entry.get("vals") or {}).get(metric)
            if not vals:
                continue
            pairs = [(d, v) for d, v in zip(entry["dates"], vals) if v is not None][-dias:]
            sp = _spark(pairs, scale)
            if sp is None:
                continue
            if metric == "Last Price":
                delta = (sp["last"] / sp["first"] - 1.0) * 100.0 if sp["first"] else None
                delta_unit, good_when_up = "%", True
            else:
                delta = sp["last"] - sp["first"]           # ya en puntos de TIR
                delta_unit, good_when_up = " pp", False    # TIR abajo = rally = verde
            def _fmt(iso: str) -> str:
                return f"{iso[8:10]}/{iso[5:7]}/{iso[2:4]}" if len(iso) >= 10 else iso
            charts.append({**sp, "label": label, "unit": unit,
                           "d0_fmt": _fmt(sp["d0"]), "d1_fmt": _fmt(sp["d1"]),
                           "delta": delta, "delta_unit": delta_unit,
                           "delta_up": (delta is not None and
                                        ((delta >= 0) == good_when_up))})
    return {"code": code, "dias": dias, "charts": charts,
            "hist_loaded": c["loaded"]}


@router.get("/hist", response_class=HTMLResponse)
async def yas_hist(request: Request, code: str = "", dias: int = 90) -> HTMLResponse:
    """Mini-histórico de la ficha (carga LAZY: la ficha nunca lo espera).
    Datos de la base en memoria; el executor sólo cubre la carga fría del
    Excel en el primer hit tras un boot sin warm."""
    dias = max(10, min(int(dias or 90), 250))
    ctx = await asyncio.get_running_loop().run_in_executor(None, _hist_ctx, code, dias)
    return _render(request, "partials/yas_hist.html", **ctx)
