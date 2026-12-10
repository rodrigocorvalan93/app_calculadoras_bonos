"""Puente HTTPS local del add-in de Excel — TLS sin tocar el uvicorn http.

Office exige https para el runtime de funciones custom: sobre http el
taskpane funciona pero el runtime de las celdas =OMS.* no arranca (queda
"Se está iniciando el runtime de los complementos…" y #N/D). Pasar TODO el
server a TLS rompería los bookmarks http y el flujo LAN actual, así que en
su lugar un listener TLS mínimo (asyncio puro, mismo proceso) acepta en
`tls_port` y pipea cada conexión al uvicorn http local.

Del stream sólo se reescribe el HEAD del PRIMER request de cada conexión:

  · pisa `X-Forwarded-Proto: https` y `X-Forwarded-For: 127.0.0.1`
    (descartando los que vengan del cliente — nadie spoofea el scheme).
    uvicorn confía proxy-headers desde 127.0.0.1 por default, así que la
    app ve `request.url.scheme == "https"` y el manifest del add-in sale
    con base https sin tocar nada más.
  · fuerza `Connection: close` → una respuesta por conexión. Así NUNCA hay
    que parsear el framing de las respuestas ni de requests siguientes
    (el cliente reabre; en loopback el handshake extra es despreciable
    para el tráfico del add-in: 1 seq/s + snapshots + calc puntuales).

El body del request y toda la respuesta se pipean crudos hasta EOF. NO es
un reverse proxy general — es el mínimo para que Office hable TLS con la
app local. Certs: backend/tools/https_local.py (el .bat los genera).
"""
from __future__ import annotations

import asyncio
import logging
import ssl
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, Optional, Tuple

from backend.config import REPO_ROOT, settings
from backend.tools.https_local import CA_CERT, LEAF_CERT, LEAF_KEY

logger = logging.getLogger("backend.tls")

_MAX_HEAD = 64 * 1024          # head más grande → conexión cerrada (nada legal mide eso)
_HEAD_TIMEOUT = 15.0           # segundos para recibir el head completo
_CHUNK = 65536
_PIPE_TIMEOUT = 120.0          # techo TOTAL de una conexión (1 request por conexión)
_MAX_CONNS = 64                # conexiones concurrentes (anti fuga de FDs/tasks)
# Diagnóstico del add-in (18/11, "las celdas quedan ocupadas"): un request de
# /excel/* sano dura milisegundos. Si tarda `_LENTO_S` o más, termina en 502 /
# 503 o toca el techo del pipe, queda UNA línea (throttle por motivo + ruta)
# con la ruta SIN query (el manifest per-usuario lleva ?token=).
_LENTO_S = 5.0
_AVISO_CADA_S = 10.0
_avisos: "dict[tuple, float]" = {}


def _ruta(head: bytes) -> str:
    """'POST /excel/v1/calc' del head, sin query y sólo ASCII imprimible."""
    try:
        linea = head.split(b"\r\n", 1)[0].decode("latin-1")
        partes = linea.split(" ")
        metodo, destino = partes[0], (partes[1] if len(partes) > 1 else "")
        txt = metodo[:8] + " " + destino.split("?", 1)[0][:80]
        return "".join(ch if " " <= ch <= "~" else "·" for ch in txt)
    except Exception:  # noqa: BLE001
        return "?"


def _avisar(motivo: str, ruta: str, detalle: str) -> None:
    if "/excel/" not in ruta:          # la web por https (SSE, descargas) puede durar: no es el add-in
        return
    ahora = time.monotonic()
    clave = (motivo, ruta)
    ultimo = _avisos.get(clave)
    if ultimo is not None and ahora - ultimo < _AVISO_CADA_S:
        return
    if len(_avisos) > 256:
        _avisos.clear()
    _avisos[clave] = ahora
    logger.warning("[tls] %s: %s — %s", motivo, ruta, detalle)

# Headers que el puente PISA (los del cliente se descartan): forwarded* para
# que nadie inyecte scheme/ip, connection para forzar el modelo 1-request.
_STRIP = (b"x-forwarded-proto:", b"x-forwarded-for:", b"x-forwarded-host:",
          b"forwarded:", b"connection:", b"proxy-connection:", b"keep-alive:")
