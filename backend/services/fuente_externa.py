"""Estado de una fuente externa que se sondea en un loop (MAE, SIOPEL…).

Log del desk, 15/12: con `api.mae.com.ar` rechazando la conexión, cada pedido
fallido dejaba un warning — 4 cada 20 s, 720 por hora. La terminal quedaba
ilegible, el ring de /admin (120 entradas) se llenaba en 10 minutos con el
mismo renglón y tapaba cualquier error de verdad, y `/salud` contaba cientos
de "avisos en la última hora".

`Fuente` deja UNA línea cuando la fuente deja de responder (con el motivo en
palabras), otra si el motivo cambia (a lo sumo cada `REPETIR_S`) y UNA cuando
vuelve, con cuánto estuvo caída. El resto de los fallos va a DEBUG. El estado
(`estado()`) es lo que leen `/salud` y /admin. Sin locks: cada fuente la
escribe un solo hilo (su poller) y los lectores sólo leen atributos.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

REPETIR_S = 300.0      # mínimo entre dos avisos de una fuente que sigue caída


def _corto(txt: str, n: int = 110) -> str:
    """La parte útil de un error de `requests`: lo de adentro del último
    "Caused by", sin el nombre de la clase repetido ni la URL entera."""
    t = " ".join(str(txt).split())
    if "Caused by " in t:
        t = t.rsplit("Caused by ", 1)[1]
    t = t.strip("()'\" ")
    return t if len(t) <= n else t[: n - 1] + "…"


def motivo_de(exc: BaseException) -> str:
    """El motivo de un pedido fallido, en una frase corta en castellano."""
    txt = str(exc)
    bajo = txt.lower()
    nombre = type(exc).__name__
    if "unrecognized_name" in bajo or "unrecognized name" in bajo:
        return "el servidor rechaza la conexión segura: no reconoce el nombre del sitio (TLS unrecognized_name)"
    if "certificate_verify_failed" in bajo or "certificate verify failed" in bajo:
        return "el certificado del servidor no se pudo validar"
    if "timeout" in nombre.lower() or "timed out" in bajo:
        return "no contestó a tiempo"
    if "getaddrinfo" in bajo or "name or service not known" in bajo or "nameresolution" in bajo \
            or "nodename nor servname" in bajo:
        return "no se pudo resolver el nombre del servidor (DNS o sin red)"
    if "ssl" in nombre.lower() or "ssl" in bajo:
        return f"falló la conexión segura (TLS): {_corto(txt)}"
    if "connection" in nombre.lower() or "connection" in bajo:
        return f"sin conexión: {_corto(txt)}"
    if isinstance(exc, ValueError):
        return f"respuesta ilegible: {_corto(txt, 80)}"
    return f"{nombre}: {_corto(txt)}"


def motivo_http(status: int) -> str:
    if status in (401, 403):
        return f"HTTP {status}: el servidor rechazó la clave (API key)"
    if status == 429:
        return "HTTP 429: demasiados pedidos"
    return f"HTTP {status}"


class Fuente:
    def __init__(self, logger: logging.Logger, tag: str, nombre: str, reintento: str = "se reintenta solo") -> None:
        self._log = logger
        self.tag = tag                 # prefijo del renglón: "[mae]"
        self.nombre = nombre           # cómo se la nombra en el aviso
        self.reintento = reintento
        self.reset()

    def reset(self) -> None:
        self._ok: Optional[bool] = None      # None = todavía no se probó
        self._motivo: Optional[str] = None
        self._desde = 0.0                    # cuándo empezó la racha de fallos
        self._fallos = 0
        self._ok_ts = 0.0
        self._avisado = ""                   # último motivo que salió al log
        self._avisado_ts = 0.0

    # ── escritura (el poller) ───────────────────────────────────────────────

    def ok(self, detalle: str = "", ahora: Optional[float] = None) -> bool:
        """La fuente respondió. True si es una transición (primera respuesta o
        vuelta de una caída): ahí, y sólo ahí, deja una línea."""
        now = time.time() if ahora is None else ahora
        antes, fallos, desde = self._ok, self._fallos, self._desde
        self._ok, self._motivo, self._fallos, self._desde = True, None, 0, 0.0
        self._ok_ts = now
        self._avisado, self._avisado_ts = "", 0.0
        cola = f" · {detalle}" if detalle else ""
        if antes is False:
            self._log.info("[%s] %s volvió a responder (estuvo %s sin datos, %d intentos)%s",
                           self.tag, self.nombre, _lapso(now - desde), fallos, cola)
            return True
        if antes is None:
            self._log.info("[%s] %s respondiendo%s", self.tag, self.nombre, cola)
            return True
        return False

    def fallo(self, motivo: str, ahora: Optional[float] = None) -> bool:
        """La fuente no respondió. True si salió una línea al log: la primera
        vez de la racha, o cuando el motivo cambia y pasaron `REPETIR_S`."""
        now = time.time() if ahora is None else ahora
        motivo = (motivo or "sin respuesta").strip()
        primera = self._ok is not False
        if primera:
            self._desde = now
            self._fallos = 0
        self._ok = False
        self._fallos += 1
        self._motivo = motivo
        if primera:
            self._log.warning("[%s] %s no responde: %s · %s; aviso cuando vuelva",
                              self.tag, self.nombre, motivo, self.reintento)
        elif motivo != self._avisado and (now - self._avisado_ts) >= REPETIR_S:
            self._log.warning("[%s] %s sigue sin responder (hace %s), ahora: %s",
                              self.tag, self.nombre, _lapso(now - self._desde), motivo)
        else:
            self._log.debug("[%s] %s sin responder (%d): %s", self.tag, self.nombre, self._fallos, motivo)
            return False
        self._avisado, self._avisado_ts = motivo, now
        return True

    # ── lectura (/salud, /admin) ────────────────────────────────────────────

    @property
    def caida(self) -> bool:
        return self._ok is False

    def estado(self, ahora: Optional[float] = None) -> Dict[str, Any]:
        now = time.time() if ahora is None else ahora
        caida = self._ok is False
        return {
            "ok": self._ok,                                   # None = sin probar
            "error": self._motivo if caida else None,
            "fallos": self._fallos if caida else 0,
            "caida_desde": self._desde if caida else 0.0,
            "caida_s": max(0.0, now - self._desde) if caida else 0.0,
            "ultimo_ok": self._ok_ts,
        }


def proxima_espera(actual: float, base: float, respondio: bool, tope: float = 60.0) -> float:
    """Cuánto espera el sondeo hasta el próximo intento: su ritmo normal si la
    fuente respondió; si no, el doble de la espera anterior hasta `tope`
    (20 → 40 → 60 s). Nunca menos que el ritmo normal."""
    if respondio:
        return base
    return min(max(actual, base) * 2, max(base, tope))


def _lapso(seg: float) -> str:
    s = max(0, int(seg))
    if s < 90:
        return f"{s} s"
    m = s // 60
    if m < 90:
        return f"{m} min"
    return f"{m // 60} h {m % 60:02d} min"


def lapso(seg: float) -> str:
    """"45 s" · "12 min" · "3 h 05 min": para los textos de /salud."""
    return _lapso(seg)
