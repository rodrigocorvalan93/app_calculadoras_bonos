"""Panel de administración (sólo superuser) — CRUD de usuarios y config de las
pestañas visibles por rol.

El acceso a /admin ya lo restringe el middleware al superuser; acá igual se
revalida de forma defensiva. Las mutaciones re-renderizan la página con un
mensaje de resultado (sin htmx: es un panel de baja frecuencia).
"""
from __future__ import annotations

import asyncio
import os
from typing import Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from backend.config import settings
from backend.services import auth

router = APIRouter(prefix="/admin", tags=["admin"])


def _guard(request: Request) -> bool:
    u = getattr(request.state, "user", None)
    return bool(u and u.get("role") == "superuser")


def _excel_bases(request: Request) -> dict:
    """Bases para instalar el add-in. Topología de la mesa: CADA UNO corre la
    app en su notebook → el manifest tiene que apuntar a `localhost`, así el
    add-in de cada compu pega contra SU instancia y el mismo archivo sirve en
    todas. OJO: Office sólo tolera http en el TASKPANE — el runtime de las
    funciones =OMS.* exige HTTPS (por http queda "iniciando el runtime…" y
    las celdas en #N/D). Con el puente TLS activo, la base local es la https
    (la única con la que las celdas andan); sin puente se cae a http con
    aviso en la tarjeta. La IP LAN queda para un server centralizado."""
    from backend.routes import excel as excel_routes
    from backend.services import tls_bridge

    tls_port = tls_bridge.active_port()
    ip = excel_routes.lan_ip()
    if tls_port:
        # La IP https sólo sirve si el puente escucha fuera de loopback (flujo
        # server centralizado: TLS_BRIDGE_HOST=0.0.0.0 + CA confiada en cada PC).
        ip_base = f"https://{ip}:{tls_port}" if ip and settings.tls_bridge_host not in (
            "127.0.0.1", "localhost", "::1") else None
        return {"local": f"https://localhost:{tls_port}", "ip": ip_base, "tls": True}
    port = request.url.port
    suf = f":{port}" if port else ""
    scheme = request.url.scheme
    return {"local": f"{scheme}://localhost{suf}",
            "ip": f"{scheme}://{ip}{suf}" if ip else None,
            "tls": scheme == "https"}


def _ctx(request: Request, msg: Optional[str] = None, error: Optional[str] = None) -> HTMLResponse:
    from backend.services import positions

    rt = auth.role_tabs()
    # Las tabs superuser-only (Alertas) no se ofrecen como checkbox: aunque se
    # tildaran, el middleware las corta con 403 — sería un link muerto.
    # Inicio (ALWAYS_TABS) tampoco: la ve todo rol, siempre.
    tabs = [{"key": k, "label": lbl} for k, lbl, _ in auth.TABS
            if k not in auth._SUPERUSER_ONLY_TABS and k not in auth.ALWAYS_TABS]
    rf = auth.role_features()
    return request.app.state.templates.TemplateResponse(
        request, "admin.html",
        {"users": auth.list_users(), "roles": auth.ROLES, "role_labels": auth.ROLE_LABELS,
         "tabs": tabs, "role_tabs": {r: set(rt.get(r, [])) for r in ("premium", "basico")},
         "features": [{"key": k, "label": lbl} for k, lbl in auth.FEATURES],
         "role_features": {r: set(rf.get(r, [])) for r in ("premium", "basico")},
         # Todos los fondos cargados (vista superuser) — para el editor de
         # visibilidad por usuario. [] si no hay carteras: la tarjeta lo avisa.
         # is_loaded(): sólo si el cache YA está (el warmup lo puebla al boot)
         # — nunca leer Excel acá adentro, que esto corre en el event loop.
         "fondos_all": positions.fondos() if positions.is_loaded() else [],
         "fondos_fuentes": positions.fuentes() if positions.is_loaded() else [],
         # el viejo Galileo_Composicion.xlsx sigue en la carpeta (no se lee)
         "galileo_viejo": bool(positions.is_loaded() and positions.status().get("galileo_viejo")),
         "excel_bases": _excel_bases(request),
         "msg": msg, "error": error},
    )


