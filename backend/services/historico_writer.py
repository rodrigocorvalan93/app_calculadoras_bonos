"""Autoguardado de la base histórica px/tasas al cierre de rueda.

Si la app está corriendo al cierre (17:01 hora BA por default), arma las
filas del día desde el estado vivo del proceso — el mismo store + métricas
que muestra la pestaña Curvas — y las appendea al Excel/Parquet que mantiene
`bymaapi.py`, con el MISMO esquema y dedup (symbol, Código, fecha_hoy;
keep last). O sea: correr bymaapi a mano sigue funcionando igual y, si ambos
guardan el mismo día, gana el que guardó último, sin duplicar filas.

Guards para no ensuciar la base:
  - fin de semana → skip;
  - feriado / sin rueda: exige un mínimo de bonos con OPERACIONES DE HOY
    (last_ts parsea a hoy) — un feriado sin ticks no llega al mínimo aunque
    el store tenga cierres pegajosos del día anterior;
  - si la base ya tiene filas de hoy (chequeo rápido vía parquet) → skip.

El guardado manual (`save_today(force=True)`) saltea los guards: es el botón
"Guardar base de hoy" de Históricos, sólo superuser.

SOLIDEZ (tras la semana perdida 25-28/08/26, base clavada en el 24):
  1. JOURNAL LOCAL por día: cada máquina guarda las filas del cierre en una
     carpeta local propia (fuera de OneDrive → sin locks ni copias de
     conflicto). El día queda CAPTURADO aunque la base compartida falle.
  2. CATCH-UP: al arrancar la app (y en cada guardado) se consolidan a la
     base los días del journal que le falten — un cierre perdido se
     auto-repara solo apenas una máquina que lo tenga vuelve a consolidar.
  3. REINTENTOS: el write de la base reintenta ante un xlsx lockeado
     (OneDrive sincronizando / archivo abierto en Excel), y el autosave de
     las 17:01 reintenta hasta ~95 min si el guardado falló: cada 5 min con
     el feed caído, cada 10 min con otros errores.
  4. MULTI-INSTANCIA: dejá HISTORICO_AUTOSAVE=1 en TODAS las máquinas (el
     journal local es gratis y es la red de seguridad); en las secundarias
     poné HISTORICO_BASE_WRITER=0 para que NO escriban la base compartida
     (evita los conflictos de OneDrive) — el botón manual la escribe igual.
  5. VISIBILIDAD: /admin/salud muestra última fecha de la base, atraso en
     días hábiles y journal pendiente (`estado()`).
  6. FEED CAÍDO AL CIERRE: con sesión de broker y el WS desconectado (o > 10
     min sin market data) el autosave NO guarda los últimos precios que
     llegaron como si fueran el cierre: avisa al superuser (banner + mail
     una vez por día) y reintenta cada 5 min. Sin `force`, un feed muerto
     nunca escribe un cierre.
  7. RECONSTRUCCIÓN (`reconstruir_cierre`): un cierre que se perdió igual
     (app cerrada a las 17:01, feed muerto toda la tarde) se rearma desde el
     precio de cierre de esa rueda que sobrevive en dos lados — el CL con
     fecha que manda el feed durante la rueda siguiente, o el `Close Price`
     de las filas de la rueda siguiente ya guardadas en la base — con las
     tasas recalculadas a la liquidación de ese día. Corre solo al arrancar
     la app y antes del autosave; botón en el banner del superuser.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import re
import socket
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from backend.services import latido

logger = logging.getLogger("backend.historico_writer")

HIST_FILENAME = "Delta - historico_byma_px_tasas.xlsx"
_TZ = ZoneInfo("America/Argentina/Buenos_Aires")

# Columnas obligatorias (mismas que el dropna de bymaapi.guardar_excel).
_REQUIRED = ["Last Price", "TIREA", "TNA", "TEM", "Paridad", "Duration"]


def _normalizar_numericas(df: "Any", origen: str) -> "Any":
    """Métricas a float64 antes de escribir (Excel leído, journal, base
    final): `espejo.normalizar_numericas`, la misma rutina que usan el lector
    de Históricos al regenerar el espejo y bymaapi. Una celda con texto o un
    entero gigante en el Excel (TIREA 1e+20) mataba `to_parquet` con "PyLong
    is too large to fit int64" y con eso TODO guardado (28/09/2026)."""
    from backend.services import espejo
    return espejo.normalizar_numericas(df, origen)

# Ventana de reintentos del autosave (minutos desde el disparo) y cadencia:
# feed caído → 5 min (el WS suele volver solo); otros errores (xlsx lockeado,
# store vacío) → 10 min. `estado_cierre` muestra "pendiente" mientras dure.
_VENTANA_MIN = 95
# Latido del autosave: marca al dormirse hasta el próximo disparo; después del
# disparo trabaja (reintentos + recaptura) hasta ~2 h sin volver a marcar.
_LATIDO_GRACIA_S = (_VENTANA_MIN + 60) * 60.0
_REINTENTO_FEED_S = 300.0
_REINTENTO_S = 600.0
# "Feed muerto" para el cierre: WS desconectado, o conectado pero más de esto
# sin market data. NO es el `feed_alive` de 90 s: después de las 17:00 el
# mercado calla y un cierre normal daría falso "caído".
_FEED_STALE_S = 600.0


def _now() -> datetime:
    """Hora actual en BA (helper monkeypatcheable en tests)."""
    return datetime.now(_TZ)


def _fecha_dato(ts: Any) -> Optional[date]:
    """Fecha (BA) de un timestamp del feed: epoch millis ('1751833623000')
    o ISO. Un ISO SIN zona se toma como hora BA (antes `astimezone` lo leía
    en la zona de la máquina: en CI/UTC un '2026-09-23' caía al 22/09). Un
    instante que es EXACTAMENTE medianoche UTC es un sello de fecha (el
    CL.date de algunos gateways es el 00:00Z del día), no un momento: va la
    fecha UTC — la hora BA sería las 21:00 del día anterior. None si no
    parsea."""
    if ts in (None, ""):
        return None
    s = str(ts).strip()
    try:
        if s.isdigit() and len(s) >= 12:
            dt = datetime.fromtimestamp(int(s) / 1000.0, tz=timezone.utc)
        else:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                return dt.date()
            dt = dt.astimezone(timezone.utc)
        if dt.hour == 0 and dt.minute == 0 and dt.second == 0 and dt.microsecond == 0:
            return dt.date()
        return dt.astimezone(_TZ).date()
    except (ValueError, OSError, OverflowError):
        return None


def build_rows(plazo: str = "24hs") -> "Any":
    """Filas del día para TODOS los códigos de las curvas (soberanos +
    corporativos), con el mismo precio de referencia que la tabla de Curvas:
    last si operó, si no cierre previo; y las PATAS de los soberanos
    hard-dollar (`services/patas`: pesos ÷ FX del día + cruzada con TIR
    directa, `Código` = ticker de la pata, columna `Pata`). Devuelve un
    DataFrame con el esquema de la base de bymaapi (fracciones numéricas, no
    % strings). `FX` = el tipo de cambio por el que se dividió un precio en
    pesos (reproducibilidad: la recaptura de las 17:31 pisa el del archivo FX)."""
    import pandas as pd

    from backend.services import curves, marketdata_store, patas, pricing
    from backend.services import fx as fx_svc
    from backend.services import symbols as syms

    store = marketdata_store.get_store()
    seen: set = set()
    rows: List[Dict[str, Any]] = []
    hoy = _now().date()
    # Mismo settle que la tabla de Curvas (CI = hoy, 24hs = t+1): comparte el
    # cache de métricas y la TIR guardada coincide con la de pantalla.
    settle = pricing.settlement_date_str(plazo)
    memo: Dict[str, Any] = {}

    def _fx():
        if "fx" not in memo:                      # lazy: sólo si hace falta dividir por FX
            memo["fx"] = fx_svc.get_fx(plazo)
        return memo["fx"]

    def _fila(code: str, calc: str, px: float, snap: Any, symbol: str, ref_px: float,
              source: str, ts: Any, pata: str = "", fx_val: Optional[float] = None) -> Optional[Dict[str, Any]]:
        m = pricing.metrics_for_market_price(calc, px, settle)
        if not m:
            return None
        var = None
        try:
            if snap.last is not None and snap.close not in (None, 0):
                var = snap.last / snap.close - 1.0
        except (TypeError, ZeroDivisionError):
            var = None
        return {
            "symbol": symbol, "Código": code,
            "Last Price": ref_px, "Close Price": snap.close, "Variación %": var,
            "TIREA": m.get("tirea"), "TNA": m.get("tna"), "TEM": m.get("tem"),
            "Paridad": m.get("paridad"), "Duration": m.get("duration"),
            "Price Source": source, "Price Date": ts,
            "fecha_hoy": hoy, "Pata": pata, "FX": fx_val,
        }

    def _snap(code: str):
        symbol = syms.md_symbol(code, plazo)
        snap = store.get(symbol)
        if snap is None:
            return None
        if snap.last is not None:
            return symbol, snap, snap.last, "LA", snap.last_ts
        if snap.close is not None:
            return symbol, snap, snap.close, "CL", snap.close_ts
        return None

    for codes in curves.build_curve_codes().values():
        for code in codes or []:
            if code in seen:
                continue
            seen.add(code)
            s = _snap(code)
            if s is None:
                continue
            symbol, snap, ref_px, source, ts = s
            # Especie en PESOS (o referencia clean) de un bono hard-dollar
            # (BPCVO/GYC5O/…): la base guardaba TIREA/paridad calculadas sobre
            # el precio en ARS crudo (GYC5O a 150.000 → TIR -100%, paridad
            # ~1500) y contaminaba el histórico todos los días. Mismo camino
            # que Curvas: ficha NATIVA (…D/…C) + precio ÷ FX de la moneda de
            # pago. El precio guardado sigue siendo el de pantalla (ARS).
            meta = pricing.bond_meta(code) or {}
            calc, px, fx_val = code, ref_px, None
            if pricing.es_especie_pesos(code):
                fx = _fx()
                calc = pricing.native_dollar_code(code) or code
                px = fx_svc.normalize_price(ref_px, "ARS", meta.get("moneda"), fx)
                if px is None:
                    continue   # sin FX no hay TIR honesta — mejor sin fila hoy
                fx_val = patas.fx_usado(fx, meta.get("moneda"))
            fila = _fila(code, calc, px, snap, symbol, ref_px, source, ts, fx_val=fx_val)
            if fila:
                rows.append(fila)

    # Patas de los soberanos hard-dollar (globales + bonares): pesos ÷ FX del
    # día y la cruzada con TIR directa sobre la ficha nativa. Lista PROPIA (no
    # entran a las curvas: Curvas / Inicio / Escenario no las heredan).
    for code, p in patas.soberanas().items():
        if code in seen:
            continue
        seen.add(code)
        s = _snap(code)
        if s is None:
            continue
        symbol, snap, ref_px, source, ts = s
        if p.directa:
            px, fx_val = ref_px, None
        else:
            fx = _fx()
            px = fx_svc.normalize_price(ref_px, "ARS", p.moneda, fx)
            if px is None:
                continue
            fx_val = patas.fx_usado(fx, p.moneda)
        fila = _fila(code, p.nativa, px, snap, symbol, ref_px, source, ts, pata=p.pata, fx_val=fx_val)
        if fila:
            rows.append(fila)
    return pd.DataFrame(rows)


def operados_en_store() -> int:
    """Bonos de las curvas con una OPERACIÓN de hoy en el store (last_ts de
    hoy). El mismo guard de `save_today` pero sin armar filas ni TIRs (~ms):
    la captura headless lo sondea para saber cuándo el feed ya mandó los
    snapshots del día."""
    from backend.services import curves, marketdata_store
    from backend.services import symbols as syms

    store = marketdata_store.get_store()
    hoy = _now().date()
    vistos: set = set()
    n = 0
    for codes in curves.build_curve_codes().values():
        for code in codes or []:
            if code in vistos:
                continue
            vistos.add(code)
            snap = store.get(syms.md_symbol(code, "24hs"))
            if snap is not None and snap.last is not None and _fecha_dato(snap.last_ts) == hoy:
                n += 1
    return n


def operados_hoy(df: "Any") -> int:
    """Cuántas filas tienen una OPERACIÓN de hoy (Price Source LA con fecha de
    hoy). Los cierres pegajosos de ayer no cuentan → un feriado da ~0."""
    if df is None or len(df) == 0:
        return 0
    hoy = _now().date()
    n = 0
    for src, ts in zip(df.get("Price Source", []), df.get("Price Date", [])):
        if src == "LA" and _fecha_dato(ts) == hoy:
            n += 1
    return n


# ── Journal LOCAL por día (red de seguridad, fuera de OneDrive) ────────────
def journal_dir() -> str:
    """Carpeta local POR MÁQUINA para el journal diario. Override:
    HISTORICO_JOURNAL_DIR. Default: %LOCALAPPDATA%\\bonos\\journal (Windows) /
    ~/.local/share/bonos/journal (mac/linux) — nunca dentro de OneDrive."""
    d = os.getenv("HISTORICO_JOURNAL_DIR")
    if not d:
        base = os.getenv("LOCALAPPDATA") or os.path.join(
            os.path.expanduser("~"), ".local", "share")
        d = os.path.join(base, "bonos", "journal")
    os.makedirs(d, exist_ok=True)
    return d


_TMP_SEQ = itertools.count(1)


def _tmp_de(path: str) -> str:
    """Nombre temporal ÚNICO al lado del destino (mismo volumen → `os.replace`
    atómico). Con un nombre fijo (`<path>.tmp`) dos escritores del mismo
    archivo a la vez (autosave + "Guardar ahora" del banner, o dos threads de
    reintento) se pisaban el temporal a medio escribir y uno renombraba el
    parquet del otro (auditoría 30/09). pid + contador del proceso (no el
    reloj: en Windows `time_ns()` repite el valor entre dos llamadas seguidas)."""
    return f"{path}.{os.getpid()}-{next(_TMP_SEQ)}.tmp"


def _escribir_parquet_atomico(df: "Any", path: str) -> None:
    tmp = _tmp_de(path)
    try:
        df.to_parquet(tmp, index=False)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)                    # que no queden temporales huérfanos
        except OSError:
            pass
        raise


def write_journal(df: "Any", dia: Optional[date] = None) -> str:
    """Parquet del día en el journal local (atómico; pisa el del mismo día).
    Es lo PRIMERO que se guarda al cierre: sin OneDrive en el medio no hay
    locks ni conflictos, el día queda capturado pase lo que pase con la base.
    `dia` (default hoy): la reconstrucción journalea la rueda que rearma."""
    path = os.path.join(journal_dir(), f"px_tasas_{(dia or _now().date()):%Y%m%d}.parquet")
    mirror = _normalizar_numericas(df.copy(), "journal")
    for col in ("symbol", "Código", "Price Source", "Price Date"):
        if col in mirror.columns:
            mirror[col] = mirror[col].astype("string")
    _escribir_parquet_atomico(mirror, path)
    return path


def _journal_days() -> Dict[date, str]:
    """{fecha: path} de los días guardados en el journal local."""
    out: Dict[date, str] = {}
    try:
        nombres = os.listdir(journal_dir())
    except OSError:
        return out
    for fn in nombres:
        m = re.fullmatch(r"px_tasas_(\d{8})\.parquet", fn)
        if m:
            try:
                out[datetime.strptime(m.group(1), "%Y%m%d").date()] = \
                    os.path.join(journal_dir(), fn)
            except ValueError:
                continue
    return out


def _cierre_journal_days() -> Dict[date, str]:
    """{fecha: path} de los cierres COMPLETOS (`cierre_AAAAMMDD.parquet`) que
    guardó el journal local — la copia por máquina de cada partición."""
    out: Dict[date, str] = {}
    try:
        nombres = os.listdir(journal_dir())
    except OSError:
        return out
    for fn in nombres:
        m = re.fullmatch(r"cierre_(\d{8})\.parquet", fn)
        if m:
            try:
                out[datetime.strptime(m.group(1), "%Y%m%d").date()] = \
                    os.path.join(journal_dir(), fn)
            except ValueError:
                continue
    return out


def _prune_journal(max_dias: int = 90, hist_dir: Optional[str] = None) -> None:
    """Higiene: journal más viejo que `max_dias` se borra, pero SÓLO si la
    copia compartida ya lo contiene (15/10, "sin perder historiales"; antes
    era sólo por edad): un `px_tasas_` cuya rueda la base no tiene, o tiene
    con menos filas reales que el journal (p. ej. sólo RC), queda; un
    `cierre_` sin partición, o con una partición armada desde la base (sin
    volumen / puntas) cuando el journal sí las tiene, queda. Esos días los
    consolida `consolidar_journal` / `consolidar_cierres_journal`. Sin
    carpeta de bases no se borra nada. Las marcas `sin_rueda` sí van por
    edad (no son historia)."""
    limite = _now().date() - timedelta(days=max_dias)
    viejos = [_sin_rueda_path(d) for d in _sin_rueda_days() if d < limite]
    if hist_dir is None:
        from backend.services import deltapaths
        hist_dir = deltapaths.historico_dir()
    if hist_dir:
        xlsx = os.path.join(hist_dir, HIST_FILENAME)
        vencidos = {d: p for d, p in _journal_days().items() if d < limite}
        if vencidos:
            todas, reales = _claves_base_cached(xlsx), _claves_reales_base_cached(xlsx)
            for d, p in vencidos.items():
                if _journal_contenido_en_base(p, todas.get(d), reales.get(d)):
                    viejos.append(p)
        for d, p in _cierre_journal_days().items():
            if d < limite and _cierre_contenido(p, cierre_path(hist_dir, d)):
                viejos.append(p)
    for path in viejos:
        try:
            os.remove(path)
        except OSError:
            pass


def _journal_contenido_en_base(path: str, claves_base: Optional[frozenset],
                               claves_reales_base: Optional[frozenset]) -> bool:
    """¿La base ya tiene todo lo de este journal? Por CLAVE (symbol, Código),
    no por conteos (revisión 15/10: con iguales conteos dos máquinas pueden
    tener símbolos distintos — permisos de market data por cuenta): cada fila
    del journal que podría entrar a la base (con las métricas que exige el
    writer) está en la base, y cada una REAL está en la base como real (una
    fila que la base tiene sólo como RC no contiene el precio real). Journal
    ilegible = no contenido (no se toca)."""
    claves = _claves_journal_para_poda(path)
    if claves is None:
        return False
    todas_j, reales_j = claves
    return todas_j <= (claves_base or frozenset()) and reales_j <= (claves_reales_base or frozenset())


def _claves_journal_para_poda(path: str) -> Optional[Tuple[frozenset, frozenset]]:
    """(todas, reales): claves (symbol, Código) de las filas del journal que
    pasan el `dropna(_REQUIRED)` del writer (las que no, nunca pueden estar en
    la base y no frenan la poda). None si no se puede leer."""
    try:
        import pandas as pd
        t = pd.read_parquet(path)
    except Exception:  # noqa: BLE001
        return None
    if not {"symbol", "Código"}.issubset(t.columns):
        return None
    req = [c for c in _REQUIRED if c in t.columns]
    if req:
        t = t.dropna(subset=req)
    claves = list(zip(t["symbol"].astype(str), t["Código"].astype(str)))
    if "Price Source" in t.columns:
        real = t["Price Source"].astype(str).str.strip().ne(PRICE_SOURCE_RC).tolist()
    else:
        real = [True] * len(claves)
    return frozenset(claves), frozenset(k for k, r in zip(claves, real) if r)


_COLS_VIVAS = ("volume", "open", "high", "low", "bid", "offer")
_VIVOS_MEMO: Dict[str, Tuple[Tuple[int, int], bool]] = {}


def _con_datos_vivos(path: str) -> Optional[bool]:
    """¿El parquet de un cierre completo trae datos que sólo da el feed en
    vivo (volumen / OHLC / puntas)? Una partición armada desde la base
    (`cierres.importar_base`) no los tiene. Lee sólo esas columnas, memo por
    (mtime, tamaño). None si no se puede leer."""
    firma = _firma_archivo(path)
    if firma is None:
        return None
    m = _VIVOS_MEMO.get(path)
    if m and m[0] == firma:
        return m[1]
    try:
        import pandas as pd
        import pyarrow.parquet as pq
        cols = [c for c in _COLS_VIVAS if c in pq.read_schema(path).names]
        vivos = bool(cols) and bool(pd.read_parquet(path, columns=cols).notna().any().any())
    except Exception:  # noqa: BLE001
        return None
    if len(_VIVOS_MEMO) > 400:
        _VIVOS_MEMO.clear()
    _VIVOS_MEMO[path] = (firma, vivos)
    return vivos


def _particion_mejorable(journal: str, particion: str) -> bool:
    """Para el catch-up: la partición no está, o está armada desde la base y
    el journal tiene la captura en vivo."""
    if not os.path.isfile(particion):
        return True
    return _con_datos_vivos(journal) is True and _con_datos_vivos(particion) is False


def _simbolos_parquet(path: str) -> Optional[frozenset]:
    try:
        import pandas as pd
        return frozenset(pd.read_parquet(path, columns=["symbol"])["symbol"].astype(str))
    except Exception:  # noqa: BLE001
        return None


def _cierre_contenido(journal: str, particion: str) -> bool:
    """¿La partición compartida ya contiene lo de este `cierre_` del journal?
    Existe, tiene TODOS los símbolos del journal (revisión 15/10: el journal
    de otra máquina puede traer símbolos que la writer no tenía suscriptos) y,
    si el journal tiene datos vivos, la partición también."""
    if not os.path.isfile(particion):
        return False
    j = _con_datos_vivos(journal)
    if j is None:
        return False
    sj, sp = _simbolos_parquet(journal), _simbolos_parquet(particion)
    if sj is None or sp is None or not sj <= sp:
        return False
    if not j:
        return True
    return bool(_con_datos_vivos(particion))


