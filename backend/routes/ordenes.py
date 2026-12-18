"""Órdenes — panel de trading del OMS.

Ticket (single) + multi-comitente, con tipo de orden Limit/Market, tenencia y
book embebidos (reusa el libro de Mercado), confirmación en dos pasos con token
de un solo uso, y blotter de estados desde el audit. Envío real detrás de
`oms_live` (default OFF → todo PAPER). Sin estado en el path caliente: el quote
y el blotter leen del store / del audit acotado.
"""
from __future__ import annotations

import math
import asyncio
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from backend.config import settings
from backend.locale_ar import parse_ar_num
from backend.services import marketdata_store as mds, oms, patas, pricing, symbols as syms

router = APIRouter(tags=["ordenes"])


def _render(request: Request, template: str, trigger: Optional[str] = None, **ctx) -> HTMLResponse:
    resp = request.app.state.templates.TemplateResponse(request, template, ctx)
    if trigger:                              # refresca el blotter tras una acción
        resp.headers["HX-Trigger"] = trigger
    return resp


# ── helpers ────────────────────────────────────────────────────────────────
def _last_ref(code: str, plazo: str) -> Optional[float]:
    snap = mds.get_store().get(syms.md_symbol(code, plazo))
    if snap is None:
        return None
    v = snap.last if snap.last is not None else snap.close
    # Sólo una referencia usable (finita y > 0); NaN/0 = sin referencia.
    return v if (v is not None and math.isfinite(v) and v > 0) else None


def _moneda(code: str) -> str:
    """Moneda en la que se OPERA el ticker (tope de notional y ticket), no la
    de la ficha: la especie en pesos de un hard-dollar (AL30, GD30, YM34O) es
    ARS aunque su ficha esté en dólares, y una pata sin ficha propia (GD30D,
    AL30C) es USB / USD. Con la moneda de la ficha, una compra de AL30 en
    pesos de VN 10.000 daba "notional 11.600.000 USD supera el tope" y una de
    GD30D por USD 17 millones pasaba como si fueran pesos."""
    return patas.moneda_ticker(code)


_MONEDAS_PESOS = ("", "ARS", "ARP", "$", "PESOS", "PESO")


async def _moneda_orden(code: str, plazo: str) -> str:
    """Moneda del ticket y del tope. Manda el resolver de patas (fichas del
    universo). Para un ticker que NO resuelve (acción, CEDEAR, una ON sin
    cargar) se le pregunta al broker en qué moneda cotiza el instrumento:
    antes todo lo desconocido era PESOS, así que `AAPLD` o una ON en dólares
    sin ficha se validaba contra el tope en pesos (revisión 09/12). Sin
    respuesta del broker queda en pesos, como siempre (paper / sin sesión).
    No se adivina por el sufijo: `YPFD` y `CARC` son acciones en pesos."""
    if patas.leg_de(code) is not None:
        return _moneda(code)
    try:
        from backend.services import instruments
        det = await asyncio.wait_for(instruments.detail(syms.md_symbol(code, plazo)), 3.0)
    except Exception:  # noqa: BLE001 — sin dato del broker: pesos, como siempre
        det = None
    cur = str((det or {}).get("currency") or "").strip().upper()
    if cur in _MONEDAS_PESOS:
        return "ARS"
    # "EXT" es el dólar cable en el feed de BYMA; cualquier otra moneda que no
    # sea pesos va contra el tope en dólares (el más chico).
    return "USD" if (cur == "EXT" or code.upper().endswith("C")) else "USB"


def _num_qty(s: Any) -> Optional[float]:
    """Cantidad (VN): parser es-AR único (`parse_ar_num`), no negativa."""
    return parse_ar_num(s, allow_negative=False)


def _num_px(s: Any) -> Optional[float]:
    """Precio: parser es-AR único. CRÍTICO: '204.600' → 204600 (no 204,6).
    Antes el viejo `_num_px` leía el punto de miles como decimal → sub-precio 1000×."""
    return parse_ar_num(s, allow_negative=False)