@router.get("", response_class=HTMLResponse)
async def admin_page(request: Request) -> HTMLResponse:
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    return _ctx(request)


@router.post("/users", response_class=HTMLResponse)
async def create_user(request: Request, username: str = Form(...), password: str = Form(...),
                      role: str = Form("basico"), email: str = Form("")) -> HTMLResponse:
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    try:
        # PBKDF2 (~50 ms GIL-bound) + fsync → threadpool, como el login.
        await asyncio.get_running_loop().run_in_executor(
            None, auth.create_user, username, password, role, email)
        return _ctx(request, msg=f"Usuario '{username.strip().lower()}' creado.")
    except auth.AuthError as exc:
        return _ctx(request, error=str(exc))


@router.post("/users/password", response_class=HTMLResponse)
async def reset_password(request: Request, username: str = Form(...), password: str = Form(...)) -> HTMLResponse:
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    try:
        # PBKDF2 (~50 ms GIL-bound) + fsync → threadpool, como el login.
        await asyncio.get_running_loop().run_in_executor(
            None, auth.set_password, username, password)
        _refrescar_sv_propia(request, username)
        return _ctx(request, msg=f"Contraseña de '{username}' actualizada "
                                 "(sus otras sesiones web quedaron cerradas).")
    except auth.AuthError as exc:
        return _ctx(request, error=str(exc))


def _refrescar_sv_propia(request: Request, username: str) -> None:
    """Si el superuser cambió SU propia clave / cerró SUS sesiones, esta
    sesión sigue viva: se le carga la versión nueva a la cookie."""
    me = (getattr(request.state, "user", None) or {}).get("username")
    if me and me == (username or "").strip().lower():
        try:
            request.session["sv"] = auth.session_version(username)
            request.session["uid"] = auth.session_uid(username)
        except Exception:  # noqa: BLE001 — sin sesión (auth apagado): nada que refrescar
            pass


@router.post("/users/sesiones", response_class=HTMLResponse)
async def cerrar_sesiones(request: Request, username: str = Form(...)) -> HTMLResponse:
    """Invalida todas las sesiones web del usuario (cookie robada, PC
    compartida, baja de un colaborador sin borrar el usuario). El token de
    Excel NO cambia: para eso está regenerar el token."""
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    try:
        await asyncio.get_running_loop().run_in_executor(None, auth.bump_session_version, username)
        _refrescar_sv_propia(request, username)
        return _ctx(request, msg=f"Sesiones web de '{username}' cerradas (Excel sigue).")
    except auth.AuthError as exc:
        return _ctx(request, error=str(exc))


@router.post("/users/role", response_class=HTMLResponse)
async def update_role(request: Request, username: str = Form(...), role: str = Form(...)) -> HTMLResponse:
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    try:
        auth.update_user(username, role=role)
        return _ctx(request, msg=f"Rol de '{username}' → {role}.")
    except auth.AuthError as exc:
        return _ctx(request, error=str(exc))


@router.post("/users/delete", response_class=HTMLResponse)
async def delete_user(request: Request, username: str = Form(...)) -> HTMLResponse:
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    # no permitir auto-borrado del superuser logueado
    me = request.state.user["username"]
    if username.strip().lower() == me:
        return _ctx(request, error="No podés borrar tu propio usuario logueado.")
    try:
        auth.delete_user(username)
        return _ctx(request, msg=f"Usuario '{username}' borrado.")
    except auth.AuthError as exc:
        return _ctx(request, error=str(exc))


@router.post("/users/excel", response_class=HTMLResponse)
async def set_excel(request: Request, username: str = Form(...), enabled: str = Form("0")) -> HTMLResponse:
    """Habilita/corta el acceso del add-in de Excel para un usuario (token por
    usuario; cortar invalida el token al instante sin borrarlo)."""
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    try:
        on = enabled == "1"
        auth.set_excel_access(username, on)
        verbo = "habilitado" if on else "cortado"
        return _ctx(request, msg=f"Acceso Excel {verbo} para '{username.strip().lower()}'.")
    except auth.AuthError as exc:
        return _ctx(request, error=str(exc))


