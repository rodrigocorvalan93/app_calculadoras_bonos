"""Inicio — página de aterrizaje de la app (07/10).

Resumen del mercado en una pantalla: tipos de cambio, tasas, Merval / riesgo
país / CEDEARs de referencia, soberanos por segmento (último · var · var % ·
TIR · Δ TIR · TEM · margen), panel líder y futuros de dólar. UN armado por
tick para toda la página y para todas las pestañas (`_armado`: contexto +
Jinja una vez por seq del store) del que salen las dos respuestas live:

  /inicio/body            el cuerpo entero (`seq_cached`: ETag / 304 / gzip
                          compartidos) — carga, respaldo cada 30 s y red de
                          seguridad;
  /inicio/body/tarjetas   sólo las tarjetas cuya huella difiere de la que el
                          navegador dice tener (`?h=id:huella,…`) — lo que pide
                          app.js en cada tick.

Las filas de bonos salen del MISMO cache por curva y seq que Mercado / Curvas
(`routes.curves._rows_en_seq`), así que con Mercado abierto en otra pestaña el
costo marginal es el Jinja de las tarjetas que cambiaron; el resto son lookups
en memoria (`services.inicio`). Nada de acá toca red ni disco.
"""
from __future__ import annotations

import asyncio
import gzip
import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response

from backend.cache_seq import seq_cached
from backend.routes.curves import _row_for_code, _row_pool, _rows_en_seq, book_context
from backend.services import auth as auth_svc, bond_universe, hoy as hoy_svc, inicio as inicio_svc, marketdata_store, pizarra as piz_svc, pricing

logger = logging.getLogger("backend.inicio.routes")

router = APIRouter(tags=["inicio"])

_PLAZO = "24hs"


def _render(request: Request, template: str, **ctx: Any) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(request, template, ctx)


def _user(request: Request) -> str:
    """Bucket del usuario para la pizarra: la sesión, o "_local" sin muro de
    login (mismo pseudo-usuario que escenario / órdenes)."""
    u = getattr(request.state, "user", None) or {}
    return str(u.get("username") or "_local")


def _perm_fp(request: Request) -> tuple:
    """Huella de PERMISOS del request para la clave del cache de la pizarra: el
    contenido depende de los fondos visibles (tenencia del libro) y de si el
    usuario puede ver el OMS (marcas de órdenes propias). Sin esto, revocar un
    fondo o cambiar el rol dejaba servir el HTML cacheado con data ya vedada
    (A04/A05). Incluye uid+sv: borrar/recrear el usuario o 'cerrar sesiones'
    también invalida."""
    u = getattr(request.state, "user", None) or None
    if not u:
        return ("_local",)
    name = u.get("username")
    vf = auth_svc.visible_fondos(name)
    return (auth_svc.session_uid(name), auth_svc.session_version(name),
            None if vf is None else tuple(sorted(vf)),
            bool(auth_svc.can_access_path(u.get("role"), "/ordenes")))


async def _filas_curvas() -> Dict[str, List[dict]]:
    """Filas de cada curva de las tarjetas, del cache compartido con Mercado /
    Curvas (1 build por curva y seq; un tick re-arma sólo su fila). En serie a
    propósito: el build es GIL-bound y así no se ocupan los 8 workers del pool
    de una vez (el libro / Mercado de otro usuario sigue teniendo worker)."""
    out: Dict[str, List[dict]] = {}
    for key in inicio_svc.CURVAS_NECESARIAS:
        try:
            _seq, rows, _meta, _oh = await _rows_en_seq(key, _PLAZO, True, "native", "byma", "", 0)
        except Exception:  # noqa: BLE001 — una curva rota no tira la página
            logger.exception("[inicio] filas de la curva %s fallaron", key)
            rows = []
        out[key] = rows
    return out