_INJECT = (b"X-Forwarded-Proto: https\r\n"
           b"X-Forwarded-For: 127.0.0.1\r\n"
           b"Connection: close\r\n")


def cert_dir() -> Path:
    return Path(settings.tls_cert_dir) if settings.tls_cert_dir else REPO_ROOT / "certs"


def ca_cert_path() -> Path:
    """Certificado (público) de la CA local — lo sirve /excel/ca.crt para
    confiar el https del puente en otra compu de la mesa."""
    return cert_dir() / CA_CERT


def _rewrite_head(head: bytes) -> Optional[bytes]:
    """Reescribe el head de un request http/1.x: descarta hop-headers y
    forwarded* del cliente e inyecta los nuestros. None si no parece HTTP."""
    sep = head.find(b"\r\n")
    if sep <= 0:
        return None
    request_line, resto = head[:sep], head[sep + 2:]
    # request-line mínima: METHOD SP TARGET SP HTTP/…
    if b" HTTP/" not in request_line or request_line.count(b" ") < 2:
        return None
    # LF PELADO dentro de los headers → rechazo de plano: h11/uvicorn cortan
    # líneas también en \n, así que "X-Junk: a\nX-Forwarded-For: 8.8.8.8"
    # sobrevivía al strip como UNA línea inocua nuestra y llegaba como DOS
    # headers al parser de la app — smuggling del X-Forwarded-* que este
    # puente existe para pisar. Ningún cliente legítimo manda LF sin CR.
    if b"\n" in resto.replace(b"\r\n", b""):
        return None
    keep = []
    for line in resto.split(b"\r\n"):
        if not line:
            continue
        if line.lstrip().lower().startswith(_STRIP):
            continue
        keep.append(line)
    return request_line + b"\r\n" + b"\r\n".join(keep) + (b"\r\n" if keep else b"") + _INJECT + b"\r\n"


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(_CHUNK)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (OSError, asyncio.CancelledError):
        pass
    try:
        writer.write_eof()
    except (OSError, RuntimeError):
        pass


# ── Saludos TLS: intentados vs completos (09/12) ─────────────────────────────
# asyncio traga EN SILENCIO un saludo TLS que falla (`ssl.SSLError` es un
# OSError: ni log ni callback): un Excel que no confía en el certificado de
# esta PC, o que entra con un host que el certificado no cubre, nunca llega a
# `_handle` y el server no decía nada — celdas en #¡OCUPADO! con el log limpio
# (desk 09/12). El `sni_callback` corre con CADA ClientHello y `_handle` sólo
# con el saludo completo: la diferencia son los fallidos. Costo: un append.
_SALUDOS: Deque[Tuple[float, str]] = deque(maxlen=512)      # (cuándo, host que pidió el cliente)
_COMPLETOS: Deque[float] = deque(maxlen=512)
_EN_CURSO_S = 5.0            # un saludo más nuevo que esto puede estar en curso: no cuenta como fallido


def _nota_saludo(_sslobj, servername, _ctx) -> None:  # noqa: ANN001 — firma de ssl.sni_callback
    try:
        _SALUDOS.append((time.time(), str(servername or "")))
    except Exception:  # noqa: BLE001 — la telemetría jamás corta un saludo
        pass
    return None


def saludos(ventana_s: float = 600.0, ahora: Optional[float] = None) -> Dict[str, Any]:
    """Saludos TLS de los últimos `ventana_s`: {intentados, completos,
    fallidos, hosts (los que pidieron los clientes), ultimo_ok (epoch | None)}."""
    now = time.time() if ahora is None else ahora
    desde = now - ventana_s
    hechos = [(t, h) for t, h in list(_SALUDOS) if desde <= t <= now - _EN_CURSO_S]
    ok = [t for t in list(_COMPLETOS) if t >= desde]
    return {"intentados": len(hechos), "completos": len(ok),
            "fallidos": max(0, len(hechos) - len(ok)),
            "hosts": sorted({h for _t, h in hechos if h}),
            "ultimo_ok": (max(_COMPLETOS) if _COMPLETOS else None)}


_cert_memo: Dict[str, Any] = {}