@router.post("/users/excel/regen", response_class=HTMLResponse)
async def regen_excel(request: Request, username: str = Form(...)) -> HTMLResponse:
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    try:
        auth.regen_excel_token(username)
        return _ctx(request, msg=f"Token de Excel de '{username.strip().lower()}' regenerado "
                                 "(el anterior dejó de valer).")
    except auth.AuthError as exc:
        return _ctx(request, error=str(exc))


@router.post("/users/fondos", response_class=HTMLResponse)
async def set_fondos(request: Request) -> HTMLResponse:
    """Fondos visibles del usuario (tenencias): checkbox `todos` (default) o
    allowlist de `cod` (multi). Lista vacía = no ve ninguna cartera. El filtro
    lo aplican los providers server-side (services.positions) en Posiciones /
    Matriz / YAS / Comparador / Curvas."""
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    form = await request.form()
    username = str(form.get("username") or "")
    try:
        if form.get("todos"):
            auth.set_visible_fondos(username, None)
            return _ctx(request, msg=f"'{username.strip().lower()}' ve todos los fondos.")
        cods = [int(c) for c in form.getlist("cod")]
        auth.set_visible_fondos(username, cods)
        n = len(cods)
        det = f"{n} fondo{'s' if n != 1 else ''}" if n else "NINGÚN fondo"
        return _ctx(request, msg=f"'{username.strip().lower()}' ahora ve {det}.")
    except (auth.AuthError, ValueError) as exc:
        return _ctx(request, error=str(exc))


@router.post("/tabs", response_class=HTMLResponse)
async def set_tabs(request: Request) -> HTMLResponse:
    """Guarda las pestañas visibles por rol. El form manda checkboxes
    `tab_<role>_<key>`; leemos todos y reconstruimos cada set."""
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    form = await request.form()
    try:
        for role in ("premium", "basico"):
            prefix = f"tab_{role}_"
            keys = [k[len(prefix):] for k in form if k.startswith(prefix)]
            auth.set_role_tabs(role, keys)
        return _ctx(request, msg="Permisos de pestañas actualizados.")
    except auth.AuthError as exc:
        return _ctx(request, error=str(exc))


@router.post("/features", response_class=HTMLResponse)
async def set_features(request: Request) -> HTMLResponse:
    """Features (paneles opcionales) por rol — checkboxes `feat_<role>_<key>`,
    mismo esquema que /admin/tabs. El superuser las tiene todas siempre."""
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    form = await request.form()
    try:
        for role in ("premium", "basico"):
            prefix = f"feat_{role}_"
            keys = [k[len(prefix):] for k in form if k.startswith(prefix)]
            auth.set_role_features(role, keys)
        return _ctx(request, msg="Features por rol actualizadas.")
    except auth.AuthError as exc:
        return _ctx(request, error=str(exc))


# ── Salud de datos + errores recientes (tarjeta on-demand, superuser) ────────
def _sec(fn) -> dict:
    """Sección best-effort: la tarjeta de salud NUNCA tira — un servicio roto
    muestra su error como dato. Valores compuestos se resumen (tipo[len])."""
    try:
        d = fn() or {}
        if not isinstance(d, dict):
            return {"valor": d}
        out = {}
        for k, v in d.items():
            if isinstance(v, (str, int, float, bool)) or v is None:
                out[str(k)] = v
            else:
                try:
                    out[str(k)] = f"{type(v).__name__}[{len(v)}]"
                except TypeError:
                    out[str(k)] = type(v).__name__
        return out
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)[:140]}


@router.get("/especies-faltantes", response_class=HTMLResponse)
async def admin_especies_faltantes(request: Request) -> HTMLResponse:
    """Reporte del panel de control: tickers de las carteras que FALTAN en
    la base — bonos sin ficha en especies.py (candidatos al flujo de carga de
    bonos) o tickers que la app no conoce. On-demand al abrir /admin: cero
    costo en el hot path; el cómputo (sets en memoria) corre en el pool."""
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    from backend.routes import posiciones as P
    from backend.services import positions as pos

    def _build():
        rep = pos.especies_faltantes()
        # qué pulir en Delta - Especies para que Posiciones clasifique por dato
        # (Ajuste/Tasa/Subclase) y no por la descripción — misma tarjeta
        try:
            rep["clasif"] = P.reporte_clasificacion()
        except Exception:  # noqa: BLE001 — el reporte de fichas sale igual
            import logging
            logging.getLogger("backend.admin").exception("[admin] reporte de clasificación de Posiciones falló")
            rep["clasif"] = None
        return rep

    loop = asyncio.get_running_loop()
    rep = await loop.run_in_executor(None, _build)
    return request.app.state.templates.TemplateResponse(
        request, "partials/admin_especies_faltantes.html", {"rep": rep})