def consolidar_cierres_journal() -> Optional[Dict[str, Any]]:
    """Catch-up del cierre COMPLETO (el par de `consolidar_journal` para las
    particiones `cierres/AAAA/AAAA-MM-DD.parquet`): cada `cierre_AAAAMMDD`
    del journal local sin partición en la carpeta compartida se escribe desde
    el journal (writer; idempotente: la partición se pisa keep-last y un día
    marcado `sin_rueda` se respeta). Antes esa copia local era recuperable
    sólo a mano — un fallo de la partición a las 17:01 seguido de un reinicio
    dejaba el hueco (auditoría 30/09). None = nada para hacer."""
    from backend.services import deltapaths
    if not es_writer():
        return None
    hist_dir = deltapaths.historico_dir()
    if not hist_dir:
        return None
    dias = _cierre_journal_days()
    if not dias:
        return None
    sin_rueda = _sin_rueda_days()
    # Sin partición compartida, o con una armada desde la base (sin volumen /
    # OHLC / puntas) cuando el journal tiene la captura en vivo (15/10).
    pendientes = sorted(d for d, p in dias.items()
                        if d not in sin_rueda and _particion_mejorable(p, cierre_path(hist_dir, d)))
    if not pendientes:
        return None
    import pandas as pd
    hechos: List[str] = []
    errores: Dict[str, str] = {}
    for d in pendientes:
        try:
            escribir_particion(pd.read_parquet(dias[d]), hist_dir, d)
            hechos.append(d.isoformat())
        except Exception as exc:  # noqa: BLE001 — un journal ilegible no frena a los demás
            errores[d.isoformat()] = str(exc)
            logger.warning("[historico_writer] catch-up del cierre completo %s falló: %s", d, exc)
    if hechos:
        logger.warning("[historico_writer] catch-up: particiones del cierre completo repuestas "
                       "desde el journal local: %s", ", ".join(hechos))
        try:
            from backend.services import cierres
            cierres.refresh()
        except Exception:  # noqa: BLE001
            logger.exception("[historico_writer] refresh de cierres tras catch-up falló")
    return {"consolidados": len(hechos), "dias": hechos, "errores": errores}


# ── Resumen FIEL de la base + memoria de lo visto + manifiesto compartido ──
# Lo que la app cree que tiene la base (huecos del chip, "ya guardado hoy",
# consolidación, reconstrucción) sale de `_resumen_base`: {rueda: (filas,
# filas REALES)} leído del espejo parquet si es copia fiel del Excel y, si no,
# del Excel (segundos, UNA vez por cambio: cache por la firma de los dos
# archivos). Antes se miraba sólo el parquet: con OneDrive trayendo el xlsx de
# una máquina y el parquet de otra, el chip acusaba huecos falsos y el botón
# Reconstruir pisaba filas reales con filas RC.
#
# "LA BASE NUNCA PIERDE RUEDAS" (05/10/2026): cada máquina recuerda en su
# journal local (`base_vista.json`, por carpeta de base) la mayor cantidad de
# filas y de filas reales que vio por rueda, y cada guardado deja en la carpeta
# compartida un manifiesto (`base_manifest.json`: host, hora, ruedas) de lo que
# escribió. Si la base en disco tiene MENOS que eso — una rueda que falta,
# filas reales que pasaron a RC, menos de la mitad de las filas — es que
# OneDrive trajo una versión vieja o la pisó otra máquina (la notebook arrancó
# con una réplica atrasada y la escribió: se perdieron 5 ruedas). Mientras
# dure la regresión NO se escribe la base compartida (ni autosave, ni catch-up,
# ni reconstrucción; el journal local sí) salvo que el journal propio pueda
# reponer TODO lo perdido — entonces el guardado lo repone. El superuser ve el
# detalle en el banner: "Reponer del journal" / "Aceptar la base como está".
VISTA_FILENAME = "base_vista.json"            # journal_dir(): memoria de ESTA máquina
MANIFEST_FILENAME = "base_manifest.json"      # carpeta de la base: lo que escribió el último guardado
_MEMORIA_DIAS = 120                           # ventana (calendario) que se vigila
_fechas_cache: tuple = ()                     # ((firma pq, firma xlsx), resumen): el chip lo sondea 1×/min
_vista_mem: tuple = ()                        # (path del json, {xlsx: {rueda: (n, reales)}})
_vista_lock = threading.Lock()
_manifest_cache: tuple = ()                   # (path, firma, data)


class BaseEnRegresion(RuntimeError):
    """La base compartida perdió ruedas que tenía y el journal de esta máquina
    no las puede reponer: no se escribe encima."""

    def __init__(self, detalle: Dict[str, Any]) -> None:
        self.detalle = detalle
        ruedas = ", ".join(d.strftime("%d/%m") for d in detalle.get("bloqueantes") or [])
        m = detalle.get("manifest") or {}
        quien = f" (última escritura: {m['host']} {m['cuando']})" if m.get("host") else ""
        super().__init__(f"la base compartida perdió ruedas que tenía ({ruedas}): OneDrive trajo una versión "
                         f"vieja o la pisó otra máquina{quien} — no escribo encima hasta que vuelvan")


def _host() -> str:
    try:
        return socket.gethostname() or "?"
    except Exception:  # noqa: BLE001
        return "?"


def _xlsx_default() -> Optional[str]:
    from backend.services import deltapaths
    hist_dir = deltapaths.historico_dir()
    return os.path.join(hist_dir, HIST_FILENAME) if hist_dir else None


# ── Writer por rol ────────────────────────────────────────────────────────────
# `HISTORICO_BASE_WRITER` sigue siendo el máster (0 = esta máquina nunca
# escribe lo compartido). Con el flag en 1 y el muro de login puesto, la
# instancia escribe la base compartida sólo si HOY la usó un SUPERUSER
# (`auth.writer_presente`; desde el 15/10 premium ya no — el desk quiere la
# menor cantidad de máquinas escribiendo el historial): la notebook de un
# premium o un básico, o una app que quedó abierta sin nadie, sólo journalea.
# La captura headless (tools/cierre.py) no tiene usuarios: decide el flag,
# como siempre (`_WRITER_HEADLESS`).
_WRITER_HEADLESS = False


def writer_estado() -> Dict[str, Any]:
    """{writer, motivo, usuario}: si ESTA instancia escribe la base compartida
    y por qué. `motivo` es texto para el chip / admin / base_check."""
    from backend.config import settings
    if not settings.historico_base_writer:
        return {"writer": False, "motivo": "base_writer=0", "usuario": None}
    if _WRITER_HEADLESS:
        return {"writer": True, "motivo": "captura headless (decide HISTORICO_BASE_WRITER)", "usuario": None}
    if not settings.auth_enabled:
        return {"writer": True, "motivo": "sin muro de login: todo es superuser", "usuario": None}
    from backend.services import auth
    u = auth.writer_presente()
    if u:
        return {"writer": True, "motivo": f"{u} ({auth.role_of(u)}) usó esta instancia hoy", "usuario": u}
    return {"writer": False, "motivo": "sin superuser conectado hoy en esta instancia", "usuario": None}


def es_writer() -> bool:
    return bool(writer_estado()["writer"])


def _firma_archivo(path: str) -> Optional[Tuple[int, int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (int(st.st_mtime_ns), int(st.st_size))


def _firmas_base(xlsx_path: str) -> tuple:
    return (_firma_archivo(os.path.splitext(xlsx_path)[0] + ".parquet"), _firma_archivo(xlsx_path))


def _resumen_de_frame(fechas: "Any", fuente: "Any" = None) -> Dict[date, Tuple[int, int]]:
    """{rueda: (filas, filas reales)} de una columna fecha_hoy (+ Price Source;
    sin ella todas cuentan como reales). Filas sin fecha se ignoran."""
    import pandas as pd
    if fechas is None or len(fechas) == 0:
        return {}
    f = pd.to_datetime(pd.Series(list(fechas)), errors="coerce")
    ok = f.notna()
    if fuente is None:
        r = pd.Series([True] * len(f))
    else:
        r = pd.Series(list(fuente)).astype(str).str.strip().ne(PRICE_SOURCE_RC)
    t = pd.DataFrame({"f": f[ok].dt.date.values, "r": r[ok].values})
    if not len(t):
        return {}
    g = t.groupby("f")["r"].agg(["size", "sum"])
    return {d: (int(n), int(s)) for d, n, s in zip(g.index, g["size"], g["sum"])}


def _resumen_parquet(pq: str, pd) -> Optional[Dict[date, Tuple[int, int]]]:
    try:
        try:
            t = pd.read_parquet(pq, columns=["fecha_hoy", "Price Source"])
        except Exception:  # noqa: BLE001 — espejo viejo sin Price Source
            t = pd.read_parquet(pq, columns=["fecha_hoy"])
        return _resumen_de_frame(t["fecha_hoy"], t["Price Source"] if "Price Source" in t.columns else None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[historico_writer] espejo parquet ilegible para las ruedas (%s)", exc)
        return None


def _resumen_base(xlsx_path: str) -> Dict[date, Tuple[int, int]]:
    """{rueda: (filas, filas reales)} según la fuente FIEL: el espejo parquet si
    es copia del Excel, si no el Excel; sin archivos → {} (la consolidación
    procede y el dedup protege)."""
    import pandas as pd
    from backend.services import espejo
    pq = os.path.splitext(xlsx_path)[0] + ".parquet"
    hay_pq, hay_xlsx = os.path.isfile(pq), os.path.isfile(xlsx_path)
    if not hay_pq and not hay_xlsx:
        return {}
    if hay_pq and (not hay_xlsx or espejo.espejo_valido(pq, xlsx_path)):
        r = _resumen_parquet(pq, pd)
        if r is not None:
            return r
    if hay_xlsx:
        t0 = time.monotonic()
        try:
            t = pd.read_excel(xlsx_path, usecols=lambda c: c in ("fecha_hoy", "Price Source"))
            r = _resumen_de_frame(t["fecha_hoy"], t["Price Source"] if "Price Source" in t.columns else None)
            logger.info("[historico_writer] ruedas de la base leídas del Excel (el espejo parquet no es copia "
                        "fiel): %d ruedas en %.1f s", len(r), time.monotonic() - t0)
            return r
        except Exception as exc:  # noqa: BLE001 — xlsx corrupto / a medio sincronizar
            logger.warning("[historico_writer] no pude leer las ruedas del Excel (%s)%s", exc,
                           " — uso el espejo parquet aunque no sea fiel" if hay_pq else "")
    if hay_pq:
        return _resumen_parquet(pq, pd) or {}
    return {}


def _fechas_base(xlsx_path: str) -> set:
    """Ruedas presentes en la base (fuente fiel), lectura fresca; deja el
    resumen en el cache y alimenta la memoria de lo visto."""
    global _fechas_cache
    key = _firmas_base(xlsx_path)
    r = _resumen_base(xlsx_path)
    _fechas_cache = (key, r)
    _recordar_vista(xlsx_path, r)
    return set(r)


def _resumen_base_cached(xlsx_path: str) -> Dict[date, Tuple[int, int]]:
    """`_resumen_base` cacheado por la firma (mtime, tamaño) del parquet y del
    xlsx: dos stat por llamada (~µs), la lectura real UNA vez por cambio de
    archivo. Es lo que sondea el chip de la topbar (1 req/min por pestaña)."""
    key = _firmas_base(xlsx_path)
    if key == (None, None):
        return {}
    c = _fechas_cache
    if c and c[0] == key:
        return c[1]
    _fechas_base(xlsx_path)                      # relee y repuebla el cache
    c = _fechas_cache
    return c[1] if c else {}


def _fechas_base_cached(xlsx_path: str) -> set:
    return set(_resumen_base_cached(xlsx_path))


# ── A03 · huella de CONTENIDO por rueda (no sólo conteos) ─────────────────────
# Un reemplazo entre réplicas que PIERDE una fila y GANA otra en la misma rueda
# deja el conteo igual → invisible a regresion_base. Comparamos las claves
# (symbol, Código) con precio REAL que ESTA máquina journaleó contra las que la
# base tiene hoy: si una que escribimos ya no está, se perdió aunque el conteo
# no baje. Preciso (una fila agregada por otro no borra una nuestra → sin falsos
# positivos) y sobre datos que ya tenemos (el journal local).
_claves_cache: tuple = ()                         # (firma base, {rueda: frozenset[(symbol, Código)]})
_journal_claves_cache: Dict[str, tuple] = {}      # path journal → (firma, frozenset real)


def _claves_de_frame(df: "Any", pd) -> Dict[date, frozenset]:
    if not {"fecha_hoy", "symbol", "Código"}.issubset(df.columns):
        return {}
    f = pd.to_datetime(df["fecha_hoy"], errors="coerce")
    ok = f.notna()
    out: Dict[date, set] = {}
    for d, s, c in zip(f[ok].dt.date.values, df["symbol"][ok].astype(str).values,
                       df["Código"][ok].astype(str).values):
        out.setdefault(d, set()).add((s, c))
    return {d: frozenset(v) for d, v in out.items()}


def _claves_base_cached(xlsx_path: str) -> Dict[date, frozenset]:
    """{rueda: claves (symbol, Código)} de la fuente FIEL, cacheado por firma."""
    global _claves_cache
    key = _firmas_base(xlsx_path)
    if key == (None, None):
        return {}
    if _claves_cache and _claves_cache[0] == key:
        return _claves_cache[1]
    import pandas as pd
    from backend.services import espejo
    pq = os.path.splitext(xlsx_path)[0] + ".parquet"
    hay_pq, hay_xlsx = os.path.isfile(pq), os.path.isfile(xlsx_path)
    res: Dict[date, frozenset] = {}
    try:
        if hay_pq and (not hay_xlsx or espejo.espejo_valido(pq, xlsx_path)):
            res = _claves_de_frame(pd.read_parquet(pq, columns=["fecha_hoy", "symbol", "Código"]), pd)
        elif hay_xlsx:
            res = _claves_de_frame(pd.read_excel(xlsx_path, usecols=lambda c: c in ("fecha_hoy", "symbol", "Código")), pd)
        elif hay_pq:
            res = _claves_de_frame(pd.read_parquet(pq, columns=["fecha_hoy", "symbol", "Código"]), pd)
    except Exception as exc:  # noqa: BLE001 — a medio sincronizar / esquema viejo: sin huellas
        logger.debug("[historico_writer] no pude leer claves de la base (%s)", exc)
        res = {}
    _claves_cache = (key, res)
    return res


_claves_reales_cache: tuple = ()


def _claves_reales_base_cached(xlsx_path: str) -> Dict[date, frozenset]:
    """{rueda: claves (symbol, Código) con precio REAL} de la fuente FIEL,
    cacheado por firma (para la poda del journal: una clave que la base tiene
    sólo como RC no contiene el precio real del journal)."""
    global _claves_reales_cache
    key = _firmas_base(xlsx_path)
    if key == (None, None):
        return {}
    if _claves_reales_cache and _claves_reales_cache[0] == key:
        return _claves_reales_cache[1]
    import pandas as pd
    from backend.services import espejo
    pq = os.path.splitext(xlsx_path)[0] + ".parquet"
    hay_pq, hay_xlsx = os.path.isfile(pq), os.path.isfile(xlsx_path)
    cols = ("fecha_hoy", "symbol", "Código", "Price Source")
    res: Dict[date, frozenset] = {}
    try:
        if hay_pq and (not hay_xlsx or espejo.espejo_valido(pq, xlsx_path)):
            df = pd.read_parquet(pq, columns=list(cols))
        elif hay_xlsx:
            df = pd.read_excel(xlsx_path, usecols=lambda c: c in cols)
        else:
            df = None
        if df is not None and "Price Source" in df.columns:
            df = df[df["Price Source"].astype(str).str.strip().ne(PRICE_SOURCE_RC)]
        res = _claves_de_frame(df, pd) if df is not None else {}
    except Exception as exc:  # noqa: BLE001 — sin huellas: la poda no borra nada
        logger.debug("[historico_writer] no pude leer claves reales de la base (%s)", exc)
        res = {}
    _claves_reales_cache = (key, res)
    return res


def _claves_reales_journal(path: str) -> frozenset:
    """Claves (symbol, Código) con precio REAL (no RC) que journaleó esta máquina
    para una rueda; cacheado por firma del parquet."""
    firma = _firma_archivo(path)
    ent = _journal_claves_cache.get(path)
    if ent is not None and ent[0] == firma:
        return ent[1]
    out: frozenset = frozenset()
    try:
        import pandas as pd
        t = pd.read_parquet(path, columns=["symbol", "Código", "Price Source"])
        real = t["Price Source"].astype(str).str.strip().ne(PRICE_SOURCE_RC)
        sub = t[real]
        out = frozenset(zip(sub["symbol"].astype(str), sub["Código"].astype(str)))
    except Exception:  # noqa: BLE001 — journal viejo sin columnas: sin huella
        out = frozenset()
    _journal_claves_cache[path] = (firma, out)
    return out


def contenido_perdido(xlsx_path: str) -> Dict[date, int]:
    """{rueda: nº de claves} que ESTA máquina journaleó con precio real y que la
    base YA NO tiene (reemplazo entre réplicas con igual conteo). {} = sana."""
    claves_base = _claves_base_cached(xlsx_path)
    piso = _now().date() - timedelta(days=_MEMORIA_DIAS)
    out: Dict[date, int] = {}
    for d, p in _journal_days().items():
        if d < piso:
            continue
        faltan = _claves_reales_journal(p) - claves_base.get(d, frozenset())
        if faltan:
            out[d] = len(faltan)
    return out


# Memoria LOCAL (por máquina y por carpeta de base) de lo que se vio en la base.
def _vista_path() -> str:
    return os.path.join(journal_dir(), VISTA_FILENAME)


def _clave_base(xlsx_path: str) -> str:
    return os.path.normcase(os.path.abspath(xlsx_path))


def _vista_todo() -> Dict[str, Dict[date, Tuple[int, int]]]:
    """{base: {rueda: (n, reales)}} de la memoria local, cacheada por path."""
    global _vista_mem
    path = _vista_path()
    with _vista_lock:
        if _vista_mem and _vista_mem[0] == path:
            return _vista_mem[1]
        todo: Dict[str, Dict[date, Tuple[int, int]]] = {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            for base, fechas in (raw.get("bases") or {}).items():
                mem: Dict[date, Tuple[int, int]] = {}
                for k, v in (fechas or {}).items():
                    try:
                        mem[date.fromisoformat(k)] = (int(v[0]), int(v[1]))
                    except (TypeError, ValueError, IndexError):
                        continue
                todo[str(base)] = mem
        except (OSError, ValueError, AttributeError):
            pass
        _vista_mem = (path, todo)
        return todo


def _vista_de(xlsx_path: str) -> Dict[date, Tuple[int, int]]:
    return dict(_vista_todo().get(_clave_base(xlsx_path), {}))


def _vista_guardar(xlsx_path: str, mem: Dict[date, Tuple[int, int]]) -> None:
    global _vista_mem
    path = _vista_path()
    todo = dict(_vista_todo())
    todo[_clave_base(xlsx_path)] = dict(mem)
    tmp = _tmp_de(path)
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"host": _host(), "actualizado": _now().strftime("%Y-%m-%d %H:%M"),
                       "bases": {b: {d.isoformat(): [n, r] for d, (n, r) in sorted(m.items())}
                                 for b, m in todo.items()}}, f)
        os.replace(tmp, path)
    except OSError as exc:
        logger.info("[historico_writer] no pude guardar la memoria de la base (%s)", exc)
        try:
            os.remove(tmp)
        except OSError:
            pass
    with _vista_lock:
        _vista_mem = (path, todo)


def _recordar_vista(xlsx_path: str, resumen: Dict[date, Tuple[int, int]]) -> None:
    """La memoria sólo CRECE: máximo de filas y de filas reales visto por
    rueda, dentro de la ventana `_MEMORIA_DIAS`."""
    if not resumen:
        return
    piso = _now().date() - timedelta(days=_MEMORIA_DIAS)
    mem = _vista_de(xlsx_path)
    cambio = False
    for d, (n, r) in resumen.items():
        if d < piso:
            continue
        p = mem.get(d)
        if p is None or n > p[0] or r > p[1]:
            mem[d] = (max(n, p[0] if p else 0), max(r, p[1] if p else 0))
            cambio = True
    for d in [d for d in mem if d < piso]:
        del mem[d]
        cambio = True
    if cambio:
        _vista_guardar(xlsx_path, mem)


# Manifiesto COMPARTIDO: qué ruedas (y cuántas filas) dejó el último guardado.
def _manifest_path(xlsx_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(xlsx_path)), MANIFEST_FILENAME)


def _manifest_leer(xlsx_path: str) -> Dict[str, Any]:
    """{host, cuando, fechas: {rueda: (n, reales)}} del manifiesto (cacheado
    por firma del archivo); vacío si no hay o no se lee."""
    global _manifest_cache
    path = _manifest_path(xlsx_path)
    firma = _firma_archivo(path)
    if firma is None:
        return {"host": None, "cuando": None, "fechas": {}}
    c = _manifest_cache
    if c and c[0] == path and c[1] == firma:
        return c[2]
    out: Dict[str, Any] = {"host": None, "cuando": None, "fechas": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            out["host"] = raw.get("host")
            out["cuando"] = raw.get("cuando")
            for k, v in (raw.get("fechas") or {}).items():
                try:
                    out["fechas"][date.fromisoformat(k)] = (int(v[0]), int(v[1]))
                except (TypeError, ValueError, IndexError):
                    continue
    except (OSError, ValueError):
        logger.warning("[historico_writer] %s ilegible — se ignora", path)
    _manifest_cache = (path, firma, out)
    return out


def _manifest_escribir(xlsx_path: str, resumen: Dict[date, Tuple[int, int]]) -> None:
    """Best-effort: sin manifiesto sólo se pierde la detección cruzada entre
    máquinas (la memoria local sigue)."""
    global _manifest_cache
    path = _manifest_path(xlsx_path)
    tmp = _tmp_de(path)
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"host": _host(), "cuando": _now().strftime("%Y-%m-%d %H:%M:%S"),
                       "xlsx": os.path.basename(xlsx_path),
                       "fechas": {d.isoformat(): [n, r] for d, (n, r) in sorted(resumen.items())}}, f)
        os.replace(tmp, path)
        _manifest_cache = ()
    except OSError as exc:
        logger.info("[historico_writer] no pude escribir %s (%s)", MANIFEST_FILENAME, exc)
        try:
            os.remove(tmp)
        except OSError:
            pass


def regresion_base(xlsx_path: Optional[str] = None,
                   resumen: Optional[Dict[date, Tuple[int, int]]] = None) -> Dict[date, Dict[str, Any]]:
    """Ruedas que la base TENÍA (memoria local ∪ manifiesto compartido, ventana
    `_MEMORIA_DIAS`) y hoy en disco faltan o se degradaron: {rueda: {motivo,
    antes, ahora}}. {} = sana."""
    if xlsx_path is None:
        xlsx_path = _xlsx_default()
        if not xlsx_path:
            return {}
    if resumen is None:
        resumen = _resumen_base_cached(xlsx_path)
    if not resumen and _firmas_base(xlsx_path) == (None, None):
        return {}                                    # base nueva: no hay nada que perder
    esperado: Dict[date, Tuple[int, int]] = _vista_de(xlsx_path)
    for d, v in _manifest_leer(xlsx_path)["fechas"].items():
        p = esperado.get(d)
        esperado[d] = v if p is None else (max(v[0], p[0]), max(v[1], p[1]))
    piso = _now().date() - timedelta(days=_MEMORIA_DIAS)
    out: Dict[date, Dict[str, Any]] = {}
    for d in sorted(esperado):
        n_esp, r_esp = esperado[d]
        if d < piso or n_esp <= 0:
            continue
        n, r = resumen.get(d, (0, 0))
        if n == 0:
            motivo = "falta"
        elif r_esp > 0 and r == 0:
            motivo = "sus filas reales pasaron a RC"
        elif n * 2 < n_esp:
            motivo = f"quedaron {n} de {n_esp} filas"
        else:
            continue
        out[d] = {"motivo": motivo, "antes": (n_esp, r_esp), "ahora": (n, r)}
    return out


