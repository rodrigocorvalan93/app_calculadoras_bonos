"""Posiciones + Matriz de tenencias (pestañas separadas).

Sirve del cache de `services.positions` (carga única; ?refresh=1 relee).
Enriquece cada tenencia con métricas vivas (TIREA/TNA/Duration/last) vía el
motor de curvas y arma el resumen de composición (Clase / Categoría / Tasa /
Calificación × Monto/%PN) matcheando Cod_Delta ↔ ticker del universo.
"""
from __future__ import annotations

import asyncio
import threading
import time
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from backend.routes.curves import _row_for_code
from backend.services import auth, bond_universe, clasificacion, delta_especies, esco, positions, pricing, svg_charts
from backend.services import fx as fx_svc
from backend import locale_ar

_TZ_BA = ZoneInfo("America/Argentina/Buenos_Aires")

router = APIRouter(tags=["posiciones"])

# Visibilidad de fondos POR USUARIO (auth.visible_fondos_for): None = todos.
# El filtro entra por acá en cada endpoint y baja al provider — un fondo no
# visible no aparece en el selector, ni por ?fondo= a mano (URL-hack), ni como
# columna de la matriz.


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(request, template, ctx)


# ── categorización (lee atributos del Bono del universo) ───────────────────
def _bono(code: Optional[str]):
    return bond_universe.get(code) if code else None


def _calc(h: Dict[str, Any]) -> Optional[str]:
    """Código de la FICHA que describe y valúa la tenencia: el suyo si tiene
    ficha propia; si no, el que concilia `services.esco` (ESCO escribe un bono
    en dólares como su ticker de pesos + "D": TTCDOD → TTCDC, GD30D → GD30C;
    o con un código propio: YPF34 → YM34C). Sin conciliación, el código tal
    cual (sin ficha, como siempre)."""
    code = h.get("cod_delta")
    if not code:
        return None
    f = esco.resolver_h(h)
    return f.calc if f is not None else code


def _fila_precio(h: Dict[str, Any], f, plazo: str, settle: Optional[str]):
    """Fila de precio + métricas de la tenencia. Con ficha propia, la de
    siempre. Conciliada por `esco`: la ficha nativa — en un fondo en DÓLARES
    con su ticker nativo (precio en dólares, lo que pide el desk); en un fondo
    en PESOS con la especie en pesos del mismo bono (el precio ÷ FX entra a la
    misma ficha, así el Last queda en la moneda del Valor del fondo)."""
    code = h.get("cod_delta")
    if not code:
        return None
    mon = positions.fondo_moneda(h.get("cod_fondo"))
    if f is None:
        return _con_canje(_row_for_code(code, plazo, settle=settle), code, mon, plazo)
    calc = f.calc
    en_dolares = (mon in ("USD", "USB")) if mon else code.upper().strip()[-1:] in ("D", "C")
    nativa = esco.es_dolar(calc) and calc[-1:] in ("C", "D")     # su ticker cotiza en dólares
    if not esco.es_dolar(calc):
        m, px_dolar = _row_for_code(calc, plazo, settle=settle), False
    elif en_dolares:
        m, px_dolar = _row_for_code(calc, plazo, settle=settle), nativa
    else:
        m, px_dolar = None, False
        tk = h.get("ticker")
        # la especie en pesos con ficha propia, SÓLO si es del mismo bono
        if (tk and tk != calc and tk[-1:] not in ("C", "D") and esco.es_dolar(tk)
                and (pricing.native_dollar_code(tk) or tk) == calc):
            m = _row_for_code(tk, plazo, settle=settle)
        if (m is None or not m.get("price_source")) and nativa:
            m = _row_for_code(calc, plazo, leg="ARS", settle=settle)
        if m is None or not m.get("price_source"):
            m, px_dolar = _row_for_code(calc, plazo, settle=settle), nativa
    # Nunca un Last en OTRA moneda que la del Valor del fondo: el "Ret. día"
    # (Last vs precio de valuación, reescalado por potencias de 10) daba −33 %
    # con un precio en dólares contra una valuación en pesos. TIR y duration
    # valen igual; el precio de pantalla queda vacío.
    if m is not None and px_dolar != en_dolares and m.get("last") is not None:
        m = dict(m)                     # copia: la fila está memoizada y es compartida
        m["last"] = None
        m["price_source"] = None
        return m
    return _con_canje(m, calc, mon, plazo) if en_dolares else m


_DOLAR_TXT = {"USD": "cable", "USB": "MEP"}


def _con_canje(m, priced: Optional[str], mon: Optional[str], plazo: str):
    """ESCO contabiliza UN solo dólar por fondo (regla del desk, 18/11): en un
    fondo CABLE (USD) a un bono que cotiza en MEP se le saca el canje
    (× MEP / CCL) y en un fondo MEP (USB) a un bono que cotiza en cable se le
    suma (× CCL / MEP). `priced` = el código cuyo ticker dio el Last: su pata
    es la Moneda de la ficha nativa (…C = USD, …D = USB). Sólo cambia el Last
    de PANTALLA (el que se compara con el precio de valuación del fondo): la
    TIR / duration son las del precio de mercado del bono en su dólar. Sin
    CCL / MEP implícito el Last queda crudo y la fila lo dice."""
    if m is None or mon not in _DOLAR_TXT or not priced or m.get("last") is None:
        return m
    if priced[-1:] not in ("C", "D"):
        return m
    pata = (pricing.bond_meta(priced) or {}).get("moneda")
    if pata not in _DOLAR_TXT or pata == mon:
        return m
    last = m["last"]
    conv = fx_svc.normalize_price(last, pata, mon, fx_svc.get_fx(plazo))
    m = dict(m)                         # copia: la fila está memoizada y es compartida
    de, a = _DOLAR_TXT[pata], _DOLAR_TXT[mon]
    if conv is None:
        m["canje"] = "sin canje"
        m["canje_txt"] = ("El fondo contabiliza dólar " + a + " y " + priced + " cotiza en dólar "
                          + de + ": falta el CCL / MEP implícito, el Last es el de " + priced
                          + " sin ajustar por canje.")
        return m
    m["last"] = conv
    m["canje"] = "canje"
    m["canje_txt"] = ("El fondo contabiliza dólar " + a + ": Last de " + priced + " (" + de + ") "
                      + locale_ar.fmt_num(last, 2) + (" × MEP / CCL" if mon == "USD" else " × CCL / MEP")
                      + " = " + locale_ar.fmt_num(conv, 2)
                      + (" (se le saca el canje)" if mon == "USD" else " (se le suma el canje)")
                      + ". TIR y duration: las del precio de mercado.")
    return m


def _ficha_leg(code: Optional[str]):
    """Fallback de ficha para PATAS FX sin match exacto en el universo: GD46D /
    GD30D (MEP de un global cuya ficha nativa es la …C) o MGCQOD (MEP de una ON
    de base …O) → prueba base, base+C, base+D. Cualquier pata es el MISMO papel
    (mismo vencimiento/emisor). Se usa sólo para atributos estáticos del papel
    (columna Vto); las métricas y la categoría siguen atadas al match exacto,
    que es el que define la valuación."""
    if not code:
        return None
    c = str(code).strip().upper()
    if len(c) > 2 and c[-1] in ("C", "D") and not c.endswith(("CC", "DD")):
        base = c[:-1]
        cands = [base, base + "C", base + "D"]
        if base.endswith("O") and len(base) > 2:
            # ONs: la pata FX REEMPLAZA la O final del ticker ARS (MGCQO →
            # MGCQD/MGCQC), pero el cod_delta de la cartera viene base+sufijo
            # (MGCQOD) → probar también las fichas con la O reemplazada.
            cands += [base[:-1] + "D", base[:-1] + "C"]
        for cand in cands:
            if cand != c:
                obj = _bono(cand)
                if obj is not None:
                    return obj
    return None


def _dual_label(obj) -> Optional[str]:
    """Etiqueta de bono dual, leída del campo `Industria` de la especie (p.ej.
    'Soberano ARS Dual CER/Tamar' o '… Dual Fija/Tamar'). None si no es dual.

    Detección por CONVENCIÓN DE NOMBRE, NO por lista de tickers: cualquier dual
    nuevo que emita el Tesoro entra solo, siempre que su `Industria` diga
    'Dual … Tamar'. No hay nada hardcodeado por código de especie.
    """
    if obj is None:
        return None
    ind = (getattr(obj, "industria", "") or "").upper()
    if "DUAL" not in ind or "TAMAR" not in ind:
        return None
    if "CER" in ind:
        return "Dual CER / TAMAR"
    if "FIJA" in ind:
        return "Dual Fija / TAMAR"
    return "Dual / TAMAR"                       # fallback para algún dual futuro


def _tasa(obj) -> str:
    if obj is None:
        return "(sin clasif.)"
    dual = _dual_label(obj)                     # dual = fija + variable (TAMAR)
    if dual:
        return dual
    if getattr(obj, "step_up", False):
        return "Step Up"
    tipo = (getattr(obj, "tipo_tasa_interes", "") or "").upper()
    idx = (getattr(obj, "index", "") or "").upper()
    if tipo in ("VARIABLE", "VARIABLE_CAP"):
        return idx or "Variable"
    if tipo == "FIJA":
        return "Fija"
    return "(sin clasif.)"