async def _contexto() -> Dict[str, Any]:
    bond_universe.ensure_loaded()
    rows_by = await _filas_curvas()
    loop = asyncio.get_running_loop()
    ctx = await loop.run_in_executor(None, inicio_svc.resumen, _PLAZO)
    ctx["bonos"] = inicio_svc.tarjetas_bonos(rows_by)
    # huellas + memo por tarjeta del render (ver la macro `tarjeta` del partial)
    ctx["tj"] = inicio_svc.Tarjetas()
    return ctx


# ── un armado por tick, del que salen el cuerpo entero y las tarjetas ────────
# Misma validez que `seq_cached`: la seq del store (un tick real invalida al
# instante) y un TTL corto para las fuentes que no pasan por el store (MAE,
# series macro). Single-flight: N pestañas que reciben el mismo tick esperan UN
# armado. La entrada guarda el cuerpo y cada tarjeta ya renderizada con su
# huella; cada respuesta de `/inicio/body/tarjetas` sólo ELIGE cuáles manda (y
# la elección se memoiza con su gzip: las pestañas en el mismo estado piden lo
# mismo).
_TTL_S = 2.0
_GZIP_LEVEL = 5
_GZIP_MIN = 1024
_GZIP_EN_LOOP_MAX = 16 * 1024       # más que esto se comprime en el pool (≥ ~0,3 ms de zlib)
_RESP_MAX = 32                      # combinaciones de tarjetas por armado (fusible)
_H_MAX = 2048                       # largo máximo de ?h=
_HTML = "text/html; charset=utf-8"
_armado_ent: Optional[Dict[str, Any]] = None
_armado_fut: Optional["asyncio.Future[Dict[str, Any]]"] = None
armado_stats: Dict[str, int] = {"hit": 0, "miss": 0, "espera": 0}


async def _armado(request: Request) -> Dict[str, Any]:
    """El armado vigente: {seq, until, body, orden, tarjetas {id: (huella,
    html)}, resp}. Lo comparten `/inicio/body` y `/inicio/body/tarjetas`."""
    global _armado_ent, _armado_fut
    seq = marketdata_store.get_store().seq()
    ent = _armado_ent
    if ent is not None and ent["seq"] == seq and time.monotonic() < ent["until"]:
        armado_stats["hit"] += 1
        return ent
    fut = _armado_fut
    if fut is not None:
        try:
            ent = await asyncio.shield(fut)
        except Exception:  # noqa: BLE001 — el que arma reporta el error; acá se reintenta
            ent = None
        if ent is not None and ent["seq"] >= seq:
            armado_stats["espera"] += 1
            return ent
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    _armado_fut = fut
    armado_stats["miss"] += 1
    try:
        ctx = await _contexto()
        tj: inicio_svc.Tarjetas = ctx["tj"]
        # Jinja al pool (como curve_table_partial): no en el event loop en cada
        # tick (auditoría 08/11). Sólo pasan por Jinja las tarjetas cuyos datos
        # cambiaron (memo por tarjeta de services.inicio).
        body = await loop.run_in_executor(
            None, lambda: bytes(_render(request, "partials/inicio_body.html", **ctx).body))
        ent = {"seq": seq, "until": time.monotonic() + _TTL_S, "body": body,
               "orden": tuple(i for i, _h, _html in tj.items),
               "tarjetas": {i: (h, str(html).encode("utf-8")) for i, h, html in tj.items},
               "resp": {}}
    except BaseException as exc:
        if not fut.done():
            # A los que esperan les llega una Exception común (reintentan ellos):
            # la cancelación de ESTE pedido no es la de los otros.
            fut.set_exception(exc if isinstance(exc, Exception) else RuntimeError("armado de Inicio cancelado"))
            fut.exception()                 # consumida: sin nadie esperando no es un "never retrieved"
        raise
    finally:
        if _armado_fut is fut:
            _armado_fut = None
    _armado_ent = ent
    if not fut.done():
        fut.set_result(ent)
    return ent


