"""Colección periódica del recolector de memoria, sin frenar el proceso.

El lifespan congela el estado de larga vida al arrancar (`gc.freeze()`) y sube
los umbrales para que una tabla ancha no dispare colecciones completas. La
válvula es la colección de cada 5 minutos del saver del store. Esa colección
recorre TODO lo alocado después del freeze del arranque — el store, las
métricas y sobre todo el memo de flujos (frames de pandas: ~540 objetos por
bono) — en una sola llamada C con el GIL tomado: medido el 18/12, 46 ms con
los caches recién calentados y 116-142 ms con uso real. Durante ese rato no
atiende NADIE (ni el event loop ni el pool): `/market/seq` pasaba de 4 a 135 ms.

Arreglo: después de cada colección se vuelve a congelar. La siguiente recorre
sólo lo alocado desde entonces (4-7 ms). Lo congelado que muere por conteo de
referencias se libera igual que siempre; lo único que una colección no vería
es basura CÍCLICA entre objetos ya congelados, y para eso hay una colección
completa (descongelar → recolectar → congelar) una vez por día fuera del
horario de rueda. Medido con 8 "horas" de uso simulado (precios nuevos, caches
que vencen): 0 objetos atrapados y la misma memoria que antes.
"""
from __future__ import annotations

import gc
import logging
import time
from datetime import datetime
from typing import Any, Dict, Optional

from backend.locale_ar import TZ_BA

logger = logging.getLogger("backend.gc")

COMPLETA_CADA_S = 20 * 3600.0     # a lo sumo una completa por día
HORA_DESDE, HORA_HASTA = 8, 20    # con la rueda (y la mesa) andando no se hace la completa
AVISO_MS = 60.0                   # una pausa más larga que esto queda en el log

_ultima_completa = time.monotonic()        # el freeze del arranque cuenta como completa
_ultimo: Dict[str, Any] = {}


def toca_completa(ahora: Optional[float] = None, hora: Optional[int] = None) -> bool:
    """¿Corresponde la colección completa? Pasó casi un día desde la última y
    es fuera del horario de rueda (hora de Buenos Aires)."""
    ahora = time.monotonic() if ahora is None else ahora
    hora = datetime.now(TZ_BA).hour if hora is None else hora
    return (ahora - _ultima_completa) >= COMPLETA_CADA_S and not (HORA_DESDE <= hora < HORA_HASTA)


def recolectar(completa: Optional[bool] = None) -> Dict[str, Any]:
    """Una vuelta: recolecta y vuelve a congelar. Corre en el executor (nunca
    en el event loop). Devuelve {ms, completa, liberados, congelados}."""
    global _ultima_completa, _ultimo
    completa = toca_completa() if completa is None else bool(completa)
    t0 = time.perf_counter()
    if completa:
        gc.unfreeze()
    liberados = gc.collect()
    gc.freeze()
    ms = (time.perf_counter() - t0) * 1000.0
    if completa:
        _ultima_completa = time.monotonic()
    _ultimo = {"ms": round(ms, 1), "completa": completa, "liberados": int(liberados),
               "congelados": gc.get_freeze_count(), "t": time.time()}
    if completa:
        logger.info("[gc] colección completa del día: %.0f ms · %d objetos liberados", ms, liberados)
    elif ms >= AVISO_MS:
        logger.info("[gc] la colección periódica tardó %.0f ms (lo normal son menos de 10)", ms)
    return dict(_ultimo)


def estado() -> Dict[str, Any]:
    """La última vuelta (para /market/diag)."""
    return dict(_ultimo)