def _categoria(obj) -> str:
    if obj is None:
        return "(sin clasif.)"
    # Duales primero (antes del chequeo de CER): aunque ajustan por CER, los
    # queremos agrupados como duales. Sólo afecta esta categoría/display — NO el
    # pricing (TNA/TIREA siguen saliendo de ajuste/tipo_tasa, sin cambios).
    dual = _dual_label(obj)
    if dual:
        return dual
    aj = (getattr(obj, "ajuste_sobre_capital", "") or "").upper()
    mon = (getattr(obj, "moneda", "") or "").upper()
    if "CER" in aj:
        return "CER"
    if "UVA" in aj:
        return "UVA"
    if "A3500" in aj:
        return "USD-Linked"
    if mon == "USD":
        return "USD"
    if mon == "USB":
        return "USB"
    tasa = _tasa(obj)
    return {"Fija": "ARS Fija", "TAMAR": "ARS TAMAR", "BADLAR": "ARS BADLAR",
            "Step Up": "ARS Step Up"}.get(tasa, "ARS (s/tasa)")


def _venc_date(obj):
    """Vencimiento de la ficha como date (o None): admite date/datetime/Timestamp
    (los con hora se normalizan con .date(); un date pelado no tiene .hour)."""
    v = getattr(obj, "vencimiento", None) if obj is not None else None
    if v is None:
        return None
    try:
        return v.date() if hasattr(v, "hour") else v
    except Exception:  # noqa: BLE001
        return v


def _calif(obj) -> str:
    """Calificación local de la ficha (AA(arg), CCC-, …). Antes los soberanos
    devolvían el literal "Soberano" y la columna Rating nunca mostraba su
    calificación real; el split soberano/corporativo ya vive en Categoría.
    "Soberano" queda sólo como fallback de una ficha soberana sin dato."""
    if obj is None:
        return "(sin clasif.)"
    cal = (getattr(obj, "calificacion", "") or "").strip()
    if cal:
        return cal
    clas = getattr(obj, "clasificacion", "") or ""
    return "Soberano" if "Soberano" in clas else "(sin clasif.)"


def _info(code: Optional[str]) -> Optional[Dict[str, Any]]:
    """Fila de 'Delta - Especies' del ticker (cache en memoria, lookup µs)."""
    return delta_especies.info(code) if code else None


def _clasif(h: Dict[str, Any], obj) -> Tuple[str, str]:
    """(Categoría, fuente) de la tenencia. Con ficha en especies.py manda la
    ficha (`_categoria`). Sin ficha, la cadena de `services.clasificacion`:
    tipo de instrumento por texto (base Delta - Especies → descripción de la
    cartera → Clase de Activo), Ajuste × Tasa de la base, Clase inferida o
    cruda. Antes todo lo sin ficha caía a la Clase cruda del Excel: en Delta
    'Renta Fija' juntaba ONs sin ficha, fideicomisos, plazos fijos, cauciones,
    cheques y pagarés en una sola línea."""
    if obj is not None:
        # prefijo del emisor por la Clasificación de la ficha: 'ON ARS TAMAR' /
        # 'Soberano CER' / 'Sub-soberano USD' — el desk lee soberano vs ON
        tipo = clasificacion.tipo_emisor_ficha(getattr(obj, "clasificacion", None))
        return clasificacion.con_emisor(_categoria(obj), tipo), "ficha"
    code = h.get("cod_delta")
    info = _info(code)
    if info is None and code:
        # Renta variable: la hoja 'Base RV' de Delta - Especies dice qué es
        # (acción / CEDEAR / ADR / ETF) por DATO. Sólo si el ticker no está en
        # la Base RF: una fila de renta fija nunca se lee como acción.
        rv = delta_especies.info_rv(code)
        if rv is not None:
            inst = str(rv.get("Instrumento") or "").strip().upper()
            return _CAT_INSTRUMENTO_RV.get(inst, "Renta Variable"), "base_rv"
    return clasificacion.clasificar(h.get("especie"), h.get("clase"), info, code)


# ── Renta variable: sector por la hoja 'Base RV' (17/11) ────────────────────
# Un fondo es "de acciones" cuando la renta variable pasa del 60 % del PN (sin
# PN, de lo invertido): ahí las tenencias de RV se agrupan por SECTOR en la
# tabla y la composición suma la dimensión Sector. En el resto de los fondos
# nada cambia (las acciones siguen en su grupo Acciones / CEDEARs).
_CAT_INSTRUMENTO_RV = {
    "ACCIONES": "Acciones", "ACCION": "Acciones", "ACCIÓN": "Acciones",
    "CEDEARS": "CEDEARs", "CEDEAR": "CEDEARs",
    "ADRS": "ADRs", "ADR": "ADRs", "ETFS": "ETFs", "ETF": "ETFs",
}
_CATS_RV = frozenset({"acciones", "cedears", "adrs", "etfs", "renta variable"})
_UMBRAL_FONDO_RV = 0.60
_SIN_SECTOR = "(sin sector)"
_NO_RV = "Resto de la cartera"


def _es_rv(cat: Optional[str], src: Optional[str]) -> bool:
    """¿La tenencia es renta variable? Por la Base RV, o por la categoría que
    dejó la Clase de Activo de la cartera (Acciones / CEDEARs / 'Renta
    Variable' cruda) cuando el ticker todavía no está en la base."""
    return src == "base_rv" or str(cat or "").strip().lower() in _CATS_RV


def _sector_for(code: Optional[str]) -> str:
    """Sector del desk ('Sector Delta'; si falta, el GICS) — lookup µs."""
    return delta_especies.sector_rv(code) or _SIN_SECTOR


def _pct_rv(rows: List[Dict[str, Any]], pn: Optional[float]) -> Optional[float]:
    """Peso de la renta variable del fondo: Σ valor RV sobre el MAYOR entre el
    PN y lo invertido. Con el PN al día son lo mismo; con un PN viejo o más
    chico que la cartera (activos brutos) el peso contra el PN solo se
    inflaba y un fondo con 7 % de acciones pasaba a "fondo de acciones"."""
    total = sum((r.get("valor") or 0.0) for r in rows)
    denom = max(pn if (pn and pn > 0) else 0.0, total if total > 0 else 0.0)
    if not denom:
        return None
    return sum((r.get("valor") or 0.0) for r in rows if r.get("es_rv")) / denom


def _rv_error() -> Optional[str]:
    """Motivo por el que la hoja 'Base RV' no aportó nada, o None si se leyó."""
    try:
        st = delta_especies.status()
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    if not st.get("loaded"):
        return st.get("error") or "Delta - Especies.xlsx no se cargó."
    if st.get("error_rv"):
        return st["error_rv"]
    return None if st.get("n_rv") else "La hoja 'Base RV' no tiene filas con ticker."


def _cat_for(h: Dict[str, Any], obj) -> str:
    return _clasif(h, obj)[0]


# Categorías que están bien como están y no tienen nada que cargar en una base
# de bonos: acciones / CEDEARs (viven en los paneles), la caja ('$', 'USD'…
# queda 'Liquidez') y la línea contable 'Otros Activos Netos'.
_SIN_NADA_QUE_CARGAR = frozenset({"Acciones", "CEDEARs", "Liquidez", "Otros Activos Netos"})


