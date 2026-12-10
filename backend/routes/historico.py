"""Históricos — series macro del BCRA + histórico de tasas por curva (BYMA).

Macro: cache del json (lectura única; refresh explícito), line chart SVG.
Curvas: Excel local pre-indexado en `services.historico_byma`. La primera
lectura del Excel (~3-4 s, 20k+ filas) se hace en un threadpool para no
bloquear el event loop; después es cache en memoria.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from backend.services import fx_hist, historico, historico_byma, nss

router = APIRouter(tags=["historicos"])
logger = logging.getLogger(__name__)

_RANGOS = {"1m": 30, "3m": 90, "6m": 180, "1a": 365, "3a": 1095, "5a": 1825, "todo": None}
# paleta para las líneas de la vista "tasas por curva" (una por bono)
_PALETTE = ["#e74c3c", "#3498db", "#2ecc71", "#f39c12", "#9b59b6", "#1abc9c",
            "#e67e22", "#16a085", "#fd79a8", "#00b894", "#0984e3", "#fdcb6e",
            "#6c5ce7", "#d63031", "#00cec9", "#a29bfe", "#e84393", "#55efc4"]


def _render(request: Request, template: str, **ctx) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(request, template, ctx)


def _pestana_resiliente(titulo: str):
    """Las pestañas lazy de Históricos se piden con hx-get al abrir el tab: si
    el handler tira una excepción, el 500 NO se swapea (htmx deja el
    placeholder "Cargando…" para siempre) y el flag de Alpine no vuelve a
    pedirla — así quedó Acciones en una Mac. Acá cualquier excepción se loguea
    con traceback y se responde 200 con un alert que dice QUÉ falló y un botón
    para reintentar en el lugar. Los HTTPException deliberados siguen igual."""
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(request: Request, *args, **kwargs):
            try:
                return await fn(request, *args, **kwargs)
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001 — el error a la vista, no un spinner eterno
                logger.exception("[historico] %s falló (%s)", titulo, request.url.path)
                return _render(request, "partials/historico_tab_error.html", titulo=titulo,
                               detalle=f"{type(exc).__name__}: {exc}"[:300])
        return wrapper
    return deco


@router.get("/cierre/chip", response_class=HTMLResponse)
async def cierre_chip(request: Request) -> HTMLResponse:
    """Chip de la topbar (todas las pestañas, 1 req/min): ¿la base histórica
    tiene el cierre de hoy? + banner oob para el superuser si falta. El estado
    es stat + listdir (~µs; la lectura del parquet se cachea por mtime) — va al
    executor igual, por el día en que el parquet cambió (decenas de ms)."""
    from backend.services import historico_writer

    e = await asyncio.get_running_loop().run_in_executor(None, historico_writer.estado_cierre)
    return _render(request, "partials/cierre_chip.html", e=e)


@router.post("/historicos/guardar-base", response_class=HTMLResponse)
async def historicos_guardar_base(request: Request) -> HTMLResponse:
    """Guardado manual de la base px/tasas de HOY (Excel + Parquet), con la
    data viva del store — reemplaza la corrida manual de bymaapi. SÓLO
    superuser (gateado en main._SUPERUSER_ONLY). force=True: el que aprieta
    el botón decide, sin guards de calendario; el dedup protege igual."""
    from backend.services import historico_writer

    loop = asyncio.get_running_loop()
    res = await loop.run_in_executor(None, lambda: historico_writer.save_today(force=True))
    if res.get("ok"):
        msg = (f"✅ Base guardada: {res['rows']} filas de hoy "
               f"({res['operados']} con operaciones) · total {res['total_rows']} filas"
               f" · Excel{' + Parquet' if res.get('parquet') else ''}")
        cls = "guardar-ok"
    else:
        msg = f"⚠ {res.get('error') or res.get('skipped') or 'no se guardó'}"
        cls = "guardar-err"
    return HTMLResponse(f'<span class="{cls} muted" style="font-size:12px">{msg}</span>')


def _msg_reconstruccion(res: Dict[str, Any]) -> str:
    if res.get("ok") and not res.get("skipped"):
        if res.get("fuente") == "journal":
            # 15/10: la rueda estaba capturada con precios reales en el journal
            # local de esta máquina → entra tal cual, no se reconstruye con RC.
            return (f"✅ Cierre del {res.get('dia_fmt')} consolidado desde el journal local de esta máquina: "
                    f"{res.get('rows')} filas reales (no RC) · total {res.get('total_rows')} filas "
                    "(el chip se actualiza en un minuto)")
        fuente = "los cierres del feed" if res.get("fuente") == "feed" else "la rueda siguiente de la base"
        extra = (f" · {res['sin_fx']} especies en pesos sin FX" if res.get("sin_fx") else "")
        return (f"✅ Cierre del {res.get('dia_fmt')} reconstruido desde {fuente}: {res.get('rows')} filas RC"
                f" · total {res.get('total_rows')} filas{extra} (el chip se actualiza en un minuto)")
    return f"⚠ {res.get('error') or res.get('skipped') or 'no se reconstruyó'}"


@router.post("/historicos/reconstruir-cierre", response_class=HTMLResponse)
async def historicos_reconstruir_cierre(request: Request) -> HTMLResponse:
    """Reconstrucción manual de un cierre perdido (botón del banner). SÓLO
    superuser (gateado en main._SUPERUSER_ONLY). `dia` (ISO) en el form; sin
    `dia`, todos los huecos de la base. Corre en el executor (~500 TIRs +
    escritura de la base, segundos). force=True: el que aprieta decide, la
    máquina no tiene que ser writer."""
    from datetime import date as _date

    from backend.services import historico_writer

    form = await request.form()
    dia_s = str(form.get("dia") or "").strip()
    loop = asyncio.get_running_loop()
    if dia_s:
        try:
            dia = _date.fromisoformat(dia_s)
        except ValueError:
            return HTMLResponse('<span class="guardar-err muted" style="font-size:12px">⚠ fecha inválida</span>',
                                status_code=400)
        res = await loop.run_in_executor(None, lambda: historico_writer.reconstruir_cierre(dia, force=True))
        msg = _msg_reconstruccion(res)
        cls = "guardar-ok" if (res.get("ok") and not res.get("skipped")) else "guardar-err"
    else:
        res = await loop.run_in_executor(None, lambda: historico_writer.reconstruir_faltantes(force=True))
        if res.get("reconstruidos"):
            msg = "✅ Reconstruido: " + ", ".join(res["reconstruidos"])
            cls = "guardar-ok"
        elif res.get("huecos"):
            pend = "; ".join(f"{p['dia']}: {p['motivo']}" for p in res.get("pendientes") or [])
            msg = f"⚠ sin reconstruir — {pend or 'sin rueda'}"
            cls = "guardar-err"
        else:
            msg = "✓ la base no tiene huecos"
            cls = "guardar-ok"
    return HTMLResponse(f'<span class="{cls} muted" style="font-size:12px">{msg}</span>')


@router.post("/historicos/ignorar-hueco", response_class=HTMLResponse)
async def historicos_ignorar_hueco(request: Request) -> HTMLResponse:
    """"Ignorar DD/MM" del banner: la base deja de reclamar esa rueda perdida
    (`historico_writer.ignorar_hueco`: JSON compartido en la carpeta de la
    base; `deshacer=1` la vuelve a reclamar). SÓLO superuser (gateado en
    main._SUPERUSER_ONLY). Con éxito manda `HX-Trigger: cierre-refresh`: el
    chip del pie (y con él el banner oob) se refresca a los pocos segundos en
    vez de esperar el poll del minuto."""
    from datetime import date as _date

    from backend.services import historico_writer

    form = await request.form()
    dia_s = str(form.get("dia") or "").strip()
    deshacer = str(form.get("deshacer") or "").strip().lower() in ("1", "true", "on", "si", "sí")
    try:
        dia = _date.fromisoformat(dia_s)
    except ValueError:
        return HTMLResponse('<span class="guardar-err muted" style="font-size:12px">⚠ fecha inválida</span>',
                            status_code=400)
    user = getattr(request.state, "user", None)
    quien = str(user.get("username") or "") if isinstance(user, dict) else ""
    loop = asyncio.get_running_loop()
    res = await loop.run_in_executor(
        None, lambda: historico_writer.ignorar_hueco(dia, deshacer=deshacer, quien=quien))
    if res.get("ok"):
        if deshacer:
            msg = f"↩ El {res['dia_fmt']} vuelve a reclamarse como hueco"
        elif res.get("accion") == "ya":
            msg = f"✓ El {res['dia_fmt']} ya estaba ignorado"
        else:
            msg = f"✓ Hueco del {res['dia_fmt']} ignorado: la base queda sin esa rueda y el aviso no vuelve"
        cls, headers = "guardar-ok", {"HX-Trigger": "cierre-refresh"}
    else:
        msg, cls, headers = f"⚠ {res.get('error') or 'no se pudo'}", "guardar-err", None
    return HTMLResponse(f'<span class="{cls} muted" style="font-size:12px">{msg}</span>', headers=headers)


def _span(msg: str, ok: bool, refrescar: bool = False) -> HTMLResponse:
    cls = "guardar-ok" if ok else "guardar-err"
    return HTMLResponse(f'<span class="{cls} muted" style="font-size:12px">{msg}</span>',
                        headers={"HX-Trigger": "cierre-refresh"} if refrescar else None)


@router.post("/historicos/aceptar-base", response_class=HTMLResponse)
async def historicos_aceptar_base(request: Request) -> HTMLResponse:
    """"Aceptar la base como está" (banner de regresión): la memoria local y el
    manifiesto compartido pasan a describir el disco — las ruedas perdidas
    dejan de reclamarse y los guardados vuelven a escribir. SÓLO superuser."""
    from datetime import date as _date

    from backend.services import historico_writer

    res = await asyncio.get_running_loop().run_in_executor(None, historico_writer.aceptar_base_actual)
    if not res.get("ok"):
        return _span(f"⚠ {res.get('error') or 'no se pudo'}", False)
    ult = res.get("ultima")
    ult_fmt = _date.fromisoformat(ult).strftime("%d/%m/%Y") if ult else "—"
    return _span(f"✓ Base aceptada tal como está: {res['ruedas']} ruedas, última {ult_fmt}", True, refrescar=True)


@router.post("/historicos/reponer-journal", response_class=HTMLResponse)
async def historicos_reponer_journal(request: Request) -> HTMLResponse:
    """"Reponer del journal" (banner de regresión): consolida a la base las
    ruedas que el journal de ESTA máquina tiene con precios reales, aunque la
    base siga en regresión por otras. SÓLO superuser."""
    from backend.services import historico_writer

    res = await asyncio.get_running_loop().run_in_executor(
        None, lambda: historico_writer.consolidar_journal(reponer=True))
    if res is None:
        return _span("✓ Nada para reponer: la base ya tiene todo lo que guarda el journal de esta máquina",
                     True, refrescar=True)
    if res.get("consolidados"):
        return _span(f"✅ Repuestas {res['consolidados']} rueda(s) desde el journal local · total "
                     f"{res.get('total_rows')} filas", True, refrescar=True)
    return _span(f"⚠ {res.get('skipped') or res.get('error') or 'no se repuso nada'}", False)


def _line_chart(serie: str, rango: str, desde: Optional[str] = None,
                hasta: Optional[str] = None, width: int = 960, height: int = 420) -> Dict[str, Any]:
    days = None if (desde or hasta) else _RANGOS.get(rango, 365)
    data = historico.series_points(serie, days, desde, hasta)
    pts = data["points"]
    n = len(pts)
    if n < 2:
        return {"n": n, "label": data["label"]}
    # downsample a ~700 puntos para un path liviano
    step = max(1, n // 700)
    sample = pts[::step]
    if sample[-1] != pts[-1]:
        sample.append(pts[-1])
    m = len(sample)
    ys = [p[1] for p in sample]
    ymin, ymax = min(ys), max(ys)
    if ymax == ymin:
        ymax = ymin + 1.0
    pady = (ymax - ymin) * 0.08
    ymin -= pady; ymax += pady
    ml, mr, mt, mb = 66, 16, 14, 40
    pw, ph = width - ml - mr, height - mt - mb

    def sx(i): return round(ml + i / (m - 1) * pw, 1)
    def sy(v): return round(mt + (1 - (v - ymin) / (ymax - ymin)) * ph, 1)

    path = "M " + " L ".join(f"{sx(i)},{sy(sample[i][1])}" for i in range(m))
    yticks = [{"y": sy(ymin + (ymax - ymin) / 5 * i), "v": round(ymin + (ymax - ymin) / 5 * i, 2)} for i in range(6)]
    xticks = []
    for i in range(6):
        idx = round(i / 5 * (m - 1))
        xticks.append({"x": sx(idx), "v": sample[idx][0]})
    return {
        "n": n, "label": data["label"], "path": path, "yticks": yticks, "xticks": xticks,
        "width": width, "height": height, "x0": ml, "x1": ml + pw, "y0": mt, "y1": mt + ph,
        "last": pts[-1][1], "last_date": pts[-1][0],
    }


@router.get("/historicos", response_class=HTMLResponse)
async def historicos_page(
    request: Request,
    serie: Optional[str] = None,
    rango: str = "1a",
    desde: Optional[str] = None,
    hasta: Optional[str] = None,
    refresh: bool = False,
) -> HTMLResponse:
    if refresh:
        # refresh() relee Excels grandes (~3-4 s): fuera del event loop o bloquea
        # TODAS las requests concurrentes (los endpoints hermanos ya lo offloadean).
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, historico.refresh)
        await loop.run_in_executor(None, historico_byma.refresh)
    series = historico.series_list()
    proyectadas = historico.series_list_proyectadas()
    keys = {s["key"] for s in series} | {s["key"] for s in proyectadas}
    selected = serie if serie in keys else (series[0]["key"] if series else None)
    chart = _line_chart(selected, rango, desde, hasta) if selected else {"n": 0}
    # La pestaña Curvas se carga lazy (htmx) la primera vez que se abre, para no
    # pagar la lectura del Excel histórico en cada visita a Macro.
    return _render(
        request, "historicos.html",
        series=series, proyectadas=proyectadas, selected=selected, rango=rango,
        desde=desde or "", hasta=hasta or "", chart=chart, status=historico.status(),
    )


@router.get("/historicos/curva", response_class=HTMLResponse)
@_pestana_resiliente("No se pudo cargar el histórico por curva")
async def historicos_curva(request: Request, curve: str = "", metric: str = "TIREA",
                           desde: Optional[str] = None, hasta: Optional[str] = None,
                           proy: str = "todos") -> HTMLResponse:
    # Sólo arma los controles (curvas con historia + meta); el chart lo dibuja
    # uPlot desde /historicos/curva/data. La 1ª vez lee el Excel (~3-4 s) → executor.
    def _light() -> Dict[str, Any]:
        from backend.services import curves
        keys = historico_byma.curves_with_history(desde, hasta, proy)
        labels = {cv.key: cv.label for cv in curves.list_curves()}
        sel = curve if curve in keys else (keys[0] if keys else None)
        return {"curve_opts": [{"key": k, "label": labels.get(k, k)} for k in keys],
                "curve_sel": sel, "metric": metric, "proy": proy, "hist_meta": historico_byma.meta()}

    loop = asyncio.get_running_loop()
    ctx = await loop.run_in_executor(None, _light)
    return _render(request, "partials/historico_curva.html",
                   desde=desde or "", hasta=hasta or "", **ctx)


def _parse_exclude(raw: str) -> List[str]:
    """'T30J6 TX26, tzxm7' → ['T30J6', 'TX26', 'TZXM7'] (sin duplicados, en orden)."""
    out: List[str] = []
    for tok in re.split(r"[\s,;]+", str(raw or "").upper()):
        if tok and tok not in out:
            out.append(tok)
    return out


def _scatter_chart(sc: Dict[str, Any], width: int = 980, height: int = 480,
                   dmin: Optional[float] = None, dmax: Optional[float] = None,
                   exclude: Optional[List[str]] = None) -> Dict[str, Any]:
    """SVG scatter 'curva en varias fechas': X = Duration, Y = métrica (%),
    una serie de puntos por fecha + la CURVA NSS AJUSTADA (misma nss.py que
    Gráficos/Curvas, robusta a outliers); polilínea sólo como fallback (<4
    puntos). Corre en el executor (curve_fit frío ~ms; después cachea).

    Con Tipo=Todos los PROYECTADOS (código con sufijo 'j') son OTRA población
    (tasa nominal-equivalente vs real: dos nubes separadas por ~1,5 pp): se
    separan en GRUPOS y se fitea una NSS POR GRUPO por fecha — una sola curva
    por el medio de las dos nubes no describía a ninguna. Proy se dibuja con
    marcador hueco y fit punteado (mismo color de la fecha). El eje X arranca
    en 0: una duration negativa no existe, era padding.

    `exclude` (códigos) y `dmin`/`dmax` (tramo de duration) sacan puntos
    ANTES del fit, como en Gráficos: un outlier o un tramo (0,1 a 3 años) se
    eligen sin recalcular nada del server (el scatter crudo está memoizado en
    historico_byma). Devuelve además `codes` (los que quedan, con su duration
    a la última fecha, para la leyenda) y `excluded` (los que se sacaron)."""
    series = sc.get("series") or []
    excl = {c.upper() for c in (exclude or [])}
    # Bonos con dato en esas fechas ANTES de filtrar (duration a la última fecha
    # en que aparecen): para decir POR QUÉ queda vacío o quiénes quedan afuera.
    crudos: Dict[str, float] = {}
    for s in sorted(series, key=lambda s: s["fecha"]):
        for p in s["points"]:
            crudos[str(p["code"])] = p["dur"]
    fuera_tramo: List[str] = []
    if series and (excl or dmin is not None or dmax is not None):
        filtradas = []
        for s in series:
            pts = [p for p in s["points"]
                   if str(p["code"]).upper() not in excl
                   and (dmin is None or p["dur"] >= dmin)
                   and (dmax is None or p["dur"] <= dmax)]
            if pts:
                filtradas.append({**s, "points": pts})
        presentes = {c.upper() for c in crudos}
        excluded = [c for c in (exclude or []) if c.upper() in presentes]
        quedan = {str(p["code"]) for s in filtradas for p in s["points"]}
        fuera_tramo = sorted(c for c in crudos if c.upper() not in excl and c not in quedan)
        series = filtradas
    else:
        excluded = []
    tramo_txt = _tramo_txt(dmin, dmax)
    if not series:
        # Vacío POR EL FILTRO (la base sí tiene historia: un tramo 0,05–1 que
        # quedó de otra curva deja afuera a todos los globales) vs. vacío por
        # falta de datos: el alert tiene que decir cuál es.
        vacio = None
        if crudos:
            durs = list(crudos.values())
            vacio = {"n": len(crudos), "dur_min": min(durs), "dur_max": max(durs),
                     "tramo": bool(fuera_tramo), "exclusiones": bool(excluded)}
        return {"loaded": sc.get("loaded", False), "n": 0, "metric": sc.get("metric"),
                "curve_label": sc.get("curve_label"), "excluded": excluded,
                "dmin": dmin, "dmax": dmax, "codes": [], "fuera_tramo": fuera_tramo,
                "tramo_txt": tramo_txt, "vacio": vacio}
    # Separar por población y fitear POR GRUPO antes de fijar los ejes: el
    # rango Y contempla los puntos Y las curvas ajustadas (sin esto, un valle
    # de la NSS entre puntos quedaba planchado contra el piso). Guardia
    # anti-divergencia: valores del fit a más de 1,5 spans de la data no
    # agrandan el eje (y el dibujo clampea al rango final igual).
    grupos_por_serie: list = []
    for s in series:
        reales = [p for p in s["points"] if not str(p["code"]).endswith("j")]
        proys = [p for p in s["points"] if str(p["code"]).endswith("j")]
        gs = [{"proy": es_proy, "raw": pts}
              for es_proy, pts in ((False, reales), (True, proys)) if pts]
        for g in gs:
            g["fit_pts"] = nss.sample([p["dur"] for p in g["raw"]],
                                      [p["v"] * 100.0 for p in g["raw"]], n=70)
        grupos_por_serie.append(gs)

    xs = [p["dur"] for s in series for p in s["points"]]
    ys = [p["v"] * 100.0 for s in series for p in s["points"]]
    dlo, dhi = min(ys), max(ys)
    span = (dhi - dlo) or 1.0
    ys += [v for gs in grupos_por_serie for g in gs for _, v in (g["fit_pts"] or [])
           if dlo - 1.5 * span <= v <= dhi + 1.5 * span]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    if xmax == xmin:
        xmax = xmin + 0.1
    if ymax == ymin:
        ymax = ymin + 0.1
    padx, pady = (xmax - xmin) * 0.06, (ymax - ymin) * 0.10
    xmin = max(0.0, xmin - padx)                # nunca duration negativa en el eje
    xmax += padx; ymin -= pady; ymax += pady
    ml, mr, mt, mb = 62, 16, 14, 42
    pw, ph = width - ml - mr, height - mt - mb

    def sx(d): return round(ml + (d - xmin) / (xmax - xmin) * pw, 1)
    def sy(v): return round(mt + (1 - (v - ymin) / (ymax - ymin)) * ph, 1)

    out = []
    mixto = False
    # La fecha MÁS RECIENTE lleva las etiquetas de los bonos (una sola vez por
    # bono, junto al punto): en las otras fechas el hover/la línea punteada ya
    # identifican al bono, y etiquetar todo sería ruido.
    ultima = max(s["fecha"] for s in series)
    for i, (s, gs) in enumerate(zip(series, grupos_por_serie)):
        grupos = []
        for g in gs:
            pts = [{"x": sx(p["dur"]), "y": sy(p["v"] * 100.0), "code": p["code"],
                    "dur": p["dur"], "v": p["v"] * 100.0, "px": p.get("px")} for p in g["raw"]]
            if g["fit_pts"]:
                path = "M " + " L ".join(f"{sx(d)},{sy(max(ymin, min(ymax, v)))}"
                                         for d, v in g["fit_pts"])
            else:
                path = "M " + " L ".join(f'{p["x"]},{p["y"]}' for p in pts)
            grupos.append({"proy": g["proy"], "points": pts, "path": path,
                           "fit": bool(g["fit_pts"])})
        if len(grupos) > 1:
            mixto = True
        out.append({"fecha": s["fecha"], "color": _PALETTE[i % len(_PALETTE)],
                    "grupos": grupos, "ultima": s["fecha"] == ultima})
    yticks = [{"y": sy(ymin + (ymax - ymin) / 5 * i), "v": round(ymin + (ymax - ymin) / 5 * i, 2)}
              for i in range(6)]
    xticks = [{"x": sx(xmin + (xmax - xmin) / 6 * i), "v": round(xmin + (xmax - xmin) / 6 * i, 1)}
              for i in range(7)]
    # Leyenda: cada bono una vez, ordenado por su duration en la fecha más
    # reciente en que aparece (así la leyenda sigue el eje X).
    dur_por_code: Dict[str, float] = {}
    for s in sorted(series, key=lambda s: s["fecha"]):
        for p in s["points"]:
            dur_por_code[str(p["code"])] = p["dur"]
    codes = [{"code": c, "dur": d} for c, d in sorted(dur_por_code.items(), key=lambda kv: (kv[1], kv[0]))]
    return {"loaded": True, "n": len(out), "series": out, "mixto": mixto,
            "n_curvas": sum(len(s["grupos"]) for s in out),   # curvas dibujadas de verdad (una fecha puede no tener proy)
            "metric": sc.get("metric"), "curve_label": sc.get("curve_label"),
            "yticks": yticks, "xticks": xticks, "ultima": ultima,
            "codes": codes, "excluded": excluded, "dmin": dmin, "dmax": dmax,
            "fuera_tramo": fuera_tramo, "tramo_txt": tramo_txt, "vacio": None,
            "delta": _delta_bars(series, width=width, ml=ml, mr=mr),
            "width": width, "height": height, "x0": ml, "x1": ml + pw, "y0": mt, "y1": mt + ph}


def _nice_step(span: float, n: int = 4) -> float:
    """Paso 'lindo' (1 / 2 / 5 × 10^k) para ~n divisiones de `span`."""
    import math
    if span <= 0:
        return 1.0
    raw = span / n
    k = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 5, 10):
        if m * k >= raw:
            return m * k
    return 10 * k


def _delta_bars(series: List[Dict[str, Any]], width: int = 980, height: int = 230,
                ml: int = 62, mr: int = 16) -> Optional[Dict[str, Any]]:
    """Panel 'change' estilo Graph Curves de Bloomberg: UNA barra por bono con
    cuánto amplió (+, rojo) o comprimió (−, verde) la métrica entre la PRIMERA
    y la ÚLTIMA fecha en que ese bono aparece en la foto, en bps — el MISMO Δ
    que muestra el hover del scatter (primer punto → último punto del bono).
    Barras ordenadas por duration a la última fecha (como la leyenda y el eje
    X). Proyectados 'j' van huecos, como sus puntos. None con una sola fecha o
    sin ningún bono presente en dos fechas (nada que comparar)."""
    por_code: Dict[str, List[Dict[str, Any]]] = {}
    for s in sorted(series, key=lambda s: s["fecha"]):
        for p in s["points"]:
            por_code.setdefault(str(p["code"]), []).append(
                {"fecha": s["fecha"], "v": p["v"] * 100.0, "dur": p["dur"]})
    bars = []
    for code, pts in por_code.items():
        if len(pts) < 2:
            continue
        a, b = pts[0], pts[-1]
        bars.append({"code": code, "bps": (b["v"] - a["v"]) * 100.0, "dur": b["dur"],
                     "f1": a["fecha"], "f2": b["fecha"], "v1": a["v"], "v2": b["v"],
                     "proy": code.endswith("j")})
    if not bars:
        return None
    bars.sort(key=lambda b: (b["dur"], b["code"]))
    vals = [b["bps"] for b in bars]
    # Eje: al menos ±5 bps de rango (una semana quieta con Δ de ±0,4 bps
    # dejaba cuatro gridlines y todas las barras rotuladas "0") y paso ≥ 1 bps.
    lo, hi = min(-5.0, min(vals)), max(5.0, max(vals))
    step = max(1.0, _nice_step(hi - lo))
    pad = (hi - lo) * 0.12
    lo, hi = lo - pad, hi + pad
    mt, mb = 20, 60                                   # arriba: valor de la barra; abajo: código rotado
    pw, ph = width - ml - mr, height - mt - mb

    def sy(v: float) -> float:
        return round(mt + (1 - (v - lo) / (hi - lo)) * ph, 1)

    n = len(bars)
    slot = pw / n
    bw = round(min(slot * 0.72, 28.0), 1)
    # Con muchas barras (CER con proy = 40, corp_hdmep = 170+) los rótulos se
    # pisan: el valor sólo si entra ("−1234" a 9 px ≈ 24 px) y el código cada
    # k barras (pitch ⟂ del texto rotado −55° ≈ 11 px); el <title> y el hover
    # siguen dando el dato de cada barra.
    import math
    val_ok = slot >= 24.0
    code_cada = max(1, math.ceil(11.0 / slot))
    y_zero = sy(0.0)
    for i, b in enumerate(bars):
        x = round(ml + slot * i + (slot - bw) / 2, 1)
        y_top = sy(max(b["bps"], 0.0))
        h = round(abs(sy(b["bps"]) - y_zero), 1)
        b.update({"x": x, "y": y_top, "w": bw, "h": max(h, 0.0), "cx": round(x + bw / 2, 1),
                  "vy": round(y_top - 4, 1) if b["bps"] >= 0 else round(y_top + h + 10, 1),
                  "txt": _bps_txt(b["bps"]), "val_lbl": val_ok, "code_lbl": i % code_cada == 0})
    ticks = []
    t = math.ceil(lo / step) * step
    while t <= hi + 1e-9:
        ticks.append({"y": sy(t), "v": _bps_txt(t, signo=False)})
        t += step
    prom = sum(vals) / n
    return {"bars": bars, "n": n, "width": width, "height": height,
            "x0": ml, "x1": ml + pw, "y0": mt, "y1": mt + ph, "y_zero": y_zero,
            "ticks": ticks, "prom": prom, "prom_txt": _bps_txt(prom),
            "f1": min(b["f1"] for b in bars), "f2": max(b["f2"] for b in bars),
            "mixto": any(b["proy"] for b in bars) and any(not b["proy"] for b in bars)}


def _bps_txt(v: float, signo: bool = True) -> str:
    """'+123' / '−85' / '0' (entero, signo tipográfico; sin separador de miles
    hasta 9.999: un Δ de curva no pasa de ahí). Medio bps redondea LEJOS de
    cero, como el `toFixed(0)` del hover en charts.js — con `round()` de
    Python (al par) 12,5 daba '+12' en la barra y '13 bps' en el hover."""
    import math
    r = int(math.floor(abs(v) + 0.5)) * (1 if v >= 0 else -1)
    if r == 0:
        return "0"
    if r < 0:
        return f"−{-r}"
    return f"+{r}" if signo else str(r)


def _tramo_txt(dmin: Optional[float], dmax: Optional[float]) -> str:
    """'0,05 a 1' / 'desde 0,5' / 'hasta 3' — el tramo como lo tipeó el usuario."""
    def f(x: float) -> str:
        return f"{x:g}".replace(".", ",")
    if dmin is not None and dmax is not None:
        return f"{f(dmin)} a {f(dmax)}"
    if dmin is not None:
        return f"desde {f(dmin)}"
    if dmax is not None:
        return f"hasta {f(dmax)}"
    return ""


# Presets de ventana de "Curva por fecha": Fecha 1 = última rueda de la base,
# Fecha 2 = última rueda ≤ (última − N) — meses calendario (mismo día del mes,
# recortado al fin de mes), "1s" = 7 días. Son botones submit con name=preset
# (htmx manda el botón que disparó el submit): cero JS, cero estado oculto.
_HC_PRESETS = (("1s", "1 sem", 7, 0), ("1m", "1 mes", 0, 1), ("2m", "2 meses", 0, 2),
               ("3m", "3 meses", 0, 3), ("6m", "6 meses", 0, 6), ("1a", "1 año", 0, 12))


def _fecha_atras(iso: str, dias: int = 0, meses: int = 0) -> str:
    """`iso` − (días | meses calendario). 31/03 − 1 mes = 28/02 (día recortado)."""
    import calendar
    from datetime import date as _date, timedelta

    d = _date.fromisoformat(str(iso)[:10])
    if meses:
        y, m0 = divmod(d.year * 12 + d.month - 1 - meses, 12)
        d = d.replace(year=y, month=m0 + 1, day=min(d.day, calendar.monthrange(y, m0 + 1)[1]))
    if dias:
        d -= timedelta(days=dias)
    return d.isoformat()


def _hc_presets(fecha_max: Optional[str]) -> List[Dict[str, Any]]:
    """Chips con la rueda REAL que usaría cada preset como Fecha 2 (`f2` None =
    la base no llega tan atrás → deshabilitado). 6 bisects: µs por request."""
    out: List[Dict[str, Any]] = []
    for key, label, dias, meses in _HC_PRESETS:
        objetivo = _fecha_atras(fecha_max, dias, meses) if fecha_max else None
        out.append({"key": key, "label": label, "objetivo": objetivo,
                    "f2": historico_byma.rueda_hasta(objetivo) if objetivo else None})
    return out


@router.get("/historicos/curva-fechas", response_class=HTMLResponse)
@_pestana_resiliente("No se pudo armar la curva por fecha")
async def historicos_curva_fechas(
    request: Request,
    curve: str = "", metric: str = "TEM", proy: str = "todos",
    f1: str = "", f2: str = "", f3: str = "", f4: str = "",
    trd1: str = "", trd2: str = "",
    dmin: str = "", dmax: str = "", exclude: str = "",
    preset: str = "",
) -> HTMLResponse:
    """Pestaña 'Curva por fecha': la misma curva fotografiada en hasta 4 fechas
    (Duration vs métrica, como el Excel del usuario) + total return REALIZADO
    de sus bonos entre dos fechas (ΔP dirty + cupones cobrados, vía la ficha).
    El scatter es índice en memoria (memoizado por fechas); `dmin`/`dmax`
    (tramo de duration, es-AR) y `exclude` (códigos a sacar del fit) se
    aplican encima, como en Gráficos. La tabla TR corre en executor y se
    cachea (el pasado no cambia)."""
    from backend.locale_ar import parse_ar_num
    from backend.services import curves as curves_svc, tr_realizado

    d_min, d_max = parse_ar_num(dmin), parse_ar_num(dmax)
    if d_min is not None and d_max is not None and d_min > d_max:
        d_min, d_max = d_max, d_min
    excl = _parse_exclude(exclude)

    # La 1ª carga de la base (~20k filas de Excel/parquet) es sync y el warmup no
    # la precalienta: corría INLINE vía meta() y congelaba el event loop entero
    # (~3-4 s sin /market/seq ni paneles para nadie). Al pool; caliente es un
    # lookup de dict y las llamadas de abajo quedan todas warm.
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, historico_byma.ensure_loaded)

    meta = historico_byma.meta()
    keys = await loop.run_in_executor(
        None, historico_byma.curves_with_history, None, None, proy)
    labels = {cv.key: cv.label for cv in curves_svc.list_curves()}
    sel = curve if curve in keys else (keys[0] if keys else None)

    # Defaults: hoy (última rueda de la base) y 1 mes atrás (misma regla que el
    # preset "1 mes", ajustada a rueda real; base más corta → su primera rueda);
    # TR entre ambas. (`fecha_max`, no `dmax`: ese nombre es el tramo del form.)
    fecha_max = meta.get("dmax")
    presets = _hc_presets(fecha_max)
    elegido = next((p for p in presets if p["key"] == preset and p["f2"]), None)
    if elegido:
        # Preset: última rueda vs rueda ≤ N atrás — 2 curvas (las fechas 3/4 se
        # vacían; para 3 o 4 curvas se cargan a mano) y TR en la misma ventana.
        f1, f2, f3, f4 = fecha_max, elegido["f2"], "", ""
        trd1, trd2 = f2, f1
    if fecha_max and not f1:
        f1 = fecha_max
    if fecha_max and not f2:
        f2 = next((p["f2"] for p in presets if p["key"] == "1m"), None) or meta.get("dmin") or ""
        if f2 == f1:
            f2 = ""                       # base de una sola rueda: una curva sola
    trd1 = trd1 or f2 or ""
    trd2 = trd2 or f1 or ""
    # Chip activo = el preset cuyas fechas coinciden con las del form; si el
    # usuario toca una fecha a mano, ninguno queda marcado (no hay estado oculto).
    preset_activo = next((p["key"] for p in presets
                          if p["f2"] and f1 == fecha_max and f2 == p["f2"] and not f3 and not f4), "")

    fechas = [f for f in (f1, f2, f3, f4) if f]
    scatter = tr_tabla = None
    if sel and meta.get("loaded"):
        # scatter_by_dates es O(fechas × códigos × obs) de Python puro y el
        # chart ahora fitea NSS (curve_fit ~ms frío): TODO al pool — inline
        # congelaba el loop por click.
        scatter = await loop.run_in_executor(
            None, lambda: _scatter_chart(
                historico_byma.scatter_by_dates(sel, fechas, metric, proy),
                dmin=d_min, dmax=d_max, exclude=excl))
        if trd1 and trd2 and trd1 < trd2:
            tr_tabla = await loop.run_in_executor(
                None, tr_realizado.tabla, sel, trd1, trd2, proy)

    return _render(request, "partials/historico_curva_fechas.html",
                   curve_opts=[{"key": k, "label": labels.get(k, k)} for k in keys],
                   curve_sel=sel, metric=metric, proy=proy,
                   f1=f1, f2=f2, f3=f3, f4=f4, trd1=trd1, trd2=trd2,
                   dmin=dmin, dmax=dmax, exclude=" ".join(excl),
                   presets=presets, preset_activo=preset_activo,
                   scatter=scatter, tr=tr_tabla, hist_meta=meta)


def _unix(iso: str) -> Optional[int]:
    """'YYYY-MM-DD' → epoch seconds (UTC), para el eje temporal de uPlot."""
    from datetime import datetime, timezone
    try:
        return int(datetime.fromisoformat(str(iso)[:10]).replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return None


# Cuerpo JSON de /historicos/data memoizado por (serie, rango, versión de la
# carga macro): la serie CER completa son ~9k puntos y el armado (parseo de
# fechas + json) corría inline en el handler async, 120-250 ms con el loop
# tomado — /market/seq y los paneles de todos esperaban (auditoría E04). Ahora
# cada fecha se convierte UNA vez, el armado va al pool y el resultado se
# sirve de memoria hasta que cambie la carga (refresh del backup BCRA).
_DATA_MEMO: Dict[tuple, bytes] = {}
_DATA_MEMO_MAX = 64


def _historicos_data_body(serie: str, days: Optional[int],
                          desde: Optional[str], hasta: Optional[str]) -> bytes:
    data = historico.series_points(serie, days, desde, hasta)
    xs, ys = [], []
    for d, v in data["points"]:
        u = _unix(d)                      # una sola conversión por punto
        if u is None:
            continue
        xs.append(u)
        ys.append(v)
    body: Dict[str, Any] = {"label": data["label"], "n": len(xs), "x": xs, "y": ys}
    if data.get("corte"):                 # serie proyectada: desde acá el trazo va punteado
        body["corte"] = _unix(data["corte"])
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")


def _macro_ver(serie: str, carga: Dict[str, Any]) -> Any:
    """Versión de la fuente de una serie macro para los memos: la carga del
    backup (observadas) o la huella de las proyecciones instaladas."""
    if historico.es_proyectada(serie):
        from backend.services import proyecciones
        return ("proy",) + proyecciones.token()
    return carga.get("ver") or id(carga)


@router.get("/historicos/data")
async def historicos_data(serie: str = "", rango: str = "1a",
                          desde: Optional[str] = None, hasta: Optional[str] = None) -> Response:
    """Serie macro en JSON para uPlot: x = epoch (s), y = valor."""
    days = None if (desde or hasta) else _RANGOS.get(rango, 365)
    carga = historico.ensure_loaded()
    key = (serie, days, desde or "", hasta or "", _macro_ver(serie, carga))
    body = _DATA_MEMO.get(key)
    if body is None:
        body = await asyncio.get_running_loop().run_in_executor(
            None, _historicos_data_body, serie, days, desde, hasta)
        if len(_DATA_MEMO) >= _DATA_MEMO_MAX:
            _DATA_MEMO.clear()
        _DATA_MEMO[key] = body
    return Response(content=body, media_type="application/json")


def _macro_csv_bytes(serie: str, days: Optional[int], desde: Optional[str], hasta: Optional[str]) -> Tuple[bytes, str]:
    from backend.services import proyecciones
    data = historico.series_points(serie, days, desde, hasta)
    label = data.get("label") or serie
    # El nombre va a un header (latin-1): sólo [A-Za-z0-9_-] de la serie pedida
    # (un "€" en ?serie= reventaba el Content-Disposition → 500).
    limpio = re.sub(r"[^A-Za-z0-9_-]+", "", serie or "")[:40] or "serie"
    return proyecciones.csv_serie(data["points"], data.get("corte"), label, dec=6), f"macro_{limpio}.csv"


_MACRO_XLSX_MEMO: Dict[tuple, bytes] = {}
_MACRO_XLSX_LOCK = threading.Lock()          # dos primeras descargas a la vez = un solo armado
_MACRO_XLSX_PAUSA_S = 0.0005                 # entre tramos del armado: suelta el GIL para los pedidos en vivo


def _macro_fechas(pts: list) -> list:
    """La columna Fecha como fechas de verdad (`date`): Excel las ordena y
    filtra como fechas. Un valor que no es una fecha ISO queda como texto."""
    from datetime import date as _date
    try:
        return [_date.fromisoformat(p[0]) for p in pts]
    except (TypeError, ValueError):
        out: list = []
        for p in pts:
            try:
                out.append(_date.fromisoformat(str(p[0])[:10]))
            except ValueError:
                out.append(None if p[0] is None else str(p[0]))
        return out


def _macro_hojas() -> list:
    """Las hojas del libro «Todas (xlsx)»: (nombre, encabezados, columnas) por
    serie — observadas del BCRA y proyectadas con las que valúa la app —, con
    Fecha · Valor y, en las proyectadas, Tramo (observado / proyectado)."""
    hojas = []
    for s in historico.series_list() + historico.series_list_proyectadas():
        k = s["key"]
        data = historico.series_points(k)
        pts, corte = data["points"], data.get("corte")
        encabezados, columnas = ["Fecha", "Valor"], [_macro_fechas(pts), [p[1] for p in pts]]
        if corte:
            encabezados.append("Tramo")
            columnas.append(["proyectado" if p[0] > corte else "observado" for p in pts])
        hojas.append((k[:31], encabezados, columnas))
    return hojas


def _macro_xlsx_bytes() -> bytes:
    """Todas las series macro, una hoja por serie (`_macro_hojas`). Memo por
    versión de las dos fuentes (carga del backup + proyecciones instaladas).

    El libro son 12 hojas y ~77 mil filas. Con `pandas.to_excel` + openpyxl
    (un objeto por celda) la PRIMERA descarga de cada versión de los datos
    eran 4,5-7 s de CPU en el proceso que atiende los paneles en vivo (medido
    con `/market/seq` sondeando al lado: 7,8 s de descarga y el sondeo con
    p99 15 ms y picos de 190-290). `xlsx_min` formatea cada columna de una
    pasada: 0,33 s sola y 0,46 s con el mismo sondeo al lado (p99 8 ms, pico
    13), cediendo el GIL entre tramos. Mismas hojas y mismos valores (los
    números van con `repr`, ida y vuelta exacta; openpyxl los escribía con 16
    cifras y perdía el último bit de algunos); la Fecha es una fecha de Excel
    con el formato corto del sistema (DD/MM/AAAA en una PC en español) y la
    columna ya viene con el ancho para verla."""
    from backend.services import proyecciones, xlsx_min
    carga = historico.ensure_loaded()
    key = (carga.get("ver") or id(carga), proyecciones.token())
    hit = _MACRO_XLSX_MEMO.get(key)
    if hit is not None:
        return hit
    with _MACRO_XLSX_LOCK:
        hit = _MACRO_XLSX_MEMO.get(key)
        if hit is not None:
            return hit
        out = xlsx_min.libro(_macro_hojas(), ceder=lambda: time.sleep(_MACRO_XLSX_PAUSA_S))
        _MACRO_XLSX_MEMO.clear()
        _MACRO_XLSX_MEMO[key] = out
    return out


@router.get("/historicos/macro.csv")
async def historicos_macro_csv(serie: str = "", rango: str = "1a",
                               desde: Optional[str] = None, hasta: Optional[str] = None) -> Response:
    """Una serie macro (observada o proyectada) como CSV es-AR (`;` + coma
    decimal + BOM) con la columna Tramo (observado / proyectado)."""
    days = None if (desde or hasta) else _RANGOS.get(rango, 365)
    cuerpo, nombre = await asyncio.get_running_loop().run_in_executor(
        None, _macro_csv_bytes, serie, days, desde, hasta)
    return Response(content=cuerpo, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{nombre}"',
                             "Content-Encoding": "identity", "Cache-Control": "no-store"})


@router.get("/historicos/macro.xlsx")
async def historicos_macro_xlsx() -> Response:
    cuerpo = await asyncio.get_running_loop().run_in_executor(None, _macro_xlsx_bytes)
    return Response(content=cuerpo,
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="series_macro.xlsx"',
                             "Content-Encoding": "identity", "Cache-Control": "no-store"})


@router.get("/historicos/curva/data")
async def historicos_curva_data(curve: str = "", metric: str = "TIREA",
                                desde: Optional[str] = None, hasta: Optional[str] = None,
                                proy: str = "todos") -> JSONResponse:
    """Histórico de tasas por curva en JSON para uPlot multilínea: una serie por
    bono (alineadas a la unión de fechas, null en los huecos) + bandas."""
    # Series + alineación a la unión de fechas + JSON en UNA tarea del pool:
    # la alineación escala con bonos × ruedas y corría en el event loop
    # (auditoría 30/09).
    body = await asyncio.get_running_loop().run_in_executor(
        None, _historicos_curva_body, curve, metric, desde, hasta, proy)
    return Response(content=body, media_type="application/json")


def _historicos_curva_body(curve: str, metric: str, desde: Optional[str], hasta: Optional[str],
                           proy: str) -> bytes:
    cs = historico_byma.curve_series(curve, metric, desde, hasta, proy)
    lines = cs.get("lines") or []
    if not lines:
        out = {"loaded": cs.get("loaded", False), "x": [], "series": [],
               "bands": None, "metric": cs.get("metric"), "curve_label": cs.get("curve_label")}
        return json.dumps(out, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    all_dates = sorted({d for ln in lines for d, _ in ln["points"]})
    idx = {d: i for i, d in enumerate(all_dates)}
    scale = float(cs.get("scale", 100.0))   # métricas: fracción→% · Precio: tal cual
    series = []
    for ln in lines:
        y = [None] * len(all_dates)
        for d, v in ln["points"]:
            y[idx[d]] = v * scale
        series.append({"code": ln["code"], "y": y, "last": ln["last"] * scale,
                       "delta": ln["delta"], "delta_unit": ln["delta_unit"]})
    agg = cs.get("agg")
    bands = {k: agg[k] * scale for k in ("mean", "min", "max")} if agg else None
    out = {"loaded": True, "x": [_unix(d) for d in all_dates], "series": series,
           "bands": bands, "metric": cs.get("metric"), "curve_label": cs.get("curve_label")}
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")


def _segment_curve(rows: list, width: int = 460, height: int = 210) -> Optional[Dict[str, Any]]:
    """SVG de "cómo se movió la curva" de un segmento: TIR (%) vs Duration, con dos
    trazos — 'antes' (inicio de la ventana) y 'ahora' (fin) — sobre los mismos bonos.

    Puro geometría sobre `rows` (dur / tir0 / tir1) que ya trae `weekly_segments`; no
    lee nada nuevo → cero costo extra. Devuelve None si no hay ≥2 bonos con duration y
    TIR en ambos extremos (no se puede trazar una curva)."""
    pts = [(r.get("dur"), r.get("tir0"), r.get("tir1")) for r in rows]
    pts = [(d, a, b) for d, a, b in pts
           if d is not None and d == d and a is not None and a == a and b is not None and b == b]
    if len(pts) < 2:
        return None
    pts.sort(key=lambda p: p[0])
    scale = 100.0
    xs = [d for d, _, _ in pts]
    ys = [v * scale for _, a, b in pts for v in (a, b)]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    if xmax == xmin:
        xmax = xmin + 1.0
    if ymax == ymin:
        ymax = ymin + 1.0
    padx = (xmax - xmin) * 0.06
    pady = (ymax - ymin) * 0.10
    xmin -= padx; xmax += padx
    ymin -= pady; ymax += pady
    ml, mr, mt, mb = 44, 12, 12, 30
    pw, ph = width - ml - mr, height - mt - mb

    def sx(d): return round(ml + (d - xmin) / (xmax - xmin) * pw, 1)
    def sy(v): return round(mt + (1 - (v - ymin) / (ymax - ymin)) * ph, 1)

    def _nodes(sel):
        return [{"x": sx(d), "y": sy((a if sel == 0 else b) * scale),
                 "dur": d, "tir": (a if sel == 0 else b) * scale} for d, a, b in pts]

    before = _nodes(0)
    after = _nodes(1)
    path_before = "M " + " L ".join(f"{n['x']},{n['y']}" for n in before)
    path_after = "M " + " L ".join(f"{n['x']},{n['y']}" for n in after)
    yticks = [{"y": sy(ymin + (ymax - ymin) / 4 * i), "v": round(ymin + (ymax - ymin) / 4 * i, 1)} for i in range(5)]
    xticks = [{"x": sx(xmin + (xmax - xmin) / 4 * i), "v": round(xmin + (xmax - xmin) / 4 * i, 2)} for i in range(5)]
    return {"width": width, "height": height, "x0": ml, "x1": ml + pw, "y0": mt, "y1": mt + ph,
            "path_before": path_before, "path_after": path_after,
            "before": before, "after": after, "yticks": yticks, "xticks": xticks}


@router.get("/que-paso", response_class=HTMLResponse)
async def que_paso_page(request: Request) -> HTMLResponse:
    """Pestaña propia de 'Qué pasó' (antes sub-tab de Históricos). Sólo el shell;
    el resumen se carga lazy vía /historicos/semanal (cómputo en executor)."""
    return _render(request, "que_paso.html")


@router.get("/historicos/semanal.csv")
async def historicos_semanal_csv(dias: int = 7):
    """Export del resumen para pegar en el mail del comité: CSV es-AR
    (';' separador, coma decimal — abre directo en Excel AR). El builder
    vive en services.quepaso_report (compartido con el mail de cierre);
    sale del cache de weekly_segments → costo ~0."""
    from fastapi.responses import PlainTextResponse

    from backend.services import quepaso_report

    dias = max(1, min(int(dias or 7), 120))
    loop = asyncio.get_running_loop()
    csv = await loop.run_in_executor(None, quepaso_report.csv_es_ar, dias)
    return PlainTextResponse(csv, media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="que_paso_{dias}d.csv"'})


@router.get("/historicos/semanal", response_class=HTMLResponse)
async def historicos_semanal(request: Request, dias: int = 7) -> HTMLResponse:
    """Resumen de la ventana (default 1 semana) por segmento: Δ Precio % (≈ total
    return realizado) y Δ TIR (pp) de CER corto/medio/largo, Tasa fija, TAMAR,
    Globales, Bonares, DLK — más la deva del dólar A3500. Cómputo en executor.
    Adjunta a cada segmento el SVG de 'curva antes/ahora' (TIR vs duration)."""
    dias = max(1, min(int(dias or 7), 120))
    loop = asyncio.get_running_loop()
    res = await loop.run_in_executor(None, historico_byma.weekly_segments, dias)
    for seg in res.get("segments", []):
        seg["curve"] = _segment_curve(seg.get("rows") or [])
    return _render(request, "partials/historico_semanal.html", w=res, dias=dias)


# ── Series diarias FX + caución (archivo Delta - historico_fx) ───────────────
_SD_VENTANAS = {"30": 30, "90": 90, "180": 180, "365": 365, "todo": 0}


def _serie_diaria_chart(rows: list, unit: str, modo: str = "linea",
                        width: int = 960, height: int = 380) -> Dict[str, Any]:
    """Geometría SVG de UNA serie diaria: línea o barras (estilo GP/HP de BBG).
    Barras: si la serie cruza el cero (canje), la base es la línea de 0 con
    las negativas marcadas; si no, la base es el piso del rango visible (una
    tasa 29-33% con base en 0 daría barras todas iguales — sin información)."""
    m = len(rows)
    if m < 2:
        return {"n": m}
    vals = [r["valor"] for r in rows]
    ymin, ymax = min(vals), max(vals)
    cruza_cero = ymin < 0.0 < ymax
    if ymax == ymin:
        ymax = ymin + 1.0
    pad = (ymax - ymin) * 0.08
    ymin -= pad
    ymax += pad
    ml, mr, mt, mb = 66, 16, 14, 40
    pw, ph = width - ml - mr, height - mt - mb

    def sx(i: int) -> float:
        return round(ml + i / (m - 1) * pw, 1)

    def sy(v: float) -> float:
        return round(mt + (1 - (v - ymin) / (ymax - ymin)) * ph, 1)

    out: Dict[str, Any] = {
        "n": m, "width": width, "height": height, "unit": unit, "modo": modo,
        "x0": ml, "x1": ml + pw, "y0": mt, "y1": mt + ph,
        "yticks": [{"y": sy(ymin + (ymax - ymin) / 5 * i),
                    "v": round(ymin + (ymax - ymin) / 5 * i, 4)} for i in range(6)],
        "xticks": [{"x": sx(round(i / 5 * (m - 1))),
                    "v": rows[round(i / 5 * (m - 1))]["fecha"]} for i in range(6)],
    }
    if modo == "barras":
        base_v = 0.0 if cruza_cero else ymin
        yb = sy(base_v)
        bw = max(1.0, round(pw / m * 0.72, 1))
        out["bars"] = [
            {"x": round(sx(i) - bw / 2, 1), "y": min(sy(v), yb), "w": bw,
             "h": max(0.5, round(abs(sy(v) - yb), 1)), "neg": v < 0.0,
             "fecha": rows[i]["fecha"], "v": v}
            for i, v in enumerate(vals)
        ]
    else:
        out["path"] = "M " + " L ".join(f"{sx(i)},{sy(v)}" for i, v in enumerate(vals))
        out["last_x"], out["last_y"] = sx(m - 1), sy(vals[-1])
    return out


def _sd_val(v, unit: str, dec: int) -> str:
    from backend.locale_ar import fmt_hum, fmt_num
    if v is None:
        return "—"
    if unit == "$":
        return fmt_hum(v)
    return fmt_num(v, dec) + ("%" if unit == "%" else "")


def _sd_fmt_rows(rows_desc: list, meta: Dict[str, Any]) -> list:
    """Celdas de la tabla HP pre-formateadas EN PYTHON (mismas clases/flechas
    que _fx_macros): 400 filas × filtros Jinja por celda costaban 40-90 ms de
    render — con f-strings el frío baja a ~10 ms y el cache por mtime hace que
    el warm sea un lookup."""
    from backend.locale_ar import fmt_num
    unit, dec = meta["unit"], meta["dec"]
    pp = " pp" if unit == "%" else ""

    def cls(v):
        if v is None:
            return ""
        return "var-up" if v > 0.00005 else ("var-down" if v < -0.00005 else "px-flat")

    def arrow(v):
        return "▲" if v > 0.00005 else ("▼" if v < -0.00005 else "■")

    out = []
    for r in rows_desc:
        out.append({
            "fecha": r["fecha"],
            "plazo": (f"{r['plazo']}D" if r.get("plazo") is not None else "—"),
            "valor_s": _sd_val(r["valor"], unit, dec),
            "var_s": ("—" if r["var"] is None else f"{arrow(r['var'])} {fmt_num(r['var'], dec)}{pp}"),
            "var_cls": cls(r["var"]),
            "pct_s": ("—" if r["var_pct"] is None else fmt_num(r["var_pct"], 2) + "%"),
            "pct_cls": cls(r["var_pct"]),
        })
    return out


# HTML renderizado por (serie, modo, ventana, mtime del archivo): la data
# cambia 1×/día → después del primer render de cada combo, servir es un lookup.
_SD_CACHE: Dict[tuple, str] = {}


def _iso_o_none(s: Optional[str]) -> Optional[str]:
    """'AAAA-MM-DD' válido → tal cual; cualquier otra cosa → None."""
    from datetime import date as _date
    s = (s or "").strip()
    if not s:
        return None
    try:
        return _date.fromisoformat(s).isoformat()
    except ValueError:
        return None


# ── Acciones / CEDEARs / Merval: price action ────────────────────────────
_AC_CACHE: Dict[tuple, str] = {}       # HTML por (parámetros, mtime de los archivos)


def _pa_fmt_rows(rows: list, dec: int) -> list:
    """Celdas pre-formateadas (mismo criterio que _sd_fmt_rows)."""
    from backend.locale_ar import fmt_hum, fmt_num

    def cls(v):
        if v is None:
            return ""
        return "var-up" if v > 0.00005 else ("var-down" if v < -0.00005 else "px-flat")

    def arrow(v):
        return "▲" if v > 0.00005 else ("▼" if v < -0.00005 else "■")

    out = []
    for r in rows:
        out.append({
            "fecha": r["fecha"],
            "valor_s": fmt_num(r["valor"], dec),
            "var_s": ("—" if r["var"] is None else f"{arrow(r['var'])} {fmt_num(r['var'], dec)}"),
            "var_cls": cls(r["var"]),
            "pct_s": ("—" if r["var_pct"] is None else fmt_num(r["var_pct"], 2) + "%"),
            "pct_cls": cls(r["var_pct"]),
            "vol_s": ("—" if not r.get("volumen") else fmt_hum(r["volumen"])),
        })
    return out


def _pa_default(names: list) -> Optional[str]:
    for pref in ("GGAL", "YPFD", "SPY", "TX26", "AL30D", "GD30C"):
        if pref in names:
            return pref
    return next((n for n in names if n != "MERVAL"), names[0] if names else None)


_GRUPOS_CACHE: tuple = ()      # (firma, grupos, nombres)


def _grupos_especies() -> tuple:
    """[(etiqueta, [{"ticker"}])] para el selector de la pestaña: acciones /
    CEDEARs / índice por panel (parquet de acciones) + BONOS por curva con
    historia guardada (cierre completo o base px/tasas). Cacheado por las
    firmas de los archivos (cambian 1×/día)."""
    global _GRUPOS_CACHE
    from backend.services import acciones_hist, cierres, curves, symbols as syms

    con_hist: set = set()
    m = cierres.ensure_loaded()            # corre en el executor de la ruta; cache por firma
    if m is not None:
        con_hist |= {m.codes[j] for j in range(len(m.simbolos)) if m.plazos[j] == "24hs"}
    base_codes = historico_byma.codigos()
    con_hist |= set(base_codes)
    sig = (acciones_hist.signature(), cierres.signature(), len(base_codes))
    if _GRUPOS_CACHE and _GRUPOS_CACHE[0] == sig:
        return _GRUPOS_CACHE[1], _GRUPOS_CACHE[2]
    grupos: list = []
    for t in acciones_hist.tickers():
        if not grupos or grupos[-1][0] != t["panel_label"]:
            grupos.append((t["panel_label"], []))
        grupos[-1][1].append(t)
    if con_hist:
        cc = curves.build_curve_codes()
        for c in curves.list_curves():
            codes = [k for k in cc.get(c.key, []) if k in con_hist or syms.calc_to_md_code(k) in con_hist]
            if codes:
                grupos.append((f"Bonos · {c.label}", [{"ticker": k} for k in codes]))
        # Patas de los soberanos hard-dollar (AO27 pesos / AO27C / GD30D):
        # sin ficha propia pero con historia (services/patas, 13/10).
        from backend.services import patas
        pat = [k for k in patas.soberanas() if k in con_hist]
        if pat:
            grupos.append(("Bonos · patas pesos / C / D (soberanos)", [{"ticker": k} for k in pat]))
    nombres = [t["ticker"] for _, items in grupos for t in items]
    _GRUPOS_CACHE = (sig, grupos, nombres)
    return grupos, nombres


@router.get("/historicos/acciones", response_class=HTMLResponse)
@_pestana_resiliente("No se pudo armar el price action")
async def historicos_acciones(
    request: Request, ticker: str = "", base: str = "ars", modo: str = "precio",
    dias: str = "90", desde: Optional[str] = None, hasta: Optional[str] = None,
    cmp: str = "1", campo: str = "precio",
) -> HTMLResponse:
    """Pestaña 'Acciones': price action de una acción / CEDEAR / Merval (parquet
    de acciones) o de un BONO (cierre completo / base px/tasas: precio o TIR)
    — nivel (ARS o ÷ A3500 / CCL / MEP) con canal de tendencia ±1σ/2σ,
    mín/máx, percentil/z y overlay del Merval, o retornos diarios;
    distribución vs normal al costado; tabla HP. Carga sólo al abrir el tab o
    tocar el form; análisis numpy en el executor; render cacheado por
    (parámetros, firmas de los archivos)."""
    from backend.services import acciones_hist, cierres, price_action

    base = base if base in price_action.BASES else "ars"
    modo = "retornos" if modo == "retornos" else "precio"
    campo = "tir" if campo == "tir" else "precio"
    dias_sel = dias if dias in price_action.VENTANAS else "90"
    desde, hasta = _iso_o_none(desde), _iso_o_none(hasta)
    comparar = cmp != "0"
    tk = (ticker or "").strip()
    sig = (acciones_hist.signature(), fx_hist.signature(), cierres.signature(), len(historico_byma.codigos()))
    key = (tk, base, modo, campo, dias_sel, desde, hasta, comparar, sig)
    html = _AC_CACHE.get(key)
    if html is not None:
        return HTMLResponse(html)
    loop = asyncio.get_running_loop()

    def _build() -> Dict[str, Any]:
        grupos, names = _grupos_especies()
        # exacto primero (los códigos de calc `…j` llevan la j minúscula), después
        # sin distinguir mayúsculas (lo que tipea alguien a mano en la URL)
        por_upper = {n.upper(): n for n in names}
        sel = tk if tk in names else (por_upper.get(tk.upper()) or _pa_default(names))
        pa = (price_action.analizar(sel, base, modo, price_action.VENTANAS[dias_sel], desde, hasta,
                                    comparar, campo)
              if sel else None)
        dec, dec_tick = 2, 0
        if pa and pa.get("ok"):
            u = abs(pa["nivel"]["ultimo"])
            dec = 2 if u >= 100 else (3 if u >= 10 else 4)
            dec_tick = 0 if u >= 100 else (2 if u >= 10 else 3)
            if pa["es_tir"]:
                dec, dec_tick = 2, 1
        archivo = acciones_hist.status()
        return {"archivo": archivo, "hay_datos": bool(archivo.get("loaded") or names),
                "grupos": grupos, "sel": sel, "base": base,
                "modo": modo, "campo": campo, "dias_sel": dias_sel, "desde": desde, "hasta": hasta,
                "comparar": comparar, "bases": price_action.BASES, "pa": pa,
                "dec": dec, "dec_tick": dec_tick, "cierres": cierres.status(),
                "rows_fmt": (_pa_fmt_rows(pa["tabla"], dec) if pa and pa.get("ok") else [])}

    ctx = await loop.run_in_executor(None, _build)
    resp = _render(request, "partials/historico_acciones.html", **ctx)
    if _AC_CACHE and next(iter(_AC_CACHE))[-1] != sig:
        _AC_CACHE.clear()                       # cambió un archivo → todo lo viejo afuera
    if len(_AC_CACHE) < 128:
        _AC_CACHE[key] = bytes(resp.body).decode("utf-8")
    return resp


# ── COMP: comparación de activos (base 100 / variación % / nivel) ─────────
_COMP_CACHE: Dict[tuple, str] = {}       # HTML por (template, parámetros, firmas de los archivos)


def _comp_ctx(tickers: str, campo: str, base: str, modo: str, rango: str,
              desde: Optional[str], hasta: Optional[str]) -> Dict[str, Any]:
    """Contexto del COMP (corre en el executor): especies con historia (mismo
    cache que Acciones), payload de `comp.comparar` y su JSON embebible."""
    from backend.services import comp, price_action

    grupos, names = _grupos_especies()
    lista = comp.parse_tickers(tickers)
    sel = lista or comp.default_tickers(names)
    res = comp.comparar(sel, campo, base, modo, rango, desde, hasta)
    # Va adentro de un <script type="application/json">: "</" cerraría el tag.
    payload = json.dumps(res, ensure_ascii=False, separators=(",", ":"), default=str).replace("</", "<\\/")
    return {"names": names, "tickers_txt": " ".join(sel), "res": res, "payload": payload,
            "campo": res["campo"], "base": res["base"], "modo": res["modo"], "rango": res["rango"],
            "desde": desde, "hasta": hasta, "bases": price_action.BASES, "modos": comp.MODOS,
            "rangos": comp.RANGOS_LABEL, "max_tickers": comp.MAX_TICKERS}


async def _comp_render(request: Request, template: str, tickers: str, campo: str, base: str, modo: str,
                       rango: str, desde: Optional[str], hasta: Optional[str]) -> HTMLResponse:
    """Render cacheado por (parámetros normalizados, firmas de los archivos):
    la data cambia 1×/día, así que un COMP repetido no vuelve a calcular."""
    from backend.services import acciones_hist, cierres, comp, price_action

    campo = "tir" if campo == "tir" else "precio"
    base = base if base in price_action.BASES else "ars"
    modo = modo if modo in comp.MODOS else "base"
    rango = rango if rango in comp.RANGOS else "6m"
    desde, hasta = _iso_o_none(desde), _iso_o_none(hasta)
    tk = " ".join(comp.parse_tickers(tickers))
    sig = (acciones_hist.signature(), fx_hist.signature(), cierres.signature(), len(historico_byma.codigos()))
    key = (template, tk, campo, base, modo, rango, desde, hasta, sig)
    html = _COMP_CACHE.get(key)
    if html is not None:
        return HTMLResponse(html)
    ctx = await asyncio.get_running_loop().run_in_executor(
        None, _comp_ctx, tk, campo, base, modo, rango, desde, hasta)
    resp = _render(request, template, **ctx)
    if _COMP_CACHE and next(iter(_COMP_CACHE))[-1] != sig:
        _COMP_CACHE.clear()                     # cambió un archivo → todo lo viejo afuera
    if len(_COMP_CACHE) < 128:
        _COMP_CACHE[key] = bytes(resp.body).decode("utf-8")
    return resp


@router.get("/historicos/comp", response_class=HTMLResponse)
@_pestana_resiliente("No se pudo armar la comparación")
async def historicos_comp(
    request: Request, tickers: str = "", campo: str = "precio", base: str = "ars", modo: str = "base",
    rango: str = "6m", desde: Optional[str] = None, hasta: Optional[str] = None,
) -> HTMLResponse:
    """Pestaña COMP completa: controles + datalist de especies + cuerpo. Sin
    `tickers` arranca con un set por defecto (líderes + Merval, o soberanos)."""
    return await _comp_render(request, "partials/historico_comp.html",
                              tickers, campo, base, modo, rango, desde, hasta)


@router.get("/historicos/comp/body", response_class=HTMLResponse)
@_pestana_resiliente("No se pudo armar la comparación")
async def historicos_comp_body(
    request: Request, tickers: str = "", campo: str = "precio", base: str = "ars", modo: str = "base",
    rango: str = "6m", desde: Optional[str] = None, hasta: Optional[str] = None,
) -> HTMLResponse:
    """Sólo el cuerpo (lo que pide el form al cambiar algo): avisos, gráfico
    con el JSON embebido y cuadro del rango."""
    return await _comp_render(request, "partials/historico_comp_body.html",
                              tickers, campo, base, modo, rango, desde, hasta)


@router.get("/historicos/series-diarias", response_class=HTMLResponse)
@_pestana_resiliente("No se pudieron cargar las series diarias")
async def historicos_series_diarias(
    request: Request, serie: str = "", chart: str = "linea", dias: str = "90",
    desde: Optional[str] = None, hasta: Optional[str] = None,
) -> HTMLResponse:
    """Pestaña 'Series diarias': las series del archivo FX/caución del cierre
    (CCL/MEP/canje/A3500 + caución $ y US$ TNA/VWAP/monto) con toggle
    línea/barras y tabla HP (fecha/valor/Δ/Δ%). Carga sólo al abrir el tab o
    tocar el form; render cacheado por mtime (ver _SD_CACHE). `desde`/`hasta`
    (ISO) tienen prioridad sobre la ventana, como en Macro."""
    modo = "barras" if chart == "barras" else "linea"
    dias_sel = dias if dias in _SD_VENTANAS else "90"
    desde, hasta = _iso_o_none(desde), _iso_o_none(hasta)
    sig = fx_hist.signature()
    key = (serie, modo, dias_sel, desde, hasta, sig)
    html = _SD_CACHE.get(key)
    if html is not None:
        return HTMLResponse(html)
    loop = asyncio.get_running_loop()

    def _build() -> Dict[str, Any]:
        lst = fx_hist.series_list()
        keys = [s["key"] for s in lst]
        sel = serie if serie in keys else (keys[0] if keys else None)
        data = fx_hist.series_rows(sel, _SD_VENTANAS[dias_sel], desde, hasta) if sel else None
        ch = (_serie_diaria_chart(data["rows"], data["meta"]["unit"], modo)
              if data and data["rows"] else {"n": 0})
        rows_desc = list(reversed(data["rows"]))[:500] if data else []
        con_plazo = any("plazo" in r for r in rows_desc)
        if data:
            for b in ch.get("bars") or []:      # tooltip por barra, pre-formateado
                b["tip"] = _sd_val(b["v"], data["meta"]["unit"], data["meta"]["dec"])
        return {"series_fx": lst, "serie_sel": sel, "chart_sel": modo,
                "dias_sel": dias_sel, "desde": desde, "hasta": hasta, "data": data, "ch": ch,
                "rows_fmt": _sd_fmt_rows(rows_desc, data["meta"]) if data else [],
                "con_plazo": con_plazo, "n_tabla": len(rows_desc),
                "archivo": fx_hist.status()}

    ctx = await loop.run_in_executor(None, _build)
    resp = _render(request, "partials/historico_series_diarias.html", **ctx)
    if _SD_CACHE and next(iter(_SD_CACHE))[-1] != sig:
        _SD_CACHE.clear()                       # cambió el archivo → todo lo viejo afuera
    if len(_SD_CACHE) < 64:
        _SD_CACHE[key] = bytes(resp.body).decode("utf-8")
    return resp


# ── Base: ver y bajar los archivos de Delta Bases ────────────────────────────
# Pestaña lazy "Base" (13/10): tarjeta de archivos (px/tasas, FX, cierres,
# acciones) + vista filtrada de la base px/tasas + descargas. El frame de la
# base se lee UNA vez por firma en el executor (services/base_export); el
# HTML se cachea por (parámetros, firmas). Las descargas binarias son
# FileResponse (streaming por chunks) y van sin gzip (main._SSESinGzip:
# un xlsx/parquet ya está comprimido y el gzip del middleware corre en el
# event loop).
_BASE_CACHE: Dict[tuple, bytes] = {}       # bytes: el partial lleva emoji y un str sería UCS-4
_BASE_CACHE_BYTES = 8 * 2 ** 20            # presupuesto: n=2000 ≈ 700 KB por entrada


def _base_sig() -> tuple:
    from backend.services import base_export, cierres
    from backend.services import historico_writer as hw
    xlsx = hw._xlsx_default() or ""
    return (hw._firmas_base(xlsx) if xlsx else None, fx_hist.signature(), cierres.signature(),
            base_export.frame_error())


@router.get("/historicos/base", response_class=HTMLResponse)
@_pestana_resiliente("No se pudo cargar la base")
async def historicos_base(request: Request, codigo: str = "", desde: Optional[str] = None,
                          hasta: Optional[str] = None, n: str = "200") -> HTMLResponse:
    from backend.services import base_export
    codigo = _codigo_qs(codigo)
    desde, hasta = _iso_o_none(desde), _iso_o_none(hasta)
    try:
        n_sel = max(1, min(int(n or 200), base_export.VISTA_MAX))
    except ValueError:
        n_sel = base_export.VISTA_DEFAULT
    loop = asyncio.get_running_loop()
    sig = await loop.run_in_executor(None, _base_sig)
    key = (codigo, desde, hasta, n_sel, sig)
    body = _BASE_CACHE.get(key)
    if body is not None:
        return HTMLResponse(body)
    tpl = request.app.state.templates.get_template("partials/historico_base.html")

    def _build() -> str:
        arch = base_export.archivos()
        # Sin base todavía (carpeta nueva, OneDrive bajando, antes del primer
        # autosave) no hay nada que filtrar: la pestaña lo dice, sin form ni CSV.
        v = base_export.vista(codigo, desde, hasta, n_sel) if arch.get("hay_base") else None
        # Jinja FUERA del loop: 2.000 filas × 15 columnas son ~36 ms de render.
        return tpl.render(request=request, arch=arch, v=v, codigo=codigo, desde=desde or "",
                          hasta=hasta or "", n_sel=n_sel, fmt_bytes=base_export.fmt_bytes,
                          csv_qs=_qs({"codigo": codigo, "desde": desde or "", "hasta": hasta or ""}))

    html = await loop.run_in_executor(None, _build)
    body = html.encode("utf-8")
    sig_ahora = await loop.run_in_executor(None, _base_sig)
    if _BASE_CACHE and next(iter(_BASE_CACHE))[-1] != sig_ahora:
        _BASE_CACHE.clear()
    if sig_ahora == sig:
        while _BASE_CACHE and sum(len(b) for b in _BASE_CACHE.values()) + len(body) > _BASE_CACHE_BYTES:
            _BASE_CACHE.pop(next(iter(_BASE_CACHE)))          # la más vieja afuera
        if len(body) <= _BASE_CACHE_BYTES:
            _BASE_CACHE[key] = body
    return HTMLResponse(body)


def _qs(params: Dict[str, str]) -> str:
    from urllib.parse import urlencode
    return urlencode({k: v for k, v in params.items() if v})


_RE_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _codigo_qs(codigo: Optional[str]) -> str:
    """`?codigo=` del usuario: sin caracteres de control (un `%0d%0a` llegaba al
    `Content-Disposition` del CSV y uvicorn cortaba la conexión con un
    traceback). El espacio se conserva: "AEROAR 31" es un código real."""
    return _RE_CONTROL.sub("", (codigo or "")).strip().upper()[:24]


def _descarga_headers(nombre: str) -> Dict[str, str]:
    from urllib.parse import quote
    # RFC 6266: nombre ASCII de respaldo + filename* UTF-8 (los nombres llevan
    # espacios y guiones largos: "Delta - historico_…"). Sin comillas ni
    # caracteres de control: un header con CR/LF es ilegal (h11 / httptools lo
    # rechazan y el cliente se queda sin respuesta); `quote` ya los codifica
    # en filename*.
    ascii_ = _RE_CONTROL.sub("", nombre.encode("ascii", "replace").decode("ascii")).replace('"', "")
    return {"Content-Disposition": f'attachment; filename="{ascii_}"; filename*=UTF-8\'\'{quote(nombre)}',
            "Cache-Control": "no-store",
            # ya comprimido (xlsx / parquet) o grande: que GZipMiddleware no lo toque
            "Content-Encoding": "identity"}


async def _archivo_legible(path: str) -> None:
    """Lee 1 byte en el executor antes del 200 (ver base_export.probar_lectura):
    503 con un motivo claro si OneDrive no lo entrega / está en uso."""
    from backend.services import base_export
    try:
        await asyncio.get_running_loop().run_in_executor(None, base_export.probar_lectura, path)
    except OSError as exc:
        raise HTTPException(status_code=503, detail="archivo no disponible en esta máquina ahora "
                                                    f"(OneDrive sin bajar o archivo en uso): {exc.strerror or exc}") from exc


@router.get("/historicos/base/archivo")
async def historicos_base_archivo(que: str = ""):
    """Un archivo de Delta Bases tal cual está en disco (clave cerrada)."""
    from fastapi.responses import FileResponse
    from backend.services import base_export
    ent = await asyncio.get_running_loop().run_in_executor(None, base_export.archivo_descargable, que)
    if not ent:
        raise HTTPException(status_code=404, detail="archivo no disponible")
    path, nombre, media = ent
    await _archivo_legible(path)
    return FileResponse(path, media_type=media, headers=_descarga_headers(nombre))


@router.get("/historicos/base/cierre")
async def historicos_base_cierre(fecha: str = "", fmt: str = "parquet"):
    """Una partición del cierre completo (parquet tal cual, o CSV es-AR)."""
    from fastapi.responses import FileResponse
    from backend.services import base_export
    loop = asyncio.get_running_loop()
    ent = await loop.run_in_executor(None, base_export.particion_descargable, _iso_o_none(fecha) or "")
    if not ent:
        raise HTTPException(status_code=404, detail="no hay cierre de esa fecha")
    path, nombre = ent
    await _archivo_legible(path)
    if (fmt or "").lower() == "csv":
        datos, _n = await loop.run_in_executor(None, base_export.csv_cierre, path)
        return Response(datos, media_type="text/csv; charset=utf-8",
                        headers=_descarga_headers(nombre.replace(".parquet", ".csv")))
    return FileResponse(path, media_type="application/vnd.apache.parquet", headers=_descarga_headers(nombre))


@router.get("/historicos/base.csv")
async def historicos_base_csv(codigo: str = "", desde: Optional[str] = None, hasta: Optional[str] = None):
    """La base px/tasas filtrada como CSV es-AR (`;` + coma decimal + BOM)."""
    from backend.services import base_export
    codigo = _codigo_qs(codigo)
    desde, hasta = _iso_o_none(desde), _iso_o_none(hasta)
    loop = asyncio.get_running_loop()
    datos, n = await loop.run_in_executor(None, base_export.csv_base, codigo, desde, hasta)
    nombre = base_export.nombre_csv("base_px_tasas", codigo, desde, hasta)
    h = _descarga_headers(nombre)
    h["X-Filas"] = str(n)
    return Response(datos, media_type="text/csv; charset=utf-8", headers=h)