def _huellas_del_cliente(h: str) -> Optional[List[Tuple[str, str]]]:
    """`tc:1a2b…,tasas:…` → [(id, huella)] en el orden que mandó el navegador;
    None si no se entiende (→ swap completo)."""
    if not h or len(h) > _H_MAX:
        return None
    out: List[Tuple[str, str]] = []
    for par in h.split(","):
        i, sep, hh = par.partition(":")
        if not sep or not i:
            return None
        out.append((i, hh))
    return out


@router.get("/inicio", response_class=HTMLResponse)
async def inicio_page(request: Request) -> HTMLResponse:
    if getattr(request.state, "is_superuser", False):
        from backend.services import fondos
        fondos.precargar()               # la pestaña Fondos abre con los datos ya en memoria (thread; µs acá)
    ctx = await _contexto()
    prefs = await _prefs(request)
    piz = await _pizarra_ctx(request, prefs)
    hoy = await asyncio.get_running_loop().run_in_executor(None, hoy_svc.linea_hoy)
    return _render(request, "inicio.html", piz_codes=bond_universe.all_codes(), piz_y=prefs["y"],
                   piz_n=len(prefs["cuadros"]), hoy=hoy, **piz, **ctx)


@router.get("/inicio/hoy", response_class=HTMLResponse)
async def inicio_hoy(request: Request) -> HTMLResponse:
    """La línea «hoy» (día, rueda, liquidaciones, próximo feriado, cierre):
    se refresca cada 5 min — cambia con la hora, no con el feed."""
    hoy = await asyncio.get_running_loop().run_in_executor(None, hoy_svc.linea_hoy)
    return _render(request, "partials/inicio_hoy.html", hoy=hoy)


@router.get("/inicio/body", response_class=HTMLResponse)
@seq_cached(ttl=_TTL_S)
async def inicio_body(request: Request) -> HTMLResponse:
    """El resumen entero (todas las tarjetas): la carga, el respaldo cada 30 s
    y el swap completo de red de seguridad. En cada tick el navegador pide
    `/inicio/body/tarjetas` (sólo lo que cambió); los dos salen del mismo
    armado."""
    ent = await _armado(request)
    return HTMLResponse(ent["body"])


@router.get("/inicio/body/tarjetas", response_class=HTMLResponse)
async def inicio_tarjetas(request: Request, h: str = "") -> Response:
    """Sólo las tarjetas cuya huella difiere de la del navegador. `h` =
    `id:huella` de cada tarjeta que el navegador tiene, en su orden.

      200 + las tarjetas distintas (cada una con su `data-card` / `data-h`)
      204   ninguna cambió: el navegador no toca el DOM
      200 vacío + `X-Full: 1`  el conjunto / orden de tarjetas del navegador no
            es el de este armado (o `h` no se entiende) → swap completo
    """
    ent = await _armado(request)
    hdr = {"Cache-Control": "no-store"}
    pares = _huellas_del_cliente(h)
    if pares is None or tuple(i for i, _ in pares) != ent["orden"]:
        return Response(b"", headers={**hdr, "X-Full": "1"}, media_type=_HTML)
    tarjetas = ent["tarjetas"]
    distintas = tuple(i for i, hh in pares if tarjetas[i][0] != hh)
    if not distintas:
        return Response(status_code=204, headers=hdr)
    hdr["X-Cards"] = str(len(distintas))
    resp = ent["resp"].get(distintas)
    if resp is None:
        body = b"\n".join(tarjetas[i][1] for i in distintas)
        gz: Optional[bytes] = None
        if len(body) >= _GZIP_MIN:
            if len(body) <= _GZIP_EN_LOOP_MAX:
                gz = gzip.compress(body, _GZIP_LEVEL)                # ~0,1 ms: no vale el salto al pool
            else:
                gz = await asyncio.get_running_loop().run_in_executor(None, gzip.compress, body, _GZIP_LEVEL)
        resp = (body, gz)
        if len(ent["resp"]) >= _RESP_MAX:
            ent["resp"].clear()
        ent["resp"][distintas] = resp
    body, gz = resp
    if gz is not None and "gzip" in (request.headers.get("accept-encoding") or ""):
        # GZipMiddleware deja pasar lo que ya trae Content-Encoding (como cache_seq)
        hdr["Content-Encoding"] = "gzip"
        hdr["Vary"] = "Accept-Encoding"
        return Response(gz, headers=hdr, media_type=_HTML)
    return Response(body, headers=hdr, media_type=_HTML)