def reporte_clasificacion() -> Dict[str, Any]:
    """Para /admin: qué pulir en 'Delta - Especies' para que Posiciones
    clasifique por DATO y no por texto. Recorre las tenencias y junta, por
    ticker, las que NO salieron de una ficha ni de la base:
      - `con_ticker`: categoría por descripción / Clase de Activo / sin regla →
        cargar Ajuste + Tasa (y Subclase para fideicomisos / FCI) en la base, o
        la ficha en especies.py. Acciones, CEDEARs, caja y 'Otros Activos
        Netos' no entran (no hay nada que cargar).
      - `sin_ticker`: sin código y sin regla → la descripción no dice qué es:
        pasarla para sumar la regla (o corregirla en la cartera).
    Corre sobre el cache de holdings con el memo de clasificación: ms."""
    c = positions.ensure_loaded()
    con_ticker: Dict[str, Dict[str, Any]] = {}
    sin_ticker: Dict[str, Dict[str, Any]] = {}
    sin_sector: Dict[str, Dict[str, Any]] = {}
    n_total = n_ficha = n_base = n_rv = 0
    for h in c["holdings"]:
        code = h.get("cod_delta")
        cat, src = _clasif(h, _bono(_calc(h)))
        n_total += 1
        if src == "ficha":
            n_ficha += 1
            continue
        if _es_rv(cat, src):
            # renta variable: lo que hay para cargar es la fila de la hoja
            # 'Base RV' (Instrumento + Sector Delta), no Ajuste / Tasa
            n_rv += 1
            if code and delta_especies.sector_rv(code) is None:
                d = sin_sector.setdefault(code, {
                    "code": code, "especie": h.get("especie"), "clase": h.get("clase"),
                    "categoria": cat, "fuente": src, "n_filas": 0, "valor": 0.0, "fondos": set(),
                    "en_base": src == "base_rv"})
                d["n_filas"] += 1
                d["valor"] += h.get("valor") or 0.0
                d["fondos"].add(h["cod_fondo"])
            if src == "base_rv":
                n_base += 1
            if code or src != "sin_regla":
                continue
            # sin ticker y con la Clase cruda ('Renta Variable'): no hay fila
            # de la Base RV que cargar — sigue a `sin_ticker`, como antes
        if src == "base":
            n_base += 1
            continue
        if cat in _SIN_NADA_QUE_CARGAR:
            continue
        if code:
            d = con_ticker.setdefault(code, {
                "code": code, "especie": h.get("especie"), "clase": h.get("clase"),
                "categoria": cat, "fuente": src, "n_filas": 0, "valor": 0.0, "fondos": set()})
        elif src == "sin_regla":
            d = sin_ticker.setdefault(str(h.get("especie") or ""), {
                "code": None, "especie": h.get("especie"), "clase": h.get("clase"),
                "categoria": cat, "fuente": src, "n_filas": 0, "valor": 0.0, "fondos": set()})
        else:
            continue                    # sin ticker pero reconocido por la descripción: nada que cargar
        d["n_filas"] += 1
        d["valor"] += h.get("valor") or 0.0
        d["fondos"].add(h["cod_fondo"])

    _FUENTE = {"texto": "descripción", "clase": "Clase de Activo", "sin_regla": "sin regla"}

    def _fin(dd: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
        rows = sorted(dd.values(), key=lambda x: -abs(x["valor"]))
        for r in rows:
            fs = sorted(r["fondos"])
            r["n_fondos"] = len(fs)
            r["fondos"] = ", ".join(positions.fondo_label(f) for f in fs[:3]) + (" …" if len(fs) > 3 else "")
            r["fuente_txt"] = _FUENTE.get(r["fuente"], r["fuente"])
        return rows

    return {"con_ticker": _fin(con_ticker), "sin_ticker": _fin(sin_ticker),
            "n_con_ticker": len(con_ticker), "n_sin_ticker": len(sin_ticker),
            # renta variable sin sector: falta la fila en la hoja 'Base RV' (o
            # su 'Sector Delta') — un fondo de acciones las deja en "(sin sector)"
            "sin_sector": _fin(sin_sector), "n_sin_sector": len(sin_sector), "n_rv": n_rv,
            # por qué no hay sectores si la hoja entera no se leyó (sin eso la
            # tarjeta mandaba a cargar filas que ya existen)
            "rv_error": _rv_error(),
            # códigos de ESCO conciliados con una ficha (y los que no se pudo)
            "esco": esco.diagnostico(c["holdings"], positions.fondo_label),
            "n_total": n_total, "n_ficha": n_ficha, "n_base": n_base}


def _tasa_for(h: Dict[str, Any], obj, categoria: str) -> str:
    """Tasa (cuadro de composición): la ficha si la hay; si no, la columna
    Tasa de la base o la que el instrumento tiene por naturaleza."""
    if obj is not None:
        return _tasa(obj)
    return clasificacion.tasa_para(categoria, _info(h.get("cod_delta")))


def _calif_for(h: Dict[str, Any], obj) -> str:
    """Calificación: la ficha; sin ficha, `Califica_Local` de la base."""
    if obj is not None:
        return _calif(obj)
    return clasificacion.calificacion_base(_info(h.get("cod_delta"))) or "(sin clasif.)"


def _emisor_for(code: Optional[str], obj) -> Optional[str]:
    """Emisor: del Excel Delta-Especies (cacheado, lookup µs); soberanos sin
    ficha ahí → 'Tesoro Nacional'."""
    from backend.services import delta_especies
    em = (delta_especies.info(code) or {}).get("Emisor / Sponsor") if code else None
    if not em and code and obj is None:              # acción / CEDEAR: hoja Base RV
        em = (delta_especies.info_rv(code) or {}).get("Emisor / Sponsor")
    if not em and obj is not None and "Soberano" in (getattr(obj, "clasificacion", "") or ""):
        em = "Tesoro Nacional"
    return em


def _venc_bucket(obj) -> str:
    """Bucket trimestral del vencimiento ('3Q2026') para la composición.
    Sin ficha o sin vencimiento (acciones, FCI, liquidez) → 'Sin vencimiento'.
    Reusa el obj que el loop ya levantó: cero lookups extra."""
    v = _venc_date(obj)
    if v is None:
        return "Sin vencimiento"
    try:
        return f"{(v.month - 1) // 3 + 1}Q{v.year}"
    except AttributeError:              # vencimiento no-fecha en una ficha rota
        return "Sin vencimiento"


def _venc_sort_key(cat: str):
    """Orden CRONOLÓGICO de los buckets ('1Q2026' < '2Q2026' < …); el bucket
    sin vencimiento va último."""
    try:
        return (int(cat[2:]), int(cat[0]))
    except (ValueError, IndexError):
        return (9999, 9)


# Clasificación regulatoria del fondo de infraestructura ("Crecimiento") —
# misma fuente que el KPI del legacy OMSposiciones (fondo 18): la columna
# `Clasificacion_especifico` del Excel Delta-Especies, servida por el cache en
# memoria de delta_especies (lookup µs). Todo lo que no es infra explícita
# (Pymes, sin ficha, acciones, liquidez) cuenta como "No infraestructura".
_INFRA_ORDEN = ("Multidestino", "Destino Específico", "No infraestructura")


def _infra_bucket(code: Optional[str]) -> str:
    from backend.services import delta_especies
    ce = str((delta_especies.info(code) or {}).get("Clasificacion_especifico") or "") if code else ""
    if "Infraestructura" in ce:
        if "Multidestino" in ce:
            return "Multidestino"
        if "Destino" in ce:
            return "Destino Específico"
    return "No infraestructura"


def _composicion_summary(hs: List[Dict[str, Any]], pn: Optional[float],
                         infra: bool = False, sector: bool = False) -> Dict[str, List[Dict[str, Any]]]:
    """`sector=True` (fondo de acciones) suma la dimensión Sector después de
    Categoría: cada tenencia de renta variable en su sector de la Base RV y
    todo lo demás junto en 'Resto de la cartera' (la dimensión cierra al 100 %
    de lo invertido, como las otras)."""
    groups: Dict[str, Dict[str, float]] = {"Clase de Activo": {}, "Categoría": {}}
    if sector:
        groups["Sector"] = {}
    groups.update({"Tasa": {}, "Calificación": {}, "Vencimiento": {}})
    if infra:
        groups["Activos infra"] = {}
    for h in hs:
        valor = h.get("valor") or 0.0
        code = h.get("cod_delta")
        obj = _bono(_calc(h))
        cat, cat_src = _clasif(h, obj)
        keys = {
            "Clase de Activo": h.get("clase") or "(sin clasif.)",
            "Categoría": cat,
            "Tasa": _tasa_for(h, obj, cat),
            "Calificación": _calif_for(h, obj),
            # mismo fallback de ficha que la columna Vto de la tabla (patas FX)
            "Vencimiento": _venc_bucket(obj if obj is not None else _ficha_leg(code)),
        }
        if infra:
            keys["Activos infra"] = _infra_bucket(code)
        if sector:
            keys["Sector"] = _sector_for(code) if _es_rv(cat, cat_src) else _NO_RV
        for g, k in keys.items():
            groups[g][k] = groups[g].get(k, 0.0) + valor
    out: Dict[str, List[Dict[str, Any]]] = {}
    for g, d in groups.items():
        # Denominador: PN si lo hay, si no Σ Valor invertido (como el legacy) —
        # sin esto, un fondo sin PN cargado mostraba TODA la columna % en blanco.
        total = sum(d.values())
        denom = pn if (pn and pn > 0) else (total if total > 0 else None)
        rows = [{"cat": k, "monto": v, "pct": (v / denom) if denom else None}
                for k, v in d.items()]
        if g == "Vencimiento":
            rows.sort(key=lambda r: _venc_sort_key(r["cat"]))        # cronológico
        elif g == "Activos infra":
            rows.sort(key=lambda r: _INFRA_ORDEN.index(r["cat"]))    # orden fijo
        elif g == "Sector":
            rows.sort(key=lambda r: (r["cat"] == _NO_RV, -abs(r["monto"])))   # lo que no es RV, al final
        else:
            rows.sort(key=lambda r: -abs(r["monto"]))
        out[g] = rows
    return out


def _px_val_like_last(px_val: Optional[float], last: Optional[float]) -> Optional[float]:
    """Reescala el precio de valuación a la MISMA base que el Last BYMA por
    potencias de 10 (el Excel valúa por VN 1 → 0,9160; BYMA cotiza por VN 100
    → 91,85). Mismo criterio de escala automática que usa el Ret. día en el
    navegador, así la columna queda comparable a simple vista. Sin Last usable
    (o escala irreconciliable) se muestra tal cual."""
    if not px_val or not last or px_val <= 0 or last <= 0:
        return px_val
    f, k = 1.0, 0
    while last * f / px_val > 5 and k < 8:
        f /= 10.0
        k += 1
    while last * f / px_val < 0.2 and k < 16:
        f *= 10.0
        k += 1
    ratio = last * f / px_val
    return px_val / f if 0.2 < ratio < 5 else px_val


def _enrich(hs: List[Dict[str, Any]], pn: Optional[float], plazo: str) -> List[Dict[str, Any]]:
    # Denominador del peso por tenencia: PN, si no Σ Valor invertido (fallback legacy).
    total_valor = sum(h["valor"] for h in hs if h.get("valor"))
    denom = pn if (pn and pn > 0) else (total_valor if total_valor > 0 else None)
    settle = pricing.settlement_date_str(plazo)   # CI = hoy, 24hs = t+1 (fecha BA)
    rows: List[Dict[str, Any]] = []

    # TEA implícita de ROFEX al plazo más cercano a la duration — el mismo
    # matching que usan los sintéticos de Futuros. El store se lee UNA vez por
    # render (lazy, en memoria, sub-ms); sin ROFEX → None y el proyectado del
    # DLK cae a su TIR base.
    fut_rows: Optional[List[Dict[str, Any]]] = None

    def _tea_rofex(dur: Optional[float]) -> Optional[float]:
        nonlocal fut_rows
        if not dur or dur != dur or dur <= 0:      # None / 0 / NaN → sin contrato
            return None
        if fut_rows is None:
            try:
                from backend.services import futuros as fut_svc
                fut_rows = [r for r in fut_svc.rows("may")
                            if r.get("dias") and r["dias"] > 0 and r.get("tea") is not None]
            except Exception:  # noqa: BLE001
                fut_rows = []
        if not fut_rows:
            return None
        f = min(fut_rows, key=lambda r: abs(r["dias"] - dur * 365.0))
        return f.get("tea")

    for h in hs:
        code = h.get("cod_delta")
        fe = esco.resolver_h(h) if code else None    # código de ESCO → ficha (None = ficha propia / sin conciliar)
        calc = fe.calc if fe is not None else code
        obj = _bono(calc)
        m = _fila_precio(h, fe, plazo, settle)
        # Especies fuera del universo de bonos (acciones, CEDEARs): el Last
        # sale directo del store del WS (lookup en memoria, ~µs) — antes estas
        # filas quedaban sin precio porque bond_meta(code) es vacío.
        eq_last = eq_src = None
        if m is None and code:
            from backend.services import equities
            eq = equities.row_for(code, plazo)
            if eq is not None:
                if eq.get("last") is not None:
                    eq_last, eq_src = eq["last"], "LA"
                elif eq.get("close") is not None:
                    eq_last, eq_src = eq["close"], "CL"
        valor = h.get("valor")
        cant = h.get("cantidad")
        last_val = (m or {}).get("last") if m is not None else eq_last
        # Precio al que está valuada la tenencia (monto / VN), reescalado a la
        # base del Last BYMA para que las columnas sean comparables. El retorno
        # del día (vs Last, editable) se calcula EN EL NAVEGADOR — cero requests.
        px_val = (valor / cant) if (valor and cant) else None
        px_val = _px_val_like_last(px_val, last_val)
        # Abreviatura (ticker del desk) + nombre completo aparte — igual que la
        # matriz: prevalece el nombre de la cartera; sin él, el de la ficha.
        nombre = h.get("especie") if h.get("especie") != code else None
        if not nombre and calc:
            nombre = (pricing.bond_meta(calc) or {}).get("nombre") or None
        tirea = (m or {}).get("tirea")
        duration = (m or {}).get("duration")
        # Versión PROYECTADA (para el switch del chip TIR/Dur del fondo —
        # leer un fondo en PESOS que tiene CER/DLK adentro). Por defecto es
        # IGUAL a la base; sólo cambia donde una proyección aplica:
        # - CER/UVA con ficha hermana "j": TIR/Dur nominales de la ficha
        #   proyectada al MISMO precio de pantalla — es literalmente la fila
        #   de la curva proyectada, mismo cache de métricas (el warmup ya
        #   calienta cerproy/todos_ars_proyectado → hit, no cálculo nuevo).
        # - DLK (A3500): TIR compuesta con la deva implícita de ROFEX a la
        #   duration, (1+tir)·(1+tea_fut)−1 — la MISMA fórmula que los
        #   sintéticos de Futuros. La duration del bono no cambia.
        tirea_p, dur_p = tirea, duration
        if calc and m is not None:
            if bond_universe.get(calc + "j") is not None:
                mj = _row_for_code(calc + "j", plazo, settle=settle)
                if mj is not None:
                    if mj.get("tirea") is not None:
                        tirea_p = mj["tirea"]
                    if mj.get("duration") is not None:
                        dur_p = mj["duration"]
            elif (pricing._bond_index_kind(calc) == "a3500"
                  and tirea is not None and tirea == tirea):
                tea = _tea_rofex(duration)
                if tea is not None:
                    tirea_p = (1.0 + tirea) * (1.0 + tea) - 1.0
        cat, cat_src = _clasif(h, obj)
        es_rv = _es_rv(cat, cat_src)
        sector = _sector_for(code) if es_rv else None
        cat_src_txt = clasificacion.FUENTES.get(cat_src, "")
        if es_rv:
            cat_src_txt = (cat_src_txt + " · " if cat_src_txt else "") + "Sector: " + sector
        rows.append({
            **h,
            "abrev": code or "—",
            "nombre": nombre or "",
            # ficha con la que se valúa cuando el código de ESCO no es el del
            # mercado (TTCDOD → TTCDC): link a YAS y aclaración en la celda
            "ficha": fe.calc if fe is not None else None,
            "ficha_txt": ("Código de ESCO " + str(code) + ": se valúa con la ficha " + fe.calc
                          + " (" + esco.VIAS.get(fe.via, fe.via)
                          + (", ISIN " + fe.isin if fe.isin else "")
                          + (", paga " + fe.pago if fe.pago else "") + ")"
                          + (". Ojo: " + fe.nota if fe.nota else "")) if fe is not None else "",
            # renta variable: sector de la hoja 'Base RV' (agrupa la tabla y
            # la composición en los fondos de acciones; tooltip en el resto)
            "es_rv": es_rv,
            "sector": sector,
            "in_universe": m is not None,
            "pct_pn": (valor / denom) if (valor is not None and denom) else None,
            "emisor": _emisor_for(code, obj) or (_emisor_for(calc, obj) if calc != code else None),
            "categoria": cat,
            # de dónde salió la categoría (tooltip): ficha / base / texto / clase / sin_regla
            "cat_src": cat_src,
            "cat_src_txt": cat_src_txt,
            "rating": _calif(obj) if obj is not None
            else (clasificacion.calificacion_base(_info(code)) or "—"),
            "px_val": px_val,
            "tirea": tirea,
            "tna": (m or {}).get("tna"),
            "tna_convention_label": (m or {}).get("tna_convention_label"),
            "duration": duration,
            "tirea_proy": tirea_p,
            "duration_proy": dur_p,
            # Vto: si el código no tiene ficha propia (pata FX como GD46D),
            # cae a la ficha nativa del mismo papel — antes quedaba "—".
            "vencimiento": _venc_date(obj if obj is not None else _ficha_leg(code)),
            "last": last_val,
            "price_source": (m or {}).get("price_source") if m is not None else eq_src,
            # un solo dólar por fondo: Last ajustado por canje (cable ↔ MEP)
            "canje": (m or {}).get("canje"),
            "canje_txt": (m or {}).get("canje_txt") or "",
        })
    rows.sort(key=lambda r: (r.get("valor") or 0.0), reverse=True)
    return rows


# ── Posiciones ─────────────────────────────────────────────────────────────
@router.get("/posiciones", response_class=HTMLResponse)
async def posiciones_page(
    request: Request,
    fondo: Optional[int] = None,
    plazo: str = "24hs",
    refresh: bool = False,
    tab: str = "",
) -> HTMLResponse:
    bond_universe.ensure_loaded()
    loop = asyncio.get_running_loop()
    if refresh:
        await loop.run_in_executor(None, positions.refresh)   # relee Excels (I/O)
    vis = auth.visible_fondos_for(request)
    fs = positions.fondos(vis)
    # `selected` se valida contra la lista YA filtrada: un ?fondo= oculto para
    # este usuario degrada al primero visible, nunca muestra el ajeno.
    selected = fondo if (fondo is not None and any(f["cod"] == fondo for f in fs)) \
        else (fs[0]["cod"] if fs else None)
    # _fondo_ctx valúa cada tenencia (pricing GIL-bound, cold ~200 ms–segundos):
    # fuera del event loop para no congelar todos los tabs live durante el refresh.
    ctx = await loop.run_in_executor(None, _fondo_ctx, selected, plazo, vis)
    # El render de la página (tabla de ~300 KB adentro) también al pool: 30 ms
    # de Jinja en el loop frenaban /market/seq de todos mientras tanto.
    return await loop.run_in_executor(None, lambda: _render(
        request, "posiciones.html",
        fondos=fs, selected=selected, plazo=plazo, status=positions.status(), pos_status=positions.status(),
        tab=("cf" if tab == "cf" else ""),       # ?tab=cf abre en «Cashflow combinado»
        **ctx,
    ))


def _agrupar_tenencias(rows: List[Dict[str, Any]], por_sector: bool = False) -> List[Dict[str, Any]]:
    """Tenencias agrupadas por Categoría — el cuadro con 'ramas' del Excel de
    carteras, pero con NUESTRO agrupamiento (el mismo de composición). Grupos
    ordenados por Σ valor desc; las filas adentro conservan su orden (valor
    desc). El subtotal de % PN sólo se muestra si alguna fila lo tiene.
    `por_sector` (fondo de acciones): la renta variable se abre por SECTOR
    (el grupo lleva `sector: True`); lo demás sigue por Categoría. Un sector
    que se llamara igual que una categoría no se mezcla con ella."""
    by: Dict[Any, Dict[str, Any]] = {}
    for r in rows:
        es_sector = bool(por_sector and r.get("es_rv"))
        cat = (r.get("sector") or _SIN_SECTOR) if es_sector else (r.get("categoria") or "(sin clasif.)")
        g = by.setdefault((es_sector, cat), {"cat": cat, "sector": es_sector, "valor": 0.0, "pct_pn": 0.0,
                                             "pct_any": False, "n": 0, "rows": []})
        g["rows"].append(r)
        g["n"] += 1
        g["valor"] += r.get("valor") or 0.0
        if r.get("pct_pn") is not None:
            g["pct_pn"] += r["pct_pn"]
            g["pct_any"] = True
    out = sorted(by.values(), key=lambda g: -g["valor"])
    for g in out:
        if not g.pop("pct_any"):
            g["pct_pn"] = None
    return out


def _fondo_ctx(selected: Optional[int], plazo: str,
               visibles: Optional[frozenset] = None) -> Dict[str, Any]:
    # `holdings(…, visibles)` devuelve [] si el fondo está oculto para el
    # usuario: el panel queda vacío también con ?fondo= inyectado a mano.
    if selected is None:
        return {"rows": [], "grupos": [], "summary": {}, "pn": None,
                "total_valor": 0.0, "nombre": ""}
    hs = positions.holdings(selected, visibles)
    if not hs:
        return {"rows": [], "grupos": [], "summary": {}, "pn": None,
                "total_valor": 0.0, "nombre": ""}
    pn = positions.pn_of(selected)
    rows = _enrich(hs, pn, plazo)
    nombre = positions.fondo_label(selected)
    # Cuadro "Activos infra" SOLO para el fondo de infraestructura (Crecimiento
    # — el del KPI regulatorio del legacy): para el resto ni se computa.
    # Fondo de acciones (renta variable > 60 %): tabla y composición por sector.
    pct_rv = _pct_rv(rows, pn)
    fondo_rv = pct_rv is not None and pct_rv > _UMBRAL_FONDO_RV
    summary = _composicion_summary(hs, pn, infra="CRECIMIENTO" in nombre.upper(), sector=fondo_rv)
    return {
        "rows": rows,
        "grupos": _agrupar_tenencias(rows, por_sector=fondo_rv),
        "fondo_rv": fondo_rv,
        "pct_rv": pct_rv,
        "summary": summary,
        # Una dona por dimensión de la composición (torta al tocar una fila;
        # svg_charts.donut es geometría pura, µs): misma data que la tabla.
        "donas": {label: svg_charts.donut([{"label": r["cat"], "val": r["monto"], "pct": r["pct"], "monto": r["monto"]}
                                           for r in filas], size=150, r_in=44.0, r_out=71.0)
                  for label, filas in summary.items()},
        # Hora BA del render = hora de los precios de la tabla (no se refresca
        # sola): el título dice "precios HH:MM · hace N min" (app.js lo mueve).
        "render_ts": time.time(),
        "render_hora": datetime.now(_TZ_BA).strftime("%H:%M"),
        "pn": pn,
        "total_valor": sum((r.get("valor") or 0.0) for r in rows),
        "nombre": nombre,
        "fondo": selected,
        # filas cuya Categoría es la Clase de Activo cruda (ni ficha, ni base,
        # ni descripción reconocida): lo que falta cargar en la base
        "n_sin_regla": sum(1 for r in rows if r.get("cat_src") == "sin_regla"),
    }


def _fondo_param(fondo: Optional[str]) -> Optional[int]:
    """`?fondo=` puede venir VACÍO (sin carteras / sin selección): con
    Optional[int] FastAPI devolvía 422 por el string vacío. Se parsea a mano
    y cualquier cosa no numérica degrada a None (panel vacío, nunca error)."""
    try:
        return int(fondo) if fondo not in (None, "") else None
    except (TypeError, ValueError):
        return None


@router.get("/posiciones/table", response_class=HTMLResponse)
async def posiciones_table(request: Request, fondo: Optional[str] = None, plazo: str = "24hs") -> HTMLResponse:
    # `fondo` opcional: el poll live (md-update) puede llegar sin selección
    # (sin carteras cargadas) y no debe romper con 422.
    bond_universe.ensure_loaded()
    fp, vis = _fondo_param(fondo), auth.visible_fondos_for(request)

    def _build() -> HTMLResponse:
        # ctx + render juntos en el executor: el partial tiene ~20 filtros
        # Jinja por fila (~4-6 ms con 100-150 tenencias) que corrían en el
        # event loop después del ctx.
        ctx = _fondo_ctx(fp, plazo, vis)
        return _render(request, "partials/posiciones_fondo.html", plazo=plazo, pos_status=positions.status(), **ctx)

    return await asyncio.get_running_loop().run_in_executor(None, _build)


@router.get("/posiciones/targets", response_class=HTMLResponse)
async def posiciones_targets(request: Request, fondo: Optional[str] = None,
                             plazo: str = "24hs") -> HTMLResponse:
    """Cuadro Target vs Actual por categoría — SEPARADO del panel live (no lleva
    `md-update` en el trigger) para no pisar la edición de los targets en cada
    tick. Los targets se guardan en localStorage por fondo (cliente); el server
    sólo aporta el % actual de cada categoría (snapshot por selección de fondo).
    Composición barata: suma de Valor por categoría, sin pricing por bono."""
    bond_universe.ensure_loaded()
    f = _fondo_param(fondo)
    cat_actual: List[Dict[str, Any]] = []
    nombre = ""
    if f is not None:
        hs = positions.holdings(f, auth.visible_fondos_for(request))
        if hs:
            summary = _composicion_summary(hs, positions.pn_of(f))
            cat_actual = [{"cat": r["cat"], "actual": r["pct"]}
                          for r in summary.get("Categoría", []) if r.get("pct") is not None]
            nombre = positions.fondo_label(f)
    return _render(request, "partials/posiciones_targets.html",
                   cat_actual=cat_actual, fondo=f, nombre=nombre)


# ── Perfil de vencimientos (flujos futuros del fondo) ──────────────────────
# Barras de cashflows proyectados (renta + amortización) del fondo, bucketeados
# por trimestre los primeros ~2 años y por año después. NO vive en el panel
# live: los flujos dependen de la ficha y del VN tenido, no del tick — se
# calcula al elegir fondo y se cachea por día/cartera. El costo (generate_
# cashflows por bono, ~ms c/u) corre en el executor y sólo la primera vez.
_perfil_cache: Dict[Any, Dict[str, Any]] = {}
_perfil_lock = threading.Lock()


def _bucket_flujo(d: date, hoy: date) -> str:
    """Trimestral hasta fin del año que viene ('4Q2026'), anual después ('2029')
    — granularidad útil cerca, sin 80 barras para un GD46."""
    if d.year <= hoy.year + 1:
        return f"{(d.month - 1) // 3 + 1}Q{d.year}"
    return str(d.year)


def _bucket_orden(label: str):
    try:
        if "Q" in label:
            q, y = label.split("Q")
            return (int(y), int(q))
        return (int(label), 0)
    except ValueError:
        return (9999, 9)


def _perfil_vencimientos(selected: Optional[int],
                         visibles: Optional[frozenset] = None) -> Dict[str, Any]:
    """Flujos futuros del fondo en ARS por bucket + resto sin vencimiento.

    Por tenencia con ficha: generate_cashflows(hoy) → cashflow_cpn_full
    (mismo camino que el TR realizado; `Total` es por 1 VN) × cantidad. Las
    fichas hard-dollar se convierten con el FX implícito vigente (USD→CCL,
    USB→MEP). Sin ficha / sin flujos / sin FX ⇒ el VALOR de la tenencia suma
    al bucket "sin vencimiento" (acciones, CEDEARs, FCI, liquidez).
    """
    vacio = {"bars": [], "otros_pct": None, "otros_ars": 0.0,
             "total_ars": 0.0, "nombre": "", "fondo": selected, "unidad": "ARS"}
    if selected is None:
        return vacio
    hs = positions.holdings(selected, visibles)
    if not hs:
        return vacio
    from backend.locale_ar import hoy_ba
    hoy = hoy_ba()                      # liquidación / corte de flujos en fecha BA, no del server
    key = (selected, visibles, hoy.toordinal(), positions.status().get("asof"))
    with _perfil_lock:
        cached = _perfil_cache.get(key)
    if cached is not None:
        return cached

    from backend.services import fx as fx_svc
    fxs = fx_svc.get_fx("24hs")
    # Los flujos van en la moneda del FONDO (la del Valor y el PN): en un fondo
    # en dólares los pesos se dividen por su FX y los dólares quedan como
    # están. Antes todo iba a pesos y se dividía por un PN en dólares (barras
    # de miles de % en los fondos en dólares).
    mon_fondo = positions.fondo_moneda(selected)
    fondo_dolar = mon_fondo in ("USD", "USB")
    fx_fondo = ((fxs.usb or fxs.ccl) if mon_fondo == "USB" else (fxs.ccl or fxs.usb)) if fondo_dolar else None

    flujos: Dict[str, List[float]] = {}      # bucket → [renta, amortización] en la moneda del fondo
    otros = 0.0
    for h in hs:
        code, cant, valor = _calc(h), h.get("cantidad"), (h.get("valor") or 0.0)
        obj = pricing._bond_obj_copy(code) if code else None
        if obj is None or not hasattr(obj, "generate_cashflows") or not cant:
            otros += valor
            continue
        pricing.aplicar_fx_dlk(obj, code)   # DLK: flujos en pesos al FX aplicable de hoy
        mon = (getattr(obj, "moneda", "") or "").upper()
        rate = 1.0
        if fondo_dolar:
            if mon not in ("USD", "USB"):               # flujo en pesos → dólares del fondo
                rate = (1.0 / fx_fondo) if fx_fondo else 0.0
        elif mon == "USD":
            rate = fxs.ccl or fxs.usb or 0.0
        elif mon == "USB":
            rate = fxs.usb or fxs.ccl or 0.0
        if not rate:                    # sin FX para convertir: no inventar
            otros += valor
            continue
        try:
            import pandas as pd
            obj.generate_cashflows(hoy.strftime("%d/%m/%Y"))
            cf = obj.cashflow_cpn_full
            # Fechas viene como object-de-dates en las fichas reales; el
            # to_datetime lo hace robusto también a un datetime64 futuro
            # (comparar datetime64 vs date revienta en pandas moderno).
            fut = cf[pd.to_datetime(cf["Fechas"]) > pd.Timestamp(hoy)]
        except Exception:  # noqa: BLE001 — ficha rara: cuenta como sin vencimiento
            otros += valor
            continue
        if fut.empty:
            otros += valor
            continue
        # Split interés/capital: Total = (Intereses + Amortización) × Ajuste/100
        # por 1 VN (verificado contra fichas reales). renta = Int×Ajuste/100 y
        # amort = Total − renta ⇒ la suma cierra EXACTA con Total (sin drift).
        con_detalle = "Intereses" in fut.columns and "Ajuste" in fut.columns
        ints = fut["Intereses"] if con_detalle else None
        ajs = fut["Ajuste"] if con_detalle else None
        for i, (fecha, tot) in enumerate(zip(fut["Fechas"], fut["Total"])):
            d = fecha.date() if hasattr(fecha, "date") else fecha
            b = _bucket_flujo(d, hoy)
            tot_ars = float(tot) * float(cant) * rate
            try:
                renta_ars = (float(ints.iloc[i]) * float(ajs.iloc[i]) / 100.0
                             * float(cant) * rate) if con_detalle else 0.0
            except (TypeError, ValueError):
                renta_ars = 0.0
            renta_ars = min(max(renta_ars, 0.0), max(tot_ars, 0.0))
            cell = flujos.setdefault(b, [0.0, 0.0])
            cell[0] += renta_ars
            cell[1] += tot_ars - renta_ars

    total_valor = sum((h.get("valor") or 0.0) for h in hs)
    pn = positions.pn_of(selected)
    denom = pn if (pn and pn > 0) else (total_valor if total_valor > 0 else None)
    max_ars = max((r + a for r, a in flujos.values()), default=0.0)
    bars = []
    for k, (renta, amort) in sorted(flujos.items(), key=lambda kv: _bucket_orden(kv[0])):
        v = renta + amort
        bars.append({
            "label": k, "ars": v, "renta_ars": renta, "amort_ars": amort,
            "pct": (v / denom) if denom else None,
            "alto": (v / max_ars * 100.0) if max_ars > 0 else 0.0,
            # % de la barra que es interés (para el segmento de arriba del stack)
            "renta_share": (renta / v * 100.0) if v > 0 else 0.0,
        })
    out = {"bars": bars,
           "otros_pct": (otros / denom) if denom else None,
           "otros_ars": otros,
           "total_ars": sum(b["ars"] for b in bars),
           "nombre": positions.fondo_label(selected),
           "unidad": "USD" if fondo_dolar else "ARS",
           "fondo": selected}
    with _perfil_lock:
        if len(_perfil_cache) > 64:     # fondos × días: nunca crece de verdad
            _perfil_cache.clear()
        _perfil_cache[key] = out
    return out


@router.get("/posiciones/vencimientos", response_class=HTMLResponse)
async def posiciones_vencimientos(request: Request, fondo: Optional[str] = None) -> HTMLResponse:
    """Partial del gráfico de vencimientos — FUERA del panel live (los flujos
    no dependen del tick); se pide al cargar la página y al cambiar de fondo.
    Filtrado por los fondos visibles del usuario como todo el subárbol."""
    bond_universe.ensure_loaded()
    ctx = await asyncio.get_running_loop().run_in_executor(
        None, _perfil_vencimientos, _fondo_param(fondo), auth.visible_fondos_for(request))
    return _render(request, "partials/posiciones_vencimientos.html", **ctx)


# ── Cashflow combinado del fondo (sub-pestaña experimental, 11/12) ──────────
# El fondo como si fuera UN bono: la tenencia de cada papel × lo que paga cada
# cupón y cada amortización, sumado por fecha de pago, a índices de hoy y con
# las proyecciones; por moneda (ARS / USB / USD) y consolidado. La TIR y la
# duration salen del flujo agregado. La cuenta vive en services/cashflow_fondo;
# acá se arma qué tenencia entra (misma ficha y misma TIR de mercado que la
# tabla de Posiciones) y qué queda afuera, con su peso y el motivo.

# Lo que no tiene flujos contractuales: no es un calc que falte cargar.
_CF_SIN_FLUJOS = ("fci", "liquidez", "otros activos")
_CF_GRUPOS = (
    ("ficha", "Renta fija sin ficha (falta el calc)",
     "Hay que cargar la ficha en especies.py para que entre al cashflow."),
    ("error", "Con ficha, pero el flujo no se pudo calcular", ""),
    ("otros", "Con flujos, pero sin valor o sin tipo de cambio", ""),
    ("sin_flujos", "Sin flujos contractuales (acciones, FCI, liquidez)",
     "No tienen cupones ni amortización: no entran a un cashflow."),
)


def _cf_grupo_sin_ficha(cat: str, src: str) -> str:
    c = (cat or "").lower()
    if _es_rv(cat, src) or any(c.startswith(x) or x in c for x in _CF_SIN_FLUJOS):
        return "sin_flujos"
    return "ficha"


_CF_SWAP = str.maketrans(",.", ".,")


def _cf_plata(x: Any, m: str) -> str:
    """Monto es-AR: pesos sin decimales, dólares con dos. Es lo mismo que
    `locale_ar.fmt_int(round(x))` / `fmt_num(x, 2)` armado en una pasada: el
    flujo por fecha de una cartera grande son miles de montos por pedido."""
    if x is None or x != x:
        return "—"
    try:
        return f"{int(round(x)):,d}".replace(",", ".") if m == "ARS" else f"{float(x):,.2f}".translate(_CF_SWAP)
    except (TypeError, ValueError, OverflowError):
        return "—"


def _cf_pct(x: Any, d: int = 1) -> str:
    return "—" if x is None else locale_ar.fmt_pct_pp(x * 100.0, d)


def _cf_filas_html(v: Dict[str, Any]) -> str:
    """Las filas del flujo por fecha, ya armadas: con 600 filas, pasarlas por
    las macros de Jinja eran 40 ms de render. Los códigos vienen del archivo
    de la cartera: van escapados. La última columna dice QUIÉN paga ese día
    (del que más paga al que menos) y el tooltip, cuánto paga cada uno."""
    from html import escape
    m, P, N = v["moneda"], _cf_plata, locale_ar.fmt_num
    out = []
    for f in v["filas"]:
        tip = []
        for cod, b, p in f["pagan"]:
            tb, tp = P(b, m), P(p, m)
            tip.append(f"{cod} · {tb}" + (f" · proyectado {tp}" if tp != tb else ""))
        tip_txt = escape("\n".join(tip), quote=True).replace("\n", "&#10;")
        out.append(
            f'<tr><td class="u-left">{f["fecha"]:%d/%m/%Y}</td><td>{N(f["t"], 2)}</td>'
            f'<td>{P(f["rb"], m)}</td><td>{P(f["ab"], m)}</td><td><b>{P(f["tb"], m)}</b></td>'
            f'<td class="muted">{_cf_pct(f["pct"])}</td>'
            f'<td class="cf-p">{P(f["rp"], m)}</td><td class="cf-p">{P(f["ap"], m)}</td>'
            f'<td class="cf-p"><b>{P(f["tp"], m)}</b></td>'
            f'<td class="cf-pagan" title="{tip_txt}">{escape(f["codes"])}</td></tr>')
    return "".join(out)


def _cf_detalle_html(detalle: List[Dict[str, Any]], mon_f: str, dol: bool = False) -> str:
    """`dol` = con las columnas «TIR MEP» y «TIR cable» (la TIR de cada
    tenencia en dólares contra su valor de hoy en cada dólar)."""
    from html import escape
    from urllib.parse import quote
    P, F = _cf_plata, locale_ar.fmt_date
    T = lambda x: locale_ar.fmt_pct(x, 2) if x is not None else "—"   # noqa: E731
    out = []
    for d in detalle:
        m = d["moneda"]
        desv = d["desvio"]
        raro = desv is not None and abs(desv) > 0.25
        sp = d.get("sin_proy")
        out.append(
            f'<tr><td class="u-left"><b>{escape(str(d["code"] or "—"))}</b></td>'
            f'<td class="u-left"><a class="lnk" href="/yas?code={quote(str(d["ficha"]))}" '
            f'title="{escape(d["nombre"], quote=True)}">{escape(str(d["ficha"]))}</a></td>'
            f'<td>{m}</td><td>{locale_ar.fmt_int(round(d["cantidad"]))}</td><td>{P(d["valor"], m)}</td>'
            + ('<td>mercado</td>' if d["fuente"] == "mercado" else '<td class="warn-txt">cartera</td>')
            + f'<td>{T(d["tir"])}</td>'
            + (f'<td class="cf-d{" cf-d-p" if m == "USB" else ""}">{T(d.get("tir_usb"))}</td>'
               f'<td class="cf-d{" cf-d-p" if m == "USD" else ""}">{T(d.get("tir_usd"))}</td>' if dol else "")
            + f'<td>{_cf_pct(d["pct"], 2)}</td><td>{P(d["valor_cartera"], mon_f)}</td>'
            + (f'<td class="warn-txt" title="Revisar: el valor de hoy difiere mucho del de la cartera">{_cf_pct(desv)}</td>'
               if raro else f'<td class="muted">{_cf_pct(desv)}</td>')
            + f'<td>{d["n"]}</td><td>{F(d["proximo"])}</td><td>{F(d["ultimo"])}</td><td>{P(d["total_base"], m)}</td>'
            + (f'<td class="cf-p" title="Sin proyección para esta ficha: queda a índices de hoy ({escape(str(sp), quote=True)})">'
               f'{P(d["total_proy"], m)} ⚠</td>' if sp else f'<td class="cf-p">{P(d["total_proy"], m)}</td>')
            + '</tr>')
    return "".join(out)


_CF_DOL_ROT = {"USB": "USB · dólar MEP", "USD": "USD · dólar cable", "dol": "Los dos dólares juntos",
               "todo": "Todo el flujo, con los pesos"}


def _cf_dolares_html(dol: Optional[Dict[str, Any]], mon_f: str) -> str:
    """Las filas del cuadro «la TIR en cada dólar» (`cashflow_fondo._en_cada_dolar`),
    ya armadas: por fila, el valor de hoy en cada dólar y la TIR en las tres
    lecturas (cada bono en su dólar · todo en MEP · todo en cable). Una fila
    cuyo flujo proyectado es otro va dos veces (sin proyectar / proyectado).
    Nada de lo que entra acá viene del usuario (rótulos fijos y números)."""
    if not dol or not dol.get("filas"):
        return ""
    N = locale_ar.fmt_num
    T = lambda x: "—" if x is None else locale_ar.fmt_pct(x, 2)                     # noqa: E731
    D = lambda x: "—" if x is None else N(x, 2)                                    # noqa: E731
    M = lambda x: "—" if x is None else N(x / 1e6, 2) + "M"                        # noqa: E731

    def celdas(f: Dict[str, Any], L: Dict[str, Any], p: str) -> str:
        dif = L.get("dif")
        dif_txt = "—" if dif is None else f'{"+" if dif > 0 else ""}{N(dif * 100.0, 2)} pp'
        v = f["valor"]
        return (f'<td class="{p}" title="{_cf_plata(v["USB"], "USB")} USB">{M(v["USB"])}</td>'
                f'<td class="{p}" title="{_cf_plata(v["USD"], "USD")} USD">{M(v["USD"])}</td>'
                f'<td class="{p} cf-dol-pr">{T(L["propia"]["tir"])}</td>'
                f'<td class="{p} cf-tir{" cf-dol-f" if mon_f == "USB" else ""}">{T(L["USB"]["tir"])}</td>'
                f'<td class="{p}">{D(L["USB"]["dur"])}</td>'
                f'<td class="{p} cf-tir{" cf-dol-f" if mon_f == "USD" else ""}">{T(L["USD"]["tir"])}</td>'
                f'<td class="{p}">{D(L["USD"]["dur"])}</td><td class="{p}">{dif_txt}</td>')

    out = []
    for f in dol["filas"]:
        rot, tot = _CF_DOL_ROT[f["key"]], (" cf-dol-tot" if f["key"] in ("dol", "todo") else "")
        if f["proy_igual"]:
            out.append(f'<tr class="cf-dol-fila{tot}" data-k="{f["key"]}"><td class="u-left"><b>{rot}</b></td>'
                       f'<td>{f["n"]}</td>{celdas(f, f["base"], "")}</tr>')
            continue
        out.append(f'<tr class="cf-dol-fila{tot}" data-k="{f["key"]}"><td class="u-left"><b>{rot}</b> '
                   f'<span class="muted">· sin proyectar</span></td><td>{f["n"]}</td>{celdas(f, f["base"], "")}</tr>'
                   f'<tr class="cf-dol-fila" data-k="{f["key"]}-proy"><td class="u-left cf-p"><b>{rot}</b> '
                   f'<span class="muted">· proyectado</span></td><td class="cf-p">{f["n"]}</td>{celdas(f, f["proy"], "cf-p")}</tr>')
    return "".join(out)


def _cf_motivo_error(err: str) -> str:
    """El error del motor en palabras (el texto crudo queda en el tooltip)."""
    e = str(err or "")
    if "Sin flujos remanentes" in e or "sin flujos pendientes" in e:
        return "ya venció a la fecha de liquidación: no le quedan pagos"
    if e.startswith("KeyError"):
        return "falta el índice (CER / UVA / A3500) de una fecha que la ficha necesita"
    return "el motor no pudo armar el flujo"


def _cf_num(raw: Optional[str]) -> Optional[float]:
    v = locale_ar.parse_ar_num(raw, allow_negative=False) if raw not in (None, "") else None
    return v if (v is not None and v > 0) else None


def _cashflow_ctx(selected: Optional[int], plazo: str, visibles: Optional[frozenset] = None,
                  ccl: Optional[float] = None, mep: Optional[float] = None,
                  ver: Optional[str] = "cons") -> Dict[str, Any]:
    """`ver` = la vista cuyo flujo por fecha se muestra (None = armar las filas
    de todas: tests y exportaciones)."""
    from backend.locale_ar import hoy_ba
    from backend.services import cashflow_fondo as cff

    out: Dict[str, Any] = {"fondo": selected, "nombre": "", "vistas": [], "faltantes": [], "grupos": [],
                           "cob": None, "plazo": plazo}
    if selected is None:
        return out
    hs = positions.holdings(selected, visibles)       # [] si el fondo no es visible para el usuario
    if not hs:
        return out
    hoy = hoy_ba()
    settle = pricing.settlement_date_str(plazo)
    settle_d = datetime.strptime(settle, "%d/%m/%Y").date() if settle else hoy
    fxs = fx_svc.get_fx(plazo)
    fx = cff.tabla_fx(ccl or fxs.ccl, mep or fxs.usb)
    mon_cruda = positions.fondo_moneda(selected)
    mon_f = cff.mon(mon_cruda)
    pn = positions.pn_of(selected)
    total_valor = sum((h.get("valor") or 0.0) for h in hs)
    denom = pn if (pn and pn > 0) else (total_valor if total_valor > 0 else None)

    items: List[Dict[str, Any]] = []
    faltantes: List[Dict[str, Any]] = []
    tok = cff.huella()                  # día + índices: una vez por pedido

    def falta(h: Dict[str, Any], grupo: str, motivo: str, cat: str, ficha: Optional[str] = None,
              crudo: str = "") -> None:
        valor = h.get("valor") or 0.0
        code = h.get("cod_delta")
        nombre = h.get("especie") if h.get("especie") != code else ""
        faltantes.append({"code": code or "—", "nombre": nombre or "", "cat": cat, "ficha": ficha,
                          # cómo nombrarlo entre los calcs faltantes: su código o, sin código, lo que dice la cartera
                          "rotulo": code or (nombre or "sin código")[:40],
                          "valor": valor, "pct": (valor / denom) if denom else None,
                          "grupo": grupo, "motivo": motivo, "crudo": crudo})

    for h in hs:
        code = h.get("cod_delta")
        fe = esco.resolver_h(h) if code else None
        calc = fe.calc if fe is not None else code
        obj0 = _bono(calc)
        cat, src = _clasif(h, obj0)
        m = _fila_precio(h, fe, plazo, settle) if code else None
        # la ficha que valuó la fila (la nativa del bono): con ésa se arma el flujo
        ficha = (m or {}).get("calc") or calc
        obj = _bono(ficha)
        if obj is None or not hasattr(obj, "generate_cashflows"):
            g = _cf_grupo_sin_ficha(cat, src)
            falta(h, g, "sin ficha" if g == "ficha" else "no tiene flujos", cat)
            continue
        cant = h.get("cantidad")
        if not cant or cant <= 0:
            falta(h, "otros", "sin cantidad (VN) en la cartera", cat, ficha)
            continue
        fl = cff.flujos_ficha(ficha, settle, tok)
        if fl.get("error"):
            falta(h, "error", _cf_motivo_error(fl["error"]), cat, ficha, crudo=str(fl["error"])[:200])
            continue
        nombre = h.get("especie") if h.get("especie") != code else None
        items.append({"code": code, "ficha": ficha, "h": h, "cat": cat,
                      "nombre": nombre or (pricing.bond_meta(ficha) or {}).get("nombre") or "",
                      "cantidad": float(cant), "valor_cartera": h.get("valor"),
                      "tir": (m or {}).get("tirea"), "fl": fl})

    res = cff.combinar(items, settle_d, mon_f, fx, hoy, ver, dolares=True)
    for it in res["sin_valor"]:
        falta(it["h"], "otros", "sin TIR de mercado ni valor de cartera para valuarlo", it["cat"], it["ficha"])
    for it in res["sin_fx"]:
        falta(it["h"], "otros", "falta el tipo de cambio para consolidarlo (está en el flujo de su moneda)",
              it["cat"], it["ficha"])
    fuera = {id(it["h"]) for it in res["sin_valor"]} | {id(it["h"]) for it in res["sin_fx"]}
    cubierto = sum((it.get("valor_cartera") or 0.0) for it in items if id(it["h"]) not in fuera)

    faltantes.sort(key=lambda f: -(f["valor"] or 0.0))
    grupos = []
    for key, titulo, ayuda in _CF_GRUPOS:
        filas = [f for f in faltantes if f["grupo"] == key]
        if filas:
            v = sum(f["valor"] or 0.0 for f in filas)
            grupos.append({"key": key, "titulo": titulo, "ayuda": ayuda, "filas": filas, "n": len(filas),
                           "valor": v, "pct": (v / denom) if denom else None})
    falta_v = sum(f["valor"] or 0.0 for f in faltantes)
    for v in res["vistas"]:
        v["filas_html"] = _cf_filas_html(v) if v["filas"] else ""
    dol = res.get("dolares") or {}
    res["detalle_html"] = _cf_detalle_html(res["detalle"], mon_f, bool(dol.get("filas")))
    if dol.get("filas"):
        dol["filas_html"] = _cf_dolares_html(dol, mon_f)
    out.update(
        res,
        nombre=positions.fondo_label(selected), faltantes=faltantes, grupos=grupos,
        fx={"ccl": fx.get("USD"), "mep": fx.get("USB"), "nota": fx.get("nota"),
            "ccl_auto": fxs.ccl, "mep_auto": fxs.usb, "ccl_manual": bool(ccl), "mep_manual": bool(mep)},
        mon_fondo=mon_f, mon_informada=bool(mon_cruda), settle=settle_d,
        asof=positions.status().get("asof"),
        render_hora=datetime.now(_TZ_BA).strftime("%H:%M"),
        cob={
            "pn": pn, "total_valor": total_valor, "denom": denom, "sobre_pn": bool(pn and pn > 0),
            "cubierto": cubierto, "pct": (cubierto / denom) if denom else None,
            "pct_invertido": (cubierto / total_valor) if total_valor > 0 else None,
            "falta": falta_v, "pct_falta": (falta_v / denom) if denom else None,
            # lo que el PN tiene y no está en las tenencias (pasivos, cuentas a cobrar / pagar)
            "resto": (pn - total_valor) if (pn and pn > 0) else None,
            "pct_resto": ((pn - total_valor) / pn) if (pn and pn > 0) else None,
            "n_cubiertas": len(res["detalle"]), "n_tenencias": len(hs),
            # los calcs que faltan, de mayor a menor peso
            "calcs": [f["rotulo"] for f in faltantes if f["grupo"] == "ficha"],
            "pct_calcs": (sum(f["valor"] or 0.0 for f in faltantes if f["grupo"] == "ficha") / denom) if denom else None,
        },
    )
    return out


@router.get("/posiciones/cashflow", response_class=HTMLResponse)
async def posiciones_cashflow(request: Request, fondo: Optional[str] = None, plazo: str = "24hs",
                              ccl: Optional[str] = None, mep: Optional[str] = None,
                              ver: str = "cons", modo: str = "base") -> HTMLResponse:
    """Sub-pestaña «Cashflow combinado» (experimental). No es un panel live:
    se pide al abrirla, al cambiar de fondo / plazo y con ↻. Filtrada por los
    fondos visibles del usuario como todo el subárbol de /posiciones."""
    bond_universe.ensure_loaded()
    fp, vis = _fondo_param(fondo), auth.visible_fondos_for(request)
    plazo = plazo if plazo in ("24hs", "CI") else "24hs"
    c, m = _cf_num(ccl), _cf_num(mep)
    ver = ver if ver in ("cons", "ARS", "USB", "USD") else "cons"
    modo = "proy" if modo == "proy" else "base"

    def _build() -> HTMLResponse:
        ctx = _cashflow_ctx(fp, plazo, vis, c, m, ver)
        return _render(request, "partials/posiciones_cashflow.html", pos_status=positions.status(),
                       modo=modo, **ctx)

    return await asyncio.get_running_loop().run_in_executor(None, _build)


# ── Matriz de tenencias (pestaña aparte) ───────────────────────────────────

# HTML de la matriz cacheado por (generación de carteras, vista, fondos
# visibles del usuario): la data cambia sólo con refresh() — típicamente
# 1×/día — y el render de ~340 filas × ~50 fondos costaba 20-100 ms por
# request. La key incluye la allowlist exacta → sin fugas entre usuarios.
# La PÁGINA /matriz embebe estos mismos bytes (tabla ~800 KB): antes rendía la
# tabla por su cuenta, sin cache y EN EL EVENT LOOP → p95 114 ms y /market/seq
# de todos frenado mientras tanto. Ahora página y partial comparten cache y el
# build frío corre en el executor.
_MATRIZ_CACHE: Dict[tuple, bytes] = {}


def _matriz_table_bytes(request: Request, visibles: Optional[frozenset], view: str) -> bytes:
    """Bytes del partial de la matriz, cacheados. Sync — llamar en executor."""
    gen = positions.generation()
    key = (gen, view, visibles)
    body = _MATRIZ_CACHE.get(key)
    if body is not None:
        return body
    bond_universe.ensure_loaded()
    resp = _render(request, "partials/matriz_table.html", view=view, status=positions.status(),
                   **_matriz_ctx(visibles, view))
    body = bytes(resp.body)
    if _MATRIZ_CACHE and next(iter(_MATRIZ_CACHE))[0] != gen:
        _MATRIZ_CACHE.clear()               # carteras releídas → render viejo afuera
    if len(_MATRIZ_CACHE) < 64:
        _MATRIZ_CACHE[key] = body
    return body


@router.get("/matriz", response_class=HTMLResponse)
async def matriz_page(request: Request, view: str = "vn", refresh: bool = False) -> HTMLResponse:
    # Un link viejo con ?familia=… (el selector Delta / Galileo ya no existe)
    # sigue respondiendo: FastAPI ignora el parámetro que no se declara.
    loop = asyncio.get_running_loop()
    if refresh:
        await loop.run_in_executor(None, positions.refresh)   # relee Excels (I/O)
    body = await loop.run_in_executor(
        None, _matriz_table_bytes, request, auth.visible_fondos_for(request), view)
    return _render(request, "matriz.html", view=view,
                   status=positions.status(), table_html=body.decode("utf-8"))


@router.get("/matriz/table", response_class=HTMLResponse)
async def matriz_table(request: Request, view: str = "vn") -> HTMLResponse:
    body = await asyncio.get_running_loop().run_in_executor(
        None, _matriz_table_bytes, request, auth.visible_fondos_for(request), view)
    return HTMLResponse(body)


def _matriz_ctx(visibles: Optional[frozenset] = None, view: str = "vn") -> Dict[str, Any]:
    """Matriz especies × fondos. SÓLO especies de mercado (filas con ticker):
    cash / cheques / plazos fijos sin código no son filas — metían ~1.100
    filas únicas × todos los fondos ≈ 3 MB de HTML por render (la lentitud
    reportada). Orden: por valor total, de mayor a menor.

    Además de `cells` (crudo), cada fila trae `txt` — el texto ya formateado
    de la vista pedida ("" = sin tenencia) — y el contexto trae los anchos de
    columna (`w_esp`, `w_nom`, `w_cols`, px) calculados del contenido: el
    template usa `table-layout: fixed` con esos anchos para que el browser no
    tenga que medir las ~17k celdas en cada layout (ver matriz_table.html)."""
    c = positions.ensure_loaded()
    fs = positions.fondos(visibles)
    # Un fondo oculto no aporta ni columna ni fila: una especie que SÓLO está
    # en fondos no visibles no debe aparecer.
    permitidos = {f["cod"] for f in fs}
    esps: Dict[str, Dict[int, Dict[str, float]]] = {}
    con_ticker: set = set()             # keys que son ABREVIATURA (cod_delta)
    nombres: Dict[str, str] = {}        # key → nombre completo (el primero que aparece)
    for h in c["holdings"]:
        if h["cod_fondo"] not in permitidos:
            continue
        if not h.get("es_especie", h.get("cod_delta") is not None):
            continue                    # cheques / cash / FCI: no son especies
        e = h.get("cod_delta") or h.get("especie")
        if not e:
            continue
        d = esps.setdefault(e, {})
        cell = d.setdefault(h["cod_fondo"], {"vn": 0.0, "valor": 0.0})
        cell["vn"] += (h.get("cantidad") or 0.0)
        cell["valor"] += (h.get("valor") or 0.0)
        if h.get("cod_delta"):
            con_ticker.add(e)
        nom = h.get("especie")
        if nom and nom != e and e not in nombres:
            nombres[e] = nom
    rows = []
    orden = sorted(esps.items(), key=lambda kv: -sum(c2["valor"] for c2 in kv[1].values()))
    for e, byf in orden:
        cells = []
        for f in fs:
            cell = byf.get(f["cod"])
            pct = (cell["valor"] / f["pn"]) if (cell and f.get("pn")) else None
            cells.append({"vn": cell["vn"] if cell else None,
                          "valor": cell["valor"] if cell else None, "pct": pct})
        # Abreviatura (el ticker que usa el desk) + nombre completo aparte:
        # el nombre sale de la cartera si está, si no de la ficha. Sin ticker
        # → sólo el nombre.
        if e in con_ticker:
            abrev = e
            nombre = nombres.get(e) or (pricing.bond_meta(e) or {}).get("nombre") or ""
        else:
            abrev, nombre = "—", e
        rows.append({"especie": e, "abrev": abrev, "nombre": nombre, "cells": cells})

    # Texto por celda + ancho por columna (px) a partir del texto más largo.
    # ~7,6 px/carácter a 12,5 px sobrestima un 10-20 % los dígitos tabulares
    # de las sans del sistema (SF/Segoe/Roboto ≈ 7 px) → nunca se pisa una
    # cifra; + 28 px de padding. Nombre: 11 px con ellipsis, tope 288 px (el
    # antiguo span de 260 px + padding).
    from backend.locale_ar import fmt_int, fmt_pct_pp
    if view == "pct":
        def fmt(c: Dict[str, Any]) -> str:
            return fmt_pct_pp(c["pct"] * 100, 1) if c["pct"] is not None else ""
    elif view == "vnpct":
        # "VN y %" (pedido del desk 09/10): en cada celda los nominales y, con
        # un espacio, el % sobre PN — "772.000.000 5,0%". Texto plano (la
        # celda se copia tal cual al detalle por fondo / Excel).
        def fmt(c: Dict[str, Any]) -> str:
            if not c["vn"]:
                return ""
            vn = fmt_int(c["vn"])
            return f"{vn} {fmt_pct_pp(c['pct'] * 100, 1)}" if c["pct"] is not None else vn
    else:
        def fmt(c: Dict[str, Any]) -> str:
            return fmt_int(c["vn"]) if c["vn"] else ""
    maxlen = [0] * len(fs)
    n_esp = n_nom = 0
    for r in rows:
        txt = [fmt(c) for c in r["cells"]]
        r["txt"] = txt
        for i, t in enumerate(txt):
            if len(t) > maxlen[i]:
                maxlen[i] = len(t)
        n_esp = max(n_esp, len(r["abrev"]))
        n_nom = max(n_nom, len(r["nombre"]))
    w_esp = max(80, 28 + int(7.6 * n_esp))
    w_nom = max(80, min(288, 28 + int(6.6 * n_nom)))
    # El título del fondo envuelve por palabras (11,5 px ≈ 6,6 px/carácter):
    # la columna tiene que entrar la palabra más larga para no partirla.
    w_cols = [max(72, 28 + int(7.6 * n),
                  28 + int(6.6 * max((len(w) for w in str(f["nombre"]).split()), default=0)))
              for n, f in zip(maxlen, fs)]
    return {"fondos": fs, "rows": rows,
            "w_esp": w_esp, "w_nom": w_nom, "w_cols": w_cols,
            "w_total": w_esp + w_nom + sum(w_cols)}