# ── Copias en conflicto / archivos viejos (superuser, on-demand) ────────────
def _copias_ctx(request: Request, *, revisar: bool, msg: Optional[str] = None,
                error: Optional[str] = None) -> dict:
    """GET: listdir + stat y lo ya revisado (cache por mtime/tamaño); Revisar:
    lee cada copia y la compara con su principal. Siempre en el pool."""
    from backend.services import copias
    entradas = copias.analizar(solo_cache=not revisar)
    grupos = copias.agrupar(entradas)
    return {"grupos": grupos, "carpetas": copias.carpetas(), "n_copias": len(entradas),
            "n_inutiles": sum(1 for e in entradas if e.get("aporta") is False),
            "analizado": revisar or all(e.get("veredicto") for e in entradas),
            "msg": msg, "error": error}


async def _copias_render(request: Request, **kw) -> HTMLResponse:
    ctx = await asyncio.get_running_loop().run_in_executor(None, lambda: _copias_ctx(request, **kw))
    return request.app.state.templates.TemplateResponse(request, "partials/admin_copias.html", ctx)


def _quien(request: Request) -> str:
    return str((getattr(request.state, "user", None) or {}).get("username") or "superuser")


@router.get("/copias", response_class=HTMLResponse)
async def admin_copias(request: Request) -> HTMLResponse:
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    return await _copias_render(request, revisar=False)


@router.post("/copias/revisar", response_class=HTMLResponse)
async def admin_copias_revisar(request: Request) -> HTMLResponse:
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    return await _copias_render(request, revisar=True)


@router.post("/copias/borrar", response_class=HTMLResponse)
async def admin_copias_borrar(request: Request, path: str = Form(...)) -> HTMLResponse:
    """Borra UNA copia (re-validada en el momento: adentro de una carpeta
    escaneada y clasificada como copia — nunca un principal)."""
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    from backend.services import copias
    r = await asyncio.get_running_loop().run_in_executor(None, copias.borrar, path, _quien(request))
    if r.get("ok"):
        return await _copias_render(request, revisar=True, msg=f"✓ Borrado {r['nombre']} ({r['tipo']}).")
    return await _copias_render(request, revisar=True, error=f"No se borró: {r.get('error')}")


@router.post("/copias/borrar-inutiles", response_class=HTMLResponse)
async def admin_copias_borrar_inutiles(request: Request) -> HTMLResponse:
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    from backend.services import copias
    r = await asyncio.get_running_loop().run_in_executor(None, copias.borrar_inutiles, _quien(request))
    n = len(r["borradas"])
    msg = (f"✓ Borradas {n} copia{'s' if n != 1 else ''} que no aportaban ({copias.fmt_bytes(r['bytes'])}): "
           f"{', '.join(r['borradas'][:8])}{' …' if n > 8 else ''}" if n else "Nada para borrar.")
    err = "; ".join(r["errores"]) if r["errores"] else None
    return await _copias_render(request, revisar=True, msg=msg, error=err)


@router.post("/copias/incorporar", response_class=HTMLResponse)
async def admin_copias_incorporar(request: Request, path: str = Form(...)) -> HTMLResponse:
    """Las ruedas que SÓLO están en la copia pasan a su base (px/tasas, FX,
    acciones) por el camino de escritura de siempre."""
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    from backend.services import copias
    r = await asyncio.get_running_loop().run_in_executor(None, copias.incorporar, path, _quien(request))
    if r.get("ok"):
        det = f"{len(r['ruedas'])} rueda(s): {r['ruedas_fmt']}" if r.get("ruedas") else f"{r.get('filas')} filas nuevas"
        return await _copias_render(request, revisar=True,
                                    msg=f"✓ Incorporado a la base {r['tipo']} desde {os.path.basename(path)}: {det} "
                                        f"({r.get('filas')} filas; total {r.get('total_rows')}).")
    return await _copias_render(request, revisar=True, error=f"No se incorporó: {r.get('error')}")