def cert_info() -> Optional[Dict[str, Any]]:
    """{vence (date), dias (que le quedan), hosts (SAN)} del certificado del
    puente, o None si no hay / no se puede leer. Memo por mtime del archivo."""
    path = cert_dir() / LEAF_CERT
    try:
        firma = (str(path), path.stat().st_mtime_ns)
    except OSError:
        return None
    if _cert_memo.get("firma") != firma:
        info: Optional[Dict[str, Any]] = None
        try:
            import datetime as dt

            from cryptography import x509

            cert = x509.load_pem_x509_certificate(path.read_bytes())
            vence = getattr(cert, "not_valid_after_utc", None)
            if vence is None:
                vence = cert.not_valid_after.replace(tzinfo=dt.timezone.utc)
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            hosts = [str(v) for v in san.get_values_for_type(x509.DNSName)]
            hosts += [str(v) for v in san.get_values_for_type(x509.IPAddress)]
            info = {"vence": vence.date(), "hosts": hosts}
        except Exception:  # noqa: BLE001 — cert ilegible: sin datos, no un error de la página
            info = None
        _cert_memo.update(firma=firma, info=info)
    info = _cert_memo.get("info")
    if not info:
        return None
    import datetime as dt

    return {**info, "dias": (info["vence"] - dt.datetime.now(dt.timezone.utc).date()).days}


class TlsBridge:
    def __init__(self, certfile: Path, keyfile: Path, host: str, port: int,
                 target_host: str, target_port: int) -> None:
        self.certfile, self.keyfile = certfile, keyfile
        self.host, self.port = host, port
        self.target_host, self.target_port = target_host, target_port
        self._server: Optional[asyncio.base_events.Server] = None
        # Conexiones en vuelo: stop() las cancela explícitamente. Sin esto, el
        # shutdown (p.ej. el auto-reload al tocar especies.py) destruía los
        # tasks pendientes y asyncio ensuciaba el log con "Task was destroyed
        # but it is pending!" por cada add-in conectado.
        self._tasks: "set[asyncio.Task]" = set()
        # Tope de conexiones concurrentes: sin él, un cliente que abre TLS y
        # deja de leer retenía 2 sockets + 2 tasks por conexión PARA SIEMPRE
        # (el pump no tenía timeout) — repetido, agotaba FDs del proceso que
        # cursa órdenes. 64 sobra para una mesa (1 request por conexión).
        self._sem = asyncio.Semaphore(_MAX_CONNS)

    async def start(self) -> None:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(self.certfile), str(self.keyfile))
        ctx.sni_callback = _nota_saludo           # cuenta los saludos intentados (ver `saludos`)
        self._server = await asyncio.start_server(
            self._handle, self.host, self.port, ssl=ctx, limit=_MAX_HEAD + _CHUNK)
        logger.info("[tls] puente HTTPS del add-in en https://localhost:%s → http://%s:%s "
                    "(manifest: https://localhost:%s/excel/manifest.xml)",
                    self.port, self.target_host, self.target_port, self.port)

    async def stop(self) -> None:
        # Orden CRÍTICO: cerrar el listener y CANCELAR los handlers antes de
        # esperar nada. En Python ≥3.12 Server.wait_closed() espera a que
        # TODAS las conexiones terminen — acá se esperaba primero y se
        # cancelaba después, así que con un add-in conectado (p.ej. un webview
        # suspendido por Office a mitad de respuesta, cuyo pump no tiene
        # timeout) el shutdown deadlockeaba… y el auto-reload de uvicorn, que
        # espera al proceso viejo SIN timeout, nunca volvía a levantar la app.
        if self._server:
            self._server.close()
        for t in list(self._tasks):
            t.cancel()
        # Drenar ACOTADO: el shutdown del reload no puede quedar rehén de una
        # conexión que no coopere con la cancelación.
        if self._tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*self._tasks, return_exceptions=True), 3.0)
            except asyncio.TimeoutError:
                logger.warning("[tls] conexiones sin drenar tras 3s; sigo el shutdown")
        if self._server:
            try:
                await asyncio.wait_for(self._server.wait_closed(), 2.0)
            except asyncio.TimeoutError:
                pass
            self._server = None

    async def _handle(self, cr: asyncio.StreamReader, cw: asyncio.StreamWriter) -> None:
        _COMPLETOS.append(time.time())            # llegar acá = saludo TLS completo
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        tw: Optional[asyncio.StreamWriter] = None
        if self._sem.locked():
            # Lleno: rechazo inmediato en vez de encolar (el add-in reintenta
            # solo al próximo poll; encolar sólo alargaría la degradación).
            _avisar("503", "* /excel/", f"puente lleno: {_MAX_CONNS} conexiones abiertas a la vez")
            try:
                cw.write(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n"
                         b"Content-Length: 0\r\n\r\n")
                await cw.drain()
            except OSError:
                pass
            finally:
                if task is not None:
                    self._tasks.discard(task)
                try:
                    cw.close()
                except (OSError, RuntimeError):
                    pass
            return
        async with self._sem:
            await self._handle_inner(cr, cw, tw, task)

    async def _handle_inner(self, cr, cw, tw, task) -> None:  # noqa: ANN001
        try:
            try:
                head = await asyncio.wait_for(cr.readuntil(b"\r\n\r\n"), _HEAD_TIMEOUT)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError,
                    asyncio.TimeoutError, OSError):
                return
            nuevo = _rewrite_head(head)
            if nuevo is None:
                return
            ruta, t0 = _ruta(head), time.monotonic()
            try:
                tr, tw = await asyncio.open_connection(self.target_host, self.target_port)
            except OSError as exc:
                _avisar("502", ruta, f"no pude conectar con la app en {self.target_host}:"
                                     f"{self.target_port} ({type(exc).__name__})")
                cw.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n"
                         b"Content-Length: 0\r\n\r\n")
                await cw.drain()
                return
            tw.write(nuevo)
            await tw.drain()
            # cliente→app (body del request, si hay) corre aparte; la conexión
            # vive hasta que la app termina su respuesta (Connection: close ⇒
            # EOF del lado app marca el final).
            c2t = asyncio.ensure_future(_pump(cr, tw))
            try:
                # Timeout TOTAL del pipe: un cliente que deja de leer bloqueaba
                # cw.drain() para siempre (socket + task retenidos). Los
                # requests del add-in son cortos (1 por conexión); 120 s sobra.
                await asyncio.wait_for(_pump(tr, cw), _PIPE_TIMEOUT)
            except asyncio.TimeoutError:
                _avisar("corte", ruta, f"la conexión superó {_PIPE_TIMEOUT:.0f} s y se cerró")
            else:
                dur = time.monotonic() - t0
                if dur >= _LENTO_S:
                    _avisar("lento", ruta, f"{dur:.1f} s entre el pedido y el fin de la respuesta")
            finally:
                c2t.cancel()
                try:
                    await c2t          # drenado: sin task pendiente al cerrar el loop
                except (Exception, asyncio.CancelledError):
                    pass
        except (ConnectionError, ssl.SSLError):
            pass  # handshake fallido / cliente cortó: ruido normal, sin log
        except Exception:  # noqa: BLE001 — nunca tirar el server por una conexión
            logger.debug("[tls] conexión con error", exc_info=True)
        finally:
            if task is not None:
                self._tasks.discard(task)
            for w in (tw, cw):
                if w is not None:
                    try:
                        w.close()
                    except (OSError, RuntimeError):
                        pass


