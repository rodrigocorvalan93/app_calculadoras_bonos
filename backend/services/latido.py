"""Latido del servidor (10/12): ¿se trabó el proceso unos segundos?, ¿sigue
viva cada tarea de fondo?

Cuando el desk dice "a veces anda lento" no había dato: ni cuánto estuvo el
event loop sin atender (ocupado, o el GIL tomado por otro hilo) ni si un
poller murió en silencio. Dos piezas, stdlib puro, sin locks:

1. **Demora del event loop** (`iniciar()` / `parar()`, los llama el lifespan).
   Una tarea asyncio duerme `INTERVALO_S` y mide cuánto DE MÁS tardó en
   despertar: eso es lo que hubiera esperado un pedido que llegaba en ese
   momento. Guarda en memoria, sin crecer (dos `array` circulares de
   `VENTANA_S / INTERVALO_S` posiciones, ~100 KB): la última, el máximo y el
   p99 de los últimos 10 minutos, y cuántas pasaron de `UMBRAL_S` (250 ms).
   Una demora ≥ `UMBRAL_LOG_S` (1 s) deja UNA línea de warning con throttle
   (`LOG_CADA_S`): "el servidor estuvo N ms sin atender (de HH:MM:SS a
   HH:MM:SS)" — lo que faltaba para cruzar con los `[tls] lento` del add-in
   (esas horas van en la hora de la máquina, la del prefijo del log; las de
   /salud, en hora de Buenos Aires). La medida es un PISO: un bloqueo de B
   segundos se ve como B menos lo que faltaba para el próximo despertar (hasta
   `INTERVALO_S`). Un hueco ≥ `PAUSA_S` sin CPU consumida es la PC suspendida
   (notebook), no una demora: no se cuenta y los latidos de las tareas se
   corren ese tiempo. Costo medido: < 1 µs por muestra de código propio; el
   despertar en sí es el de cualquier `asyncio.sleep` (10 por segundo).

2. **Tareas de fondo vivas** (`marcar(nombre, periodo_s)`): cada loop marca
   "sigo vivo" en cada vuelta con cuánto falta, como mucho, para la próxima
   marca. Es UNA asignación a un dict (~150 ns, atómica bajo el GIL, nunca
   tira): se puede llamar desde cualquier hilo y desde el event loop. Una
   tarea está "atrasada" si pasó `periodo_s + gracia` sin marcar; la gracia
   por default son 2 períodos más (o sea, 3 períodos de silencio) con piso
   `GRACIA_MIN_S` y techo `GRACIA_MAX_S`. `apagar(nombre, motivo)` = apagada
   a propósito (sin token, `X=0`, cliente detenido): no es un atraso.

Lecturas (`estado()`, `tareas()`): copias de memoria, pensadas para /salud,
/admin · Salud y `/market/diag`. Nada de esto corre en el camino por tick.
`LATIDO=0` apaga el medidor (las marcas siguen: no cuestan nada)."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from array import array
from bisect import bisect_left
from collections import deque
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger("backend.latido")
_TZ_BA = ZoneInfo("America/Argentina/Buenos_Aires")

# Un solo reloj para las demoras y para la edad de los latidos (así el hueco
# de una suspensión se puede descontar de los dos): monotónico y fino también
# en Windows (time.monotonic ahí avanza de a 15,6 ms).
_reloj = time.perf_counter

# ── Tareas de fondo: registro de latidos ─────────────────────────────────────
GRACIA_MIN_S = 120.0       # piso de la gracia: un loop de 1 s no es "atrasado" a los 3 s
GRACIA_MAX_S = 3600.0      # techo: un loop diario no espera 3 días para avisar

# nombre → (instante del reloj, período, gracia | None)   · viva
#          (None, motivo, None)                           · apagada a propósito
_latidos: Dict[str, Tuple[Any, Any, Any]] = {}

TITULOS = {
    "feed": "Feed del broker",
    "warmup": "Precálculo de curvas",
    "news": "Noticias",
    "mae": "MAE (tasas y cauciones)",
    "siopel": "Dólar oficial (SIOPEL)",
    "cafci": "CAFCI",
    "riesgo_pais": "Riesgo país",
    "bna": "Dólar BNA",
    "autosave": "Guardado del cierre histórico",
    "store": "Guardado del estado de mercado",
    "proyecciones": "Vigilante de proyecciones",
    "datos_nube": "Vigilante de archivos de OneDrive",
    "watchdog": "Aviso de feed caído",
    "alertas": "Alertas",
    "paneles": "Paneles de acciones (BYMA)",
    "ust": "Curva del Tesoro de EE.UU.",
    "version": "Vigilante de la versión en disco",
}


def marcar(nombre: str, periodo_s: float = 60.0, gracia_s: Optional[float] = None) -> None:
    """"Sigo vivo": la próxima marca de `nombre` llega en `periodo_s` como
    mucho (+ la gracia). Una asignación; nunca tira, desde cualquier hilo."""
    try:
        _latidos[nombre] = (_reloj(), periodo_s, gracia_s)
    except Exception:  # noqa: BLE001 — un latido jamás voltea el loop que lo marca
        pass


def apagar(nombre: str, motivo: str = "") -> None:
    """La tarea no corre A PROPÓSITO (sin token, apagada por configuración,
    terminó su trabajo, cliente detenido): figura como apagada, no atrasada."""
    try:
        _latidos[nombre] = (None, motivo, None)
    except Exception:  # noqa: BLE001
        pass


def olvidar(nombre: Optional[str] = None) -> None:
    """Saca una tarea del registro (o todas, sin argumento: los tests)."""
    try:
        if nombre is None:
            _latidos.clear()
        else:
            _latidos.pop(nombre, None)
    except Exception:  # noqa: BLE001
        pass


def limite_de(periodo_s: Any, gracia_s: Any = None) -> float:
    """Segundos de silencio a partir de los cuales la tarea está atrasada."""
    p = max(float(periodo_s), 0.0)
    g = float(gracia_s) if gracia_s is not None else min(max(2.0 * p, GRACIA_MIN_S), GRACIA_MAX_S)
    return p + max(g, 0.0)


def _hora(ts: float, fmt: str = "%H:%M:%S") -> str:
    try:
        return datetime.fromtimestamp(ts, _TZ_BA).strftime(fmt)
    except Exception:  # noqa: BLE001
        return "?"


def _hora_log(ts: float) -> str:
    """Hora local de la máquina: la misma del prefijo de cada línea del log
    (consola), para que "de 14:03:19 a 14:03:21" se pueda buscar ahí."""
    try:
        return time.strftime("%H:%M:%S", time.localtime(ts))
    except Exception:  # noqa: BLE001
        return "?"


def duracion(seg: float) -> str:
    """Duración en palabras cortas: 45 s · 12 min · 3 h · 2 días."""
    s = max(float(seg), 0.0)
    if s < 90:
        return f"{int(round(s))} s"
    if s < 5400:
        return f"{int(s // 60)} min"
    if s < 172800:
        return f"{int(s // 3600)} h"
    return f"{int(s // 86400)} días"


def tareas() -> List[Dict[str, Any]]:
    """Todas las tareas que marcaron (o se apagaron), las atrasadas primero.
    Cada una: nombre, titulo, estado (ok | atrasada | apagada), hace_s,
    periodo_s, limite_s, ultimo (HH:MM:SS) y motivo (apagadas)."""
    ahora, wall = _reloj(), time.time()
    try:
        crudo = list(_latidos.items())
    except RuntimeError:               # el dict cambió de tamaño justo ahora
        crudo = list(dict(_latidos).items())
    out: List[Dict[str, Any]] = []
    for nombre, v in crudo:
        try:
            titulo = TITULOS.get(nombre) or str(nombre)
            if v[0] is None:
                out.append({"nombre": str(nombre), "titulo": titulo, "estado": "apagada",
                            "hace_s": None, "periodo_s": None, "limite_s": None, "ultimo": None,
                            "motivo": str(v[1] or "")})
                continue
            hace = max(ahora - float(v[0]), 0.0)
            limite = limite_de(v[1], v[2])
            out.append({"nombre": str(nombre), "titulo": titulo,
                        "estado": "atrasada" if hace > limite else "ok",
                        "hace_s": round(hace, 1), "periodo_s": round(float(v[1]), 1),
                        "limite_s": round(limite, 1), "ultimo": _hora(wall - hace), "motivo": ""})
        except Exception:  # noqa: BLE001 — una marca rara (período no numérico) no rompe la lista
            continue
    orden = {"atrasada": 0, "ok": 1, "apagada": 2}
    out.sort(key=lambda t: (orden.get(t["estado"], 3), t["titulo"].lower()))
    return out


def _perdonar(seg: float) -> None:
    """La PC estuvo suspendida `seg` segundos: ese tiempo no es silencio de
    ninguna tarea (los `wait` de los hilos no lo cuentan; el reloj sí)."""
    for nombre, v in list(_latidos.items()):
        try:
            if v[0] is not None:
                _latidos[nombre] = (float(v[0]) + seg, v[1], v[2])
        except Exception:  # noqa: BLE001
            continue


# ── Demora del event loop ────────────────────────────────────────────────────
INTERVALO_S = 0.1          # 10 despertares por segundo (los mismos que ya hace uvicorn)
VENTANA_S = 600.0          # lo que se guarda: los últimos 10 minutos
UMBRAL_S = 0.25            # desde acá es un "momento de espera" (se cuenta)
UMBRAL_LOG_S = 1.0         # desde acá, una línea de warning al log
LOG_CADA_S = 60.0          # … a lo sumo una por minuto (+ un resumen de las calladas)
PAUSA_S = 120.0            # un hueco así sin CPU consumida = equipo suspendido
_CPU_BLOQUEO = 0.25        # fracción del hueco en CPU del proceso para llamarlo bloqueo
_MEMO_S = 1.0              # estado(): una cuenta por segundo aunque lo pidan N pestañas


class _Medidor:
    """Estado del medidor. Lo escribe SÓLO el event loop (`_anotar`); los
    lectores copian los arrays y verifican `n` (un seqlock sin lock)."""

    def __init__(self) -> None:
        self.cap = max(16, int(VENTANA_S / INTERVALO_S))
        self.t = array("d", bytes(8 * self.cap))     # instante de cada muestra (reloj)
        self.d = array("d", bytes(8 * self.cap))     # demora de cada muestra (s)
        self.n = 0                                   # muestras escritas desde el arranque
        self.ultima = 0.0
        self.desde = time.time()
        self.sobre_umbral = 0                        # desde el arranque
        self.sobre_log = 0
        self.max = 0.0
        self.max_wall = 0.0
        self.episodios: deque = deque(maxlen=60)     # (reloj, wall, demora) de las ≥ UMBRAL_S
        self.pausas = 0
        self.ultima_pausa: Optional[Tuple[float, float]] = None      # (wall, segundos)
        self.log_t = float("-inf")
        self.callados = 0                            # ≥ UMBRAL_LOG_S sin línea propia (throttle)
        self.callado_peor: Tuple[float, float] = (0.0, 0.0)          # (demora, wall)
        self.fallo_logueado = False


_M: Optional[_Medidor] = None
_tarea: Optional["asyncio.Task[None]"] = None
_detenido = False
_memo: Tuple[float, Optional[Dict[str, Any]]] = (float("-inf"), None)


def habilitado() -> bool:
    return os.getenv("LATIDO", "1") != "0"


def _ms(seg: float) -> str:
    """Milisegundos en es-AR para el log: 1.840 ms."""
    return f"{int(round(seg * 1000.0)):,d}".replace(",", ".") + " ms"


def _anotar(m: _Medidor, ahora: float, demora: float, cpu_s: Optional[float] = None) -> None:
    """Una muestra. `cpu_s` = CPU que consumió el proceso desde la muestra
    anterior (sólo importa para distinguir una suspensión de un bloqueo)."""
    if demora >= PAUSA_S and (cpu_s is None or cpu_s < _CPU_BLOQUEO * demora):
        m.pausas += 1
        m.ultima_pausa = (time.time(), demora)
        _perdonar(demora)
        logger.info("[latido] el proceso estuvo %s sin correr (equipo suspendido o proceso detenido): "
                    "no se cuenta como demora", duracion(demora))
        return
    i = m.n % m.cap
    m.d[i] = demora
    m.t[i] = ahora
    m.n += 1
    m.ultima = demora
    if demora > m.max:
        m.max, m.max_wall = demora, time.time()
    if demora >= UMBRAL_S:
        wall = time.time()
        m.sobre_umbral += 1
        m.episodios.append((ahora, wall, demora))
        if demora >= UMBRAL_LOG_S:
            m.sobre_log += 1
            if ahora - m.log_t >= LOG_CADA_S:
                m.log_t = ahora
                logger.warning("[latido] el servidor estuvo %s sin atender (de %s a %s): el event loop ocupado "
                               "o el GIL tomado por otro hilo — los pedidos de ese momento esperaron eso",
                               _ms(demora), _hora_log(wall - demora), _hora_log(wall))
            else:
                m.callados += 1
                if demora > m.callado_peor[0]:
                    m.callado_peor = (demora, wall)
    if m.callados and ahora - m.log_t >= LOG_CADA_S:
        # las que el throttle calló: un resumen, para que ninguna quede sin rastro
        m.log_t = ahora
        peor, cuando = _ms(m.callado_peor[0]), _hora_log(m.callado_peor[1])
        if m.callados == 1:
            logger.warning("[latido] hubo otra demora de más de 1 s en el último minuto: %s sin atender a las %s",
                           peor, cuando)
        else:
            logger.warning("[latido] hubo otras %d demoras de más de 1 s en el último minuto (la peor, %s sin "
                           "atender a las %s)", m.callados, peor, cuando)
        m.callados, m.callado_peor = 0, (0.0, 0.0)


async def _medir(m: _Medidor) -> None:
    reloj, cpu = _reloj, time.process_time
    prev, cpu_prev = reloj(), cpu()
    while True:
        intervalo = INTERVALO_S
        await asyncio.sleep(intervalo)
        ahora = reloj()
        demora = ahora - prev - intervalo
        prev = ahora
        try:
            c = cpu()                                 # CPU del proceso entre muestras: sólo decide
            cpu_s, cpu_prev = c - cpu_prev, c         # si un hueco largo fue suspensión o bloqueo
            _anotar(m, ahora, demora if demora > 0.0 else 0.0, cpu_s)
        except Exception:  # noqa: BLE001 — el medidor no se cae por una muestra
            if not m.fallo_logueado:
                m.fallo_logueado = True
                logger.exception("[latido] no pude anotar una muestra (sigo midiendo)")


def iniciar() -> bool:
    """Arranca el medidor en el event loop que corre (lifespan). Idempotente."""
    global _M, _tarea, _detenido, _memo
    if not habilitado():
        logger.info("[latido] medidor apagado (LATIDO=0)")
        return False
    loop = asyncio.get_running_loop()
    if _tarea_viva() and _tarea.get_loop() is loop:
        return True
    _M, _detenido, _memo = _Medidor(), False, (float("-inf"), None)
    _tarea = loop.create_task(_medir(_M), name="latido")
    return True


async def parar() -> None:
    global _detenido, _memo
    _detenido, _memo = True, (float("-inf"), None)
    t = _tarea
    if t is None or t.done():
        return
    try:
        t.cancel()
        if t.get_loop() is asyncio.get_running_loop():
            await asyncio.wait({t}, timeout=2.0)      # no relanza la cancelación de la tarea
    except Exception:  # noqa: BLE001 — su event loop ya cerró: no queda nada que parar
        pass


def _tarea_viva() -> bool:
    """La tarea del medidor existe, no terminó y su event loop sigue abierto
    (una tarea pendiente de un loop ya cerrado no va a medir nunca más)."""
    t = _tarea
    if t is None or t.done():
        return False
    try:
        return not t.get_loop().is_closed()
    except Exception:  # noqa: BLE001 — un doble de test sin get_loop: vale lo que diga done()
        return True


def _medidor_estado() -> str:
    """nunca (no arrancó en este proceso) · activo · detenido (parar(), o su
    event loop se cerró) · caido (la tarea terminó sola: no debería pasar)."""
    if _M is None or _tarea is None:
        return "nunca"
    if _tarea_viva():
        return "activo"
    if _detenido:
        return "detenido"
    try:
        if _tarea.get_loop().is_closed():             # el proceso (o el test) cerró su loop
            return "detenido"
    except Exception:  # noqa: BLE001
        pass
    return "caido" if _tarea.done() else "detenido"


def _ventana(m: _Medidor, ahora: float, wall: float) -> Dict[str, Any]:
    for _ in range(3):                                # seqlock: reintenta si escribieron en el medio
        n0 = m.n
        t, d = m.t[:], m.d[:]
        if m.n == n0:
            break
    if n0 >= m.cap:                                   # anillo lleno: lo más viejo está en n0 % cap
        i = n0 % m.cap
        t, d = t[i:] + t[:i], d[i:] + d[:i]
    else:
        t, d = t[:n0], d[:n0]
    corte = ahora - VENTANA_S
    k = bisect_left(t, corte)                         # en orden de llegada: el reloj sólo crece
    d = d[k:]
    vals = sorted(d)                                  # todo en C: ~0,3 ms con la ventana llena
    nv = len(vals)
    peor = vals[-1] if nv else 0.0
    peor_t = t[k + d.index(peor)] if nv else None
    p99 = vals[int(0.99 * (nv - 1))] if nv else 0.0
    try:
        eps = [e for e in list(m.episodios) if e[0] >= corte]
    except RuntimeError:
        eps = []
    return {
        "muestras": nv,
        # segundos desde la última muestra: si crece, el loop está trabado AHORA
        "ultima_hace_s": round(max(ahora - t[-1], 0.0), 2) if len(t) else None,
        "ultima_ms": round(m.ultima * 1e3, 2),
        "max_ms": round(peor * 1e3, 2),
        "max_hora": _hora(wall - (ahora - peor_t)) if peor_t is not None else None,
        "p99_ms": round(p99 * 1e3, 2),
        "esperas": nv - bisect_left(vals, UMBRAL_S),
        "esperas_1s": nv - bisect_left(vals, UMBRAL_LOG_S),
        "episodios": [{"hora": _hora(w), "ms": round(x * 1e3, 1)} for _t, w, x in reversed(eps[-10:])],
        "total": {"desde": _hora(m.desde, "%d/%m %H:%M:%S"), "muestras": m.n,
                  "esperas": m.sobre_umbral, "esperas_1s": m.sobre_log,
                  "max_ms": round(m.max * 1e3, 2),
                  "max_hora": _hora(m.max_wall, "%d/%m %H:%M:%S") if m.max_wall else None,
                  "pausas": m.pausas,
                  "ultima_pausa": ({"hora": _hora(m.ultima_pausa[0], "%d/%m %H:%M:%S"),
                                    "segundos": round(m.ultima_pausa[1], 1)} if m.ultima_pausa else None)},
    }


def estado(fresco: bool = False) -> Dict[str, Any]:
    """Foto completa y serializable: el medidor (ventana de 10 min + totales
    desde el arranque) y todas las tareas de fondo. Memo de 1 s (`fresco`
    lo saltea); el dict devuelto es compartido: sólo lectura."""
    global _memo
    ahora = _reloj()
    if not fresco and _memo[1] is not None and 0.0 <= ahora - _memo[0] < _MEMO_S:
        return _memo[1]
    out: Dict[str, Any] = {
        "medidor": _medidor_estado(), "intervalo_ms": round(INTERVALO_S * 1e3),
        "ventana_s": round(VENTANA_S), "umbral_ms": round(UMBRAL_S * 1e3),
        "umbral_log_ms": round(UMBRAL_LOG_S * 1e3),
    }
    m = _M
    if m is not None:
        try:
            out.update(_ventana(m, ahora, time.time()))
        except Exception as exc:  # noqa: BLE001 — el diagnóstico no tira
            out["error"] = f"{type(exc).__name__}: {exc}"
    out["tareas"] = tareas()
    out["atrasadas"] = [t["nombre"] for t in out["tareas"] if t["estado"] == "atrasada"]
    _memo = (ahora, out)
    return out


# ── Vistas chatas para /admin · Salud (pills: clave → texto) ─────────────────
def ms_txt(ms: Any) -> str:
    try:
        v = float(ms)
    except (TypeError, ValueError):
        return "—"
    if v < 10.0:
        return f"{v:.1f}".replace(".", ",") + " ms"
    if v < 10000.0:
        return f"{int(round(v)):,d}".replace(",", ".") + " ms"
    return f"{v / 1000.0:.1f}".replace(".", ",") + " s"


def pills_loop() -> Dict[str, Any]:
    e = estado()
    out: Dict[str, Any] = {"medidor": e["medidor"]}
    if "muestras" not in e:
        return out
    tot = e["total"]
    out.update({
        "última": ms_txt(e["ultima_ms"]),
        "peor 10 min": ms_txt(e["max_ms"]) + (f" ({e['max_hora']})" if e.get("max_hora") and e["esperas"] else ""),
        "p99 10 min": ms_txt(e["p99_ms"]),
        f"esperas > {e['umbral_ms']} ms (10 min)": e["esperas"],
        "esperas > 1 s (10 min)": e["esperas_1s"],
        "desde el arranque": f"{tot['esperas']} esperas · {tot['esperas_1s']} de más de 1 s · peor "
                             f"{ms_txt(tot['max_ms'])}" + (f" ({tot['max_hora']})" if tot.get("max_hora") else ""),
    })
    if e.get("episodios"):
        out["últimas esperas"] = " · ".join(f"{x['hora']} {ms_txt(x['ms'])}" for x in e["episodios"][:6])
    if tot.get("pausas"):
        up = tot.get("ultima_pausa") or {}
        out["suspensiones"] = f"{tot['pausas']} (última {up.get('hora')}, {duracion(up.get('segundos') or 0)})"
    return out


def pills_tareas() -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for t in estado()["tareas"]:
        if t["estado"] == "apagada":
            out[t["titulo"]] = "apagada" + (f" ({t['motivo']})" if t["motivo"] else "")
        else:
            txt = f"hace {duracion(t['hace_s'])} · cada {duracion(t['periodo_s'])}"
            out[t["titulo"]] = ("ATRASADA · " + txt) if t["estado"] == "atrasada" else txt
    return out or {"tareas": "ninguna marcó todavía"}