@router.get("/salud", response_class=HTMLResponse)
async def admin_salud(request: Request) -> HTMLResponse:
    """Salud de datos en una tarjeta: feed WS, store, seq-cache (ahorro 304),
    pollers MAE/CAFCI, macro BCRA, warmup, OMS — más el ring de errores.
    On-demand (carga al abrir /admin + refresh cada 60 s con la página
    abierta): cero costo en el hot path. Todo el gather corre en el pool."""
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)

    def _gather():
        import os
        from datetime import datetime as _dt

        from backend import cache_seq
        from backend.services import (bond_universe, cafci_api, errores, historico,
                                      historico_writer, latido, mae as mae_svc,
                                      marketdata_store, oms)
        from backend.services.primary_ws import get_ws_client
        from backend.services.warmup import get_daemon

        ws = get_ws_client()
        st = marketdata_store.get_store()

        def _store():
            sy = st.symbols()
            q = 0
            for s_ in sy:
                snap = st.get(s_)
                if snap and (snap.last is not None or snap.bid is not None
                             or snap.offer is not None):
                    q += 1
            return {"seq": st.seq(), "símbolos": len(sy), "cotizando": q}

        def _bcra():
            h = historico.status()
            out = {"ok": h.get("loaded"), "series": h.get("n")}
            try:
                mt = os.path.getmtime(h.get("path") or "")
                out["backup"] = _dt.fromtimestamp(mt).strftime("%d/%m %H:%M")
            except (OSError, TypeError):
                pass
            return out

        def _cache():
            cs = dict(cache_seq.stats)
            tot = sum(cs.values())
            cs["ahorro 304"] = f"{(cs['hit_304'] + cs['miss_304']) / tot * 100:.0f}%" if tot else "—"
            return cs

        def _oms():
            kb = 0
            try:
                if os.path.isfile(oms._AUDIT_PATH):
                    kb = round(os.path.getsize(oms._AUDIT_PATH) / 1024)
            except OSError:
                pass
            return {"live": oms.is_live(), "kill": oms.kill_switch(), "audit_KB": kb}

        def _datos_nube():
            # Marcadores de OneDrive en Delta Bases / Carteras / CAFCI: pill roja
            # mientras falte algo esencial, con el remedio (04/11).
            from backend.services import datos_nube
            return datos_nube.status()

        def _news():
            # Qué medio responde y cuál no (y por qué): el desk veía sólo dos
            # fuentes en la marquesina y no había dónde mirarlo.
            from backend.services import news
            s = news.status()
            ok = [f"{f['fuente']} ({f['items']})" for f in s["fuentes"] if f["status"] in ("ok", "304")]
            mal = [f"{f['fuente']}: {f['status']}" for f in s["fuentes"]
                   if f["status"] not in ("ok", "304", "pendiente")]
            kb = sum(f["bytes"] for f in s["fuentes"]) / 1024
            return {"titulares": s["items"], "ciclo": s["ciclo"], "último ciclo KB": f"{kb:.0f}",
                    "ok": ", ".join(ok) or "—", "caídas": ", ".join(mal) or "ninguna"}

        secs = [
            ("Feed broker (WS)", _sec(lambda: {"auth": ws.authenticated,
                                               "vivo": ws.feed_alive, **(ws.stats() or {})})),
            ("Store de mercado", _sec(_store)),
            ("Seq-cache (render compartido)", _sec(_cache)),
            ("MAE (OTC)", _sec(mae_svc.status)),
            ("CAFCI API", _sec(cafci_api.status)),
            ("Macro BCRA", _sec(_bcra)),
            ("Base histórica px/tasas", _sec(historico_writer.estado)),
            ("Archivos de datos (OneDrive)", _sec(_datos_nube)),
            ("Universo + warmup", _sec(lambda: {"bonos": len(bond_universe.all_codes()),
                                                **(get_daemon().stats() or {})})),
            ("OMS", _sec(_oms)),
            ("Noticias (RSS)", _sec(_news)),
            # Latido (10/12): demora del event loop y último "sigo vivo" de cada tarea de fondo
            ("Servidor (demora del event loop)", _sec(latido.pills_loop)),
            ("Tareas de fondo (último latido)", _sec(latido.pills_tareas)),
        ]
        return secs, errores.ultimos(40)

    secs, errs = await asyncio.get_running_loop().run_in_executor(None, _gather)
    return request.app.state.templates.TemplateResponse(
        request, "partials/admin_salud.html", {"secs": secs, "errs": errs})