# ── Pizarra por usuario ──────────────────────────────────────────────────────
# Prefs en memoria por firma del archivo (mtime + tamaño, µs): el GET corre en
# cada tick y no tiene por qué leer el JSON; otra instancia que escriba el
# mismo archivo (carpeta compartida) se ve igual porque cambia la firma.
_PREFS_MEMO: Dict[str, Tuple[tuple, Dict[str, Any]]] = {}
# Render de la pizarra por usuario: (seq del store, firma de prefs) → HTML. Un
# tick o un cambio de cuadros lo invalidan; con la seq quieta (fuera de rueda)
# el GET de cada refresh es un lookup.
_PIZ_MEMO: Dict[str, Tuple[int, tuple, tuple, str]] = {}
piz_stats: Dict[str, int] = {"hit": 0, "miss": 0}


def _prefs_sig() -> tuple:
    try:
        st = os.stat(piz_svc._path())
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


async def _prefs(request: Request) -> Dict[str, Any]:
    user = _user(request)
    sig = _prefs_sig()
    ent = _PREFS_MEMO.get(user)
    if ent is not None and ent[0] == sig:
        return ent[1]
    prefs = await asyncio.get_running_loop().run_in_executor(None, piz_svc.load_user, user)
    _PREFS_MEMO[user] = (sig, prefs)
    return prefs


async def _pizarra_ctx(request: Request, prefs: Dict[str, Any]) -> Dict[str, Any]:
    """Contexto de `partials/inicio_pizarra.html`: un item por cuadro. Las
    cotizaciones se arman todas en UNA tarea del pool; cada libro reusa
    `book_context` (el del libro de Mercado / Órdenes), que ya corre su parte
    GIL-bound en el pool."""
    y = prefs["y"]
    cuadros = prefs["cuadros"]
    loop = asyncio.get_running_loop()
    cots = [(i, c) for i, c in enumerate(cuadros) if c["tipo"] == "cotizacion"]

    def _build_cots() -> Dict[int, Optional[dict]]:
        out: Dict[int, Optional[dict]] = {}
        for i, c in cots:
            try:
                out[i] = _row_for_code(c["code"], c["plazo"], "native", None, book=True, fuente="byma",
                                       settle=pricing.settlement_date_str(c["plazo"]))
            except Exception:  # noqa: BLE001 — un cuadro roto no tira la pizarra
                logger.exception("[pizarra] cotización de %s falló", c["code"])
                out[i] = None
        return out

    filas = await loop.run_in_executor(_row_pool, _build_cots) if cots else {}
    items: List[Dict[str, Any]] = []
    for i, c in enumerate(cuadros):
        if c["tipo"] == "libro":
            try:
                ctx: Optional[Dict[str, Any]] = await book_context(request, c["code"], c["plazo"], "native", "byma", y)
            except Exception:  # noqa: BLE001
                logger.exception("[pizarra] libro de %s falló", c["code"])
                ctx = None
            items.append({"tipo": "libro", "cuadro": c, "ctx": ctx})
        else:
            meta = pricing.bond_meta(c["code"]) or {}
            items.append({"tipo": "cotizacion", "cuadro": c,
                          "ctx": {"row": filas.get(i), "code": c["code"],
                                  # una pata sin ficha propia (GD30D) toma el nombre de la nativa que la valúa
                                  "nombre": meta.get("nombre") or (filas.get(i) or {}).get("nombre") or c["code"],
                                  "plazo": c["plazo"]}})
    return {"cuadros": items, "y": y}


