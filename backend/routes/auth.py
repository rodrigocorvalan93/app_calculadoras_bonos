"""Rutas de auth — login / logout / recuperación de contraseña.

Todas públicas (el middleware las deja pasar sin sesión). Las páginas usan
templates standalone (sin nav). La cookie de sesión la firma SessionMiddleware;
acá sólo escribimos/borramos `request.session['user']`.
"""
from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from typing import Dict, List, Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from backend.services import auth, mailer

router = APIRouter(tags=["auth"])

# ── Throttle de fuerza bruta ─────────────────────────────────────────────────
# Login corre PBKDF2 (~50 ms) y es público: sin límite, es a la vez un vector de
# fuerza bruta y de DoS (cada intento ocupa un hilo del executor). Contamos los
# fallos por IP en una ventana; superado el tope, respondemos 429 sin siquiera
# hashear. En memoria (deploy single-process); se limpia al primer login exitoso.
_LOGIN_MAX_FAILS = 10
_LOGIN_WINDOW = 300.0                       # 5 min
_login_fails: Dict[str, List[float]] = defaultdict(list)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _login_throttled(key: str) -> bool:
    now = time.time()
    fails = [t for t in _login_fails.get(key, ()) if now - t < _LOGIN_WINDOW]
    if fails:
        _login_fails[key] = fails
    else:
        _login_fails.pop(key, None)
    return len(fails) >= _LOGIN_MAX_FAILS


def _render(request: Request, template: str, status: int = 200, **ctx) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(request, template, ctx, status_code=status)


def _safe_next(nxt: Optional[str]) -> str:
    """Sólo redirigimos a paths internos para evitar open-redirect. Rechaza
    esquemas y URLs scheme-relative: '//host', y también '/\\host' o control
    chars, que los browsers normalizan a '//host' (el '\\' se convierte en '/')."""
    if (nxt and nxt.startswith("/") and not nxt.startswith("//")
            and "\\" not in nxt and not any(c in nxt for c in "\t\r\n")):
        return nxt
    return "/inicio"


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = "/inicio") -> HTMLResponse:
    if request.session.get("user") and auth.role_of(request.session["user"]):
        return RedirectResponse(url=_safe_next(next), status_code=303)
    return _render(request, "login.html", next=_safe_next(next), error=None,
                   no_superuser=not auth.has_any_superuser())


@router.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request, username: str = Form(...),
                       password: str = Form(...), next: str = Form("/inicio")) -> HTMLResponse:
    ip = _client_ip(request)
    if _login_throttled(ip):
        return _render(request, "login.html", status=429, next=_safe_next(next),
                       error="Demasiados intentos fallidos. Esperá unos minutos y reintentá.",
                       no_superuser=not auth.has_any_superuser())
    # PBKDF2 (~50 ms, GIL-bound) fuera del event loop: en el hilo del handler
    # bloquearía /market/seq y todos los paneles live de los demás usuarios.
    # La versión de sesión y el uid se capturan ANTES de verificar: si la
    # clave cambia mientras se verifica la vieja (reset simultáneo, auditoría
    # R04/B17), la versión ya no coincide y el login se rechaza — antes se
    # emitía una cookie con la versión NUEVA a partir de la clave VIEJA.
    sv0, uid0 = auth.session_version(username), auth.session_uid(username)
    loop = asyncio.get_running_loop()
    ok = await loop.run_in_executor(None, auth.verify_password, username, password)
    if ok and (auth.session_version(username) != sv0 or auth.session_uid(username) != uid0):
        ok = False
    if ok:
        _login_fails.pop(ip, None)                 # sesión limpia: reset del contador
        request.session["user"] = username.strip().lower()
        # versión de sesión: un cambio/reset de clave posterior la invalida;
        # uid: la cuenta concreta (borrar + recrear el nombre = otra cuenta)
        request.session["sv"] = sv0
        request.session["uid"] = uid0
        return RedirectResponse(url=_safe_next(next), status_code=303)
    _login_fails[ip].append(time.time())
    if len(_login_fails) > 256:
        # Sweep global: sin esto, cada IP distinta que falla una vez deja su
        # entrada para siempre (la poda por-key de _login_throttled sólo corre
        # si ESA ip vuelve a intentar) → crecimiento sin tope ante scans.
        now = time.time()
        for k in [k for k, ts in _login_fails.items()
                  if not ts or now - ts[-1] >= _LOGIN_WINDOW]:
            _login_fails.pop(k, None)
    return _render(request, "login.html", status=401, next=_safe_next(next),
                   error="Usuario o contraseña incorrectos.",
                   no_superuser=not auth.has_any_superuser())


@router.get("/logout")
async def logout(request: Request) -> RedirectResponse:
    request.session.clear()
    return RedirectResponse(url="/login", status_code=303)


@router.get("/forgot", response_class=HTMLResponse)
async def forgot_page(request: Request) -> HTMLResponse:
    return _render(request, "forgot.html", sent=False, error=None,
                   smtp_ok=mailer.is_configured())