# ── Auditoría del OMS: visor filtrable + export CSV (superuser) ──────────────
_AUD_COLS = ("ts", "event", "live", "user", "code", "side", "qty", "price",
             "account", "motivo")


def _audit_filtrado(q: str, evento: str, n: int) -> list:
    import json as _json

    from backend.services import oms
    recs = oms.audit_tail(max(50, min(int(n or 300), 5000)))
    ql = (q or "").strip().lower()
    ev = (evento or "").strip().lower()
    out = []
    for r in recs:
        if not isinstance(r, dict):
            continue
        if ev and not str(r.get("event", "")).lower().startswith(ev):
            continue
        if ql and ql not in _json.dumps(r, ensure_ascii=False, default=str).lower():
            continue
        out.append(r)
    return out


@router.get("/auditoria", response_class=HTMLResponse)
async def admin_auditoria(request: Request, q: str = "", evento: str = "",
                          n: int = 300) -> HTMLResponse:
    """Visor del audit trail (oms_audit.jsonl): últimas n entradas, filtro por
    texto y por tipo de evento. Lee SOLO la cola del archivo (audit_tail) y en
    el pool — abrir la tarjeta no toca el event loop ni el hot path."""
    if not _guard(request):
        return HTMLResponse("<h1>403</h1>", status_code=403)
    recs = await asyncio.get_running_loop().run_in_executor(
        None, _audit_filtrado, q, evento, n)
    filas = []
    for r in recs:
        extra = {k: v for k, v in r.items() if k not in _AUD_COLS and k != "token"}
        filas.append({**{c: r.get(c) for c in _AUD_COLS},
                      "extra": " · ".join(f"{k}={v}" for k, v in list(extra.items())[:6])[:240]})
    return request.app.state.templates.TemplateResponse(
        request, "partials/admin_auditoria.html",
        {"filas": filas, "q": q, "evento": evento, "n": n})


@router.get("/auditoria.csv")
async def admin_auditoria_csv(request: Request, q: str = "", evento: str = "",
                              n: int = 2000):
    """Mismo filtro del visor, en CSV (separador ';' + BOM → Excel es-AR lo
    abre directo). Para compliance/backup puntual."""
    from fastapi.responses import Response as _Resp
    if not _guard(request):
        return _Resp("403", status_code=403)

    def _csv() -> str:
        import csv
        import io
        import json as _json
        recs = _audit_filtrado(q, evento, n)
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(list(_AUD_COLS) + ["extra"])
        for r in recs:
            extra = {k: v for k, v in r.items() if k not in _AUD_COLS}
            w.writerow([r.get(c, "") for c in _AUD_COLS]
                       + [_json.dumps(extra, ensure_ascii=False, default=str) if extra else ""])
        return buf.getvalue()

    text = await asyncio.get_running_loop().run_in_executor(None, _csv)
    from datetime import date as _date
    # BOM: Excel es-AR detecta UTF-8. OJO: el media_type va como argumento REAL
    # \u2014 una edici\u00f3n anterior lo dej\u00f3 pegado dentro de este comentario y el CSV
    # sal\u00eda SIN Content-Type (con nosniff, algunos clientes lo bajaban opaco).
    return _Resp("\ufeff" + text,
                 media_type="text/csv; charset=utf-8",
                 headers={"Content-Disposition":
                          f'attachment; filename="oms_audit_{_date.today():%Y%m%d}.csv"'})