def _theo_ref(code: str) -> Optional[float]:
    """Valor técnico del bono como referencia TEÓRICA para la banda fat-finger
    cuando no hay cotización de mercado. Es yield-independiente (no depende del
    precio): sólo sirve para descartar errores de orden de magnitud.
    Sync GIL-bound (~18-100 ms un CER pesado): llamar SIEMPRE vía
    `await _theo_ref_async(code)` desde los handlers — en el event loop
    congelaba /market/seq y los paneles live de todos."""
    try:
        # El valor técnico sale de la ficha que valúa el ticker (la nativa) y
        # se lleva a la moneda en que cotiza: en pesos para AL30 / GD30 / …O
        # (× MEP o CCL), con el canje para la otra pata dólar. Sin FX no hay
        # referencia (el ticket pide confirmación), nunca una en otra moneda.
        lg = patas.leg_de(code)
        m = pricing.compute_metrics(lg.calc if lg else code, "tir", 10.0,
                                    settle=pricing.settlement_date_str("24hs"))
        vt = (m or {}).get("valor_tecnico")
        if vt is None or not (vt == vt and vt > 0):
            return None
        return patas.desde_nativo(lg, vt) if lg is not None and lg.convierte else float(vt)
    except Exception:  # noqa: BLE001
        return None


async def _theo_ref_async(code: str) -> Optional[float]:
    return await asyncio.get_running_loop().run_in_executor(None, _theo_ref, code)


def _base_ctx() -> Dict[str, Any]:
    return {"live": oms.is_live(), "kill": oms.kill_switch(),
            "max_notional": settings.oms_max_notional,
            "max_notional_usd": settings.oms_max_notional_usd,
            "band": settings.oms_price_band_pct}


def _req_user(request: Request) -> str:
    """Username para la auditoría (quién armó/confirmó/switcheó)."""
    u = getattr(request.state, "user", None) or {}
    return str(u.get("username") or "_local")


def _digits(s: str) -> str:
    return "".join(ch for ch in (s or "") if ch.isdigit())


def _role_block(request: Request, *, superuser: bool = False) -> Optional[HTMLResponse]:
    """Defensa en profundidad sobre el gating del middleware: cada endpoint que
    mueve plata re-chequea el rol server-side. Devuelve un partial de error si el
    usuario no está autorizado, o None si puede seguir.

    - `superuser=True` → sólo el superuser (armar LIVE / kill-switch).
    - default → cualquier rol con la pestaña Órdenes (premium/superuser); el
      básico, que no la tiene, queda afuera de cursar/confirmar.
    Con el muro apagado (AUTH_ENABLED=0, dev) no bloquea nada."""
    if not settings.auth_enabled:
        return None
    from backend.services import auth
    u = getattr(request.state, "user", None)
    role = u.get("role") if isinstance(u, dict) else None
    if role == "superuser":
        return None
    if superuser:
        return _render(request, "partials/orden_confirm.html",
                       error="Acción reservada al superuser (armar LIVE / kill-switch).",
                       **_base_ctx())
    if role and auth.can_access_path(role, "/ordenes"):
        return None
    return _render(request, "partials/orden_confirm.html",
                   error="No tenés permiso para cursar órdenes.", **_base_ctx())


# ── páginas / parciales ──────────────────────────────────────────────────────
@router.get("/ordenes", response_class=HTMLResponse)
async def ordenes_page(request: Request, code: str = "", side: str = "buy",
                       px: str = "", plazo: str = "24hs") -> HTMLResponse:
    return _render(request, "ordenes.html", code=code.upper(), side=side, px=px,
                   plazo=plazo, **_base_ctx())