_bridge: Optional[TlsBridge] = None


def active_port() -> Optional[int]:
    """Puerto del puente si está corriendo (para la tarjeta de /admin)."""
    return _bridge.port if _bridge and _bridge._server else None


async def start_from_settings() -> Optional[TlsBridge]:
    """Arranca el puente si está habilitado y los certs existen. Failure-silent:
    sin certs (o puerto tomado) la app sigue en http puro, con un log claro."""
    global _bridge
    if not settings.tls_bridge:
        return None
    cert, key = cert_dir() / LEAF_CERT, cert_dir() / LEAF_KEY
    if not cert.exists() or not key.exists():
        logger.info("[tls] sin certs en %s — el add-in de Excel queda en http y las "
                    "funciones =OMS.* NO arrancan (correr: python -m backend.tools.https_local)",
                    cert_dir())
        return None
    bridge = TlsBridge(cert, key, settings.tls_bridge_host, settings.tls_port,
                       "127.0.0.1", settings.tls_target_port)
    try:
        await bridge.start()
    except OSError as e:
        logger.warning("[tls] no pude escuchar en %s:%s (%s) — sigo sin https",
                       settings.tls_bridge_host, settings.tls_port, e)
        return None
    _bridge = bridge
    return bridge


async def stop() -> None:
    global _bridge
    if _bridge:
        await _bridge.stop()
        _bridge = None