def _reales_por_dia(df: "Any") -> Dict[Any, int]:
    """{fecha_hoy: filas reales (no RC)} de un frame de la base."""
    if df is None or not len(df) or "fecha_hoy" not in df.columns:
        return {}
    if "Price Source" not in df.columns:
        return df.groupby("fecha_hoy").size().to_dict()
    real = df["Price Source"].astype(str).str.strip().ne(PRICE_SOURCE_RC)
    return real.groupby(df["fecha_hoy"]).sum().astype(int).to_dict()


def _journal_reales(path: str) -> int:
    """Filas con precio REAL (no RC) de un parquet del journal; 0 si no se lee."""
    try:
        import pandas as pd
        try:
            t = pd.read_parquet(path, columns=["Price Source"])
            return int(t["Price Source"].astype(str).str.strip().ne(PRICE_SOURCE_RC).sum())
        except Exception:  # noqa: BLE001 — journal viejo sin la columna
            return int(len(pd.read_parquet(path, columns=["fecha_hoy"])))
    except Exception:  # noqa: BLE001
        return 0


def regresion_detalle(xlsx_path: Optional[str] = None,
                      resumen: Optional[Dict[date, Tuple[int, int]]] = None) -> Dict[str, Any]:
    """Para el guard de escritura y el banner: {ruedas, recuperables (el journal
    local las tiene con filas reales), bloqueantes, detalle, manifest}."""
    if xlsx_path is None:
        xlsx_path = _xlsx_default()
    out: Dict[str, Any] = {"ruedas": [], "recuperables": [], "bloqueantes": [], "detalle": {},
                           "manifest": None, "contenido_perdido": {}}
    if not xlsx_path:
        return out
    # A03 (informativo, NO bloquea): filas reales que journaleamos y ya no están
    # en la base aunque el conteo no haya bajado. Separado del gate por conteos.
    try:
        out["contenido_perdido"] = {d.isoformat(): n for d, n in contenido_perdido(xlsx_path).items()}
    except Exception:  # noqa: BLE001 — la detección de contenido jamás frena un guardado
        logger.debug("[historico_writer] contenido_perdido falló", exc_info=True)
    reg = regresion_base(xlsx_path, resumen)
    out["detalle"] = reg
    out["ruedas"] = sorted(reg)
    if not reg:
        return out
    jd = _journal_days()
    for d in out["ruedas"]:
        p = jd.get(d)
        if p and _journal_reales(p) >= max(1, reg[d]["antes"][1] // 2):
            out["recuperables"].append(d)
        else:
            out["bloqueantes"].append(d)
    m = _manifest_leer(xlsx_path)
    out["manifest"] = {"host": m.get("host"), "cuando": m.get("cuando")}
    return out


def aceptar_base_actual() -> Dict[str, Any]:
    """El superuser da por buena la base TAL COMO ESTÁ: la memoria local y el
    manifiesto compartido pasan a describir el disco (lo perdido deja de
    reclamarse y los guardados vuelven a escribir)."""
    global _fechas_cache
    xlsx = _xlsx_default()
    if not xlsx:
        return {"ok": False, "error": "carpeta Delta Bases no montada en esta máquina"}
    _fechas_cache = ()
    resumen = _resumen_base(xlsx)
    piso = _now().date() - timedelta(days=_MEMORIA_DIAS)
    _vista_guardar(xlsx, {d: v for d, v in resumen.items() if d >= piso})
    _manifest_escribir(xlsx, resumen)
    _fechas_cache = ()
    logger.warning("[historico_writer] base ACEPTADA tal como está por el superuser: %d ruedas, última %s",
                   len(resumen), max(resumen).isoformat() if resumen else "—")
    return {"ok": True, "ruedas": len(resumen), "ultima": max(resumen).isoformat() if resumen else None}


def _disparo_vencido(disparo: datetime, ahora: datetime) -> bool:
    """El temporizador del autosave venció mientras el equipo dormía (notebook
    suspendida un fin de semana: el disparo del sábado 17:01 saltó el lunes a
    las 11:14 y evaluó el cierre con el WS recién desconectado por el resume →
    "feed caído al cierre" falso + aviso). Pasada la ventana de reintentos el
    disparo ya no vale: se rearma para el próximo."""
    return ahora > disparo + timedelta(minutes=_VENTANA_MIN)


def _hora_archivo(xlsx_path: str) -> Optional[str]:
    """HH:MM (BA) del último write del espejo parquet — la hora a la que se
    guardó el cierre, válida también en las máquinas que sólo leen la base."""
    pq = os.path.splitext(xlsx_path)[0] + ".parquet"
    try:
        return datetime.fromtimestamp(os.path.getmtime(pq), _TZ).strftime("%H:%M")
    except OSError:
        return None


# ── Calendario hábil (feriados AR vía dias_habiles; sin el módulo, sólo finde) ─
def _es_habil(d: date) -> bool:
    if d.weekday() >= 5:
        return False
    try:
        import dias_habiles
        return d not in dias_habiles.ar_holidays
    except Exception:  # noqa: BLE001 — sin calendario: aproximación lun-vie
        return True


def _hhmm(s: str) -> tuple:
    try:
        hh, mm = (int(x) for x in str(s).split(":", 1))
        return hh, mm
    except ValueError:
        return 17, 1


def _ultimo_cierre_esperado(ahora: datetime, hhmm: str, excluir: Optional[set] = None) -> date:
    """Último día hábil cuyo cierre YA debería estar en la base: hoy si pasó la
    hora del autosave, si no el hábil anterior. Feriados y días marcados
    'sin rueda' por el autosave no cuentan."""
    hh, mm = _hhmm(hhmm)
    d = ahora.date()
    if (ahora.hour, ahora.minute) < (hh, mm):
        d -= timedelta(days=1)
    while not _es_habil(d) or (excluir and d in excluir):
        d -= timedelta(days=1)
    return d


def _atraso_habiles(ultima: Optional[date], esperado: date, excluir: Optional[set] = None) -> Optional[int]:
    """Ruedas que le faltan a la base entre su última fecha y el cierre esperado."""
    if ultima is None:
        return None
    n, d = 0, ultima
    while d < esperado:
        d += timedelta(days=1)
        if _es_habil(d) and not (excluir and d in excluir):
            n += 1
    return n


# ── Marcas locales "sin rueda" ──────────────────────────────────────────────
# Cuando el autosave encuentra un día hábil sin operaciones (feriado que el
# calendario no tiene / mercado cerrado) lo marca en el journal local: el
# estado del cierre no reclama ese día como faltante en esta máquina.
def _sin_rueda_path(d: date) -> str:
    return os.path.join(journal_dir(), f"sin_rueda_{d:%Y%m%d}")


def _marcar_sin_rueda(d: date) -> None:
    try:
        with open(_sin_rueda_path(d), "w", encoding="utf-8") as f:
            f.write("sin rueda\n")
    except OSError as exc:
        # sin la marca, el estado del cierre sigue reclamando el día en esta
        # máquina: que quede en el log por qué
        logger.warning("[historico_writer] no pude marcar %s como sin rueda: %s", d, exc)


def _feed_vivo() -> bool:
    """WS del broker conectado y con market data reciente (feed_alive)."""
    try:
        from backend.services.primary_ws import get_ws_client
        return bool(get_ws_client().feed_alive)
    except Exception:  # noqa: BLE001
        return False


def _feed_estado() -> Tuple[bool, str]:
    """(vivo, motivo) para el guard del autosave. "Muerto" = hay broker
    configurado y el WS está desconectado (nunca logueó, sesión caída) o
    conectado pero más de `_FEED_STALE_S` sin market data. Sin broker
    (dev / tests / paper) cuenta como vivo: ahí decide el guard de operados
    de siempre. Nunca lanza."""
    try:
        from backend.config import settings
        if not settings.primary_user:
            return True, ""
        from backend.services.primary_ws import get_ws_client
        st = get_ws_client().stats() or {}
        if not st.get("connected"):
            return False, "WS del broker desconectado"
        stale = st.get("stale_seconds")
        if stale is not None and stale > _FEED_STALE_S:
            return False, f"sin market data hace {int(stale // 60)} min"
        return True, ""
    except Exception:  # noqa: BLE001
        return True, ""


def _intervalo_reintento(res: Optional[Dict[str, Any]]) -> float:
    """Segundos hasta el próximo intento del autosave: 5 min con el feed
    caído (suele volver solo), 10 min para el resto."""
    return _REINTENTO_FEED_S if (res or {}).get("feed_muerto") else _REINTENTO_S


def _sin_rueda_days() -> set:
    out: set = set()
    try:
        nombres = os.listdir(journal_dir())
    except OSError:
        return out
    for fn in nombres:
        m = re.fullmatch(r"sin_rueda_(\d{8})", fn)
        if m:
            try:
                out.add(datetime.strptime(m.group(1), "%Y%m%d").date())
            except ValueError:
                continue
    return out


# ── Huecos IGNORADOS (decisión del desk, compartida) ───────────────────────
# Una rueda perdida que no se va a reconstruir (dos huecos seguidos: el más
# viejo no tiene de dónde salir; o simplemente no importa) quedaba en el
# banner del superuser y en el log de cada arranque para siempre. "Ignorar
# DD/MM" la anota en `huecos_ignorados.json` EN LA CARPETA DE LA BASE (viaja
# por OneDrive: todas las máquinas, la writer incluida, dejan de reclamarla)
# y `huecos_base` la saltea. NO es "sin rueda": para la reconstrucción de la
# rueda anterior sigue siendo una rueda que falta (no se fabrica una RC desde
# un día ignorado). `deshacer` la vuelve a reclamar.
IGNORADOS_FILENAME = "huecos_ignorados.json"
_ignorados_cache: tuple = ()          # (path, mtime_ns, size, {date: info})


def _ignorados_path() -> Optional[str]:
    from backend.services import deltapaths
    hist_dir = deltapaths.historico_dir()
    return os.path.join(hist_dir, IGNORADOS_FILENAME) if hist_dir else None


def _leer_ignorados(path: str) -> Dict[date, Dict[str, Any]]:
    """{fecha: {quien, cuando}} del JSON. Entradas inválidas se saltean; un
    archivo ilegible cuenta como vacío (queda en el log, no rompe el chip)."""
    import json
    out: Dict[date, Dict[str, Any]] = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except OSError:
        return out
    except ValueError as exc:
        logger.warning("[historico_writer] %s ilegible (%s): se lee como vacío", path, exc)
        return out
    items = raw.get("ignorados") if isinstance(raw, dict) else None
    if not isinstance(items, dict):
        return out
    for k, v in items.items():
        try:
            out[date.fromisoformat(str(k))] = dict(v) if isinstance(v, dict) else {}
        except ValueError:
            continue
    return out


def huecos_ignorados() -> Dict[date, Dict[str, Any]]:
    """Ruedas que el desk decidió no reclamar, cacheadas por (mtime, size) del
    JSON: un stat por llamada (el chip lo pide 1×/min por pestaña); sin
    carpeta de bases o sin archivo, vacío."""
    global _ignorados_cache
    path = _ignorados_path()
    if not path:
        return {}
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = (path, st.st_mtime_ns, st.st_size)
    c = _ignorados_cache
    if c and c[:3] == key:
        return c[3]
    data = _leer_ignorados(path)
    _ignorados_cache = key + (data,)
    return data


def _texto_ignorados(ignorados: Dict[date, Any]) -> str:
    ds = sorted(ignorados)
    n = len(ds)
    muestra = ", ".join(d.strftime("%d/%m") for d in ds[-3:])
    if n > 3:
        muestra = "… " + muestra
    return f"{n} hueco{'s' if n != 1 else ''} ignorado{'s' if n != 1 else ''}: {muestra}"


def ignorar_hueco(dia: date, *, deshacer: bool = False, quien: str = "") -> Dict[str, Any]:
    """Anota (o borra, con `deshacer`) `dia` en el JSON compartido de huecos
    ignorados. Lee el archivo fresco (otra máquina pudo escribir), escritura
    atómica, nunca lanza: {ok, dia, dia_fmt, accion (ignorado | ya | vuelve |
    no_estaba), ignorados, error}."""
    global _ignorados_cache
    import json
    dia_fmt = dia.strftime("%d/%m/%Y")
    res: Dict[str, Any] = {"ok": False, "dia": dia.isoformat(), "dia_fmt": dia_fmt, "accion": None,
                           "ignorados": [], "error": None}
    path = _ignorados_path()
    if not path:
        res["error"] = ("No encontré la carpeta 'Delta Bases' (DELTA_HISTORICO_DIR / "
                        "DELTA_BASES_DIR en secrets.txt).")
        return res
    if dia >= _now().date():
        res["error"] = f"{dia_fmt} no es una rueda pasada"
        return res
    actual = dict(_leer_ignorados(path))
    if deshacer:
        res["accion"] = "vuelve" if actual.pop(dia, None) is not None else "no_estaba"
    elif dia in actual:
        res["accion"] = "ya"
    else:
        actual[dia] = {"quien": quien or "", "cuando": _now().strftime("%Y-%m-%d %H:%M")}
        res["accion"] = "ignorado"
    if res["accion"] in ("ignorado", "vuelve"):
        cuerpo = {"ignorados": {d.isoformat(): actual[d] for d in sorted(actual)}}
        tmp = _tmp_de(path)
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cuerpo, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except OSError as exc:
            try:
                os.remove(tmp)
            except OSError:
                pass
            res["error"] = f"no pude escribir {IGNORADOS_FILENAME}: {exc}"
            return res
        _ignorados_cache = ()
        logger.info("[historico_writer] hueco del %s %s (%s)", dia_fmt,
                    "vuelve a reclamarse" if deshacer else "ignorado", quien or "superuser")
    res["ok"] = True
    res["ignorados"] = [d.isoformat() for d in sorted(actual)]
    return res


def estado_cierre() -> Dict[str, Any]:
    """Estado del cierre para el chip de la topbar, el banner y /admin/salud.
    Costo ~50 µs (stat + listdir + fechas); nunca abre el Excel.

    estado: ok | pendiente | capturado | falta | sin_base
      ok        → el último cierre esperado está en la base compartida
      pendiente → pasó la hora del autosave, hoy no está, ventana de reintentos
      capturado → esta máquina lo journaleó pero la base compartida no lo tiene
      falta     → el cierre esperado no está (¿app cerrada a las 17:01?)
      sin_base  → carpeta Delta Bases no montada (chip oculto)"""
    from backend.config import settings
    from backend.services import deltapaths

    ahora = _now()
    hoy = ahora.date()
    hh, mm = _hhmm(settings.historico_autosave_hhmm)
    we = writer_estado()
    out: Dict[str, Any] = {"estado": "sin_base", "texto": "", "detalle": "",
                           "writer": bool(we["writer"]), "writer_motivo": we["motivo"],
                           "autosave": bool(settings.historico_autosave),
                           "hhmm": f"{hh:02d}:{mm:02d}", "hoy": hoy.isoformat()}
    hist_dir = deltapaths.historico_dir()
    if not hist_dir:
        return out
    xlsx = os.path.join(hist_dir, HIST_FILENAME)
    resumen = _resumen_base_cached(xlsx)
    fechas = set(resumen)
    ultima = max(fechas) if fechas else None
    sin_rueda = _sin_rueda_days()
    esperado = _ultimo_cierre_esperado(ahora, settings.historico_autosave_hhmm, sin_rueda)
    journal = _journal_days()
    atraso = _atraso_habiles(ultima, esperado, sin_rueda)
    r = (_autosave.last_result or {}) if _autosave is not None else {}
    # El último intento del autosave habla del cierre esperado sólo si es de
    # ESE día (a la mañana siguiente `last_result` sigue siendo el de ayer).
    if r.get("dia") and r.get("dia") != esperado.isoformat():
        r = {}
    feed_muerto = r.get("feed_muerto") if r.get("retry") else None
    disparo = ahora.replace(hour=hh, minute=mm, second=0, microsecond=0)
    hasta = (disparo + timedelta(minutes=_VENTANA_MIN)).strftime("%H:%M")
    # Huecos: ruedas anteriores al cierre esperado que a la base le faltan (el
    # chip sólo reclama el ÚLTIMO cierre; un día perdido en el medio quedaba
    # invisible). Sólo el más nuevo lleva de dónde se reconstruye. Los que el
    # desk decidió ignorar (JSON compartido) no se reclaman.
    ignorados = huecos_ignorados()
    huecos = [d for d in huecos_base(fechas, sin_rueda, hoy, ignorados=ignorados) if d != esperado]
    out.update({"ultima": ultima.isoformat() if ultima else None,
                "esperado": esperado.isoformat(), "esperado_fmt": esperado.strftime("%d/%m/%Y"),
                "atraso": atraso, "hoy_en_base": hoy in fechas, "hoy_en_journal": hoy in journal,
                "error": r.get("error"), "feed_muerto": feed_muerto, "hasta": hasta,
                "reintento_min": int(_intervalo_reintento(r) // 60),
                "reconstruible": None, "reconstruible_luego": False,
                "feed_cierres": None, "feed_caido": None,
                "huecos": [d.isoformat() for d in huecos],
                "ignorados": [d.isoformat() for d in sorted(ignorados)],
                "hueco": huecos[-1].isoformat() if huecos else None,
                "hueco_fmt": huecos[-1].strftime("%d/%m/%Y") if huecos else None,
                "hueco_reconstruible": (_fuente_reconstruccion(huecos[-1], fechas, sin_rueda, hoy)
                                        if huecos else None),
                "reconstruccion": _ultima_reconstruccion})
    # Regresión ("la base nunca pierde ruedas"): manda sobre falta / hueco —
    # esos son el síntoma; esto es el diagnóstico y frena las escrituras.
    reg = regresion_detalle(xlsx, resumen=resumen)
    m = reg.get("manifest") or {}
    out.update({"regresion": [d.isoformat() for d in reg["ruedas"]],
                "regresion_fmt": ", ".join(d.strftime("%d/%m") for d in reg["ruedas"]),
                "regresion_recuperables": [d.isoformat() for d in reg["recuperables"]],
                "regresion_bloqueantes": [d.isoformat() for d in reg["bloqueantes"]],
                "regresion_host": m.get("host"), "regresion_cuando": m.get("cuando")})
    if reg["ruedas"]:
        n, nr = len(reg["ruedas"]), len(reg["recuperables"])
        pl = "s" if n != 1 else ""
        out["estado"] = "regresion"
        out["texto"] = f"⚠ la base perdió {n} rueda{pl}"
        out["detalle"] = (f"La base histórica perdió {n} rueda{pl} que tenía ({out['regresion_fmt']}): OneDrive "
                          "trajo una versión vieja o la pisó otra máquina"
                          + (f" (última escritura: {m['host']} {m['cuando']})" if m.get("host") else "")
                          + ". No se escribe encima hasta que vuelvan"
                          + (f"; el journal de esta máquina puede reponer {nr}" if nr else "") + ".")
        return out
    dm = esperado.strftime("%d/%m")
    if esperado in fechas:
        out["estado"] = "ok"
        if esperado == hoy:
            hora = _hora_archivo(xlsx) or r.get("hora")
            out["texto"] = "✓ cierre hoy" + (f" {hora}" if hora else "")
            out["detalle"] = ("Base histórica con el cierre de hoy"
                              + (f" (guardado {hora})" if hora else "")
                              + (f" · {r['rows']} filas" if r.get("rows") else ""))
            pend = r.get("pendientes") or []
            if pend:
                # base guardada, pero fx / acciones / cierre completo fallaron:
                # que no parezca un cierre entero
                out["parcial"] = list(pend)
                out["texto"] += " · parcial"
                out["detalle"] += (f" · PARCIAL: falta {', '.join(pend)} (se reintenta cada "
                                   f"{int(_REINTENTO_FEED_S // 60)} min; la recaptura también)")
        else:
            out["texto"] = f"✓ cierre {dm}"
            quien = (f"hoy se guarda solo a las {hh:02d}:{mm:02d} — dejá la app abierta (o la captura programada)"
                     if out["autosave"] and out["writer"]
                     else f"esta instancia no escribe la base ({out['writer_motivo']}): hoy la guarda la "
                          f"máquina writer a las {hh:02d}:{mm:02d}")
            out["detalle"] = f"Base histórica al día (último cierre {dm}); {quien}"
        if huecos:
            out["detalle"] += f" · hueco el {huecos[-1]:%d/%m}" + (f" (+{len(huecos) - 1})" if len(huecos) > 1 else "")
        if ignorados:
            out["detalle"] += " · " + _texto_ignorados(ignorados)
        return out
    if esperado in journal:
        out["estado"] = "capturado"
        out["texto"] = f"⏳ cierre {dm} capturado"
        out["detalle"] = ("Esta máquina guardó el journal local pero la base compartida todavía no lo "
                          "tiene (se consolida en el próximo guardado / al arrancar la app writer)"
                          + ("" if out["writer"] else f" · esta instancia no escribe la base: {out['writer_motivo']}"))
        return out
    if esperado == hoy:
        mins = (ahora - disparo).total_seconds() / 60.0
        if mins <= _VENTANA_MIN and out["autosave"]:
            out["estado"] = "pendiente"
            if feed_muerto:
                out["texto"] = "⏳ cierre pendiente · feed caído"
                out["detalle"] = (f"A las {hh:02d}:{mm:02d} el feed estaba caído ({feed_muerto}): el autosave no "
                                  f"guarda precios viejos y reintenta cada {out['reintento_min']} min hasta las {hasta}")
            else:
                out["texto"] = "⏳ cierre pendiente"
                out["detalle"] = (f"El autosave de las {hh:02d}:{mm:02d} todavía no guardó "
                                  f"(reintenta cada 10 min hasta las {hasta})")
            return out
    else:
        out["reconstruible"], conteo = _fuente_y_cierres(esperado, fechas, sin_rueda, hoy)
        if out["reconstruible"] is None and conteo is not None:
            # Sin fuente AHORA: lo que ve el feed (para no adivinar) y si
            # todavía puede llegar (el broker manda el cierre previo con la
            # rueda de hoy; el autosave revisa cada 5 min y a las 17:01).
            out["feed_cierres"] = conteo
            out["reconstruible_luego"] = _cierres_por_llegar(conteo, ahora, settings.historico_autosave_hhmm,
                                                              sin_rueda)
            vivo, motivo_feed = _feed_estado()
            out["feed_caido"] = None if vivo else motivo_feed
    # El texto del error (paths de OneDrive, etc.) NO va al tooltip que ven todos
    # los roles: viaja en `error` y lo muestra sólo el banner del superuser.
    out["estado"] = "falta"
    out["texto"] = f"⚠ falta cierre {dm}" + (f" (+{atraso - 1})" if atraso and atraso > 1 else "")
    if r.get("error"):
        motivo = " · el último intento de guardado falló (detalle en el panel)"
    elif feed_muerto:
        motivo = f" · a las {hh:02d}:{mm:02d} el feed estaba caído ({feed_muerto}) y no volvió en la ventana de reintentos"
    else:
        motivo = (f" · ¿la app estaba cerrada a las {hh:02d}:{mm:02d}? "
                  "Programá la captura headless (backend/tools/cierre.py)")
    if out["reconstruible"]:
        motivo += (" · se reconstruye desde los cierres del feed" if out["reconstruible"] == "feed"
                   else " · se reconstruye desde la rueda siguiente de la base")
    elif out.get("reconstruible_luego"):
        c = out["feed_cierres"]
        motivo += (f" · el feed todavía no trae los cierres de esa rueda ({c['en_dia']} de {c['minimo']}): "
                   f"se reconstruye solo cuando lleguen o a las {hh:02d}:{mm:02d}")
    out["detalle"] = (f"La base histórica no tiene el cierre del {dm}"
                      + (f" — atraso {atraso} ruedas" if atraso and atraso > 1 else "")
                      + motivo)
    return out


# El read→concat→write de la base NO es reentrante: dos guardados a la vez
# (autosave 17:01 + botón manual, o doble click del botón — cada POST va a un
# thread distinto del executor) compartían el MISMO tmp determinístico y se
# pisaban (xlsx corrupto promovido a base, o lost update). El tmp+replace
# protege contra un CORTE, no contra concurrencia — esto sí.
_save_lock = threading.Lock()

# Backoff ante un xlsx lockeado (OneDrive sincronizando / abierto en Excel):
# 3 reintentos, después sube el error (el autosave reintenta a los 10 min).
_LOCK_ESPERAS = (2.0, 5.0, 15.0)


def append_and_save(df: "Any", xlsx_path: str, incluir_journal: bool = True,
                    ignorar_regresion: bool = False) -> Dict[str, Any]:
    """Appendea `df` a la base (Excel + espejo Parquet) con la semántica de
    bymaapi.guardar_excel: concat con lo existente, dedup (symbol, Código,
    fecha_hoy) keep last, dropna de métricas, Proy por sufijo 'j'. Escritura
    atómica (tmp + replace) — un corte a mitad de escritura no corrompe la
    base — y SERIALIZADA (_save_lock) — dos guardados concurrentes tampoco.

    `df` puede ser None (consolidación pura). Con `incluir_journal`, mergea
    además los días del journal local que a la base le FALTEN — un cierre que
    la base se perdió se repara solo. Reintenta ante un xlsx lockeado.

    Lanza `BaseEnRegresion` si la base en disco perdió ruedas que tenía y el
    journal local no las repone (ver el bloque "la base nunca pierde ruedas");
    `ignorar_regresion` = el superuser pidió escribir igual (Reponer del journal)."""
    import numpy as np
    import pandas as pd

    with _save_lock:
        for i in range(len(_LOCK_ESPERAS) + 1):
            try:
                return _append_and_save_locked(df, xlsx_path, np, pd, incluir_journal, ignorar_regresion)
            except (PermissionError, OSError) as exc:
                if i == len(_LOCK_ESPERAS):
                    raise
                logger.warning("[historico_writer] base lockeada/inaccesible (%s) — "
                               "reintento en %.0f s", exc, _LOCK_ESPERAS[i])
                time.sleep(_LOCK_ESPERAS[i])
    raise RuntimeError("unreachable")            # pragma: no cover


def _apartar_si_corrupto(xlsx_path: str) -> None:
    """xlsx que no es ni un zip (OneDrive a mitad de sync / Excel que murió
    guardando): se aparta como .corrupto-<fecha> (evidencia, nunca se borra) y
    el write de salida regenera uno limpio. Chequeo de ms, sin abrir el libro."""
    import zipfile
    from backend.services import nube
    try:
        if not os.path.isfile(xlsx_path) or zipfile.is_zipfile(xlsx_path):
            return
    except OSError:
        return
    # Un marcador de OneDrive sin bajar NO es un zip (is_zipfile traga el
    # EINVAL y devuelve False) pero tampoco está corrupto: no se aparta. El
    # espejo es copia fiel (por eso estamos acá) y el write de salida lo
    # regenera igual. 04/11: PC nueva con la base entera 'sólo en la nube'.
    if nube.es_marcador(xlsx_path):
        logger.warning("[historico_writer] %s: no se aparta (se regenera desde el espejo)", nube.remedio(xlsx_path))
        return
    marca = _now().strftime("%Y%m%d-%H%M%S")
    respaldo = f"{xlsx_path}.corrupto-{marca}"
    try:
        os.replace(xlsx_path, respaldo)
    except OSError as exc_mv:
        raise RuntimeError(
            f"La base {xlsx_path} está corrupta pero no se pudo apartar "
            f"({exc_mv}) — ¿archivo abierto en Excel? Cerralo y reintentá."
        ) from exc_mv
    logger.warning("[historico_writer] base xlsx CORRUPTA — apartada como %s; "
                   "se regenera desde el espejo parquet", respaldo)


def _leer_base(xlsx_path: str, pd) -> "Any":
    """Lee la base existente con AUTO-RECUPERACIÓN: si el xlsx está corrupto
    (OneDrive a mitad de sync, Excel que murió guardando, write viejo no
    atómico) pero el espejo parquet está sano, el corrupto se renombra a
    .corrupto-<fecha> (evidencia, nunca se borra) y la base sigue desde el
    espejo — el write de salida regenera un xlsx limpio. Sin espejo sano, el
    error sube con la instrucción de recuperación manual."""
    # Espejo parquet FIEL (misma regla que historico_byma._pick_source, en
    # `espejo.espejo_valido`: firma del Excel en el sidecar, o mtime estricto
    # si no hay firma): leerlo en vez del Excel — 28 ms vs ~18 s de read_excel
    # con un año de base, todo con el GIL tomado en plena app. Antes había 2 s
    # de gracia: una corrección a mano justo después del guardado (o un Excel
    # sincronizado por OneDrive con mtime viejo) se ignoraba y el próximo
    # guardado la pisaba (auditoría R06).
    from backend.services import espejo
    pq_fresh = os.path.splitext(xlsx_path)[0] + ".parquet"
    try:
        if espejo.espejo_valido(pq_fresh, xlsx_path):
            prev = pd.read_parquet(pq_fresh)
            prev["fecha_hoy"] = pd.to_datetime(prev["fecha_hoy"]).dt.date
            _apartar_si_corrupto(xlsx_path)     # evidencia, como el camino lento
            return prev
    except Exception as exc:  # noqa: BLE001 — espejo roto: el Excel manda
        logger.warning("[historico_writer] espejo parquet ilegible (%s) — leo el Excel", exc)
    try:
        prev = pd.read_excel(xlsx_path, parse_dates=["fecha_hoy"])
        prev["fecha_hoy"] = pd.to_datetime(prev["fecha_hoy"]).dt.date
        # El Excel lo edita gente (y OneDrive lo pisa): una celda con texto o
        # un entero gigante no puede voltear el guardado entero.
        return _normalizar_numericas(prev, f"Excel {os.path.basename(xlsx_path)}")
    except Exception as exc_xlsx:  # noqa: BLE001 — BadZipFile/ValueError/etc.
        pq = os.path.splitext(xlsx_path)[0] + ".parquet"
        try:
            import pandas as _pd
            prev = _pd.read_parquet(pq)
            prev["fecha_hoy"] = _pd.to_datetime(prev["fecha_hoy"]).dt.date
        except Exception as exc_pq:  # noqa: BLE001
            from backend.services import nube as _nube
            if _nube.ilegible_por_nube(xlsx_path, exc_xlsx) or _nube.ilegible_por_nube(pq, exc_pq):
                raise RuntimeError(f"No guardo: {_nube.remedio(xlsx_path)}.") from exc_xlsx
            raise RuntimeError(
                f"La base {xlsx_path} está ilegible ({exc_xlsx}) y el espejo "
                f"parquet tampoco se pudo leer ({exc_pq}). Recuperación manual: "
                "restaurar el xlsx desde el Historial de versiones de OneDrive."
            ) from exc_xlsx
        # El Excel es un marcador de OneDrive sin bajar (no corrupto): acá el
        # espejo NO es fiel (si lo fuera habríamos salido arriba), así que
        # seguir desde el parquet perdería lo que el Excel tiene de más. Ni se
        # aparta ni se guarda: el autosave reintenta solo.
        from backend.services import nube
        if nube.ilegible_por_nube(xlsx_path, exc_xlsx):
            raise RuntimeError(f"No guardo: {nube.remedio(xlsx_path)}.") from exc_xlsx
        marca = _now().strftime("%Y%m%d-%H%M%S")
        respaldo = f"{xlsx_path}.corrupto-{marca}"
        try:
            os.replace(xlsx_path, respaldo)
        except OSError as exc_mv:
            raise RuntimeError(
                f"La base {xlsx_path} está corrupta pero no se pudo apartar "
                f"({exc_mv}) — ¿archivo abierto en Excel? Cerralo y reintentá."
            ) from exc_mv
        logger.warning("[historico_writer] base xlsx CORRUPTA (%s) — apartada como %s; "
                       "regenerando desde el espejo parquet (%d filas)",
                       exc_xlsx, respaldo, len(prev))
        return prev


def _append_and_save_locked(df: "Any", xlsx_path: str, np, pd,
                            incluir_journal: bool = True, ignorar_regresion: bool = False) -> Dict[str, Any]:
    global _fechas_cache
    prev = None
    pq_solo = os.path.splitext(xlsx_path)[0] + ".parquet"
    if os.path.exists(xlsx_path):
        prev = _leer_base(xlsx_path, pd)
    elif os.path.isfile(pq_solo):
        # Base SÓLO en parquet (xlsx apartado por corrupto, sync a medias,
        # corte entre las dos escrituras): antes se ignoraba y el guardado
        # pisaba el espejo con el día nuevo — la historia se perdía salvo lo
        # que rescatara el journal (≤ 90 días). El lector ya aceptaba el
        # parquet suelto; el writer tiene que hacer lo mismo. Si existe pero
        # no se puede leer, NO se sigue: pisar una base ilegible es borrarla.
        try:
            prev = pd.read_parquet(pq_solo)
            prev["fecha_hoy"] = pd.to_datetime(prev["fecha_hoy"]).dt.date
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"La base histórica existe sólo como parquet y no se pudo leer ({exc}). "
                f"No guardo para no pisarla: revisá {pq_solo}") from exc
        logger.warning("[historico_writer] sin %s: base leída del espejo parquet (%d filas)",
                       os.path.basename(xlsx_path), len(prev))

    # "La base nunca pierde ruedas": lo que se va a reescribir (prev) contra lo
    # que esta máquina vio y lo que dice el manifiesto compartido. Si a la base
    # le faltan ruedas que el journal local no puede reponer, NO se escribe —
    # escribir desde una réplica vieja de OneDrive propaga la pérdida a todos.
    res_prev = (_resumen_de_frame(prev["fecha_hoy"], prev["Price Source"] if "Price Source" in prev.columns else None)
                if prev is not None and len(prev) else {})
    reg = regresion_detalle(xlsx_path, resumen=res_prev)
    if reg["bloqueantes"] and not ignorar_regresion:
        raise BaseEnRegresion(reg)
    if reg["ruedas"]:
        logger.warning("[historico_writer] la base perdió %s — %s",
                       ", ".join(d.strftime("%d/%m") for d in reg["ruedas"]),
                       "las repongo desde el journal local" if not reg["bloqueantes"]
                       else "escribo igual por pedido del superuser y repongo del journal lo que hay")
    degradadas = set(reg["ruedas"])

    frames = [prev] if prev is not None else []
    consolidados = 0
    if incluir_journal:
        en_base = set(prev["fecha_hoy"]) if prev is not None else set()
        dias_df = set(df["fecha_hoy"]) if df is not None and len(df) else set()
        reales_base: Optional[Dict[Any, int]] = None
        for dia, path in sorted(_journal_days().items()):
            # La rueda que viene fresca en `df` (hoy, o la que la reconstrucción
            # acaba de journalear) no se duplica desde el journal; de ahí entran
            # las que a la base le FALTAN, las que perdió (regresión) si el
            # journal las tiene con filas reales, y las que la base tiene SÓLO
            # como RC si el journal las capturó reales (las reales pisan a las
            # RC por símbolo en el dedup keep-last de abajo).
            if dia in dias_df:
                continue
            if dia in en_base and (dia not in degradadas or _journal_reales(path) == 0):
                if reales_base is None:
                    reales_base = _reales_por_dia(prev)
                if reales_base.get(dia, 0) > 0 or _journal_reales(path) == 0:
                    continue
            try:
                jf = pd.read_parquet(path)
                jf["fecha_hoy"] = pd.to_datetime(jf["fecha_hoy"]).dt.date
                frames.append(jf)
                consolidados += 1
                logger.info("[historico_writer] %s %s desde el journal local",
                            "reponiendo" if dia in degradadas else "consolidando", dia)
            except Exception as exc:  # noqa: BLE001 — un journal roto no frena la base
                logger.warning("[historico_writer] journal %s ilegible: %s", path, exc)
    if df is not None and len(df):
        frames.append(df)
    if not frames:
        return {"total_rows": 0, "xlsx": xlsx_path, "parquet": None, "consolidados": 0}
    df_final = pd.concat(frames, ignore_index=True)
    # Red de seguridad para TODO lo que entra (base, journal, filas nuevas):
    # las métricas van a parquet/Excel como float64 o no van (dropna abajo).
    df_final = _normalizar_numericas(df_final, "base + journal + filas nuevas")

    df_last = df_final.drop_duplicates(subset=["symbol", "Código", "fecha_hoy"], keep="last")
    df_last = df_last.dropna(subset=[c for c in _REQUIRED if c in df_last.columns])
    df_last = df_last.copy()
    df_last["Proy"] = np.where(df_last["Código"].astype(str).str.endswith("j"), 1, 0)

    # Excel no acepta datetimes tz-aware (mataría el guardado entero).
    for col in df_last.columns:
        if isinstance(df_last[col].dtype, pd.DatetimeTZDtype):
            df_last[col] = df_last[col].dt.tz_localize(None)

    # 1) Espejo parquet PRIMERO (99 ms): es lo que lee la app y lo que lee el
    #    próximo guardado. Columnas de texto con tipos mixtos rompen pyarrow
    #    (read_excel devolvía 'Price Date' como int y el df nuevo str) → string.
    from backend.services import espejo
    pq_path = os.path.splitext(xlsx_path)[0] + ".parquet"
    mirror = espejo.normalizar_texto(df_last.copy())
    tmp_pq = pq_path + ".tmp"
    mirror.to_parquet(tmp_pq, index=False)
    os.replace(tmp_pq, pq_path)

    # 2) Excel (para el equipo / bymaapi) en un SUBPROCESO: openpyxl es Python
    #    puro y con un año de base son ~35 s con el GIL tomado — cada request y
    #    tick del server se frenaba mientras tanto. El hijo lee el parquet recién
    #    escrito y escribe el tmp; acá sólo el replace (atómico, con los
    #    reintentos ante lock del caller). Si el hijo falla, se escribe acá.
    tmp = xlsx_path + ".tmp.xlsx"
    if not _xlsx_en_subproceso(pq_path, tmp):
        df_last.to_excel(tmp, index=False)
    os.replace(tmp, xlsx_path)
    # El espejo tiene que quedar NO más viejo que el xlsx (regla de lectura
    # sin firma de _pick_source / _leer_base): re-estampar su mtime después
    # del replace…
    try:
        os.utime(pq_path, None)
    except OSError:
        pass
    # …y dejar la FIRMA del xlsx recién escrito junto al espejo: la próxima
    # lectura sabe que este parquet es copia de ESTE Excel; cualquier cambio
    # posterior del Excel (mtime o tamaño) hace ganar al Excel.
    from backend.services import espejo
    espejo.marcar_espejo(pq_path, xlsx_path)
    # Manifiesto compartido + memoria local de lo que quedó escrito.
    resumen_final = _resumen_de_frame(df_last["fecha_hoy"],
                                      df_last["Price Source"] if "Price Source" in df_last.columns else None)
    _manifest_escribir(xlsx_path, resumen_final)
    _recordar_vista(xlsx_path, resumen_final)
    _fechas_cache = ()

    return {"total_rows": len(df_last), "xlsx": xlsx_path, "parquet": pq_path,
            "consolidados": consolidados}


_XLSX_HIJO = ("import sys, pandas as pd\n"
              "df = pd.read_parquet(sys.argv[1])\n"
              "df.to_excel(sys.argv[2], index=False)\n")


def _xlsx_en_subproceso(pq_path: str, tmp_xlsx: str) -> bool:
    """Escribe `tmp_xlsx` desde el parquet en un intérprete aparte (mismo
    venv). True si quedó escrito; False → el caller lo hace en proceso."""
    import subprocess
    import sys
    try:
        r = subprocess.run([sys.executable, "-c", _XLSX_HIJO, pq_path, tmp_xlsx],
                           capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("[historico_writer] xlsx en subproceso no corrió (%s) — escribo en proceso", exc)
        return False
    if r.returncode != 0 or not os.path.isfile(tmp_xlsx):
        detalle = (r.stderr or r.stdout or "").strip().splitlines()
        logger.warning("[historico_writer] xlsx en subproceso falló (rc=%s: %s) — escribo en proceso",
                       r.returncode, detalle[-1] if detalle else "?")
        return False
    return True


def _ya_guardado_hoy(xlsx_path: str) -> bool:
    """Chequeo rápido vía el espejo parquet (ms). Sin parquet devolvemos False
    y seguimos: el dedup del append garantiza que no se duplique nada."""
    return _now().date() in _fechas_base(xlsx_path)


def consolidar_journal(*, reponer: bool = False) -> Optional[Dict[str, Any]]:
    """Mergea a la base los días del journal local que le FALTEN (o que perdió:
    regresión con filas reales en el journal), sin armar filas nuevas. Corre al
    ARRANCAR la app (catch-up): si la base se perdió un cierre que esta máquina
    sí capturó (app caída a las 17:01, xlsx lockeado, conflicto de OneDrive),
    se repara acá. None = nada para hacer. Con la base en regresión por ruedas
    que este journal NO tiene, no escribe (`skipped`); `reponer` = el botón
    "Reponer del journal" del banner: escribe igual lo que hay, sin exigir
    ser writer."""
    from backend.services import deltapaths
    if not es_writer() and not reponer:
        return None
    hist_dir = deltapaths.historico_dir()
    if not hist_dir:
        return None
    dias = _journal_days()
    if not dias:
        return None
    xlsx = os.path.join(hist_dir, HIST_FILENAME)
    resumen = _resumen_base_cached(xlsx)
    fechas = set(resumen)
    reg = regresion_detalle(xlsx, resumen=resumen)
    # Faltan, se degradaron (regresión) o la base los tiene SÓLO como RC y este
    # journal los capturó reales (15/10: antes un día RC nunca subía a real).
    pendientes = sorted(d for d, p in dias.items()
                        if d not in fechas
                        or ((d in reg["detalle"] or resumen.get(d, (0, 0))[1] == 0)
                            and _journal_reales(p) > 0))
    if not pendientes:
        return None
    fmt = ", ".join(str(d) for d in pendientes)
    if reg["bloqueantes"] and not reponer:
        logger.warning("[historico_writer] catch-up frenado: la base perdió %s y este journal no las tiene "
                       "(sí podría reponer %s) — ver el banner",
                       ", ".join(str(d) for d in reg["bloqueantes"]),
                       ", ".join(str(d) for d in reg["recuperables"]) or "ninguna")
        return {"skipped": "base en regresión", "consolidados": 0,
                "bloqueantes": [d.isoformat() for d in reg["bloqueantes"]],
                "recuperables": [d.isoformat() for d in reg["recuperables"]]}
    logger.warning("[historico_writer] catch-up: a la base le faltan %s — consolidando "
                   "desde el journal local", fmt)
    try:
        res = append_and_save(None, xlsx, ignorar_regresion=reponer)
    except BaseEnRegresion as exc:           # el disco cambió entre el chequeo y la escritura
        logger.warning("[historico_writer] catch-up frenado: %s", exc)
        return {"skipped": str(exc), "consolidados": 0}
    # Una rueda que la base NO tenía (capturada por una instancia que ese día
    # no era writer) entra sin fila FX: el save_today no-writer no la journalea.
    # CCL/MEP desde la columna FX de las patas en pesos + A3500 (best-effort;
    # el merge FX nunca pisa celdas con valor).
    for d in pendientes:
        if d in fechas:
            continue
        try:
            import pandas as pd
            jf = pd.read_parquet(dias[d])
            jf = jf[pd.to_datetime(jf["fecha_hoy"]).dt.date == d]
            fila = _fx_row_reconstruida(d, _fx_desde_journal(jf))
            if fila:
                _guardar_fx(hist_dir, fila=fila)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[historico_writer] FX del %s desde el journal falló: %s", d, exc)
    try:
        from backend.services import historico_byma
        historico_byma.refresh()
    except Exception:  # noqa: BLE001
        logger.exception("[historico_writer] refresh tras catch-up falló")
    return res


def estado() -> Dict[str, Any]:
    """Estado de la base para /admin/salud: última fecha guardada, atraso en
    ruedas vs el último cierre esperado (calendario de feriados AR + días
    marcados 'sin rueda'), journal local, chip y el último autosave."""
    from backend.services import deltapaths
    e = estado_cierre()
    out: Dict[str, Any] = {"writer": e["writer"], "cierre": e["texto"] or "—"}
    hist_dir = deltapaths.historico_dir()
    if not hist_dir:
        out["error"] = "carpeta Delta Bases no montada en esta máquina"
        return out
    xlsx = os.path.join(hist_dir, HIST_FILENAME)
    fechas = _fechas_base_cached(xlsx)
    out["ultima_fecha"] = e["ultima"] or "—"
    out["esperado"] = e["esperado"]
    out["atraso_habiles"] = e["atraso"]
    out["ok"] = e["estado"] == "ok"
    out["detalle"] = e["detalle"]
    out["regresion"] = e.get("regresion") or []
    dias_j = _journal_days()
    out["journal_dias"] = len(dias_j)
    pend = sorted(d for d in dias_j if d not in fechas)
    if pend:
        out["journal_pendiente"] = ", ".join(str(d) for d in pend)
    try:
        import pandas as _pd
        pq_fx = os.path.splitext(os.path.join(hist_dir, FX_FILENAME))[0] + ".parquet"
        if os.path.isfile(pq_fx):
            f = _pd.read_parquet(pq_fx, columns=["fecha_hoy"])["fecha_hoy"]
            out["fx_ultima"] = str(_pd.to_datetime(f).max().date())
    except Exception:  # noqa: BLE001
        pass
    if _autosave is not None and _autosave.last_result:
        r = _autosave.last_result
        out["ultimo_autosave"] = (r.get("skipped") or r.get("error")
                                  or f"OK {r.get('rows')} filas")
    try:
        from backend.services import cierres
        out["cierre_completo"] = cierres.status_texto()
    except Exception:  # noqa: BLE001
        pass
    return out


def save_today(force: bool = False) -> Dict[str, Any]:
    """Orquesta el guardado del día. `force=True` (botón manual del superuser)
    saltea los guards de calendario/actividad, nunca el dedup."""
    from backend.config import settings
    from backend.services import deltapaths, historico_byma

    res: Dict[str, Any] = {"ok": False, "skipped": None, "error": None,
                           "rows": 0, "operados": 0, "total_rows": None, "xlsx": None,
                           "dia": _now().date().isoformat()}
    hist_dir = deltapaths.historico_dir()
    if not hist_dir:
        res["error"] = ("No encontré la carpeta 'Delta Bases' (DELTA_HISTORICO_DIR / "
                        "DELTA_BASES_DIR en secrets.txt).")
        return res
    xlsx = os.path.join(hist_dir, HIST_FILENAME)
    res["xlsx"] = xlsx

    if not force:
        if _now().weekday() >= 5:
            res["skipped"] = "fin de semana"
            return res
        if not _es_habil(_now().date()):
            # Feriado del calendario: antes caía al guard de operados y, con el
            # feed conectado pero mudo todo el día, el guard de feed de abajo
            # habría avisado "caído" y reintentado toda la tarde.
            res["skipped"] = "feriado (calendario AR)"
            return res
        if _ya_guardado_hoy(xlsx):
            res["skipped"] = "la base ya tiene filas de hoy"
            return res
        vivo, motivo = _feed_estado()
        res["feed_vivo"] = vivo
        if not vivo:
            # Con el feed muerto, lo que hay en el store son los últimos precios
            # que llegaron ANTES de la caída (un feed que murió a las 15:00 deja
            # 'last' de las 15:00 con fecha de hoy y pasaría el guard de
            # operados): no se guardan como cierre. Se avisa al superuser, se
            # reintenta cada 5 min y, si no vuelve, mañana el cierre se
            # reconstruye desde los cierres del feed (`reconstruir_cierre`).
            res["skipped"] = f"feed caído al cierre ({motivo}): no guardo precios viejos como cierre"
            res["retry"] = True
            res["feed_muerto"] = motivo
            return res

    df = build_rows()
    res["rows"] = int(len(df))
    res["operados"] = operados_hoy(df)
    if len(df) == 0:
        # error (no skip): en día hábil un store vacío es una anomalía y el
        # autosave debe REINTENTAR (feed que se cae justo a las 17:01)
        res["error"] = "sin datos en el store (¿feed caído?)"
        return res
    if not force and res["operados"] < settings.historico_autosave_min_operados:
        res["skipped"] = (f"sólo {res['operados']} bonos operaron hoy "
                          f"(mínimo {settings.historico_autosave_min_operados}: ¿feriado?)")
        # "Sin rueda" sólo con evidencia POSITIVA: el feed está vivo (WS conectado
        # y recibiendo) y aun así nadie operó → feriado no listado; el chip no
        # reclama el día. Con el feed caído a las 17:01 los cierres pegajosos de
        # ayer también dan 0 operados: ahí NO se marca y el autosave reintenta
        # (antes marcaba igual y el día perdido quedaba en verde para siempre).
        res["sin_rueda"] = _feed_vivo()
        if res["sin_rueda"]:
            _marcar_sin_rueda(_now().date())
        else:
            res["retry"] = True
        return res

    # 1) JOURNAL LOCAL primero: el día queda capturado aunque la base falle.
    try:
        res["journal"] = write_journal(df)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[historico_writer] journal local no guardado: %s", exc)
        res["journal_error"] = str(exc)

    # 2) Base compartida (OneDrive) — sólo si esta máquina es writer (el
    #    botón manual la escribe siempre).
    we = writer_estado()
    if not we["writer"] and not force:
        if res.get("journal_error"):
            # En una máquina que NO es writer el journal ES el guardado: sin
            # él no hay nada capturado. Antes devolvía ok=True igual y el
            # autosave cortaba ahí (éxito falso, auditoría 30/09).
            res["error"] = f"journal local no guardado: {res['journal_error']}"
            res["retry"] = True
            return res
        res["ok"] = True
        res["skipped"] = f"{we['motivo']}: sólo journal local (la consolida otra máquina)"
        try:                                   # cierre completo: también al journal local
            _guardar_cierre(hist_dir, df, force=force, solo_journal=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[historico_writer] journal del cierre completo falló: %s", exc)
            res["pendientes"] = ["cierre"]
        return res
    try:
        saved = append_and_save(df, xlsx)
        res.update(saved)
        res["ok"] = True
        res["hora"] = _now().strftime("%H:%M")
        _prune_journal(hist_dir=hist_dir)
    except BaseEnRegresion as exc:
        # El día ya quedó en el journal local; la base compartida no se toca
        # hasta que vuelvan las ruedas perdidas (o el superuser las reponga /
        # acepte la base). El autosave reintenta dentro de su ventana.
        res["skipped"] = str(exc)
        res["retry"] = True
        res["regresion"] = [d.isoformat() for d in exc.detalle.get("bloqueantes") or []]
        logger.warning("[historico_writer] cierre de hoy sólo en el journal local: %s", exc)
        return res
    except Exception as exc:  # noqa: BLE001
        logger.exception("[historico_writer] guardado falló")
        res["error"] = str(exc)
        return res
    # Los componentes que siguen son best-effort respecto de la BASE (un FX
    # caído jamás voltea el cierre de bonos ya guardado), pero un fallo no
    # es "éxito": queda en `pendientes` y el autosave lo reintenta sólo a él
    # (`completar_cierre`); la recaptura también vuelve sobre los tres.
    pendientes: List[str] = []
    # Historial FX del día (cable/MEP/canje/A3500): 1 fila, archivo propio.
    try:
        fxres = _guardar_fx(hist_dir)
        if fxres:
            res["fx_filas"] = fxres["filas"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("[historico_writer] historial FX falló: %s", exc)
        pendientes.append("fx")
    # Cierre de acciones / CEDEARs / Merval (price action en Históricos).
    try:
        acres = _guardar_acciones(hist_dir)
        if acres:
            res["acciones_filas"] = acres["hoy"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("[historico_writer] historial de acciones falló: %s", exc)
        pendientes.append("acciones")
    # Cierre COMPLETO del día (todos los símbolos del store + métricas de los
    # bonos): partición cierres/AAAA/AAAA-MM-DD.parquet.
    try:
        cres = _guardar_cierre(hist_dir, df, force=force)
        if cres:
            res["cierre_filas"] = cres["filas"]
            res["cierre_opero"] = cres["opero"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("[historico_writer] cierre completo falló: %s", exc)
        pendientes.append("cierre")
    if pendientes:
        res["pendientes"] = pendientes
        logger.warning("[historico_writer] base guardada pero el cierre quedó PARCIAL: falta %s "
                       "— se reintenta cada %d min", ", ".join(pendientes), int(_REINTENTO_FEED_S // 60))
    try:
        historico_byma.refresh()          # Qué pasó / Históricos ven el día nuevo ya
    except Exception:  # noqa: BLE001
        logger.exception("[historico_writer] refresh del histórico falló")
    try:
        from backend.services import acciones_hist, cierres
        acciones_hist.refresh()
        cierres.refresh()
    except Exception:  # noqa: BLE001
        logger.exception("[historico_writer] refresh del histórico de acciones falló")
    logger.info("[historico_writer] base guardada: %d filas de hoy (%d operados) → %s",
                res["rows"], res["operados"], xlsx)
    return res


# ── Reconstrucción de un cierre perdido ────────────────────────────────────
# La app no corría a las 17:01 (o el feed estuvo muerto toda la tarde) y a la
# base le falta la rueda D. El precio de cierre de D sobrevive en dos lados:
#   feed  durante la rueda siguiente el broker manda, por símbolo, el cierre
#         previo (CL) con su fecha: si es D, ES el cierre de D. Vale sólo
#         mientras el feed esté en la rueda D+1.
#   base  las filas de la rueda siguiente (D+1) guardan ese mismo cierre en
#         `Close Price`: vale para siempre, una vez que D+1 está guardada.
# Con el precio se recalculan TIREA/TNA/TEM/paridad/duration con liquidación
# al hábil siguiente de D (24hs — la misma fecha que usó la tabla de Curvas
# ese día), con el mismo camino que build_rows (especie en pesos de un
# hard-dollar → ficha nativa ÷ FX, acá el FX implícito de los CIERRES). Las
# filas van marcadas `Price Source = RC`. Sólo se recupera el último día de un
# hueco (nadie guarda el cierre de D-1 después de D). Lo que NO vuelve:
# volumen / OHLC / puntas del cierre completo (la partición sale de la base,
# sin ellos) y la caución del día en la serie FX.
PRICE_SOURCE_RC = "RC"
_MAX_HUECOS = 15                      # ruedas hacia atrás que se revisan
_ESPERA_SNAPSHOT_S = 240.0            # al arrancar: cuánto esperar los cierres del feed
_ESPERA_WRITER_S = 300.0              # al arrancar: cuánto esperar a que entre un superuser (writer por rol)
# Durante el día: cada cuánto mira el autosave si un hueco ya tiene de dónde
# rearmarse (17/12: la app abierta antes de que el broker mande el cierre
# previo intentaba UNA vez al arrancar y recién de nuevo a las 17:01; quien
# cerraba antes perdía la rueda para siempre) y cuántas veces lo intenta por
# día una vez que hay fuente (cada intento son ~500 TIRs en un thread).
_REVISAR_HUECO_S = 300.0
_REINTENTOS_HUECO = 3
_reconstruir_lock = threading.Lock()
_ultima_reconstruccion: Optional[Dict[str, Any]] = None


def _habil_siguiente(d: date, excluir: Optional[set] = None) -> date:
    d += timedelta(days=1)
    while not _es_habil(d) or (excluir and d in excluir):
        d += timedelta(days=1)
    return d


def _habil_anterior(d: date, excluir: Optional[set] = None) -> date:
    d -= timedelta(days=1)
    while not _es_habil(d) or (excluir and d in excluir):
        d -= timedelta(days=1)
    return d


def _settle_24hs(dia: date) -> str:
    """Liquidación 24hs de la rueda `dia`: el hábil siguiente en que se
    liquida (DD/MM/AAAA), igual que `pricing.settlement_date_str("24hs")`
    evaluada ese día."""
    import dias_habiles
    return dias_habiles.liquidacion(dia, 1).strftime("%d/%m/%Y")


def huecos_base(fechas: Optional[set] = None, sin_rueda: Optional[set] = None,
                hoy: Optional[date] = None, max_ruedas: int = _MAX_HUECOS,
                ignorados: Optional[Dict[date, Any]] = None) -> List[date]:
    """Ruedas de las últimas `max_ruedas` (anteriores a HOY, hoy es cosa de
    `save_today`) que a la base le faltan, ascendente. Feriados y días
    marcados sin rueda no cuentan; las ruedas que el desk decidió IGNORAR
    (`huecos_ignorados`) faltan igual pero no se reclaman. Con la base vacía
    sólo la última rueda: no hay historia contra la que medir un hueco. ~µs
    con `fechas` dado."""
    if fechas is None or sin_rueda is None:
        from backend.services import deltapaths
        hist_dir = deltapaths.historico_dir()
        if not hist_dir:
            return []
        fechas = _fechas_base_cached(os.path.join(hist_dir, HIST_FILENAME))
        sin_rueda = _sin_rueda_days()
    if ignorados is None:
        ignorados = huecos_ignorados()
    hoy = hoy or _now().date()
    d = _habil_anterior(hoy, sin_rueda)
    piso = min(fechas) if fechas else d
    out: List[date] = []
    for _ in range(max_ruedas):
        if d < piso:
            break
        if d not in fechas and d not in ignorados:
            out.append(d)
        d = _habil_anterior(d, sin_rueda)
    return sorted(out)


def cierres_en_store(dia: date, plazo: str = "24hs") -> Dict[str, int]:
    """Qué cierre previo trae el feed, contado sobre los bonos de las curvas:
    `en_dia` = símbolos con CL fechado `dia`; `posteriores` = con CL fechado
    DESPUÉS (el feed ya pasó de la rueda siguiente: esos cierres no sirven);
    `liquidos` / `liquidos_en_dia` = lo mismo en la canasta líquida (bases FX
    y sus patas C/D) — si ni los soberanos líquidos tienen cierre de `dia`,
    la fecha del CL no es la que creemos. ~1 ms."""
    from backend.services import curves, marketdata_store
    from backend.services import fx as fx_svc
    from backend.services import symbols as syms

    store = marketdata_store.get_store()
    out = {"en_dia": 0, "posteriores": 0, "liquidos": 0, "liquidos_en_dia": 0}
    vistos: set = set()
    for codes in curves.build_curve_codes().values():
        for code in codes or []:
            if code in vistos:
                continue
            vistos.add(code)
            snap = store.get(syms.md_symbol(code, plazo))
            if snap is None or snap.close is None:
                continue
            f = _fecha_dato(snap.close_ts)
            if f == dia:
                out["en_dia"] += 1
            elif f is not None and f > dia:
                out["posteriores"] += 1
    try:
        bases = fx_svc.fx_bases()
    except Exception:  # noqa: BLE001 — universo no cargado
        bases = []
    for b in bases:
        for suf in ("", "C", "D"):
            snap = store.get(syms.md_symbol(b + suf, plazo))
            if snap is None or snap.close is None:
                continue
            f = _fecha_dato(snap.close_ts)
            if f is None:
                continue
            out["liquidos"] += 1
            if f == dia:
                out["liquidos_en_dia"] += 1
    return out


def _feed_en_rueda_siguiente(c: Dict[str, int], minimo: int) -> bool:
    """El store tiene los cierres de `dia`: bastantes símbolos con CL de ese
    día, ninguno ya posterior y, si la canasta líquida tiene fecha, al menos
    la mitad cae en `dia`."""
    return (c["posteriores"] == 0 and c["en_dia"] >= minimo
            and (c["liquidos"] == 0 or c["liquidos_en_dia"] * 2 >= c["liquidos"]))


def _fuente_y_cierres(dia: date, fechas: set, sin_rueda: set,
                       hoy: date) -> Tuple[Optional[str], Optional[Dict[str, int]]]:
    """(fuente, conteo): de dónde se puede reconstruir `dia` ahora mismo —
    'feed' (sólo la última rueda antes de hoy, mientras el store tenga sus
    cierres), 'base' (la rueda siguiente ya está guardada) o None — y lo que
    contó `cierres_en_store` más `minimo` (None si `dia` no es la última rueda
    antes de hoy: el feed no puede traerla, o si el universo no cargó). El
    conteo es lo que explica un None: el banner lo muestra."""
    from backend.config import settings
    conteo: Optional[Dict[str, int]] = None
    try:
        if dia == _habil_anterior(hoy, sin_rueda):
            minimo = int(settings.historico_autosave_min_operados)
            conteo = dict(cierres_en_store(dia), minimo=minimo)
            if _feed_en_rueda_siguiente(conteo, minimo):
                return "feed", conteo
    except Exception:  # noqa: BLE001 — universo no cargado todavía
        conteo = None
    if _habil_siguiente(dia, sin_rueda) in fechas:
        return "base", conteo
    return None, conteo


def _fuente_reconstruccion(dia: date, fechas: set, sin_rueda: set, hoy: date) -> Optional[str]:
    """De dónde se puede reconstruir `dia` ahora mismo: 'feed', 'base' o None
    (ver `_fuente_y_cierres`)."""
    return _fuente_y_cierres(dia, fechas, sin_rueda, hoy)[0]


def _cierres_por_llegar(conteo: Optional[Dict[str, int]], ahora: datetime, hhmm: str,
                        sin_rueda: set) -> bool:
    """La última rueda antes de hoy no tiene fuente AHORA, pero el feed
    todavía puede traer sus cierres: hoy hay rueda, el feed no pasó de largo
    (ningún cierre con fecha posterior) y no venció la ventana del autosave de
    hoy (que la rearma antes de guardar). El broker manda el cierre previo con
    la rueda de hoy; antes de eso el store tiene lo que quedó de la sesión
    anterior de la app, con fecha vieja."""
    if not conteo or conteo.get("posteriores"):
        return False
    hoy = ahora.date()
    if not _es_habil(hoy) or hoy in sin_rueda:
        return False
    hh, mm = _hhmm(hhmm)
    limite = ahora.replace(hour=hh, minute=mm, second=0, microsecond=0) + timedelta(minutes=_VENTANA_MIN)
    return ahora <= limite


def hueco_reconstruible_ahora() -> Optional[date]:
    """El hueco más nuevo de la base si AHORA hay de dónde rearmarlo (los
    cierres llegaron al feed, o la rueda siguiente llegó a la base por
    OneDrive) y esta instancia puede hacer algo con eso. None si no hay
    hueco, no hay fuente todavía, la base está en regresión, o esta máquina
    no escribe la base y ya lo tiene en su journal. Lo sondea el autosave
    durante el día (un stat + ~1 ms de conteo; nunca en un pedido)."""
    from backend.config import settings
    from backend.services import deltapaths
    if not settings.historico_reconstruir:
        return None
    hist_dir = deltapaths.historico_dir()
    if not hist_dir:
        return None
    xlsx = os.path.join(hist_dir, HIST_FILENAME)
    fechas = _fechas_base_cached(xlsx)
    sin_rueda = _sin_rueda_days()
    hoy = _now().date()
    huecos = huecos_base(fechas, sin_rueda, hoy)
    if not huecos:
        return None
    dia = huecos[-1]
    if _fuente_reconstruccion(dia, fechas, sin_rueda, hoy) is None:
        return None
    if not es_writer() and dia in _journal_days():
        return None
    return dia


def _leer_base_lectura(xlsx_path: str) -> "Any":
    """La base completa para leer (espejo parquet si es fiel, si no el
    Excel; parquet suelto si el xlsx no está). None si no hay base."""
    import pandas as pd
    pq = os.path.splitext(xlsx_path)[0] + ".parquet"
    try:
        if os.path.exists(xlsx_path):
            return _leer_base(xlsx_path, pd)
        if os.path.isfile(pq):
            prev = pd.read_parquet(pq)
            prev["fecha_hoy"] = pd.to_datetime(prev["fecha_hoy"]).dt.date
            return prev
    except Exception as exc:  # noqa: BLE001
        logger.warning("[historico_writer] no pude leer la base para reconstruir: %s", exc)
    return None


def _ultimos_previos(base_df: "Any", dia: date) -> Dict[tuple, float]:
    """{(symbol, Código): Last Price} de la última rueda de la base ANTERIOR
    a `dia` — el 'Close Price' de las filas reconstruidas y la evidencia de
    que hubo rueda."""
    if base_df is None or not len(base_df):
        return {}
    f = base_df["fecha_hoy"]
    mask = f < dia
    if not mask.any():
        return {}
    sub = base_df[f == f[mask].max()]
    out: Dict[tuple, float] = {}
    for s, c, p in zip(sub["symbol"], sub["Código"], sub["Last Price"]):
        try:
            v = float(p)
        except (TypeError, ValueError):
            continue
        if v == v:
            out[(str(s), str(c))] = v
    return out


def _filas_base_en(base_df: "Any", dia: date) -> List[Dict[str, Any]]:
    """[{symbol, Código, close}] de la rueda `dia` en la base (cierre previo
    con valor)."""
    if base_df is None or not len(base_df):
        return []
    sub = base_df[base_df["fecha_hoy"] == dia]
    # Una rueda RECONSTRUIDA no sirve de fuente para la anterior: su 'Close
    # Price' es el último de la rueda previa DISPONIBLE en la base (no el
    # cierre real de D-1). Leerlo como cierre de D-1 fabricaría esa rueda con
    # los precios de D-2 — o peor, la marcaría "sin rueda" (0 movidos) para
    # siempre. Sólo se recupera el último día de un hueco; el resto queda
    # pendiente y visible.
    if "Price Source" in sub.columns:
        sub = sub[sub["Price Source"].astype(str) != PRICE_SOURCE_RC]
    out: List[Dict[str, Any]] = []
    for s, c, cl in zip(sub["symbol"], sub["Código"], sub.get("Close Price", [None] * len(sub))):
        try:
            v = float(cl)
        except (TypeError, ValueError):
            continue
        if v == v and v > 0:
            out.append({"symbol": str(s), "Código": str(c), "close": v})
    return out


def _filas_reales_en(base_df: "Any", dia: date) -> int:
    """Filas de la rueda `dia` en la base con precio REAL (Price Source ≠ RC)."""
    if base_df is None or not len(base_df):
        return 0
    sub = base_df[base_df["fecha_hoy"] == dia]
    if "Price Source" in sub.columns:
        sub = sub[sub["Price Source"].astype(str).str.strip() != PRICE_SOURCE_RC]
    return int(len(sub))


def _evidencia_rueda(filas_sig: List[Dict[str, Any]], previos: Dict[tuple, float]) -> Optional[Tuple[int, int]]:
    """(comparados, movidos): cuántos cierres previos de la rueda siguiente
    difieren del último de la rueda anterior. Si casi ninguno se movió, en el
    medio NO hubo rueda (feriado no listado). None sin rueda anterior."""
    if not previos:
        return None
    comparados = movidos = 0
    for r in filas_sig:
        p = previos.get((r["symbol"], r["Código"]))
        if p is None:
            continue
        comparados += 1
        if abs(r["close"] - p) > 1e-9 * max(1.0, abs(p)):
            movidos += 1
    return comparados, movidos


def _fx_desde_filas(filas_sig: List[Dict[str, Any]]) -> "Any":
    """FX implícito (CCL / MEP) de la rueda D desde los cierres previos que
    guardan las filas de D+1: precio en pesos ÷ pata C (cable) o D (MEP) de
    la misma base soberana. None si ninguna base tiene las dos patas."""
    from backend.services import fx as fx_svc
    por_codigo = {r["Código"]: r["close"] for r in filas_sig}
    try:
        bases = fx_svc.fx_bases()
    except Exception:  # noqa: BLE001
        bases = []
    orden = [b for b in ("AL30", "GD30") if b in bases] + [b for b in bases if b not in ("AL30", "GD30")]
    # Cada pata se resuelve POR SEPARADO en la primera base que la tenga (como
    # `fx.compute_fx_cierres`): sin AL30C en D+1 el CCL sale de GD30 / GD30C y
    # el MEP de AL30 / AL30D. Antes volvía con la primera base que tuviera
    # UNA pata y el otro FX quedaba None (todas las pesos de la otra familia
    # caían en `sin_fx`).
    ccl = usb = None
    ccl_base = usb_base = None
    for b in orden:
        ars = por_codigo.get(b)
        if not ars:
            continue
        c, d = por_codigo.get(b + "C"), por_codigo.get(b + "D")
        if ccl is None and c:
            ccl, ccl_base = ars / c, b
        if usb is None and d:
            usb, usb_base = ars / d, b
        if ccl and usb:
            break
    if not (ccl or usb):
        return None
    return fx_svc.FxSnapshot(ccl=ccl, usb=usb, ccl_base=ccl_base, usb_base=usb_base,
                             canje=(ccl / usb - 1.0) if (ccl and usb) else None,
                             bases=len(bases), as_of=time.time())


def _metricas_a_fecha(code: str, px: float, settle: str) -> Optional[Dict[str, Any]]:
    """Métricas de `code` a `px` liquidando en `settle` (DD/MM/AAAA), SIN
    pasar por el cache de las curvas (otra fecha de liquidación: no comparte
    keys y sólo desalojaría entradas calientes). None si el calc falló."""
    from backend.services import pricing
    if not (px > 0 and px < 10_000_000):
        return None
    try:
        m = pricing.compute_metrics(code=code, mode="precio", value=float(px), settle=settle,
                                    include_cashflows=False)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[historico_writer] reconstrucción: %s a %s falló: %s", code, px, exc)
        return None
    if not m or m.get("error"):
        return None
    return m


def _fila_rc(code: str, symbol: str, close: float, close_ts: Any, dia: date, settle: str,
             previos: Dict[tuple, float], fx_getter, contadores: Dict[str, int]) -> Optional[Dict[str, Any]]:
    """Una fila reconstruida (mismo esquema que build_rows) o None. Una pata
    de soberano (AO27 / AO27C / GD30D) se calcula con su ficha nativa
    (`services/patas`): sin el resolver, `bond_meta('AO27C')` es {} y caía en
    `sin_calc` en silencio."""
    from backend.services import patas, pricing
    from backend.services import fx as fx_svc

    p = patas.pata_de(code)
    meta = pricing.bond_meta(code) or {}
    calc, px, pata, fx_val = code, float(close), "", None
    if p is not None:
        calc, pata = p.nativa, p.pata
        if not p.directa:
            fx = fx_getter()
            px = fx_svc.normalize_price(close, "ARS", p.moneda, fx) if fx is not None else None
            if px is None:
                contadores["sin_fx"] += 1
                return None
            fx_val = patas.fx_usado(fx, p.moneda)
    elif pricing.es_especie_pesos(code):
        fx = fx_getter()
        calc = pricing.native_dollar_code(code) or code
        px = fx_svc.normalize_price(close, "ARS", meta.get("moneda"), fx) if fx is not None else None
        if px is None:
            contadores["sin_fx"] += 1
            return None
        fx_val = patas.fx_usado(fx, meta.get("moneda"))
    m = _metricas_a_fecha(calc, px, settle)
    if not m:
        contadores["sin_calc"] += 1
        return None
    prev = previos.get((symbol, code))
    var = None
    try:
        if prev:
            var = float(close) / prev - 1.0
    except (TypeError, ZeroDivisionError):
        var = None
    return {
        "symbol": symbol, "Código": code,
        "Last Price": float(close), "Close Price": prev, "Variación %": var,
        "TIREA": m.get("tirea"), "TNA": m.get("tna"), "TEM": m.get("tem"),
        "Paridad": m.get("paridad"), "Duration": m.get("duration"),
        "Price Source": PRICE_SOURCE_RC, "Price Date": (str(close_ts) if close_ts else None),
        "fecha_hoy": dia, "Pata": pata, "FX": fx_val,
    }


def _filas_desde_feed(dia: date, settle: str, previos: Dict[tuple, float],
                      plazo: str = "24hs") -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Filas de la rueda `dia` con el cierre previo (CL) que trae el feed
    durante la rueda siguiente. Un CL fechado antes de `dia` es un cierre
    pegajoso (el bono no operó en `dia`): entra igual, como en build_rows."""
    from backend.services import curves, marketdata_store
    from backend.services import fx as fx_svc
    from backend.services import symbols as syms

    store = marketdata_store.get_store()
    memo: Dict[str, Any] = {}

    def _fx():
        if "fx" not in memo:
            try:
                memo["fx"] = fx_svc.compute_fx_cierres(plazo)
            except Exception:  # noqa: BLE001
                memo["fx"] = None
            if memo["fx"] is not None and not (memo["fx"].ccl or memo["fx"].usb):
                memo["fx"] = None
        return memo["fx"]

    contadores = {"sin_fx": 0, "sin_calc": 0}
    rows: List[Dict[str, Any]] = []
    vistos: set = set()

    def _uno(code: str) -> None:
        if code in vistos:
            return
        vistos.add(code)
        symbol = syms.md_symbol(code, plazo)
        snap = store.get(symbol)
        if snap is None or snap.close is None:
            return
        f = _fecha_dato(snap.close_ts)
        if f is None or f > dia:
            return
        fila = _fila_rc(code, symbol, snap.close, snap.close_ts, dia, settle, previos, _fx, contadores)
        if fila:
            rows.append(fila)

    from backend.services import patas
    for codes in curves.build_curve_codes().values():
        for code in codes or []:
            _uno(code)
    for code in patas.soberanas():          # las patas también se rearman
        _uno(code)
    return rows, {"fx": _fx(), **contadores}


def _filas_desde_base(dia: date, filas_sig: List[Dict[str, Any]], settle: str,
                      previos: Dict[tuple, float]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Filas de la rueda `dia` con el `Close Price` de las filas de la rueda
    siguiente ya guardadas en la base."""
    memo: Dict[str, Any] = {}

    def _fx():
        if "fx" not in memo:
            memo["fx"] = _fx_desde_filas(filas_sig)
        return memo["fx"]

    contadores = {"sin_fx": 0, "sin_calc": 0}
    rows: List[Dict[str, Any]] = []
    for r in filas_sig:
        fila = _fila_rc(r["Código"], r["symbol"], r["close"], None, dia, settle, previos, _fx, contadores)
        if fila:
            rows.append(fila)
    return rows, {"fx": _fx(), **contadores}


def _fx_row_reconstruida(dia: date, fx: "Any") -> Optional[Dict[str, Any]]:
    """Fila FX de la rueda `dia`: CCL/MEP implícitos de los cierres y el A3500
    de ese día (serie BCRA, ya publicada al día siguiente). Sin caución (no
    sobrevive). None si no hay ningún dato."""
    a3500 = None
    try:
        from backend.services import historico
        pts = historico.series_points("a3500", desde=dia.isoformat(), hasta=dia.isoformat()).get("points") or []
        if pts:
            a3500 = float(pts[-1][1])
    except Exception:  # noqa: BLE001
        a3500 = None
    ccl = getattr(fx, "ccl", None) if fx is not None else None
    usb = getattr(fx, "usb", None) if fx is not None else None
    if not (ccl or usb or a3500):
        return None
    fila: Dict[str, Any] = dict.fromkeys(FX_COLUMNAS)
    fila.update({"fecha_hoy": dia, "ccl": ccl, "mep": usb,
                 "canje": (ccl / usb - 1.0) if (ccl and usb) else None,
                 "oficial_a3500": a3500,
                 "ccl_base": (getattr(fx, "ccl_base", None) if fx is not None else None) or ""})
    return fila


def _fx_desde_journal(jf: "Any") -> "Any":
    """CCL / MEP de la rueda desde las filas del journal: la columna `FX` de
    las patas en pesos de los soberanos (`Pata` = ARS) es el tipo de cambio
    por el que se dividió su precio — MEP para un bonar (ficha USB), CCL para
    un global (USD). None si el journal no las trae (journals de antes del
    13/10)."""
    if jf is None or not len(jf) or "Pata" not in jf.columns or "FX" not in jf.columns:
        return None
    from types import SimpleNamespace

    from backend.services import patas
    ccl = usb = None
    try:
        soberanas = patas.soberanas()
    except Exception:  # noqa: BLE001 — universo sin cargar: sin FX
        return None
    for cod, pata, fx in zip(jf["Código"], jf["Pata"], jf["FX"]):
        if str(pata) != patas.ARS or fx is None or fx != fx:
            continue
        p = soberanas.get(str(cod))
        if p is None:
            continue
        if p.moneda == "USB" and usb is None:
            usb = float(fx)
        elif p.moneda != "USB" and ccl is None:
            ccl = float(fx)
        if ccl is not None and usb is not None:
            break
    if ccl is None and usb is None:
        return None
    return SimpleNamespace(ccl=ccl, usb=usb, ccl_base="journal")


def _consolidar_rueda_del_journal(dia: date, jpath: str, xlsx: str, hist_dir: str,
                                  res: Dict[str, Any]) -> Dict[str, Any]:
    """`reconstruir_cierre` con la rueda en el journal local con filas reales:
    entra a la base TAL CUAL se capturó (filas LA, no RC; si la base tenía RC
    de ese día, las reales las reemplazan por símbolo), la fila FX con el
    CCL/MEP de esas filas + A3500, y la partición del cierre completo desde
    `cierre_<dia>` del journal (con volumen / OHLC) o, si no está, desde la
    base. El journal NO se toca. Llamar con `_reconstruir_lock` tomado."""
    import pandas as pd

    from backend.services import historico_byma
    dia_fmt = res["dia_fmt"]
    try:
        jf = pd.read_parquet(jpath)
        jf["fecha_hoy"] = pd.to_datetime(jf["fecha_hoy"]).dt.date
        jf = jf[jf["fecha_hoy"] == dia]
        saved = append_and_save(jf, xlsx)
    except Exception as exc:  # noqa: BLE001
        logger.exception("[historico_writer] consolidar el %s desde el journal falló", dia_fmt)
        res["error"] = f"no pude consolidar el {dia_fmt} desde el journal local: {exc}"
        return res
    res.update(ok=True, fuente="journal", rows=int(len(jf)), journal=jpath,
               total_rows=saved.get("total_rows"))
    try:
        fila = _fx_row_reconstruida(dia, _fx_desde_journal(jf))
        if fila:
            _guardar_fx(hist_dir, fila=fila)
            res["fx"] = True
    except Exception as exc:  # noqa: BLE001
        logger.warning("[historico_writer] FX del %s desde el journal falló: %s", dia_fmt, exc)
    try:
        consolidar_cierres_journal()                     # la partición real (volumen / OHLC) si la hay
        from backend.services import cierres
        r_cie = cierres.importar_base(force=True)        # si no, desde la base (sólo fechas sin partición)
        if r_cie.get("error"):
            logger.warning("[historico_writer] partición de cierres del %s: %s", dia_fmt, r_cie["error"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("[historico_writer] partición de cierres del %s falló: %s", dia_fmt, exc)
    try:
        historico_byma.refresh()
    except Exception:  # noqa: BLE001
        logger.exception("[historico_writer] refresh tras consolidar el journal falló")
    logger.warning("[historico_writer] cierre del %s CONSOLIDADO desde el journal local: %d filas reales "
                   "(no se reconstruye con RC) → %s", dia_fmt, res["rows"], xlsx)
    return res


def reconstruir_cierre(dia: date, *, force: bool = False, plazo: str = "24hs") -> Dict[str, Any]:
    """Rearma en la base la rueda `dia` que le falta (ver el bloque de
    arriba): primero desde los cierres del feed, si no desde la rueda
    siguiente de la base. Journal local siempre; base compartida sólo en la
    máquina writer (o `force` = botón). `force` también pisa un día que ya
    está. Nunca lanza: todo va en el dict (ok / skipped / error)."""
    global _ultima_reconstruccion
    import pandas as pd

    from backend.config import settings
    from backend.services import deltapaths, historico_byma

    dia_fmt = dia.strftime("%d/%m/%Y")
    res: Dict[str, Any] = {"ok": False, "dia": dia.isoformat(), "dia_fmt": dia_fmt, "fuente": None,
                           "rows": 0, "sin_fx": 0, "sin_calc": 0, "skipped": None, "error": None,
                           "total_rows": None, "sin_rueda": False, "journal": None}
    hist_dir = deltapaths.historico_dir()
    if not hist_dir:
        res["error"] = ("No encontré la carpeta 'Delta Bases' (DELTA_HISTORICO_DIR / "
                        "DELTA_BASES_DIR en secrets.txt).")
        return res
    if dia >= _now().date():
        res["skipped"] = "el cierre de hoy lo guarda el autosave (o Guardar ahora)"
        return res
    if not _es_habil(dia):
        res["skipped"] = f"{dia_fmt} no es día hábil"
        return res
    if not _reconstruir_lock.acquire(blocking=False):
        res["skipped"] = "ya hay una reconstrucción en curso"
        return res
    try:
        xlsx = os.path.join(hist_dir, HIST_FILENAME)
        fechas = _fechas_base(xlsx)
        if dia in fechas and not force:
            res["skipped"] = f"la base ya tiene el {dia_fmt}"
            return res
        reg = regresion_detalle(xlsx)
        if reg["bloqueantes"]:
            # Reconstruir sobre una réplica vieja fabrica RC y propaga la pérdida.
            res["skipped"] = ("la base compartida está en regresión (perdió "
                              + ", ".join(d.strftime("%d/%m") for d in reg["bloqueantes"])
                              + "): no reconstruyo encima — primero reponer o aceptar la base (banner)")
            return res
        we = writer_estado()
        if not we["writer"] and not force and dia in _journal_days():
            # Máquina secundaria: ya lo journaleó; no recalcular 500 TIRs en
            # cada arranque hasta que la writer consolide.
            res["ok"] = True
            res["skipped"] = f"{we['motivo']}: el {dia_fmt} ya está en el journal local"
            return res
        minimo = int(settings.historico_autosave_min_operados)
        base_df = _leer_base_lectura(xlsx)
        ya = _filas_reales_en(base_df, dia)
        if ya > 0:
            # El "hueco" venía de un espejo parquet desactualizado: la base real
            # tiene la rueda con precios de verdad — jamás se pisa con RC.
            res["skipped"] = (f"la base ya tiene el {dia_fmt} con {ya} filas reales — no se pisa "
                              "(el aviso de hueco venía de un espejo parquet desactualizado)")
            return res
        jpath = _journal_days().get(dia)
        if jpath and _journal_reales(jpath) > 0:
            # Esta máquina CAPTURÓ la rueda con precios reales (ese día no era
            # writer: sólo premium / básico la usó, o falló la base) → se
            # consolida desde el journal. Nunca se reconstruye con RC encima ni
            # se pisa ese journal (15/10: la reconstrucción del día siguiente
            # reemplazaba el cierre real por RC — "sin perder historiales").
            return _consolidar_rueda_del_journal(dia, jpath, xlsx, hist_dir, res)
        previos = _ultimos_previos(base_df, dia)
        settle = _settle_24hs(dia)
        rows: List[Dict[str, Any]] = []
        info: Dict[str, Any] = {}
        fuente = None
        c = cierres_en_store(dia, plazo)
        if _feed_en_rueda_siguiente(c, minimo):
            rows, info = _filas_desde_feed(dia, settle, previos, plazo)
            fuente = "feed"
        sig = _habil_siguiente(dia, _sin_rueda_days())
        filas_sig: List[Dict[str, Any]] = []
        if len(rows) < minimo:
            filas_sig = _filas_base_en(base_df, sig)
            if len(filas_sig) >= minimo:
                ev = _evidencia_rueda(filas_sig, previos)
                if ev is not None and ev[0] >= minimo and ev[1] < max(3, ev[0] // 10):
                    _marcar_sin_rueda(dia)
                    res["sin_rueda"] = True
                    res["skipped"] = (f"sin rueda el {dia_fmt}: los cierres previos de la rueda siguiente son los "
                                      f"de la rueda anterior ({ev[1]} de {ev[0]} se movieron) — feriado no listado; "
                                      "queda marcado y el chip ya no lo reclama")
                    return res
                rows, info = _filas_desde_base(dia, filas_sig, settle, previos)
                fuente = "base"
        if len(rows) < minimo:
            sig_en_base = (base_df is not None and len(base_df) > 0
                           and bool((base_df["fecha_hoy"] == sig).any()))
            if sig_en_base and len(filas_sig) < minimo:
                # Está la fecha pero sus filas no sirven: rueda reconstruida (RC,
                # con el Close Price de la rueda previa disponible) o sin cierres.
                motivo_sig = (f"y la rueda siguiente de la base ({sig:%d/%m}) no sirve de fuente: es "
                              f"reconstruida (RC, su Close Price no es el cierre del {dia:%d/%m}) o no trae "
                              "precios de cierre")
            else:
                motivo_sig = f"y la base no tiene la rueda siguiente ({sig:%d/%m}) con precios de cierre"
            res["error"] = (f"no hay de dónde reconstruir el {dia_fmt}: el feed no trae los cierres de esa rueda "
                            f"({c['en_dia']} símbolos con cierre del {dia:%d/%m}, {c['posteriores']} ya posteriores) "
                            + motivo_sig
                            + (f" — {len(rows)} filas calculables (mínimo {minimo})" if rows else ""))
            return res
        df = pd.DataFrame(rows)
        res.update(fuente=fuente, rows=int(len(df)), sin_fx=info.get("sin_fx", 0),
                   sin_calc=info.get("sin_calc", 0))
        try:
            res["journal"] = write_journal(df, dia)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[historico_writer] journal de la reconstrucción no guardado: %s", exc)
        if not we["writer"] and not force:
            res["ok"] = True
            res["skipped"] = f"{we['motivo']}: sólo journal local (la consolida la máquina writer)"
            return res
        try:
            saved = append_and_save(df, xlsx)
        except Exception as exc:  # noqa: BLE001
            logger.exception("[historico_writer] reconstrucción del %s: guardado falló", dia_fmt)
            res["error"] = str(exc)
            return res
        res["total_rows"] = saved.get("total_rows")
        res["ok"] = True
        try:
            fila = _fx_row_reconstruida(dia, info.get("fx"))
            if fila:
                _guardar_fx(hist_dir, fila=fila)
                res["fx"] = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("[historico_writer] FX de la reconstrucción falló: %s", exc)
        try:
            from backend.services import cierres
            r_cie = cierres.importar_base(force=True)   # partición del día desde la base (sin volumen/OHLC)
            if r_cie.get("error"):
                logger.warning("[historico_writer] partición de cierres de la reconstrucción: %s", r_cie["error"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("[historico_writer] partición de cierres de la reconstrucción falló: %s", exc)
        try:
            historico_byma.refresh()
        except Exception:  # noqa: BLE001
            logger.exception("[historico_writer] refresh tras la reconstrucción falló")
        logger.warning("[historico_writer] cierre del %s RECONSTRUIDO desde %s: %d filas RC "
                       "(sin FX %d, sin calc %d) → %s", dia_fmt,
                       "los cierres del feed" if fuente == "feed" else f"la rueda del {sig:%d/%m} en la base",
                       res["rows"], res["sin_fx"], res["sin_calc"], xlsx)
        return res
    finally:
        _reconstruir_lock.release()
        _ultima_reconstruccion = dict(res, hora=_now().strftime("%H:%M"))


def reconstruir_faltantes(*, force: bool = False) -> Dict[str, Any]:
    """Recorre los huecos de la base (últimas ruedas) e intenta reconstruir
    cada uno, del más nuevo al más viejo (el feed sólo sirve para la última
    rueda). Lo llama el daemon al arrancar y antes del autosave; con `force`
    el botón. {huecos, reconstruidos, sin_rueda, pendientes, resultados}."""
    from backend.config import settings
    out: Dict[str, Any] = {"huecos": [], "reconstruidos": [], "sin_rueda": [], "pendientes": [],
                           "resultados": [], "skipped": None}
    if not settings.historico_reconstruir and not force:
        out["skipped"] = "historico_reconstruir=0"
        return out
    reg = regresion_detalle()
    if reg["bloqueantes"]:
        out["skipped"] = ("base en regresión (perdió "
                          + ", ".join(d.strftime("%d/%m") for d in reg["bloqueantes"])
                          + "): no se reconstruye nada hasta reponer o aceptar la base")
        logger.warning("[historico_writer] reconstrucción frenada: %s", out["skipped"])
        return out
    huecos = huecos_base()
    out["huecos"] = [d.isoformat() for d in huecos]
    for d in reversed(huecos):
        r = reconstruir_cierre(d, force=force)
        out["resultados"].append(r)
        if r.get("ok") and not r.get("skipped"):
            out["reconstruidos"].append(d.isoformat())
        elif r.get("sin_rueda"):
            out["sin_rueda"].append(d.isoformat())
        else:
            out["pendientes"].append({"dia": d.isoformat(), "motivo": r.get("error") or r.get("skipped")})
    return out


def avisar_feed_muerto_mail(res: Dict[str, Any], hhmm: str = "17:01") -> Tuple[bool, str]:
    """Mail al destinatario operativo cuando el feed está caído a la hora del
    cierre (el banner sólo sirve si alguien mira la app). Best-effort: sin
    SMTP devuelve (False, motivo) y queda en el log. Nunca lanza."""
    try:
        from backend.services import mailer
        motivo = res.get("feed_muerto") or "feed caído"
        hh, mm = _hhmm(hhmm)
        hasta = (_now().replace(hour=hh, minute=mm, second=0, microsecond=0)
                 + timedelta(minutes=_VENTANA_MIN)).strftime("%H:%M")
        to = mailer.default_recipient()
        if not mailer.is_configured() or not to:
            return False, "sin SMTP/destinatario"
        return mailer.send(
            to, f"⚠ Cierre {hh:02d}:{mm:02d}: feed caído — reintento cada {int(_REINTENTO_FEED_S // 60)} min",
            f"A las {hh:02d}:{mm:02d} (BA) el feed del broker estaba caído ({motivo}).\n\n"
            "El autosave NO guardó los últimos precios que llegaron como si fueran el cierre; "
            f"reintenta cada {int(_REINTENTO_FEED_S // 60)} min hasta las {hasta}.\n"
            "Si el feed no vuelve, mañana el cierre se reconstruye solo desde los cierres del feed "
            "(o desde la rueda siguiente de la base). En la app, el banner del superuser tiene "
            "'Guardar igual' para forzar el guardado con los precios que hay.\n\n"
            "— Calculadora de Bonos (autosave)")
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


# ── Historial diario de FX (cable / MEP / canje) ───────────────────────────
# Se guarda junto con el cierre de siempre: UNA fila por día (contra las ~500
# de bonos es costo cero), en su propio archivo con espejo parquet, escritura
# atómica y dedup por fecha. Lo escribe sólo la máquina writer (mismo gate que
# la base) dentro del autosave / botón manual.
FX_FILENAME = "Delta - historico_fx.xlsx"


def build_fx_row() -> Optional[Dict[str, Any]]:
    """Fila del día con los FX de referencia del proceso: CCL (cable) y MEP
    implícitos del store (mismos que usa toda la app), canje = CCL/MEP − 1,
    el oficial A3500, y la caución BYMA overnight EN PESOS Y EN DÓLARES
    (plazo real del día por volumen — viernes 3D, feriado mid-week 2D,
    feriado+finde 4D — con TNA de cierre y, si el feed lo codifica en EV/NV,
    el VWAP del día). Serie diaria acumulada estilo A3500/TAMAR, en el mismo
    archivo FX. None si no hay NINGÚN dato."""
    from backend.services import dolares, fx as fx_svc
    snap = fx_svc.get_fx("24hs")
    oficial = None
    try:
        oficial = (dolares.official_fx() or {}).get("last")
    except Exception:  # noqa: BLE001
        pass
    cauc = cauc_usd = None
    try:
        from backend.services import cauciones
        cauc = cauciones.hist_row("PESOS")
        cauc_usd = cauciones.hist_row("DOLAR")
        # Trazabilidad: qué caución se lleva el histórico y, si no hay, por qué
        # (el riel puede mostrar una tasa y la base quedar vacía: cierre de
        # otra rueda, plazo fuera de 1D-4D, símbolos sin tick).
        logger.info("[historico_writer] FX del día: ccl=%s mep=%s a3500=%s · caución $=%s · caución US$=%s",
                    snap.ccl, snap.usb, oficial, cauc, cauc_usd)
        for mon, fila in (("PESOS", cauc), ("DOLAR", cauc_usd)):
            if fila is None:
                logger.warning("[historico_writer] sin caución %s para el histórico: %s",
                               mon, cauciones.diagnostico(mon))
    except Exception:  # noqa: BLE001 — la caución jamás frena el guardado del FX
        logger.warning("[historico_writer] caución para el histórico falló", exc_info=True)
    if not (snap.ccl or snap.usb or oficial or cauc or cauc_usd):
        return None
    return {"fecha_hoy": _now().date(), "ccl": snap.ccl, "mep": snap.usb,
            "canje": snap.canje, "oficial_a3500": oficial,
            "ccl_base": snap.ccl_base or "",
            # Caución BYMA o/n en $ y US$ (las claves van SIEMPRE para que las
            # columnas existan aunque un día no haya dato — None = celda vacía).
            "caucion_plazo_d": (cauc or {}).get("plazo_d"),
            "caucion_tna": (cauc or {}).get("tna"),
            "caucion_tna_vwap": (cauc or {}).get("vwap"),
            "caucion_monto": (cauc or {}).get("monto"),
            "caucion_usd_plazo_d": (cauc_usd or {}).get("plazo_d"),
            "caucion_usd_tna": (cauc_usd or {}).get("tna"),
            "caucion_usd_tna_vwap": (cauc_usd or {}).get("vwap"),
            "caucion_usd_monto": (cauc_usd or {}).get("monto")}


# Columnas de la fila FX que van JUNTAS: una caución es (plazo, TNA, VWAP,
# monto) de UN instrumento. Al mergear dos guardados del mismo día el grupo
# se toma entero del guardado nuevo cuando trae la caución (plazo + TNA), o
# se conserva entero del viejo — nunca columna por columna (auditoría R08:
# el VWAP de la caución a 1 día quedaba pegado a la TNA de la de 3 días).
_FX_GRUPOS = (("caucion_plazo_d", "caucion_tna", "caucion_tna_vwap", "caucion_monto"),
              ("caucion_usd_plazo_d", "caucion_usd_tna", "caucion_usd_tna_vwap", "caucion_usd_monto"))
_FX_EN_GRUPO = frozenset(c for g in _FX_GRUPOS for c in g)


def _nulo(v: Any) -> bool:
    """None / NaN / NaT / pd.NA (lo que venga de Excel o parquet)."""
    if v is None:
        return True
    try:
        import numpy as np
        import pandas as pd
        r = pd.isna(v)
        return bool(r) if isinstance(r, (bool, np.bool_)) else False
    except Exception:  # noqa: BLE001 — tipos raros: no es nulo
        return False


def _merge_fila_fx(vieja: Optional[Dict[str, Any]], nueva: Dict[str, Any]) -> Dict[str, Any]:
    """Merge de dos filas FX del MISMO día: escalares (CCL, MEP, canje, A3500,
    base) por columna con el último valor no nulo; cada grupo de caución
    entero desde la fila nueva si trae plazo + TNA, si no entero desde la
    vieja. Un segundo guardado del día completa lo que falta y nunca pisa con
    vacío lo ya guardado — ni mezcla plazos."""
    if vieja is None:
        return dict(nueva)
    out = dict(vieja)
    for col, v in nueva.items():
        if col not in _FX_EN_GRUPO and not _nulo(v):
            out[col] = v
    for grupo in _FX_GRUPOS:
        plazo, tna = grupo[0], grupo[1]
        if not _nulo(nueva.get(plazo)) and not _nulo(nueva.get(tna)):
            for col in grupo:
                out[col] = nueva.get(col)
        else:
            for col in grupo:
                if col not in out:
                    out[col] = None
    return out


def _apartar_fx_ilegible(path: str, exc: BaseException) -> None:
    """Copia ilegible del historial FX: se aparta como .corrupto-<fecha>
    (evidencia, nunca se borra) para que el write de salida regenere una
    limpia sin pisar lo que hubiera adentro. Un marcador de OneDrive sin
    bajar no está corrupto: no se aparta ni se guarda (RuntimeError)."""
    from backend.services import nube
    if nube.ilegible_por_nube(path, exc):
        raise RuntimeError(f"No guardo el historial FX: {nube.remedio(path)}.") from exc
    marca = _now().strftime("%Y%m%d-%H%M%S")
    respaldo = f"{path}.corrupto-{marca}"
    try:
        os.replace(path, respaldo)
        logger.warning("[historico_writer] historial FX ilegible (%s: %s) — apartado como %s",
                       os.path.basename(path), exc, os.path.basename(respaldo))
    except OSError as exc_mv:
        raise RuntimeError(
            f"El historial FX {path} está ilegible ({exc}) y no se pudo apartar ({exc_mv}) "
            "— ¿archivo abierto en Excel? Cerralo y reintentá.") from exc_mv


def _leer_fx_previo(xlsx: str, pq: str, pd) -> Optional["Any"]:
    """Historial FX existente. Fuente: el espejo parquet si es copia fiel del
    Excel (`espejo.espejo_valido`), si no el Excel (más nuevo / corregido a
    mano: auditoría R06/B16); si la elegida no se puede leer, la otra. Si hay
    archivos pero NINGUNO se puede leer → RuntimeError: guardar igual sería
    pisar la historia con una sola fila (auditoría R07/B15)."""
    from backend.services import espejo

    hay_x, hay_p = os.path.isfile(xlsx), os.path.isfile(pq)
    if not hay_x and not hay_p:
        return None
    if hay_p and espejo.espejo_valido(pq, xlsx):
        orden = [(pq, pd.read_parquet), (xlsx, pd.read_excel)]
    else:
        orden = [(xlsx, pd.read_excel), (pq, pd.read_parquet)]
    orden = [(p, r) for p, r in orden if os.path.isfile(p)]
    errores = []
    for path, reader in orden:
        try:
            prev = reader(path)
        except Exception as exc:  # noqa: BLE001
            errores.append((path, exc))
            continue
        for p_mal, e_mal in errores:
            if p_mal == xlsx:
                _apartar_fx_ilegible(p_mal, e_mal)     # el parquet ilegible se regenera al escribir
        if len(errores):
            logger.warning("[historico_writer] historial FX: %s ilegible — leído de %s",
                           ", ".join(os.path.basename(p) for p, _ in errores), os.path.basename(path))
        return prev
    detalle = "; ".join(f"{os.path.basename(p)}: {e}" for p, e in errores)
    from backend.services import nube
    if any(nube.ilegible_por_nube(p, e) for p, e in errores):
        raise RuntimeError(f"No guardo el historial FX: {nube.remedio(xlsx)}.")
    raise RuntimeError(
        f"El historial FX existe pero no se pudo leer ninguna copia ({detalle}). "
        "NO guardo para no pisarlo: restaurá el xlsx desde el Historial de versiones "
        "de OneDrive o apartá los archivos y reintentá.")


def _guardar_fx(hist_dir: str, fila: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Appendea la fila FX del día a Delta - historico_fx (xlsx + espejo
    parquet firmado): merge por día (escalares por columna, caución por
    grupo), escritura atómica y reintentos ante lock — la misma solidez que
    la base grande, en miniatura. Con el historial ilegible NO escribe.
    `fila` (default `build_fx_row()` = hoy): la reconstrucción trae la de
    otra rueda; el merge nunca pisa un dato ya guardado de ese día."""
    import pandas as pd

    if fila is None:
        fila = build_fx_row()
    if fila is None:
        logger.info("[historico_writer] sin FX para guardar (feed sin CCL/MEP/A3500)")
        return None
    xlsx = os.path.join(hist_dir, FX_FILENAME)
    pq = os.path.splitext(xlsx)[0] + ".parquet"
    prev = _leer_fx_previo(xlsx, pq, pd)
    # Merge por día en orden (las filas previas pueden traer duplicados de
    # versiones anteriores): dict fecha → fila mergeada.
    acumulado: Dict[Any, Dict[str, Any]] = {}
    if prev is not None and len(prev):
        prev = prev.copy()
        prev["fecha_hoy"] = pd.to_datetime(prev["fecha_hoy"]).dt.date
        for r in prev.to_dict("records"):
            if _nulo(r.get("fecha_hoy")):          # fila sin fecha (Excel a mano): no es un día
                continue
            acumulado[r["fecha_hoy"]] = _merge_fila_fx(acumulado.get(r["fecha_hoy"]), r)
    fila = dict(fila)
    fila["fecha_hoy"] = pd.to_datetime(fila["fecha_hoy"]).date()
    acumulado[fila["fecha_hoy"]] = _merge_fila_fx(acumulado.get(fila["fecha_hoy"]), fila)
    columnas = list(fila.keys()) + [c for r in acumulado.values() for c in r if c not in fila]
    columnas = list(dict.fromkeys(columnas))
    df = pd.DataFrame([acumulado[k] for k in sorted(acumulado)], columns=columnas)
    return escribir_fx(df.reset_index(drop=True), xlsx)


# Columnas canónicas de la fila FX (mismo orden que build_fx_row).
FX_COLUMNAS = ("fecha_hoy", "ccl", "mep", "canje", "oficial_a3500", "ccl_base",
               "caucion_plazo_d", "caucion_tna", "caucion_tna_vwap", "caucion_monto",
               "caucion_usd_plazo_d", "caucion_usd_tna", "caucion_usd_tna_vwap", "caucion_usd_monto")


def escribir_fx(df: "Any", xlsx: str) -> Dict[str, Any]:
    """Escribe el historial FX COMPLETO (`df`, una fila por día, ya mergeado):
    xlsx atómico con reintentos ante lock, espejo parquet y firma del espejo.
    Es el ÚNICO camino de escritura del archivo — lo usan el autosave
    (`_guardar_fx`) y el backfill (`backend.tools.backfill_fx`), así los dos
    dejan exactamente el mismo formato."""
    pq = os.path.splitext(xlsx)[0] + ".parquet"
    for i in range(len(_LOCK_ESPERAS) + 1):
        try:
            tmp = xlsx + ".tmp.xlsx"
            df.to_excel(tmp, index=False)
            os.replace(tmp, xlsx)
            break
        except (PermissionError, OSError) as exc:
            if i == len(_LOCK_ESPERAS):
                raise
            logger.warning("[historico_writer] FX lockeado (%s) — reintento en %.0f s",
                           exc, _LOCK_ESPERAS[i])
            time.sleep(_LOCK_ESPERAS[i])
    from backend.services import espejo
    try:
        mirror = df.copy()
        if "ccl_base" in mirror.columns:
            mirror["ccl_base"] = mirror["ccl_base"].astype("string")
        tmp_pq = pq + ".tmp"
        mirror.to_parquet(tmp_pq, index=False)
        os.replace(tmp_pq, pq)
        espejo.marcar_espejo(pq, xlsx)
    except Exception as exc:  # noqa: BLE001 — el xlsx ya quedó bien
        logger.warning("[historico_writer] espejo parquet FX no guardado: %s", exc)
        espejo.olvidar_firma(pq)              # el espejo viejo ya no es copia de este Excel
    return {"filas": len(df), "xlsx": xlsx}


# ── Historial diario de acciones / CEDEARs / Merval ────────────────────────
# Cierre de las especies de los paneles de equities (Líder + General + CEDEARs
# suscriptos) y del índice Merval, para el "price action" de Históricos. Sólo
# las que OPERARON hoy (last_ts de hoy: un cierre pegajoso de ayer no es dato
# de hoy, igual que `operados_hoy` para bonos). Parquet puro, SIN espejo xlsx:
# son cientos de filas por día que nadie abre a mano — un Excel de 100k filas
# tardaría segundos en cada cierre. Lo escribe la máquina writer dentro del
# autosave / botón manual / captura headless, best-effort después del FX.
ACCIONES_FILENAME = "Delta - historico_acciones.parquet"
MERVAL_TICKER = "MERVAL"


def _accion_row(hoy: date, code: str, panel: str, snap) -> Dict[str, Any]:
    return {"fecha_hoy": hoy, "ticker": code, "panel": panel,
            "ultimo": float(snap.last), "apertura": snap.open, "maximo": snap.high,
            "minimo": snap.low, "cierre_ant": snap.close, "vwap": snap.vwap(),
            "volumen": snap.volume, "nominal": snap.nominal}


def build_acciones_rows(plazo: str = "24hs") -> List[Dict[str, Any]]:
    """Filas del día: una por acción/CEDEAR con operación de HOY en el store
    (plazo 24hs) + el Merval si el feed lo publicó hoy. ~µs por símbolo (puro
    lookup, sin pricing)."""
    from backend.services import equities, marketdata_store
    from backend.services import symbols as syms

    store = marketdata_store.get_store()
    hoy = _now().date()
    paneles = equities.panel_map()
    try:
        # CEDEARs suscriptos on-demand (buscador / "ver más"): si operaron
        # hoy y están en el store, también se guardan.
        for c in equities.cedears_universo():
            paneles.setdefault(c, "C")
    except Exception:  # noqa: BLE001
        pass
    rows: List[Dict[str, Any]] = []
    for code, tag in paneles.items():
        snap = store.get(syms.md_symbol(code, plazo))
        if snap is None or snap.last is None or snap.last <= 0:
            continue
        if _fecha_dato(snap.last_ts) != hoy:
            continue
        rows.append(_accion_row(hoy, code, tag, snap))
    mv = equities.merval_snapshot()
    if mv is not None and mv.last and _fecha_dato(mv.last_ts) == hoy:
        rows.append(_accion_row(hoy, MERVAL_TICKER, "I", mv))
    return rows


def append_acciones(df: "Any", pq: str, *, gana_previo: bool = False) -> Dict[str, Any]:
    """Appendea filas al parquet de acciones con dedup por (fecha, ticker),
    orden (ticker, fecha), escritura atómica y reintentos ante lock. Default:
    la fila nueva pisa a la vieja; `gana_previo=True` (backfill) conserva lo
    que la app ya capturó. Un parquet ilegible se aparta como `.corrupto-…`
    en vez de perderse (la serie sigue desde hoy)."""
    import pandas as pd

    prev = None
    if os.path.exists(pq):
        try:
            prev = pd.read_parquet(pq)
        except Exception:  # noqa: BLE001 — lock de OneDrive / antivirus: un reintento
            time.sleep(1.0)
            try:
                prev = pd.read_parquet(pq)
            except Exception as exc:  # noqa: BLE001
                from backend.services import nube
                if nube.ilegible_por_nube(pq, exc):
                    # marcador de OneDrive sin bajar: ni se aparta ni se pisa
                    # la historia con las filas de hoy; el autosave reintenta
                    raise RuntimeError(f"No guardo las acciones: {nube.remedio(pq)}.") from exc
                marca = _now().strftime("%Y%m%d-%H%M%S")
                try:
                    os.replace(pq, f"{pq}.corrupto-{marca}")
                except OSError as exc2:
                    # NO seguir con prev=None: el guardado de abajo pisaría la
                    # historia entera con las filas de hoy (y el log diría que
                    # se apartó). Mismo criterio que _leer_base con la base.
                    raise RuntimeError(
                        f"parquet de acciones ilegible ({exc}) y no pude apartarlo ({exc2}): "
                        f"no guardo para no pisar la historia — revisá {pq}") from exc
                logger.warning("[historico_writer] parquet de acciones ilegible (%s): "
                               "apartado como .corrupto-%s, arranco de nuevo", exc, marca)
    partes = [df, prev] if gana_previo else [prev, df]
    df = pd.concat([p for p in partes if p is not None and len(p)], ignore_index=True)
    df["fecha_hoy"] = pd.to_datetime(df["fecha_hoy"]).dt.date
    df = (df.drop_duplicates(subset=["fecha_hoy", "ticker"], keep="last")
            .sort_values(["ticker", "fecha_hoy"]).reset_index(drop=True))
    for i in range(len(_LOCK_ESPERAS) + 1):
        try:
            tmp = pq + ".tmp"
            df.to_parquet(tmp, index=False)
            os.replace(tmp, pq)
            break
        except (PermissionError, OSError) as exc:
            if i == len(_LOCK_ESPERAS):
                raise
            logger.warning("[historico_writer] acciones lockeado (%s) — reintento en %.0f s",
                           exc, _LOCK_ESPERAS[i])
            time.sleep(_LOCK_ESPERAS[i])
    hoy = _now().date()
    return {"filas": int(len(df)), "hoy": int((df["fecha_hoy"] == hoy).sum()),
            "tickers": int(df["ticker"].nunique()), "parquet": pq}


def _guardar_acciones(hist_dir: str) -> Optional[Dict[str, Any]]:
    import pandas as pd

    rows = build_acciones_rows()
    if not rows:
        logger.info("[historico_writer] sin acciones operadas hoy para guardar")
        return None
    return append_acciones(pd.DataFrame(rows), os.path.join(hist_dir, ACCIONES_FILENAME))


# ── Cierre COMPLETO por rueda (cierres/AAAA/AAAA-MM-DD.parquet) ─────────────
# Una fila por símbolo del store con precio (bonos en todas sus patas, CI y
# 24hs, acciones, CEDEARs, índice, futuros, cauciones…): último + hora, cierre
# previo, OHLC, puntas con tamaño, volumen $, nominal, trades, `opero` (último
# de HOY) y, para los bonos con ficha, TIREA/TNA/TEM/paridad/duration del mismo
# build_rows que va a la base. Append-only: cada rueda es su propio archivo
# (se pisa keep-last — el autosave lo captura a las 17:01 y lo RE-captura
# `historico_recaptura_min` después para llevarse los prints tardíos), nunca
# se reescribe la historia. Lo lee services/cierres (matrices numpy). Journal
# local primero, como la base.
CIERRES_DIRNAME = "cierres"
_CIERRE_STR_COLS = ("symbol", "code", "plazo", "last_ts", "close_ts", "price_source")


def cierre_path(hist_dir: str, fecha: date) -> str:
    return os.path.join(hist_dir, CIERRES_DIRNAME, f"{fecha:%Y}", f"{fecha.isoformat()}.parquet")


def _metricas_por_simbolo(df_bonos: "Any") -> Dict[str, Dict[str, Any]]:
    """{symbol: fila de build_rows}. La variante base gana sobre la proyectada
    (`…j`, mismo símbolo): la partición se indexa por símbolo."""
    out: Dict[str, Dict[str, Any]] = {}
    if df_bonos is None or len(df_bonos) == 0:
        return out
    for r in df_bonos.to_dict("records"):
        sym = r.get("symbol")
        if not sym:
            continue
        prev = out.get(sym)
        if prev is None or (str(prev.get("Código", "")).endswith("j") and not str(r.get("Código", "")).endswith("j")):
            out[sym] = r
    return out


def build_cierre_rows(df_bonos: "Any" = None) -> List[Dict[str, Any]]:
    """Filas del cierre completo de HOY desde el store (ver CIERRES_DIRNAME)."""
    from backend.services import marketdata_store
    from backend.services import symbols as syms

    hoy = _now().date()
    met = _metricas_por_simbolo(df_bonos)
    rows: List[Dict[str, Any]] = []
    for sym, snap in marketdata_store.get_store().snapshots():
        if snap is None or (snap.last is None and snap.close is None):
            continue
        code, plazo = syms.split_md_symbol(sym)
        m = met.get(sym) or {}
        rows.append({
            "fecha_hoy": hoy, "symbol": sym, "code": code, "plazo": plazo,
            "last": snap.last, "last_size": snap.last_size, "last_ts": snap.last_ts,
            "close": snap.close, "close_ts": snap.close_ts,
            "open": snap.open, "high": snap.high, "low": snap.low,
            "bid": snap.bid, "bid_size": snap.bid_size, "offer": snap.offer, "offer_size": snap.offer_size,
            "volume": snap.volume, "nominal": snap.nominal, "trade_count": snap.trade_count,
            "opero": bool(snap.last is not None and _fecha_dato(snap.last_ts) == hoy),
            "codigo_calc": m.get("Código"), "price_ref": m.get("Last Price"),
            "price_source": m.get("Price Source"),
            "tirea": m.get("TIREA"), "tna": m.get("TNA"), "tem": m.get("TEM"),
            "paridad": m.get("Paridad"), "duration": m.get("Duration"),
        })
    return rows


def _cierre_df(rows: List[Dict[str, Any]]) -> "Any":
    import pandas as pd
    df = pd.DataFrame(rows)
    for col in _CIERRE_STR_COLS + ("codigo_calc",):
        if col in df.columns:
            df[col] = df[col].astype("string")
    return df


def write_cierre_journal(df: "Any", fecha: Optional[date] = None) -> str:
    """Copia local del cierre completo (fuera de OneDrive), atómica, pisa el
    mismo día."""
    fecha = fecha or _now().date()
    path = os.path.join(journal_dir(), f"cierre_{fecha:%Y%m%d}.parquet")
    _escribir_parquet_atomico(df, path)
    return path


def escribir_particion(df: "Any", hist_dir: str, fecha: date) -> str:
    """Escribe (pisa) la partición del día: atómico (temporal único por
    escritor, ver `_tmp_de`) + reintentos ante lock."""
    path = cierre_path(hist_dir, fecha)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    for i in range(len(_LOCK_ESPERAS) + 1):
        try:
            _escribir_parquet_atomico(df, path)
            return path
        except (PermissionError, OSError) as exc:
            if i == len(_LOCK_ESPERAS):
                raise
            logger.warning("[historico_writer] partición lockeada (%s) — reintento en %.0f s",
                           exc, _LOCK_ESPERAS[i])
            time.sleep(_LOCK_ESPERAS[i])
    return path


def _guardar_cierre(hist_dir: str, df_bonos: "Any" = None, *, force: bool = False,
                    solo_journal: bool = False) -> Optional[Dict[str, Any]]:
    """Cierre completo de hoy → journal local + partición compartida (writer).
    Sin `force`, con menos de `historico_autosave_min_operados` símbolos
    operados hoy no escribe nada (feriado / feed caído: no se guarda un día
    de precios pegajosos como si fuera rueda)."""
    from backend.config import settings

    rows = build_cierre_rows(df_bonos)
    if not rows:
        logger.info("[historico_writer] cierre completo: store vacío, nada que guardar")
        return None
    df = _cierre_df(rows)
    opero = int(df["opero"].sum())
    if not force and opero < settings.historico_autosave_min_operados:
        logger.info("[historico_writer] cierre completo salteado: sólo %d símbolos operaron hoy", opero)
        return None
    hoy = _now().date()
    try:
        write_cierre_journal(df, hoy)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[historico_writer] journal del cierre completo no guardado: %s", exc)
    res = {"filas": int(len(df)), "opero": opero, "path": None}
    if solo_journal:
        return res
    res["path"] = escribir_particion(df, hist_dir, hoy)
    return res


def completar_cierre(pendientes: List[str], force: bool = False) -> Dict[str, Any]:
    """Reintenta SÓLO los componentes del cierre de hoy que fallaron después
    de guardar la base (`fx` / `acciones` / `cierre` completo). Son
    idempotentes (merge por columna, dedup keep-last, partición que se pisa)
    y NO tocan la base px/tasas. {hechos, pendientes, errores}."""
    from backend.services import deltapaths

    out: Dict[str, Any] = {"hechos": [], "pendientes": [], "errores": {}}
    hist_dir = deltapaths.historico_dir()
    if not hist_dir:
        out["pendientes"] = list(pendientes)
        return out
    df_bonos = None
    if "cierre" in pendientes:
        try:
            df_bonos = build_rows()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[historico_writer] completar cierre: build_rows falló (%s) — sin métricas", exc)
    for comp in pendientes:
        try:
            if comp == "fx":
                _guardar_fx(hist_dir)
            elif comp == "acciones":
                _guardar_acciones(hist_dir)
            elif comp == "cierre":
                _guardar_cierre(hist_dir, df_bonos, force=force)
            else:
                continue
            out["hechos"].append(comp)
        except Exception as exc:  # noqa: BLE001
            out["pendientes"].append(comp)
            out["errores"][comp] = str(exc)
            logger.warning("[historico_writer] %s del cierre sigue fallando: %s", comp, exc)
    if out["hechos"]:
        try:
            from backend.services import acciones_hist, cierres, fx_hist
            acciones_hist.refresh()
            cierres.refresh()
            fx_hist.refresh()
        except Exception:  # noqa: BLE001
            pass
        logger.info("[historico_writer] cierre completado: %s", ", ".join(out["hechos"]))
    return out


def recapturar_cierre(force: bool = False) -> Dict[str, Any]:
    """Segunda captura del día (~30 min después del cierre): pisa la partición
    con los prints tardíos y re-escribe el parquet de acciones (dedup
    keep-last). NO toca la base px/tasas (esa se guarda una vez)."""
    from backend.services import deltapaths

    res: Dict[str, Any] = {"ok": False, "skipped": None, "error": None}
    hist_dir = deltapaths.historico_dir()
    if not hist_dir:
        res["error"] = "sin carpeta Delta Bases"
        return res
    if not force and _now().weekday() >= 5:
        res["skipped"] = "fin de semana"
        return res
    try:
        df_bonos = build_rows()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[historico_writer] recaptura: build_rows falló (%s) — sin métricas", exc)
        df_bonos = None
    solo_journal = not es_writer() and not force
    try:
        c = _guardar_cierre(hist_dir, df_bonos, force=force, solo_journal=solo_journal)
    except Exception as exc:  # noqa: BLE001
        logger.exception("[historico_writer] recaptura del cierre falló")
        res["error"] = str(exc)
        return res
    if c is None:
        res["skipped"] = "sin operados suficientes"
        return res
    res.update(ok=True, filas=c["filas"], opero=c["opero"], path=c["path"])
    if not solo_journal:
        try:
            a = _guardar_acciones(hist_dir)
            res["acciones_filas"] = (a or {}).get("hoy")
        except Exception as exc:  # noqa: BLE001
            logger.warning("[historico_writer] recaptura de acciones falló: %s", exc)
        # Segunda chance para la fila FX/caución del día: el merge por columna
        # sólo completa lo que quedó vacío en el autosave (caución que no
        # estaba como "de hoy" a las 17:01), nunca pisa un dato ya guardado.
        try:
            f = _guardar_fx(hist_dir)
            res["fx"] = bool(f)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[historico_writer] recaptura del FX/caución falló: %s", exc)
    try:
        from backend.services import acciones_hist, cierres
        acciones_hist.refresh()
        cierres.refresh()
    except Exception:  # noqa: BLE001
        pass
    return res


def next_fire(now: datetime, hhmm: str) -> datetime:
    """Próximo disparo: hoy a HH:MM (BA) si todavía no pasó, si no mañana.
    El guard de fin de semana / feriado vive en save_today, no acá."""
    try:
        hh, mm = (int(x) for x in hhmm.split(":", 1))
    except ValueError:
        hh, mm = 17, 1
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


class HistoricoAutosave:
    """Task asyncio: duerme hasta las HH:MM de cada día y corre save_today()
    en el threadpool (Excel I/O + TIRs fuera del event loop)."""

    def __init__(self, hhmm: str = "17:01") -> None:
        self.hhmm = hhmm
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self.last_result: Optional[Dict[str, Any]] = None
        self.last_recaptura: Optional[Dict[str, Any]] = None
        self.last_reconstruccion: Optional[Dict[str, Any]] = None
        self._aviso_feed_dia: Optional[str] = None      # ISO del día ya avisado (1 mail/día)
        self._hueco_intentos: Dict[Tuple[str, str], int] = {}   # (hoy, hueco) → intentos con fuente

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="historico-autosave")
        logger.info("[historico_writer] autosave armado (%s BA, días hábiles)", self.hhmm)

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        latido.marcar("autosave", _ESPERA_WRITER_S + _ESPERA_SNAPSHOT_S, _LATIDO_GRACIA_S)   # catch-up del arranque
        # CATCH-UP al arranque: si la base se perdió un cierre que el journal
        # local sí tiene (app caída a las 17:01, xlsx lockeado, conflicto de
        # OneDrive), se consolida acá mismo, sin esperar al próximo cierre.
        try:
            r0 = await loop.run_in_executor(None, consolidar_journal)
            if r0 and r0.get("consolidados"):
                logger.info("[historico_writer] catch-up del journal OK: %s día(s) "
                            "consolidados (%s filas totales)",
                            r0.get("consolidados"), r0.get("total_rows"))
        except Exception:  # noqa: BLE001
            logger.exception("[historico_writer] catch-up del journal falló")
        # Lo mismo para las particiones del cierre completo (`cierre_*` del
        # journal sin partición compartida): antes no había replay.
        try:
            r1 = await loop.run_in_executor(None, consolidar_cierres_journal)
            if r1 and r1.get("consolidados"):
                logger.info("[historico_writer] catch-up del cierre completo OK: %s",
                            ", ".join(r1.get("dias") or []))
        except Exception:  # noqa: BLE001
            logger.exception("[historico_writer] catch-up del cierre completo falló")
        # RECONSTRUCCIÓN al arranque: a la base le falta una rueda que el
        # journal tampoco tiene (app cerrada ayer a las 17:01) → esperar los
        # cierres del feed y rearmarla (o desde la rueda siguiente de la base).
        try:
            await self._reconstruir_al_arrancar(loop)
        except Exception:  # noqa: BLE001
            logger.exception("[historico_writer] reconstrucción al arranque falló")
        while not self._stop.is_set():
            disparo = next_fire(_now(), self.hhmm)
            if await self._dormir_hasta(loop, disparo):
                break                                  # stop durante la espera
            if _disparo_vencido(disparo, _now()):
                # El equipo durmió (notebook suspendida): el temporizador saltó
                # con la ventana ya vencida. Evaluarlo igual daba "feed caído al
                # cierre" sobre el WS recién reconectado por el resume.
                logger.info("[historico_writer] disparo de las %s del %s vencido al despertar — rearmo para el próximo",
                            self.hhmm, disparo.strftime("%d/%m"))
                continue
            # Antes de guardar HOY: lo que el journal tenga (días capturados
            # sin writer) y después los huecos anteriores (el feed todavía trae
            # los cierres de ayer; a partir de mañana ya no).
            await self._catch_up_journal(loop)
            try:
                self.last_reconstruccion = await loop.run_in_executor(None, reconstruir_faltantes)
                self._log_reconstruccion(self.last_reconstruccion)
            except Exception:  # noqa: BLE001
                logger.exception("[historico_writer] reconstrucción previa al autosave falló")
            # Ventana de REINTENTOS (`_VENTANA_MIN`): un xlsx lockeado o el feed
            # caído justo a las 17:01 no puede costar el día entero — cada 5 min
            # con el feed muerto (avisa al superuser una vez), cada 10 min con
            # otros errores. Los skips de calendario (finde/feriado/ya guardado)
            # cortan al primer intento.
            guardado_hoy = False
            limite = disparo + timedelta(minutes=_VENTANA_MIN)
            while True:
                try:
                    self.last_result = await loop.run_in_executor(None, save_today)
                except Exception:  # noqa: BLE001
                    logger.exception("[historico_writer] autosave reventó")
                    self.last_result = {"ok": False, "skipped": None,
                                        "error": "excepción — ver log"}
                r = self.last_result
                if r.get("ok"):
                    guardado_hoy = True
                    logger.info("[historico_writer] autosave OK: %s filas de hoy", r["rows"])
                    # Mail de cierre con el "Qué pasó" del día (best-effort,
                    # en el threadpool; SMTP apagado → no-op logueado).
                    try:
                        from backend.services import quepaso_report
                        await loop.run_in_executor(None, quepaso_report.send_close_mail)
                    except Exception:  # noqa: BLE001
                        logger.exception("[historico_writer] mail de cierre falló")
                    break
                if r.get("skipped") and not r.get("retry"):
                    guardado_hoy = "ya tiene" in (r.get("skipped") or "")
                    logger.info("[historico_writer] autosave salteado: %s", r["skipped"])
                    break
                if r.get("feed_muerto"):
                    await self._avisar_feed_muerto(loop, r)
                espera = _intervalo_reintento(r)
                if _now() + timedelta(seconds=espera) > limite:
                    logger.warning("[historico_writer] cierre de HOY sin guardar (%s): ventana de reintentos "
                                   "agotada a las %s — mañana se reconstruye desde los cierres del feed "
                                   "(o 'Guardar igual' en el banner)",
                                   r.get("skipped") or r.get("error"), limite.strftime("%H:%M"))
                    break
                # skipped+retry = feed caído / 0 operados con el feed caído: puede
                # ser el WS reconectando a las 17:01, no un feriado → reintentar.
                logger.warning("[historico_writer] autosave %s (%s) — reintento en %d min",
                               "sin datos frescos" if r.get("skipped") else "falló",
                               r.get("skipped") or r.get("error"), int(espera // 60))
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=espera)
                    return                             # shutdown durante la espera
                except asyncio.TimeoutError:
                    continue
            # Base guardada pero con componentes fallidos (fx / acciones /
            # cierre completo): reintentar SÓLO esos hasta la recaptura.
            if guardado_hoy and (self.last_result or {}).get("pendientes"):
                await self._completar_pendientes(loop, disparo, limite)
            # RE-captura del cierre completo N min después del disparo: la
            # partición del día se pisa con los prints tardíos (y el parquet de
            # acciones se re-escribe keep-last). La base px/tasas no se toca.
            await self._recaptura(loop, disparo, guardado_hoy)

    async def _completar_pendientes(self, loop, disparo: datetime, limite: datetime) -> None:
        """Reintentos (cada _REINTENTO_FEED_S) de los componentes del cierre que
        fallaron después de guardar la base, hasta la recaptura o el fin de la
        ventana. Idempotentes; la base no se vuelve a tocar."""
        from backend.config import settings
        mins = int(getattr(settings, "historico_recaptura_min", 0) or 0)
        tope = min(limite, disparo + timedelta(minutes=mins)) if mins > 0 else limite
        while (self.last_result or {}).get("pendientes"):
            if _now() + timedelta(seconds=_REINTENTO_FEED_S) > tope:
                break
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=_REINTENTO_FEED_S)
                return                                 # shutdown durante la espera
            except asyncio.TimeoutError:
                pass
            pend = list(self.last_result["pendientes"])
            try:
                r2 = await loop.run_in_executor(None, completar_cierre, pend)
            except Exception:  # noqa: BLE001
                logger.exception("[historico_writer] completar el cierre reventó")
                continue
            self.last_result["pendientes"] = list(r2.get("pendientes") or [])
        if (self.last_result or {}).get("pendientes"):
            logger.warning("[historico_writer] cierre de HOY PARCIAL: falta %s — la recaptura vuelve a intentar",
                           ", ".join(self.last_result["pendientes"]))

    async def _avisar_feed_muerto(self, loop, r: Dict[str, Any]) -> None:
        """Aviso al superuser, UNA vez por día: log + mail (best-effort, en el
        threadpool). El banner lo arma `estado_cierre` desde `last_result`."""
        hoy = _now().date().isoformat()
        if self._aviso_feed_dia == hoy:
            return
        self._aviso_feed_dia = hoy
        logger.warning("[historico_writer] ⚠ feed caído al cierre (%s): no guardo precios viejos — "
                       "reintento cada %d min; aviso al superuser (banner + mail)",
                       r.get("feed_muerto"), int(_REINTENTO_FEED_S // 60))
        try:
            ok, detalle = await loop.run_in_executor(None, lambda: avisar_feed_muerto_mail(r, self.hhmm))
            (logger.info if ok else logger.warning)("[historico_writer] mail de feed caído: %s",
                                                    "enviado" if ok else detalle)
        except Exception:  # noqa: BLE001
            logger.exception("[historico_writer] mail de feed caído falló")

    async def _dormir_hasta(self, loop, disparo: datetime) -> bool:
        """Espera hasta `disparo` en tramos de `_REVISAR_HUECO_S`; entre
        tramos mira si un hueco de la base ya tiene de dónde rearmarse.
        True si pidieron parar. El primer tramo es de por lo menos 1 s (un
        disparo que ya pasó no deja el loop girando)."""
        primero = True
        while True:
            wait = (disparo - _now()).total_seconds()
            if wait <= 0 and not primero:
                return False
            tramo = max(min(wait, _REVISAR_HUECO_S), 1.0)
            primero = False
            latido.marcar("autosave", tramo, _LATIDO_GRACIA_S)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=tramo)
                return True
            except asyncio.TimeoutError:
                pass
            if (disparo - _now()).total_seconds() > 1.0:
                # a la hora del disparo la reconstrucción la hace el camino de
                # siempre (antes de guardar hoy): acá sólo los tramos del medio
                try:
                    await self._revisar_huecos(loop)
                except Exception:  # noqa: BLE001
                    logger.exception("[historico_writer] revisión de huecos falló")

    async def _revisar_huecos(self, loop) -> bool:
        """Si AHORA hay de dónde rearmar el hueco más nuevo de la base (los
        cierres llegaron al feed después del arranque), lo reconstruye. A lo
        sumo `_REINTENTOS_HUECO` intentos por día y por hueco. True si corrió
        una reconstrucción."""
        dia = await loop.run_in_executor(None, hueco_reconstruible_ahora)
        if dia is None:
            return False
        clave = (_now().date().isoformat(), dia.isoformat())
        n = self._hueco_intentos.get(clave, 0)
        if n >= _REINTENTOS_HUECO:
            return False
        self._hueco_intentos = {clave: n + 1}          # sólo el día en curso: no crece
        logger.info("[historico_writer] ya hay de dónde reconstruir el cierre del %s — reconstrucción "
                    "(intento %d de %d)", dia.strftime("%d/%m/%Y"), n + 1, _REINTENTOS_HUECO)
        self.last_reconstruccion = await loop.run_in_executor(None, reconstruir_faltantes)
        self._log_reconstruccion(self.last_reconstruccion)
        return True

    async def _catch_up_journal(self, loop) -> None:
        """consolidar_journal + consolidar_cierres_journal (no-op sin writer o
        sin nada pendiente; un error se loguea y se sigue)."""
        for fn, que in ((consolidar_journal, "journal"), (consolidar_cierres_journal, "cierre completo")):
            try:
                r = await loop.run_in_executor(None, fn)
                if r and r.get("consolidados"):
                    logger.info("[historico_writer] catch-up del %s OK: %s", que,
                                r.get("dias") or r.get("consolidados"))
            except Exception:  # noqa: BLE001
                logger.exception("[historico_writer] catch-up del %s falló", que)

    async def _reconstruir_al_arrancar(self, loop) -> None:
        from backend.config import settings
        if not settings.historico_reconstruir:
            return
        # Writer por rol: al arrancar todavía no entró nadie, y la decisión de
        # escribir la base (o sólo journalear) depende de quién usa esta
        # instancia hoy. El que la prende abre el navegador enseguida: se le
        # da hasta _ESPERA_WRITER_S para loguearse antes de decidir.
        if settings.auth_enabled and settings.historico_base_writer and not _WRITER_HEADLESS:
            t0 = time.monotonic()
            while (not es_writer() and time.monotonic() - t0 < _ESPERA_WRITER_S
                   and not self._stop.is_set()):
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=15.0)
                except asyncio.TimeoutError:
                    pass
            if not es_writer():
                logger.info("[historico_writer] sin superuser conectado tras %.0f min: la "
                            "reconstrucción del arranque sólo journalea en esta instancia",
                            _ESPERA_WRITER_S / 60)
        # El catch-up del principio de `_run` corre antes de que entre nadie:
        # con el muro de login puesto no hacía nada. Ahora que (quizás) hay
        # writer, lo del journal entra ANTES de buscar huecos — un día que esta
        # máquina capturó real nunca se reconstruye con RC.
        await self._catch_up_journal(loop)
        reg = await loop.run_in_executor(None, regresion_detalle)
        if reg["bloqueantes"]:
            logger.warning("[historico_writer] la base perdió %s%s — no reconstruyo ni escribo hasta que "
                           "vuelvan (OneDrive / otra máquina; ver el banner)",
                           ", ".join(d.strftime("%d/%m") for d in reg["bloqueantes"]),
                           f" (última escritura: {reg['manifest']['host']} {reg['manifest']['cuando']})"
                           if (reg.get("manifest") or {}).get("host") else "")
            return
        huecos = await loop.run_in_executor(None, huecos_base)
        if not huecos:
            return
        ultimo = huecos[-1]
        logger.warning("[historico_writer] a la base le falta el cierre del %s%s — reconstrucción",
                       ultimo.strftime("%d/%m/%Y"), f" (+{len(huecos) - 1})" if len(huecos) > 1 else "")
        # Con broker: esperar el snapshot inicial (CL de ayer) — sin él la
        # reconstrucción sólo tendría la base. Hasta _ESPERA_SNAPSHOT_S.
        if settings.primary_user:
            minimo = int(settings.historico_autosave_min_operados)
            t0 = time.monotonic()
            while time.monotonic() - t0 < _ESPERA_SNAPSHOT_S and not self._stop.is_set():
                try:
                    c = await loop.run_in_executor(None, lambda: cierres_en_store(ultimo))
                except Exception:  # noqa: BLE001 — universo cargándose
                    c = {"en_dia": 0, "posteriores": 0}
                if c["en_dia"] >= minimo or c["posteriores"] > 0:
                    break
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=10.0)
                    return
                except asyncio.TimeoutError:
                    pass
        self.last_reconstruccion = await loop.run_in_executor(None, reconstruir_faltantes)
        self._log_reconstruccion(self.last_reconstruccion)

    @staticmethod
    def _log_reconstruccion(res: Optional[Dict[str, Any]]) -> None:
        if not res or not res.get("huecos"):
            return
        if res.get("reconstruidos"):
            logger.info("[historico_writer] reconstrucción OK: %s", ", ".join(res["reconstruidos"]))
        for p in res.get("pendientes") or []:
            logger.warning("[historico_writer] hueco del %s sin reconstruir: %s", p["dia"], p["motivo"])

    async def _recaptura(self, loop, disparo: datetime, guardado_hoy: bool) -> None:
        from backend.config import settings
        mins = int(getattr(settings, "historico_recaptura_min", 0) or 0)
        if not guardado_hoy or mins <= 0:
            return
        objetivo = disparo + timedelta(minutes=mins)
        wait = (objetivo - _now()).total_seconds()
        if wait > 0:
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=wait)
                return                                 # shutdown durante la espera
            except asyncio.TimeoutError:
                pass
        try:
            r = await loop.run_in_executor(None, recapturar_cierre)
            self.last_recaptura = r
            if r.get("ok"):
                logger.info("[historico_writer] recaptura del cierre OK: %s símbolos (%s operados)",
                            r.get("filas"), r.get("opero"))
                # la recaptura rehízo el cierre completo (y acciones / FX si no
                # fallaron): lo que quedaba pendiente de la tarde ya está
                pend = (self.last_result or {}).get("pendientes") or []
                if pend:
                    hechos = {"cierre"} | ({"acciones"} if "acciones_filas" in r else set()) \
                        | ({"fx"} if "fx" in r else set())
                    self.last_result["pendientes"] = [p for p in pend if p not in hechos]
                    if self.last_result["pendientes"]:
                        logger.warning("[historico_writer] cierre de HOY sigue PARCIAL tras la recaptura: falta %s",
                                       ", ".join(self.last_result["pendientes"]))
            else:
                logger.info("[historico_writer] recaptura del cierre: %s",
                            r.get("skipped") or r.get("error"))
        except Exception:  # noqa: BLE001
            logger.exception("[historico_writer] recaptura del cierre reventó")


_autosave: Optional[HistoricoAutosave] = None


def get_autosave() -> HistoricoAutosave:
    global _autosave
    if _autosave is None:
        from backend.config import settings
        _autosave = HistoricoAutosave(hhmm=settings.historico_autosave_hhmm)
    return _autosave