@router.get("/ordenes/quote", response_class=HTMLResponse)
async def ordenes_quote(request: Request, code: str = "", plazo: str = "24hs") -> HTMLResponse:
    """Book + bid/offer + tenencia del bono — idéntico al de Mercado (reusa su
    render). Se dispara al tipear/elegir la especie."""
    code = code.strip().upper()
    if not code:
        return HTMLResponse("")
    from backend.routes.curves import mercado_book   # mismo libro que Mercado
    # ?y= (métrica por nivel) viaja tal cual: app.js lo agrega desde localStorage
    return await mercado_book(request, code, plazo, y=request.query_params.get("y", "tirea"))


@router.get("/ordenes/blotter", response_class=HTMLResponse)
async def ordenes_blotter(request: Request) -> HTMLResponse:
    # el blotter lee el final del audit (archivo en la carpeta OneDrive):
    # I/O de disco fuera del event loop — el partial se auto-refresca.
    rows = await asyncio.get_running_loop().run_in_executor(None, oms.blotter, 60)
    return _render(request, "partials/ordenes_blotter.html", blotter=rows)


@router.get("/ordenes/panel", response_class=HTMLResponse)
async def ordenes_panel(request: Request, account: str = "") -> HTMLResponse:
    """Comitentes + órdenes vivas del broker (lectura). Degrada con mensaje
    claro si la sesión REST no está autenticada."""
    accs: List[Dict[str, Any]] = []
    orders: List[Dict[str, Any]] = []
    err = None
    # Guard: sin login REST NO tocamos la red (cada poll colgaría ~5 s en el
    # connect timeout, paper/offline). Igual mostramos las comitentes
    # configuradas (OMS_COMITENTES): no requieren sesión y sirven para armar
    # órdenes PAPER. Sólo si tampoco hay configuradas avisamos que falta login.
    from backend.services.primary_ws import get_ws_client
    if not get_ws_client().authenticated:
        accs = oms.configured_comitentes()
        if not accs:
            err = "Sesión del broker sin login (paper/offline). Conectá en /conexion."
    else:
        try:
            accs = await oms.accounts()
            if account:
                orders = await oms.live_orders(account)
        except Exception as exc:  # noqa: BLE001
            err = str(exc)
            accs = oms.configured_comitentes()   # fallback: al menos los configurados
    return _render(request, "partials/ordenes_panel.html",
                   accounts=accs, orders=orders, account=account, err=err, **_base_ctx())


# ── ticket single (2 pasos) ──────────────────────────────────────────────────
@router.post("/ordenes/ticket", response_class=HTMLResponse)
async def ordenes_ticket(request: Request, code: str = Form(""), side: str = Form("buy"),
                         ordtype: str = Form("limit"), qty: str = Form(""),
                         price: str = Form(""), account: str = Form(""),
                         plazo: str = Form("24hs"),
                         confirm_no_ref: str = Form("")) -> HTMLResponse:
    blocked = _role_block(request)
    if blocked is not None:
        return blocked
    code = code.strip().upper()
    fqty = _num_qty(qty)
    fpx = _num_px(price)
    if fqty is None or (ordtype != "market" and fpx is None):
        return _render(request, "partials/orden_confirm.html",
                       error="Cantidad/precio inválidos.", **_base_ctx())
    moneda = await _moneda_orden(code, plazo)
    ref = _last_ref(code, plazo)
    if ref is None:                             # ON ilíquido sin dato en el store:
        ref = await oms.market_ref_rest(syms.md_symbol(code, plazo))  # ref del broker
    theo = await _theo_ref_async(code)          # GIL-bound → threadpool
    motivo = oms.validate(code, side, fqty, fpx, account, ref, moneda, ordtype,
                          theo_ref=theo, confirmed=(confirm_no_ref == "1"))
    if motivo:
        await oms.audit_async("rechazada_pretrade", {"code": code, "side": side, "qty": fqty,
                                                     "price": fpx, "account": account,
                                                     "ordtype": ordtype, "motivo": motivo,
                                                     "user": _req_user(request)})
        return _render(request, "partials/orden_confirm.html", error=motivo,
                       trigger="orden-done", **_base_ctx())
    est_px = fpx if ordtype != "market" else ref
    # notional None (no 0) cuando Market no tiene referencia: la card muestra
    # "sin referencia" en vez de un engañoso "notional ≈ 0".
    payload = {"code": code, "symbol": syms.md_symbol(code, plazo), "side": side,
               "ordtype": ordtype, "qty": fqty, "price": fpx, "account": account,
               "plazo": plazo, "moneda": moneda, "ref": ref,
               "notional": (fqty * est_px / 100.0) if est_px else None,
               "user": _req_user(request)}
    token = await asyncio.get_running_loop().run_in_executor(None, oms.new_token, payload)
    return _render(request, "partials/orden_confirm.html",
                   p=payload, token=token, **_base_ctx())