@router.post("/forgot", response_class=HTMLResponse)
async def forgot_submit(request: Request, identifier: str = Form(...)) -> HTMLResponse:
    """Acepta usuario o email. No revela si existe (respuesta uniforme). Si hay
    match y SMTP configurado, manda el link de reset en un threadpool."""
    # Throttle: /forgot es público y dispara SMTP + trabajo en el executor. Sin
    # tope es un vector de DoS (mail-bombing de un usuario conocido, saturar el
    # threadpool) y de enumeración por volumen. Misma respuesta uniforme al pasar
    # el tope (no revela nada).
    _fk = f"forgot:{_client_ip(request)}"
    if not _login_throttled(_fk):
        _login_fails[_fk].append(time.time())
        ident = (identifier or "").strip()
        username = ident.lower()
        if not auth.get_user(username):
            username = auth.find_user_by_email(ident) or ""
        if username:
            token = auth.make_reset_token(username, ttl_seconds=3600)
            base = _base_url(request)
            link = f"{base}/reset?token={token}"
            user = auth.get_user(username)
            to = (user or {}).get("email") or ""
            body = ("Recibimos un pedido para restablecer tu contraseña de la Calculadora "
                    f"de Bonos.\n\nEntrá a este link (vence en 1 hora):\n{link}\n\n"
                    "Si no fuiste vos, ignorá este mail.")
            if to and mailer.is_configured():
                # Fire-and-forget en el threadpool: NO se hace `await`. Esperar
                # el envío SMTP (0,5-3 s) haría que el tiempo de respuesta
                # delate qué identificadores existen (los que no matchean
                # responden al instante) → oracle de enumeración que anula la
                # respuesta uniforme. Sin await, el tiempo es constante.
                asyncio.get_running_loop().run_in_executor(
                    None, mailer.send, to, "Restablecer contraseña · Calculadora de Bonos", body)
    # respuesta uniforme (no filtra existencia de usuarios)
    return _render(request, "forgot.html", sent=True, error=None, smtp_ok=mailer.is_configured())


@router.get("/reset", response_class=HTMLResponse)
async def reset_page(request: Request, token: str = "") -> HTMLResponse:
    user = auth.check_reset_token(token)
    if not user:
        return _render(request, "reset.html", token="", valid=False, error=None, done=False)
    return _render(request, "reset.html", token=token, valid=True, error=None, done=False, username=user)


@router.post("/reset", response_class=HTMLResponse)
async def reset_submit(request: Request, token: str = Form(...),
                       password: str = Form(...), password2: str = Form("")) -> HTMLResponse:
    user = auth.check_reset_token(token)
    if not user:
        return _render(request, "reset.html", token="", valid=False, error=None, done=False)
    if password != password2:
        return _render(request, "reset.html", token=token, valid=True, done=False,
                       username=user, error="Las contraseñas no coinciden.")
    try:
        # PBKDF2 (200k iteraciones, ~50 ms GIL-bound) + fsync del store: al
        # threadpool, igual que el login — en el event loop congelaba los
        # paneles live de todos mientras se re-hasheaba. `reset_with_token`
        # re-valida el token y cambia la clave bajo el MISMO lock: dos POST
        # simultáneos con el mismo token no pueden cambiarla dos veces.
        await asyncio.get_running_loop().run_in_executor(None, auth.reset_with_token, token, password)
    except auth.AuthError as exc:
        if "enlace" in str(exc):                   # token consumido en el medio
            return _render(request, "reset.html", token="", valid=False, error=None, done=False)
        return _render(request, "reset.html", token=token, valid=True, done=False,
                       username=user, error=str(exc))
    return _render(request, "reset.html", token="", valid=False, done=True, error=None)


def _base_url(request: Request) -> str:
    """Base del link de reset que viaja por MAIL. Con `APP_BASE_URL` manda la
    config. Sin ella NO se usa el header Host a ciegas (lo elige el cliente:
    un POST a /forgot con `Host: sitio-ajeno` hacía que la víctima recibiera
    un link válido apuntando a ese sitio, que se quedaba con el token —
    revisión 09/12): el Host vale sólo si es ESTA máquina (loopback o su IP de
    LAN); si no, el link se arma con la IP de LAN y el puerto del server."""
    import os

    from backend.config import settings
    if settings.app_base_url:
        return settings.app_base_url.rstrip("/")
    from backend.routes.excel import lan_ip
    propia = lan_ip()
    mias = {"localhost", "127.0.0.1", "::1"} | ({propia} if propia else set())
    host = (request.url.hostname or "").lower()
    if host in mias:
        return str(request.base_url).rstrip("/")
    puerto = os.environ.get("PORT") or (str(request.url.port) if request.url.port else "8000")
    if not puerto.isdigit():
        puerto = "8000"
    return f"{request.url.scheme if request.url.scheme in ('http', 'https') else 'http'}://{propia or '127.0.0.1'}:{puerto}"
