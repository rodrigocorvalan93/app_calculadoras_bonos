"""Diseño de Portafolio — cartera teórica (SÓLO superuser, 13/12).

El gating fuerte está en el middleware de `main` (`/portafolio` entero en
`_SUPERUSER_ONLY`) y la pestaña no aparece en la nav de los otros roles: se
puede partir de las tenencias reales de un fondo.

- GET  /portafolio               la página (editor + análisis)
- POST /portafolio/calc          la cartera en JSON → valuación por línea
                                 (JSON) + el análisis (HTML)
- GET  /portafolio/guardadas     las carteras guardadas del usuario
- GET  /portafolio/cargar        una cartera guardada
- POST /portafolio/guardar       guarda / pisa una cartera
- POST /portafolio/borrar        borra una cartera guardada
- GET  /portafolio/desde-fondo   una cartera armada con las tenencias de un fondo

La cuenta está en `services.portafolio` (tamaños, colocaciones, shocks,
exposiciones) y en `services.cashflow_fondo` (el flujo combinado: el mismo
motor de Posiciones · Cashflow combinado). Acá se resuelve cada línea contra
el universo y los precios, con las mismas filas de Curvas (`_row_for_code`),
el mismo resolver de tickers (`patas.leg_de`) y la misma clasificación de
Posiciones. No es un panel en vivo: se calcula cuando el usuario cambia algo
o pide los precios de nuevo.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import unicodedata
from datetime import date, datetime
from html import escape
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from backend import locale_ar
from backend.routes import posiciones as rpos
from backend.routes.curves import _row_for_code
from backend.services import auth, bond_universe, delta_especies, equities, esco, patas, positions, pricing
from backend.services import fx as fx_svc
from backend.services import portafolio as pfm
from backend.services import portafolios as store
from backend.services import svg_charts

logger = logging.getLogger("backend.portafolio.routes")

router = APIRouter(prefix="/portafolio", tags=["portafolio"])

_TZ_BA = ZoneInfo("America/Argentina/Buenos_Aires")
_MAX_BODY = 400_000                     # bytes del JSON de una cartera (300 líneas son ~40 KB)
_TIPO_TXT = {"bono": "Renta fija", "rv": "Renta variable", "pf": "Colocaciones", "cau": "Colocaciones",
             "chq": "Cheques y pagarés", "pag": "Cheques y pagarés", "otro": "Otros"}
_CAT_SINT = {"pf": "Plazos Fijos", "cau": "Caución", "chq": "Cheques", "pag": "Pagarés"}
_LIQ = "Liquidez sin asignar"
_RV_DOLAR = ("cedear", "adr", "etf")


def _render(request: Request, template: str, **ctx: Any) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(request, template, ctx)


def _user(request: Request) -> str:
    u = getattr(request.state, "user", None) or {}
    return str(u.get("username") or "_local")


# ── catálogo para el buscador (código o nombre) ──────────────────────────────
_catalogo_memo: Dict[str, Any] = {}


def _plano(s: Any) -> str:
    """Minúsculas y sin acentos, para buscar por nombre."""
    t = unicodedata.normalize("NFKD", str(s or ""))
    return "".join(ch for ch in t if not unicodedata.combining(ch)).casefold().strip()


def _catalogo() -> Dict[str, Any]:
    """Códigos y nombres que ofrece el buscador: los bonos del universo (sin
    las patas calculadas «j» / «v») y la renta variable que conoce la app.
    Se arma una vez por universo (el `<datalist>` de la página y la búsqueda
    por nombre salen de acá)."""
    bond_universe.ensure_loaded()
    objs = bond_universe._objs or {}
    tok = (id(objs), len(objs))
    if _catalogo_memo.get("tok") == tok:
        return _catalogo_memo
    items: List[Tuple[str, str, str]] = []           # (código, nombre, tipo)
    for code in bond_universe.all_codes():
        if code[-1:].islower():
            continue
        m = pricing.bond_meta(code) or {}
        items.append((code, str(m.get("nombre") or ""), "bono"))
    vistos = {c for c, _, _ in items}
    try:
        rv = list(equities.panel_map()) + list(equities.cedears_universo())
    except Exception:  # noqa: BLE001 — sin lista de acciones el buscador sigue con los bonos
        rv = []
    for code in rv:
        if code in vistos:
            continue
        vistos.add(code)
        info = delta_especies.info_rv(code) or {}
        items.append((code, str(info.get("Emisor / Sponsor") or ""), "rv"))
    opciones = "".join(
        f'<option value="{escape(c, quote=True)}"{(" label=" + chr(34) + escape(n, quote=True) + chr(34)) if n else ""}></option>'
        for c, n, _ in items)
    _catalogo_memo.clear()
    _catalogo_memo.update(tok=tok, items=items, opciones=opciones,
                          nombres=[(_plano(n), c) for c, n, t in items if n and t == "bono"])
    return _catalogo_memo


def _es_rv(code: str, plazo: str) -> bool:
    if delta_especies.info_rv(code) is not None:
        return True
    try:
        if code in equities.panel_map() or code in set(equities.cedears_universo()):
            return True
    except Exception:  # noqa: BLE001
        pass
    return equities.row_for(code, plazo) is not None


def _resolver_codigo(raw: str, plazo: str) -> Tuple[str, Any]:
    """Lo que tipeó el usuario → ("bono", Leg) · ("rv", ticker) · ("nada",
    motivo). Primero como código (ficha, pata de un hard-dollar, acción);
    después como nombre: vale sólo si señala UN bono."""
    lg = patas.leg_de(raw)
    if lg is not None:
        return "bono", lg
    up = raw.upper()
    if _es_rv(up, plazo):
        return "rv", up
    q = _plano(raw)
    if len(q) >= 3:
        hits = [c for n, c in _catalogo()["nombres"] if q in n]
        if len(hits) == 1:
            lg = patas.leg_de(hits[0])
            if lg is not None:
                return "bono", lg
        elif hits:
            muestra = ", ".join(hits[:6]) + (" …" if len(hits) > 6 else "")
            return "nada", f"«{raw}» coincide con {len(hits)} bonos ({muestra}): escribí el código."
    return "nada", "No encuentro ese código ni ese nombre."


# ── una línea contra el mercado ──────────────────────────────────────────────
def _bucket(ficha: Optional[str], mon_pago: str) -> str:
    kind = pricing._bond_index_kind(ficha) if ficha else ""
    if kind in ("cer", "uva"):
        return "cer"
    if kind == "a3500":
        return "dlk"
    if mon_pago in ("USB", "USD"):
        return "usd"
    if kind in ("tamar", "badlar"):
        return "ars_var"
    return "ars_fija"


_EXPO = {"cer": "cer", "dlk": "ofi", "usd": "fin", "ars_fija": "pesos", "ars_var": "pesos"}


def _venc_q(d: Optional[date]) -> str:
    return f"{(d.month - 1) // 3 + 1}Q{d.year}" if d else "Sin vencimiento"


def _resolver(l: Dict[str, Any], plazo: str, settle: str, settle_d: date, fx: Dict[str, Any],
              fx_obj: Any, base: str, tok: Any) -> Dict[str, Any]:
    """Una línea de la cartera con todo lo que sale del mercado y de la ficha:
    precio, moneda, TIR, flujos, categoría. El tamaño se resuelve después
    (`portafolio.dimensionar`)."""
    from backend.services import cashflow_fondo as cff

    k = l["k"]
    r: Dict[str, Any] = {
        "k": k, "u": l["u"], "x": l["x"], "vacia": pfm.linea_vacia(l), "tipo": k if k != "m" else "",
        "code": l["code"], "rotulo": l["code"] or l["nombre"] or "—", "ficha": None, "nombre": l["nombre"],
        "cat": "", "mon": "ARS", "mon_pago": "", "px_mkt": None, "px_src": None, "px": None,
        "px_manual": False, "pu": None, "pu_q": None, "tir": None, "fl": None, "obj": None, "aviso": "",
        "error": "", "bucket": "", "expo": "", "emisor": None, "vto": None, "calif": "", "tasa": "",
        "nominal": None, "nota": "", "es_bono": False,
    }
    if r["vacia"]:
        return r
    h: Dict[str, Any] = {"cod_delta": None, "especie": l["nombre"], "clase": None}

    if k == "m":
        kind, res = _resolver_codigo(l["code"], plazo)
        if kind == "nada":
            r.update(tipo="", error=res)
            return r
        if kind == "bono":
            lg = res
            ficha = lg.calc
            meta = pricing.bond_meta(ficha) or {}
            obj = bond_universe.get(ficha)
            row = _row_for_code(lg.ticker, plazo, settle=settle) or {}
            px_mkt = row.get("last") if row.get("last") is not None else row.get("close")
            px = l["px"] or px_mkt
            fl = cff.flujos_ficha(ficha, settle, tok)
            if fl.get("error"):
                r["aviso"] = rpos._cf_motivo_error(str(fl["error"]))
                fl = None
            # La TIR sale del FLUJO de la ficha contra el precio sucio en el dólar de la ficha
            # (el precio de pantalla llevado por el tipo de cambio): exacta para ESE precio —
            # el cache de métricas de Curvas redondea el precio a 2 decimales — y sin depender
            # de cómo cotiza la ficha (clean / residual). Es la misma TIREA de la calculadora.
            tir = None
            if px and fl is not None:
                p_nat = patas.precio_nativo(lg, px, plazo, fx_obj)
                if p_nat:
                    t = np.maximum((fl["pago"] - settle_d.toordinal()).astype(float) / 365.0, 0.0)
                    # arranca en la TIR de la fila de Curvas (la del precio redondeado): una o dos iteraciones
                    tir = cff.tir(t, fl["rb"] + fl["ab"], p_nat / 100.0, None if l["px"] else row.get("tirea"))
                if tir is None:
                    r["aviso"] = ("No valúa a ese precio: va sin TIR." if l["px"]
                                  else ("Falta el tipo de cambio para sacar la TIR." if not p_nat else "Sin TIR a este precio."))
            mon_pago = fl["moneda"] if fl else cff.mon(meta.get("moneda"))
            h["cod_delta"] = ficha
            cat, _src = rpos._clasif(h, obj)
            bucket = _bucket(ficha, mon_pago)
            r.update(
                tipo="bono", es_bono=True, code=lg.ticker, rotulo=lg.ticker, ficha=ficha, obj=obj,
                nombre=l["nombre"] or str(meta.get("nombre") or ""),
                mon=cff.mon(lg.basis or meta.get("moneda")), mon_pago=mon_pago,
                px_mkt=px_mkt, px_src=row.get("price_source"), px=px, px_manual=bool(l["px"]),
                pu_q=(px / 100.0) if px else None, tir=tir, fl=fl, cat=cat, bucket=bucket,
                expo=_EXPO[bucket], emisor=rpos._emisor_for(ficha, obj), vto=rpos._venc_date(obj),
                calif=rpos._calif_for(h, obj), tasa=rpos._tasa_for(h, obj, cat),
                nominal=row.get("nominal"), nota=patas.como_se_valua(lg),
            )
            if not px:
                r["aviso"] = "Sin precio de mercado: cargá uno a mano."
        else:                                   # renta variable
            code = res
            eq = equities.row_for(code, plazo) or {}
            px_mkt = eq.get("last") if eq.get("last") is not None else eq.get("close")
            px = l["px"] or px_mkt
            h["cod_delta"] = code
            h["clase"] = "Renta Variable"
            cat, _src = rpos._clasif(h, None)
            info = delta_especies.info_rv(code) or {}
            # una acción cotiza en pesos; el ticker con D / C al final de una especie conocida, en dólares
            mon = "ARS"
            if not info and code[-1:] in ("D", "C") and delta_especies.info_rv(code[:-1]) is not None:
                mon = "USB" if code[-1] == "D" else "USD"
                info = delta_especies.info_rv(code[:-1]) or {}
                h["cod_delta"] = code[:-1]
                cat, _src = rpos._clasif(h, None)
            en_dolar = mon != "ARS" or any(t in _plano(cat) for t in _RV_DOLAR)
            r.update(
                tipo="rv", code=code, rotulo=code,
                nombre=l["nombre"] or str(info.get("Emisor / Sponsor") or ""),
                mon=mon, px_mkt=px_mkt, px_src=("LA" if eq.get("last") is not None else ("CL" if px_mkt else None)),
                px=px, px_manual=bool(l["px"]), pu_q=px if px else None, cat=cat,
                expo="fin" if en_dolar else "pesos", emisor=rpos._emisor_for(h["cod_delta"], None),
                calif="(sin clasif.)", tasa="Renta variable", nominal=eq.get("nominal"),
                nota=("Sector: " + rpos._sector_for(h["cod_delta"])) if info else "",
            )
            if not px:
                r["aviso"] = "Sin precio de mercado: cargá uno a mano."
    elif k in pfm.SINT:
        mon = l["mon"]
        s = pfm.sintetico(k, mon, l["vto"], l["tna"], settle_d, l["ini"])
        titulo = pfm.SINT[k]
        rot = l["nombre"] or (titulo + (f" {locale_ar.fmt_num(l['tna'], 2)}%" if l["tna"] is not None else "")
                              + (f" {l['vto']:%d/%m/%y}" if l["vto"] else ""))
        bucket = "usd" if mon in ("USB", "USD") else "ars_fija"
        r.update(tipo=k, code="", rotulo=rot, nombre=l["nombre"] or titulo, mon=mon, mon_pago=mon,
                 cat=_CAT_SINT[k], bucket=bucket, expo=_EXPO[bucket], vto=l["vto"], calif="(sin clasif.)",
                 tasa="Fija", emisor=None)
        if s.get("error"):
            r["error"] = s["error"]
            return r
        r.update(pu_q=s["pu"], px=s["pu"] * 100.0, tir=s["tir"], fl=s["fl"],
                 nota=f"cobra {locale_ar.fmt_num(s['final'] * 100.0, 4)} por cada 100 el {s['pago']:%d/%m/%Y} ({s['dias']} días)")
    else:                                       # monto suelto, sin flujos
        mon = l["mon"]
        from backend.services import clasificacion
        cat, src = clasificacion.clasificar(l["nombre"], None, None, None)
        r.update(tipo="otro", code="", rotulo=l["nombre"] or "Otro activo", nombre=l["nombre"] or "Otro activo",
                 mon=mon, pu_q=1.0, px=None, cat=l.get("cat") or (cat if src != "sin_regla" and cat else "Otros"),
                 expo="fin" if mon in ("USB", "USD") else "pesos", calif="(sin clasif.)", tasa="Sin tasa")

    a = cff.tasa(r["mon"], base, fx)
    if r["pu_q"] and a:
        r["pu"] = r["pu_q"] * a
    elif r["pu_q"] and not a:
        r["aviso"] = (r["aviso"] + " " if r["aviso"] else "") + "Falta el tipo de cambio para pasarlo a la moneda base."
    return r


# ── formato ──────────────────────────────────────────────────────────────────
def _plata(x: Optional[float], base: str) -> str:
    if x is None:
        return ""
    return locale_ar.fmt_int(round(x)) if base == "ARS" else locale_ar.fmt_num(x, 2)


def _cant(x: Optional[float]) -> str:
    if x is None:
        return ""
    return locale_ar.fmt_int(round(x)) if abs(x) >= 1000 or abs(x - round(x)) < 5e-3 else locale_ar.fmt_num(x, 2)


def _px_txt(x: Optional[float]) -> str:
    if x is None:
        return ""
    return locale_ar.fmt_num(x, 2 if abs(x) >= 10 else 4)


def _fila_json(r: Dict[str, Any], base: str, md: Dict[str, Any], base100: bool = False) -> Dict[str, Any]:
    """Lo que el editor muestra en la fila (todo texto es-AR ya armado). Sin
    patrimonio y con todo por peso (`base100`) los montos van sobre 100 y un
    VN no dice nada: no se muestra."""
    if r["vacia"]:
        return {"vacia": True}
    if base100:
        vn_txt = ""
        monto_txt = locale_ar.fmt_num(r["monto"], 2) if r.get("monto") is not None else ""
    else:
        vn_txt, monto_txt = _cant(r.get("vn")), _plata(r.get("monto"), base)
    return {
        "vacia": False, "tipo": r["tipo"], "code": r["code"], "ficha": r["ficha"] or "",
        "nombre": r["nombre"], "cat": r["cat"], "mon": r["mon"],
        "px_mkt": _px_txt(r["px_mkt"]), "px_src": r["px_src"] or "", "px": _px_txt(r["px"]),
        "px_manual": r["px_manual"],
        "pct": locale_ar.fmt_num(r["peso"] * 100.0, 2) if r.get("peso") is not None else "",
        "vn": vn_txt, "monto": monto_txt,
        "tir": locale_ar.fmt_pct(r["tir"], 2) if r["tir"] is not None else "",
        "dur": locale_ar.fmt_num(md["dur"], 2) if md.get("dur") is not None else "",
        "vto": locale_ar.fmt_date(r["vto"]) if r["vto"] else "",
        "nota": r["nota"], "aviso": r["aviso"], "error": r["error"],
    }


# ── la cartera entera ────────────────────────────────────────────────────────
SECCIONES = ("resumen", "riesgo", "comp", "cf", "det")


def analizar(spec: Dict[str, Any], ver: Optional[str] = "cons", sec: Optional[str] = None) -> Dict[str, Any]:
    """La cartera (ya saneada) → `{filas, ctx}`: `filas` = una entrada por
    línea para el editor; `ctx` = lo que dibuja `partials/portafolio_analisis.html`.

    `sec` = la sección del análisis que está a la vista: sólo ésa se dibuja y
    sólo para «cf» se arma el flujo por fecha (con 120 bonos son 400 fechas y
    200 KB que no hace falta mandar en cada tecla). None = todas (tests)."""
    from backend.locale_ar import hoy_ba
    from backend.services import cashflow_fondo as cff

    bond_universe.ensure_loaded()
    hoy = hoy_ba()
    base, plazo = spec["base"], spec["plazo"]
    settle = pricing.settlement_date_str(plazo)
    settle_d = datetime.strptime(settle, "%d/%m/%Y").date() if settle else hoy
    fxs = fx_svc.get_fx(plazo)
    fx = cff.tabla_fx(spec["ccl"] or fxs.ccl, spec["mep"] or fxs.usb)
    fx_manual = bool(spec["ccl"] or spec["mep"])
    # el MISMO tipo de cambio para llevar un precio en pesos a la ficha en dólares y para
    # consolidar: así VN × precio y VN × valor presente a la TIR dan el mismo monto
    fx_obj = dataclasses.replace(fxs, ccl=fx.get("USD"), usb=fx.get("USB")) if fx_manual else fxs
    tok = cff.huella()

    lineas = [_resolver(l, plazo, settle, settle_d, fx, fx_obj, base, tok) for l in spec["lineas"]]
    vivas = [r for r in lineas if not r["vacia"] and not r["error"]]
    dim = pfm.dimensionar(vivas, spec["pn"])
    total = dim["total"]

    # ── el flujo combinado (renta fija + colocaciones) ──
    items = []
    for r in vivas:
        if r["fl"] is None or not r.get("vn") or not r.get("monto"):
            continue
        items.append({"code": r["rotulo"], "ficha": r["ficha"] or r["rotulo"], "nombre": r["nombre"],
                      "cantidad": float(r["vn"]), "valor_cartera": r["monto"], "tir": r["tir"],
                      "fl": r["fl"], "h": r, "cat": r["cat"]})
    res = cff.combinar(items, settle_d, base, fx, hoy, ver, con_filas=sec in (None, "cf"))
    fuera = {id(it["h"]) for it in res["sin_valor"]} | {id(it["h"]) for it in res["sin_fx"]}
    for v in res["vistas"]:
        v["filas_html"] = rpos._cf_filas_html(v) if v["filas"] else ""

    # ── por línea: medidas y lo que entra a cada cuenta ──
    filas_json: List[Dict[str, Any]] = []
    detalle: List[Dict[str, Any]] = []
    comp: List[Tuple[Dict[str, str], float]] = []
    riesgo_items: List[Dict[str, Any]] = []
    por_tipo: Dict[str, float] = {}
    valor_flujos = 0.0
    tir_num = tir_den = 0.0
    for r in lineas:
        md = pfm.medidas_linea(r["fl"], r["tir"], settle_d) if (r["fl"] is not None and not r["vacia"]) else {}
        filas_json.append(_fila_json(r, base, md, dim["base100"]))
        if r["vacia"] or r["error"] or not r.get("monto"):
            continue
        m = r["monto"]
        tipo_txt = _TIPO_TXT.get(r["tipo"], "Otros")
        por_tipo[tipo_txt] = por_tipo.get(tipo_txt, 0.0) + m
        en_flujo = r["fl"] is not None and bool(r.get("vn")) and id(r) not in fuera
        if en_flujo:
            valor_flujos += m
            a = cff.tasa(r["fl"]["moneda"], base, fx)
            if r["tir"] is not None and a:
                riesgo_items.append({"fl": r["fl"], "vn": r["vn"], "tir": r["tir"], "a_base": a, "bucket": r["bucket"]})
                tir_num += m * r["tir"]
                tir_den += m
        if r["tipo"] == "rv":
            riesgo_txt = "Renta variable"
        elif r["tipo"] == "otro":
            riesgo_txt = "Otros en " + pfm.BASE_TXT[r["mon"]]
        else:
            riesgo_txt = pfm.BUCKET_TXT.get(r["bucket"], "Otros")
        vto_b = rpos._venc_bucket(r["obj"]) if r["es_bono"] else _venc_q(r["vto"])
        comp.append(({"Tipo de activo": tipo_txt, "Categoría": r["cat"] or "Otros", "Moneda / ajuste": riesgo_txt,
                      "Tasa": r["tasa"] or "Sin tasa", "Calificación": r["calif"] or "(sin clasif.)",
                      "Vencimiento": vto_b, "Emisor": r["emisor"] or "(sin emisor)"}, m))
        vol_x = (r["vn"] / r["nominal"]) if (r.get("vn") and r.get("nominal")) else None
        detalle.append({
            "rotulo": r["rotulo"], "ficha": r["ficha"], "es_bono": r["es_bono"], "nombre": r["nombre"],
            "cat": r["cat"], "mon": r["mon"], "px": r["px"], "px_manual": r["px_manual"], "px_src": r["px_src"],
            "vn": r.get("vn"), "monto": m, "peso": r.get("peso"), "tir": r["tir"],
            "dur": md.get("dur"), "md": md.get("md"), "conv": md.get("conv"), "al": md.get("al"),
            "vto": r["vto"], "emisor": r["emisor"], "calif": r["calif"], "tasa": r["tasa"],
            "en_flujo": en_flujo, "vol_x": vol_x, "nota": r["nota"], "aviso": r["aviso"],
            "riesgo": riesgo_txt,
        })
    detalle.sort(key=lambda d: -(d["monto"] or 0.0))

    liquidez = dim["liquidez"]
    if liquidez and liquidez > 0:
        por_tipo["Liquidez"] = por_tipo.get("Liquidez", 0.0) + liquidez
        comp.append(({k: _LIQ for k in ("Tipo de activo", "Categoría", "Moneda / ajuste", "Tasa",
                                         "Calificación", "Emisor")} | {"Vencimiento": "Sin vencimiento"}, liquidez))

    # Emisor: los 9 más grandes y el resto junto (un fondo con 60 emisores no es una torta)
    por_emisor: Dict[str, float] = {}
    for dims, m in comp:
        por_emisor[dims["Emisor"]] = por_emisor.get(dims["Emisor"], 0.0) + m
    grandes = set(sorted(por_emisor, key=lambda e: -por_emisor[e])[:9])
    comp = [(dict(dims, Emisor=dims["Emisor"] if dims["Emisor"] in grandes else "Resto de los emisores"), m)
            for dims, m in comp]
    summary = pfm.componer(comp, total, {"Vencimiento": rpos._venc_sort_key})
    donas = {label: svg_charts.donut([{"label": x["cat"], "val": x["monto"], "pct": x["pct"], "monto": x["monto"]}
                                      for x in filas], size=150, r_in=44.0, r_out=71.0)
             for label, filas in summary.items()} if sec in (None, "comp") else {}

    sh = pfm.shocks(riesgo_items, settle_d, total)
    saltos = pfm.saltos([{"monto": r.get("monto"), "expo": r["expo"]} for r in vivas], base, total)
    conc = pfm.concentracion([{"rotulo": r["rotulo"], "monto": r.get("monto"), "emisor": r["emisor"]} for r in vivas],
                             total)

    avisos: List[str] = []
    if dim["aviso"]:
        avisos.append(dim["aviso"])
    if fx.get("nota") and any(r["mon"] != base or (r["mon_pago"] and r["mon_pago"] != base) for r in vivas):
        avisos.append(fx["nota"])
    n_err = sum(1 for r in lineas if r["error"])
    if n_err:
        avisos.append(f"{n_err} línea(s) no se pudieron resolver: están marcadas en la tabla.")
    sin_tam = [r["rotulo"] for r in vivas if r["x"] is not None and not r.get("monto")]
    if sin_tam:
        avisos.append("Sin monto (falta el precio o el tipo de cambio): " + ", ".join(sin_tam[:8])
                      + (" …" if len(sin_tam) > 8 else "") + ".")
    sin_x = [r["rotulo"] for r in vivas if r["x"] is None]
    if sin_x:
        avisos.append("Sin tamaño cargado (peso, VN o monto): " + ", ".join(sin_x[:8])
                      + (" …" if len(sin_x) > 8 else "") + ".")
    if liquidez is not None and total and liquidez < -1e-6 * total:
        avisos.append(f"La cartera pide {locale_ar.fmt_pct_pp(-liquidez / total * 100.0, 2)} más que el patrimonio "
                      f"({_plata(-liquidez, base)} {base}).")
    for it in res["sin_valor"]:
        avisos.append(f"{it['code']}: no se pudo valuar su flujo.")

    cons = res["vistas"][0] if (res["vistas"] and res["vistas"][0]["key"] == "cons") else None
    pct_flujos = (valor_flujos / total) if total else None
    kpi = {
        "total": total, "invertido": dim["invertido"], "liquidez": liquidez,
        "pct_liquidez": (liquidez / total) if (liquidez is not None and total) else None,
        "base100": dim["base100"], "con_pn": dim["con_pn"], "pct_sum": dim["pct_sum"],
        "n": len(detalle), "valor_flujos": valor_flujos, "pct_flujos": pct_flujos,
        "tir": cons["base"]["tir"] if cons else None, "tir_proy": cons["proy"]["tir"] if cons else None,
        "dur": cons["base"]["dur"] if cons else None, "md": cons["base"]["md"] if cons else None,
        "conv": cons["base"]["conv"] if cons else None, "al": cons["base"]["al"] if cons else None,
        "dur_proy": cons["proy"]["dur"] if cons else None,
        # promedio ponderado de las TIR de cada línea: referencia, no es la TIR del flujo
        "tir_pp": (tir_num / tir_den) if tir_den > 0 else None,
        # duration modificada llevada al total (lo que no tiene flujos cuenta 0)
        "md_total": (sh["total"]["md"] * sh["total"]["valor"] / total) if (sh["total"] and total) else None,
        "dv01": sh["total"]["dv01"] if sh["total"] else None,
        "por_tipo": sorted(({"tipo": t, "monto": v, "pct": (v / total) if total else None}
                            for t, v in por_tipo.items()), key=lambda x: -x["monto"]),
    }
    ctx = dict(
        res, kpi=kpi, detalle=detalle, cf_detalle=res["detalle"], summary=summary, donas=donas, shocks=sh, saltos=saltos, conc=conc,
        avisos=avisos, base=base, base_txt=pfm.BASE_TXT[base], mon_fondo=base, plazo=plazo, settle=settle_d,
        pn=None, comp_pct_label="% total", comp_sin_tabla=True, sec=sec,
        fx={"ccl": fx.get("USD"), "mep": fx.get("USB"), "ccl_auto": fxs.ccl, "mep_auto": fxs.usb,
            "manual": fx_manual},
        render_hora=datetime.now(_TZ_BA).strftime("%H:%M"), nombre=spec.get("nombre") or "",
    )
    tot_json = {
        "total": _plata(total, base) if total else "",
        "invertido": locale_ar.fmt_num(dim["invertido"], 2) if dim["base100"] else _plata(dim["invertido"], base),
        "liquidez": ((locale_ar.fmt_num(liquidez, 2) if dim["base100"] else _plata(liquidez, base))
                     if liquidez is not None else ""),
        "pct": locale_ar.fmt_num(dim["invertido"] / total * 100.0, 2) if total else "",
        "base100": dim["base100"], "ccl": locale_ar.fmt_num(fx.get("USD"), 2) if fx.get("USD") else "",
        "mep": locale_ar.fmt_num(fx.get("USB"), 2) if fx.get("USB") else "",
        "settle": locale_ar.fmt_date(settle_d), "hora": ctx["render_hora"],
        "ver": res.get("ver") or "cons",
    }
    return {"filas": filas_json, "tot": tot_json, "ctx": ctx}


# ── partir de un fondo real ──────────────────────────────────────────────────
def desde_fondo(fondo: int, visibles: Optional[frozenset]) -> Optional[Dict[str, Any]]:
    """Una cartera teórica con las tenencias de un fondo: cada bono o acción
    por su VN, y lo que no tiene precio (plazos fijos, caja, FCI) como monto
    suelto. Respeta los fondos visibles del usuario."""
    from backend.services import cashflow_fondo as cff

    hs = positions.holdings(fondo, visibles)
    if not hs:
        return None
    base = cff.mon(positions.fondo_moneda(fondo))
    en_dolares = base in ("USB", "USD")
    fx = fx_svc.get_fx("24hs")
    tabla = cff.tabla_fx(fx.ccl, fx.usb)
    lineas: List[Dict[str, Any]] = []
    for h in sorted(hs, key=lambda x: -(x.get("valor") or 0.0)):
        code = h.get("cod_delta")
        cant = h.get("cantidad")
        valor = h.get("valor")
        ticker = None
        if code:
            fe = esco.resolver_h(h)
            if fe is None:
                ticker = code
            elif en_dolares:
                ticker = fe.calc
            else:
                # fondo en pesos: la especie en pesos del mismo bono si existe
                cands = [h.get("ticker"), fe.calc[:-1] if fe.calc[-1:] in ("C", "D") else None]
                ticker = next((c for c in cands if c and (lg := patas.leg_de(c)) is not None
                               and lg.basis == "ARS" and lg.calc == fe.calc), fe.calc)
        if ticker and cant and cant > 0 and _resolver_codigo(ticker, "24hs")[0] != "nada":
            lineas.append({"k": "m", "code": ticker, "u": "vn", "x": float(cant)})
        elif valor and valor > 0:
            nombre = " · ".join(x for x in (code, h.get("especie") if h.get("especie") != code else None) if x)
            # la categoría que le da Posiciones (Liquidez, Plazos Fijos, FCI…): un monto suelto no tiene ficha
            cat, _src = rpos._clasif(h, rpos._bono(rpos._calc(h)))
            lineas.append({"k": "otro", "nombre": nombre or "Sin descripción", "cat": cat, "u": "monto",
                           "x": float(valor), "mon": base if tabla.get(base) else "ARS"})
    pn = positions.pn_of(fondo)
    return pfm.a_json(pfm.normalizar({"nombre": "Copia de " + positions.fondo_label(fondo), "base": base,
                                      "plazo": "24hs", "pn": pn if (pn and pn > 0) else None, "lineas": lineas}))


# ── rutas ────────────────────────────────────────────────────────────────────
async def _json_body(request: Request) -> Any:
    raw = await request.body()
    if len(raw) > _MAX_BODY:
        raise pfm.PortafolioError("La cartera es demasiado grande.")
    import json
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise pfm.PortafolioError("No pude leer la cartera.") from None


def _fondos_visibles(request: Request) -> List[Dict[str, Any]]:
    vis = auth.visible_fondos_for(request)
    try:
        return [{"cod": int(f["cod"]), "nombre": f.get("nombre") or str(f["cod"])} for f in positions.fondos(vis)]
    except Exception:  # noqa: BLE001 — sin carteras cargadas la página igual abre
        return []


@router.get("", response_class=HTMLResponse)
async def portafolio_page(request: Request) -> HTMLResponse:
    loop = asyncio.get_running_loop()
    cat = await loop.run_in_executor(None, _catalogo)
    user = _user(request)
    guardadas = await loop.run_in_executor(None, store.listar, user)
    fondos = await loop.run_in_executor(None, _fondos_visibles, request)
    return _render(request, "portafolio.html", opciones=cat["opciones"], n_catalogo=len(cat["items"]),
                   guardadas=guardadas, fondos=fondos, sint=pfm.SINT, max_lineas=pfm.MAX_LINEAS)


@router.post("/calc")
async def portafolio_calc(request: Request, ver: str = "cons", sec: str = "resumen") -> JSONResponse:
    try:
        spec = pfm.normalizar(await _json_body(request))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    ver = ver if ver in ("cons", "ARS", "USB", "USD") else "cons"
    sec = sec if sec in SECCIONES else "resumen"
    tpl = request.app.state.templates.env.get_template("partials/portafolio_analisis.html")

    def _build() -> Dict[str, Any]:
        out = analizar(spec, ver, sec)
        html = tpl.render(request=request, **out["ctx"])
        return {"ok": True, "filas": out["filas"], "tot": out["tot"], "html": html}

    try:
        data = await asyncio.get_running_loop().run_in_executor(None, _build)
    except Exception:  # noqa: BLE001 — el editor no se queda sin respuesta por una línea rara
        logger.exception("[portafolio] no pude calcular la cartera")
        return JSONResponse({"ok": False, "error": "No pude calcular la cartera. Revisá las líneas y probá de nuevo."},
                            status_code=500)
    return JSONResponse(data)


@router.get("/guardadas")
async def portafolio_guardadas(request: Request) -> JSONResponse:
    lista = await asyncio.get_running_loop().run_in_executor(None, store.listar, _user(request))
    return JSONResponse({"ok": True, "carteras": lista})


@router.get("/cargar")
async def portafolio_cargar(request: Request, id: str = "") -> JSONResponse:
    c = await asyncio.get_running_loop().run_in_executor(None, store.cargar, _user(request), id[:32])
    if c is None:
        return JSONResponse({"ok": False, "error": "Esa cartera ya no está guardada."}, status_code=404)
    return JSONResponse({"ok": True, "id": c["id"], "nombre": c["nombre"], "spec": c["spec"]})


@router.post("/guardar")
async def portafolio_guardar(request: Request) -> JSONResponse:
    user = _user(request)
    try:
        body = await _json_body(request)
        if not isinstance(body, dict):
            raise pfm.PortafolioError("No pude leer la cartera.")
        spec = pfm.normalizar(body.get("spec"))
        cid = str(body.get("id") or "")[:32] or None
        nombre = str(body.get("nombre") or "")
        loop = asyncio.get_running_loop()
        info = await loop.run_in_executor(None, store.guardar, user, spec, nombre, cid)
        lista = await loop.run_in_executor(None, store.listar, user)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError:
        logger.exception("[portafolio] no pude guardar la cartera")
        return JSONResponse({"ok": False, "error": "No pude escribir el archivo de carteras. Probá de nuevo."},
                            status_code=500)
    return JSONResponse({"ok": True, **info, "carteras": lista})


@router.post("/borrar")
async def portafolio_borrar(request: Request) -> JSONResponse:
    user = _user(request)
    try:
        body = await _json_body(request)
        cid = str((body or {}).get("id") or "")[:32] if isinstance(body, dict) else ""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, store.borrar, user, cid)
        lista = await loop.run_in_executor(None, store.listar, user)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError:
        logger.exception("[portafolio] no pude borrar la cartera")
        return JSONResponse({"ok": False, "error": "No pude escribir el archivo de carteras. Probá de nuevo."},
                            status_code=500)
    return JSONResponse({"ok": True, "carteras": lista})


@router.get("/desde-fondo")
async def portafolio_desde_fondo(request: Request, fondo: str = "") -> JSONResponse:
    fp = rpos._fondo_param(fondo)
    vis = auth.visible_fondos_for(request)
    if fp is None:
        return JSONResponse({"ok": False, "error": "Elegí un fondo."}, status_code=400)
    bond_universe.ensure_loaded()
    spec = await asyncio.get_running_loop().run_in_executor(None, desde_fondo, fp, vis)
    if spec is None:
        return JSONResponse({"ok": False, "error": "No hay cartera cargada para ese fondo."}, status_code=404)
    return JSONResponse({"ok": True, "spec": spec})