@router.post("/ordenes/confirmar", response_class=HTMLResponse)
async def ordenes_confirmar(request: Request, token: str = Form(""),
                            confirm_live: str = Form("")) -> HTMLResponse:
    blocked = _role_block(request)
    if blocked is not None:
        return blocked
    # Gate LIVE (anti fat-finger): con el modo real armado, confirmar exige
    # RETIPEAR el nominal exacto. Se valida ANTES de consumir el token — un
    # error de tipeo re-muestra la card con el mismo ticket, sin rearmar.
    peek = oms.peek_token(token)
    if peek is not None and "batch" not in peek and oms.is_live():
        if _digits(confirm_live) != str(int(round(peek.get("qty") or 0))):
            return _render(request, "partials/orden_confirm.html",
                           p=peek, token=token, confirm_err="Estás en LIVE: "
                           "reescribí el nominal exacto (VN) para enviar.",
                           **_base_ctx())
    payload = oms.pop_token(token)
    if payload is None or "batch" in payload:
        return _render(request, "partials/orden_confirm.html",
                       error="Token vencido o ya usado — volvé a armar el ticket.",
                       **_base_ctx())
    payload.setdefault("confirmed_by", _req_user(request))
    res = await oms.place(payload)
    return _render(request, "partials/orden_confirm.html", result=res,
                   trigger="orden-done", **_base_ctx())


# ── multi-comitente (mismo bono → N cuentas) ─────────────────────────────────
@router.post("/ordenes/multi", response_class=HTMLResponse)
async def ordenes_multi(request: Request, code: str = Form(""), side: str = Form("buy"),
                        ordtype: str = Form("limit"), price: str = Form(""),
                        plazo: str = Form("24hs"), lines: str = Form(""),
                        confirm_no_ref: str = Form("")) -> HTMLResponse:
    """Una orden por línea 'comitente, cantidad' (misma especie/lado/precio)."""
    blocked = _role_block(request)
    if blocked is not None:
        return blocked
    code = code.strip().upper()
    fpx = _num_px(price)
    if ordtype != "market" and fpx is None:
        return _render(request, "partials/orden_confirm.html",
                       error="Precio inválido (Limit).", **_base_ctx())
    moneda = await _moneda_orden(code, plazo)
    ref = _last_ref(code, plazo)
    if ref is None:                             # ON ilíquido sin dato en el store:
        ref = await oms.market_ref_rest(syms.md_symbol(code, plazo))  # ref del broker
    theo = await _theo_ref_async(code)          # GIL-bound → threadpool
    confirmed = (confirm_no_ref == "1")
    est_px = fpx if ordtype != "market" else (ref or theo)
    batch: List[Dict[str, Any]] = []
    errors: List[str] = []
    for i, raw in enumerate(lines.splitlines(), 1):
        ln = raw.strip()
        if not ln:
            continue
        parts = [p.strip() for p in ln.replace(";", ",").replace("\t", ",").split(",")]
        if len(parts) < 2:
            errors.append(f"Línea {i}: formato 'comitente, cantidad'.")
            continue
        acct, q = parts[0], _num_qty(parts[1])
        if not acct or q is None:
            errors.append(f"Línea {i}: comitente o cantidad inválidos.")
            continue
        motivo = oms.validate(code, side, q, fpx, acct, ref, moneda, ordtype,
                              theo_ref=theo, confirmed=confirmed)
        if motivo:
            errors.append(f"{acct}: {motivo}")
            continue
        batch.append({"code": code, "symbol": syms.md_symbol(code, plazo), "side": side,
                      "ordtype": ordtype, "qty": q, "price": fpx, "account": acct,
                      "plazo": plazo, "moneda": moneda, "ref": ref,
                      "notional": (q * est_px / 100.0) if est_px else None,
                      "user": _req_user(request)})
    if not batch:
        return _render(request, "partials/orden_confirm.html",
                       error="Sin líneas válidas. " + " · ".join(errors), **_base_ctx())
    token = await asyncio.get_running_loop().run_in_executor(
        None, oms.new_token, {"batch": batch})
    return _render(request, "partials/orden_confirm.html",
                   batch=batch, batch_total=sum((b["notional"] or 0) for b in batch),
                   batch_moneda=("USD" if (moneda or "ARS").upper() in ("USD", "USB") else "ARS"),
                   warnings=errors, token=token, **_base_ctx())