async def _pizarra_response(request: Request, error: Optional[str] = None) -> HTMLResponse:
    user = _user(request)
    prefs = await _prefs(request)
    sig = _PREFS_MEMO[user][0]
    perm = _perm_fp(request)
    seq = marketdata_store.get_store().seq()
    hdr = {"Cache-Control": "no-store"}
    if error is None:
        ent = _PIZ_MEMO.get(user)
        if ent is not None and ent[0] == seq and ent[1] == sig and ent[2] == perm:
            piz_stats["hit"] += 1
            return HTMLResponse(ent[3], headers=hdr)
    piz_stats["miss"] += 1
    ctx = await _pizarra_ctx(request, prefs)
    resp = await asyncio.get_running_loop().run_in_executor(
        None, lambda: _render(request, "partials/inicio_pizarra.html", error=error, **ctx))
    if error is None:
        if len(_PIZ_MEMO) > 256:            # fusible (usuarios reales: decenas)
            _PIZ_MEMO.clear()
        _PIZ_MEMO[user] = (seq, sig, perm, resp.body.decode("utf-8"))
    for k, v in hdr.items():
        resp.headers[k] = v
    return resp


@router.get("/inicio/pizarra", response_class=HTMLResponse)
async def inicio_pizarra(request: Request) -> HTMLResponse:
    """La pizarra del usuario entera (todos sus cuadros) — lo que swapea el
    motor live en cada tick."""
    return await _pizarra_response(request)


async def _mutar(request: Request, fn, *args: Any) -> HTMLResponse:
    """Aplica una mutación de la pizarra (I/O del JSON en el executor) y
    devuelve la pizarra re-renderizada; un error de negocio va como aviso."""
    user = _user(request)
    error: Optional[str] = None
    try:
        await asyncio.get_running_loop().run_in_executor(None, fn, user, *args)
    except piz_svc.PizarraError as exc:
        error = str(exc)
    except OSError as exc:
        logger.exception("[pizarra] no pude guardar")
        error = f"No pude guardar la pizarra: {exc}"
    resp = await _pizarra_response(request, error=error)
    if error:
        # Para quien no mira el partial (Ctrl+K «+BONO»): el 200 trae el aviso
        # adentro, el header dice que NO se agregó.
        resp.headers["X-Pizarra-Error"] = "1"
    return resp


@router.post("/inicio/pizarra/agregar", response_class=HTMLResponse)
async def pizarra_agregar(request: Request, code: str = Form(""), tipo: str = Form("libro"),
                          plazo: str = Form("24hs")) -> HTMLResponse:
    return await _mutar(request, piz_svc.agregar, code, tipo, plazo)


@router.post("/inicio/pizarra/quitar", response_class=HTMLResponse)
async def pizarra_quitar(request: Request, idx: int = Form(...)) -> HTMLResponse:
    return await _mutar(request, piz_svc.quitar, idx)


@router.post("/inicio/pizarra/mover", response_class=HTMLResponse)
async def pizarra_mover(request: Request, idx: int = Form(...), delta: int = Form(1)) -> HTMLResponse:
    return await _mutar(request, piz_svc.mover, idx, delta)


@router.post("/inicio/pizarra/metrica", response_class=HTMLResponse)
async def pizarra_metrica(request: Request, y: str = Form("tirea")) -> HTMLResponse:
    return await _mutar(request, piz_svc.set_metrica, y)


@router.post("/inicio/pizarra/limpiar", response_class=HTMLResponse)
async def pizarra_limpiar(request: Request) -> HTMLResponse:
    return await _mutar(request, piz_svc.limpiar)