@router.post("/ordenes/multi/confirmar", response_class=HTMLResponse)
async def ordenes_multi_confirmar(request: Request, token: str = Form(""),
                                  confirm_live: str = Form("")) -> HTMLResponse:
    blocked = _role_block(request)
    if blocked is not None:
        return blocked
    peek = oms.peek_token(token)
    if peek is not None and "batch" in peek and oms.is_live():
        total = int(round(sum((b.get("qty") or 0) for b in peek["batch"])))
        if _digits(confirm_live) != str(total):
            return _render(request, "partials/orden_confirm.html",
                           batch=peek["batch"],
                           batch_total=sum((b.get("notional") or 0) for b in peek["batch"]),
                           token=token, confirm_err="Estás en LIVE: reescribí el "
                           "VN TOTAL exacto de la tanda para enviar.",
                           **_base_ctx())
    payload = oms.pop_token(token)
    if payload is None or "batch" not in payload:
        return _render(request, "partials/orden_confirm.html",
                       error="Token vencido o ya usado — volvé a armar la multiorden.",
                       **_base_ctx())
    results = [await oms.place(p) for p in payload["batch"]]
    return _render(request, "partials/orden_confirm.html", results=results,
                   trigger="orden-done", **_base_ctx())


@router.post("/ordenes/kill", response_class=HTMLResponse)
async def ordenes_kill(request: Request, on: str = Form("1")) -> HTMLResponse:
    blocked = _role_block(request, superuser=True)
    if blocked is not None:
        return blocked
    # Flag inmediato + audit fuera del loop (un disco lento no frena la app
    # mientras alguien frena la mesa).
    await oms.kill_switch_async(on == "1", user=_req_user(request))
    return _render(request, "partials/oms_status.html", trigger="orden-done", **_base_ctx())


@router.post("/ordenes/live", response_class=HTMLResponse)
async def ordenes_live(request: Request, arm: str = Form("0"),
                       confirm: str = Form("")) -> HTMLResponse:
    """Prende/apaga el modo LIVE en caliente. Armar exige escribir 'LIVE'
    (anti-click accidental); apagar es inmediato. No persiste (reboot→config)."""
    blocked = _role_block(request, superuser=True)
    if blocked is not None:
        return blocked
    if arm == "1":
        if confirm.strip().upper() != "LIVE":
            return _render(request, "partials/oms_status.html",
                           live_msg="Para activar LIVE escribí exactamente LIVE y confirmá.",
                           **_base_ctx())
        await oms.set_live_async(True, user=_req_user(request))
    else:
        await oms.set_live_async(False, user=_req_user(request))
    return _render(request, "partials/oms_status.html", trigger="orden-done",
                   live_msg=("⚠️ MODO LIVE activado — las órdenes viajan al broker."
                             if oms.is_live() else "Modo PAPER — nada viaja al broker."),
                   **_base_ctx())
