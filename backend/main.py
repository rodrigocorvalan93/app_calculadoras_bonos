"""FastAPI entry point.

Run with:
    uvicorn backend.main:app --reload

Lifespan:
- imports `especies` (which lazily fires `indices.main()` on first attribute
  access from `rentafija.inputs`)
- optionally logs into the broker if PRIMARY_USER / PRIMARY_PASS are set
- closes the httpx client on shutdown
"""
from __future__ import annotations

import asyncio
import gc
import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

from urllib.parse import quote

from fastapi import FastAPI, Request, Response
from markupsafe import Markup
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from backend.config import settings
from backend.locale_ar import JINJA_FILTERS
from backend.routes.alertas import router as alertas_router
from backend.routes.fondos import router as fondos_router
from backend.routes.portafolio import router as portafolio_router
from backend.routes.breakeven import router as breakeven_router
from backend.routes.cafci import router as cafci_router
from backend.routes.comparador import router as comparador_router
from backend.routes.conexion import router as conexion_router
from backend.routes.credito import router as creditos_router
from backend.routes.curves import forwards_router, graficos_router, mercado_router, router as curves_router
from backend.routes.dolares import router as dolares_router
from backend.routes.futuros import router as futuros_router
from backend.routes.mae import router as tasas_router
from backend.routes.ordenes import router as ordenes_router
from backend.routes.total_return import router as total_return_router
from backend.routes.escenario import router as escenario_router
from backend.routes.proyecciones import router as proyecciones_router
from backend.routes.excel import router as excel_router
from backend.routes.historico import router as historico_router
from backend.routes.inicio import router as inicio_router
from backend.routes.market import router as market_router
from backend.routes.posiciones import router as posiciones_router
from backend.routes.tape import router as tape_router
from backend.routes.yas import router as yas_router
from backend.routes.nueva import router as nueva_router
from backend.routes.auth import router as auth_router
from backend.routes.admin import router as admin_router
from backend.routes.salud import router as salud_router
from backend.routes.prefs import router as prefs_router
from backend.services import bond_universe, curves as curves_svc, fx as fx_svc, symbols as syms
from backend.services import version_proceso
from backend.services.primary_ws import get_ws_client
from backend.services.warmup import get_daemon as get_warmup_daemon

from backend import consola  # noqa: E402 — formato de consola antes de cualquier log

consola.instalar(logging.INFO)          # HH:MM:SS · módulo · mensaje (también uvicorn)
logger = logging.getLogger("backend.main")


class _QuietPolls(logging.Filter):
    """Silencia el access-log de los endpoints de polling: /market/seq (1 req/s),
    los partials live (`md-update` + `every N s`: cada tick real del feed
    re-pide el panel abierto — una pestaña de Curvas sola escribía ~430 líneas
    `GET /curves/table → 200` por rueda, 2 de cada 3 líneas del log) y las
    sondas del frontend / add-in. Costo-0: menos I/O de log y consola legible;
    los endpoints 'reales' se siguen logueando igual. Sólo se calla el 2xx/3xx:
    un 4xx/5xx en un panel live SÍ sale (es la única señal de que se rompió)."""
    _NOISY = ("/market/seq", "/tape", "/dolares/rail", "/news/marquee",
              "/excel/v1/seq", "/excel/v1/snapshot", "/excel/v1/beacon", "/cierre/chip",
              # paneles live (md-update from:body) y sondas periódicas de app.js
              "/curves/table", "/mercado/rows", "/mercado/book/", "/mercado/table",
              "/tasas/table", "/tasas/caucion/book", "/dolares/oficial", "/dolares/tables",
              "/futuros/table", "/futuros/book", "/breakeven/table", "/breakeven/chart",
              "/forwards/table", "/forwards/hist", "/alertas/tabla", "/alertas/estado",
              "/yas/market", "/ordenes/quote", "/market/health", "/market/events",
              "/inicio/body", "/inicio/pizarra")

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5:
            # uvicorn.access: (cliente, método, ruta, versión http, status)
            try:
                if int(args[4]) >= 400:
                    return True
            except (TypeError, ValueError):
                pass
        msg = record.getMessage()
        return not any(p in msg for p in self._NOISY)


logging.getLogger("uvicorn.access").addFilter(_QuietPolls())

BACKEND_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BACKEND_DIR / "templates"
STATIC_DIR = BACKEND_DIR / "static"


def _auth_secret() -> str:
    """Clave de firma de la cookie de sesión (env o autogenerada/persistida)."""
    from backend.services import auth
    return auth.get_secret_key()


def _initial_symbols() -> list[str]:
    """Curves we want subscribed on the WS at boot."""
    try:
        codes_by_curve = curves_svc.build_curve_codes()
    except Exception:  # noqa: BLE001
        return []
    seed: set[str] = set()
    # Todas las curvas — soberanas Y corporativas (corp_tamar/badlar/tasafija/
    # uva/dlk/hdmep/hdcable). Antes sólo se sembraban las soberanas, así que los
    # corporativos (p. ej. RVS1O, TAMAR corp) no levantaban precio ni libro.
    for codes in codes_by_curve.values():
        for code in codes or []:
            seed.update(syms.md_symbols([code], plazo="24hs"))
            seed.update(syms.md_symbols([code], plazo="CI"))
    # Implicit-FX legs: the C (cable) and D (MEP) tickers of the liquid
    # sovereigns, needed to derive the CCL / USB reference rates.
    try:
        for pl in ("24hs", "CI"):
            seed.update(fx_svc.fx_leg_symbols(pl))
    except Exception:  # noqa: BLE001
        logger.exception("[main] fx leg seed failed")
    # Spot mayorista ROFEX (símbolo crudo): da el dólar oficial intradía para
    # la pestaña Dólares / el riel. Si el broker no lo sirve, degrada al A3500.
    from backend.services.dolares import SPOT_SYMBOL
    seed.add(SPOT_SYMBOL)
    # Cauciones BYMA (pesos y dólares): MERV - XMEV - PESOS/DOLAR - {n}D, para
    # la pestaña Tasas. Se leen del store igual que los bonos.
    try:
        from backend.services import cauciones as cauc_svc
        seed.update(cauc_svc.symbols("PESOS"))
        seed.update(cauc_svc.symbols("DOLAR"))
    except Exception:  # noqa: BLE001
        logger.exception("[main] caución seed failed")
    # Tickers de las carteras (Posiciones): lo que el fondo TIENE siempre se
    # suscribe — así las acciones fuera del panel curado también levantan Last.
    try:
        from backend.services import positions
        for code in positions.especies_universe():
            seed.add(syms.md_symbol(code, "24hs"))
            seed.add(syms.md_symbol(code, "CI"))
        # Códigos de ESCO conciliados con una ficha (TTCDOD → TTCDC): el
        # símbolo del código de ESCO no existe en el mercado; hay que suscribir
        # el ticker de la ficha, su especie en pesos y el ticker de la base.
        for code in positions.tickers_conciliados():
            seed.add(syms.md_symbol(code, "24hs"))
            seed.add(syms.md_symbol(code, "CI"))
    except Exception:  # noqa: BLE001
        logger.exception("[main] positions seed failed")
    # Acciones + CEDEARs (panel Mercado y barra superior): precio puro, sin TIR.
    try:
        from backend.services import equities
        seed.update(equities.all_symbols())
    except Exception:  # noqa: BLE001
        logger.exception("[main] equities seed failed")
    # Futuros de dólar (DLR/MMMYY + …M): tasas implícitas en la pestaña Futuros.
    try:
        from backend.services import futuros as fut_svc
        seed.update(fut_svc.all_symbols())
    except Exception:  # noqa: BLE001
        logger.exception("[main] futuros seed failed")
    return sorted(seed)


@asynccontextmanager
async def lifespan(app: FastAPI):
    import time as _time
    t0 = _time.monotonic()
    # Bienvenida en la terminal (qué app es, de quién, para quién, dónde escucha
    # y qué versión corre) antes de la secuencia de arranque.
    consola.imprimir_banner(consola.url_app(),
                            f"https://localhost:{settings.tls_port}" if settings.tls_bridge else "")
    _aviso_host = consola.aviso_host()
    if _aviso_host:
        logger.info(_aviso_host)
    # Segunda instancia (la app ya abierta en otra ventana): uvicorn bindea
    # el puerto recién DESPUÉS del arranque (~15 s) y moría con "solo se
    # permite un uso de cada dirección de socket" al final. Con PORT (lo
    # exportan los launchers) se pregunta ANTES de cargar nada; en modo
    # --reload (OMS_RELOAD=1) no aplica: el puerto lo tiene el supervisor.
    puerto = consola.puerto_configurado()
    if puerto and os.environ.get("OMS_RELOAD") != "1" and consola.app_ya_corriendo(puerto):
        logger.error("[main] el puerto %s ya está en uso: la app YA está corriendo en esta PC "
                     "(otra ventana o el servicio). Cerrá esa instancia o usá la que está: "
                     "http://127.0.0.1:%s — no se arranca una segunda.", puerto, puerto)
        # Salida directa (código 3, el mismo de uvicorn ante un bind fallido):
        # todavía no hay nada cargado ni escrito, y un raise acá imprimiría
        # 20 líneas de traceback de uvicorn debajo del mensaje.
        logging.shutdown()
        os._exit(3)
    # Foto del código con el que arranca este proceso + vigilante: si el disco
    # cambia después (otra PC actualizó y OneDrive trajo los archivos), /salud
    # y un cartel avisan que hay que cerrar y volver a abrir. Va PRIMERO: la
    # foto tiene que ser la de lo que este proceso cargó.
    if version_proceso.congelado():
        try:
            version_proceso.iniciar()
        except Exception:  # noqa: BLE001
            logger.exception("[main] el vigilante de la versión no arrancó")
    else:
        from backend.services import latido as _latido_v
        _latido_v.apagar("version", "modo desarrollo: plantillas y estáticos se leen del disco")
    logger.info("[main] arrancando…")
    # Auth: sembrar el superuser desde env si el store está vacío (login wall).
    try:
        from backend.services import auth
        b = auth.ensure_bootstrapped()
        if b.get("created"):
            logger.info("[main] auth: superuser '%s' bootstrapped from env", b["user"])
        # (el warning de "sin superuser" ya lo loguea auth: no se repite acá)
    except Exception:  # noqa: BLE001
        logger.exception("[main] auth bootstrap failed")

    # «Qué hay de nuevo» (/novedades): git log en un thread, nunca en un request.
    try:
        from backend.services import novedades as _novedades
        _novedades.iniciar()
    except Exception:  # noqa: BLE001
        logger.exception("[main] novedades no se pudo iniciar")

    try:
        bond_universe.ensure_loaded()
    except Exception:  # noqa: BLE001
        logger.exception("[main] bond universe load failed (calculator will return errors)")

    # Archivos de datos 'sólo en la nube' (OneDrive, Windows): UNA línea con
    # qué falta y el remedio ANTES de la primera lectura, y recarga sola cuando
    # bajen (04/11: PC nueva con la biblioteca entera sin bajar).
    datos_nube_st = {}
    try:
        from backend.services import datos_nube
        datos_nube_st = datos_nube.chequear_arranque()
    except Exception:  # noqa: BLE001
        logger.exception("[main] chequeo de archivos de datos (OneDrive) falló")

    # Posiciones Delta: lectura ÚNICA de los Excel al arranque (cache en
    # memoria). Failure-silent: si faltan los archivos, la pestaña lo avisa —
    # y el motivo va al log (antes `error` quedaba sólo en el dict).
    try:
        from backend.services import positions
        st = positions.ensure_loaded()
        logger.info("[main] positions: loaded=%s holdings=%s", st["loaded"], len(st["holdings"]))
        if not st["loaded"] and st.get("error"):
            logger.warning("[main] positions: %s", st["error"])
    except Exception:  # noqa: BLE001
        logger.exception("[main] positions load failed")

    # Delta - Especies.xlsx: metadata extra de bonos (lectura única, cache).
    try:
        from backend.services import delta_especies
        de = delta_especies.ensure_loaded()
        logger.info("[main] delta_especies: loaded=%s n=%s rv=%s", de["loaded"], len(de["by_code"]), de.get("n_rv", 0))
        if not de["loaded"] and de.get("error"):
            logger.warning("[main] delta_especies: %s", de["error"])
    except Exception:  # noqa: BLE001
        logger.exception("[main] delta_especies load failed")

    # Históricos macro (BCRA): lectura única del json (en el repo).
    try:
        from backend.services import historico
        h = historico.ensure_loaded()
        logger.info("[main] historico: loaded=%s series=%s", h["loaded"], len(h["series"]))
    except Exception:  # noqa: BLE001
        logger.exception("[main] historico load failed")

    # CAFCI: vector de precios (~6k filas; read ~1 s + posible descubrimiento de
    # carpeta). Lo calentamos en un thread aparte para NO demorar el arranque;
    # cuando el usuario abra la pestaña ya está cacheado (abre instantáneo). El
    # lock interno evita doble-carga si llega un request mientras calienta.
    try:
        import threading
        from backend.services import cafci, historico_byma
        threading.Thread(target=cafci.ensure_loaded, name="cafci-warm", daemon=True).start()
        # Pre-carga el Excel histórico BYMA (~3-4 s) al boot → la 1ª visita a
        # Históricos / "Qué pasó" no paga la lectura del Excel.
        threading.Thread(target=historico_byma.ensure_loaded, name="hist-byma-warm", daemon=True).start()
    except Exception:  # noqa: BLE001
        logger.exception("[main] cafci/historico warm failed to start")

    # Snapshot del store persistido: la app abre poblada con el último dato
    # conocido (cierres, últimos precios) aunque el broker todavía no haya
    # mandado nada — clave tras un reinicio fuera de rueda. El restore corre
    # ANTES de arrancar el WS, así el feed vivo pisa lo persistido y no al
    # revés (restore() nunca pisa un snapshot más nuevo).
    from backend.services import store_persist
    try:
        store_persist.load()
    except Exception:  # noqa: BLE001
        logger.exception("[main] market snapshot restore failed")

    # Emisiones nuevas (bonos de la última licitación): su rechazo por el
    # broker es "todavía no listado", no "símbolo inválido" — el feed no lo
    # manda al cache de 7 días y lo reprueba solo. Antes de crear el cliente:
    # su __init__ ya carga el cache de rechazados.
    from backend.services import estreno as _estreno, primary_ws as _pws
    _pws.set_estreno_provider(_estreno.simbolos)

    ws = get_ws_client()
    feed_txt = "sin broker (PRIMARY_USER no seteado)"
    if settings.primary_user and settings.primary_pass:
        try:
            ok = await ws.login(settings.primary_user, settings.primary_pass)
        except Exception:  # noqa: BLE001
            logger.exception("[main] broker login raised; continuing without live data")
            ok = False
        feed_txt = "login al broker falló (sin datos vivos)"
        if ok:
            seed = _initial_symbols()
            # Índices: además de las variantes conocidas (MMSCI = MSCI Merval
            # desde el 22/10, e I.MERVAL; ya en el seed), buscamos en el
            # universo REAL del broker cualquier símbolo con esos tokens —
            # robusto al naming exacto que use cada endpoint. De paso
            # calienta el cache de instruments para el pre-trade.
            try:
                from backend.services import equities as eq_svc, instruments
                todos = await instruments.valid_symbols()
                if todos:
                    extra = [s for s in todos if eq_svc.es_simbolo_indice(s) and s not in seed]
                    if extra:
                        seed.extend(extra)
                        logger.info("[main] índices del broker sumados al seed: %s", extra)
            except Exception:  # noqa: BLE001
                logger.exception("[main] índice seed failed (sigo con el seed base)")
            await ws.start(symbols=seed)
            logger.info("[main] primary WS started, %d symbols subscribed", len(seed))
            feed_txt = f"broker conectado ({len(seed)} símbolos)"
        else:
            logger.warning("[main] broker login returned False; WS not started")
    else:
        logger.info("[main] PRIMARY_USER/PRIMARY_PASS not set; skipping broker login")

    # Warmup daemon: primes the calc engine (kills the cold lazy-load) and
    # keeps the curve metrics cache hot. Runs regardless of the broker —
    # the prime step benefits YAS even with no live data.
    warmup = None
    if settings.warmup_enabled:
        warmup = get_warmup_daemon()
        await warmup.start()

    # Poller SIOPEL (MAE): mantiene caliente el snapshot del dólar oficial en
    # background, sólo si hay MAE_API_KEY. Sin key, la pestaña Dólares usa el
    # A3500 de la serie macro (en memoria); el path de request nunca hace I/O.
    from backend.services import dolares as dolares_svc
    try:
        await dolares_svc.get_poller().start()
    except Exception:  # noqa: BLE001
        logger.exception("[main] SIOPEL poller start failed")

    # Poller MAE Market Data (renta fija / cauciones / repo): snapshot OTC en
    # background, sólo si hay MAE_API_KEY. Alimenta la pestaña Tasas y el
    # cross-venue de Mercado; el path de request sólo lee cache.
    from backend.services import mae as mae_svc
    try:
        await mae_svc.get_poller().start()
    except Exception:  # noqa: BLE001
        logger.exception("[main] MAE poller start failed")

    # Poller API CAFCI (VCP fondos propios, panel superuser): sólo con
    # CAFCI_TOKEN; dato diario → cada 30 min. Request path = cache puro.
    from backend.services import cafci_api as cafci_api_svc
    try:
        await cafci_api_svc.get_poller().start()
    except Exception:  # noqa: BLE001
        logger.exception("[main] CAFCI API poller start failed")

    # Noticias (RSS): poller en thread daemon — el request sólo lee cache.
    try:
        from backend.services import news
        news.start()
    except Exception:  # noqa: BLE001
        logger.exception("[main] news poller start failed")

    # Riesgo país (ArgentinaDatos, dato diario) para la tarjeta Mercado de
    # Inicio: thread daemon, un fetch cada 30 min; el request sólo lee memoria.
    from backend.services import riesgo_pais
    try:
        riesgo_pais.start()
    except Exception:  # noqa: BLE001
        logger.exception("[main] riesgo país poller start failed")

    # Dólar BNA (billete / divisa) para el add-in de Excel: thread daemon, un
    # fetch por hora (pedido del desk); el snapshot de Excel sólo lee memoria.
    from backend.services import bna_fx
    try:
        bna_fx.start()
    except Exception:  # noqa: BLE001
        logger.exception("[main] BNA FX poller start failed")

    # Proyecciones vigentes (inflación / A3500): si otra PC escribe el JSON
    # compartido (OneDrive), este proceso lo toma solo — un stat por segundo,
    # recalcula la parte proyectada e instala en rentafija.inputs. PROYECCIONES_WATCH=0 apaga.
    from backend.services import proyecciones as proyecciones_svc
    try:
        proyecciones_svc.start_vigilante()
    except Exception:  # noqa: BLE001
        logger.exception("[main] vigilante de proyecciones no arrancó")

    # Autoguardado del histórico px/tasas al cierre (17:01 BA, días hábiles):
    # si la app está corriendo a esa hora, la base del día se guarda sola en
    # el Excel/Parquet de bymaapi (mismo esquema/dedup — correr bymaapi a mano
    # sigue funcionando igual).
    from backend.services import historico_writer
    autosave = None
    if settings.historico_autosave:
        try:
            autosave = historico_writer.get_autosave()
            await autosave.start()
        except Exception:  # noqa: BLE001
            logger.exception("[main] historico autosave start failed")

    # GC freeze (truco Instagram): todo el estado de larga vida (universo de
    # bonos, templates, singletons) ya está alocado. Lo movemos a la generación
    # "permanente" que el GC NO re-escanea, así las colecciones gen-2 disparadas
    # por la basura por-request (miles de dicts al armar una tabla ancha) dejan
    # de pausar ~100 ms. GC sigue activo para los ciclos por-request. El cache de
    # métricas todavía está vacío acá (el warmup corre después del yield); las
    # entradas con TTL se congelan después, en cada vuelta de `gc_fondo` (una
    # entrada congelada que vence se libera igual, por conteo de referencias).
    # Medido: p99 de Mercado 98 → 26 ms.
    try:
        gc.collect()
        gc.freeze()
        # Umbrales del GC: con los defaults (700, 10, 10) una tabla ancha (miles
        # de dicts por request) disparaba ~6 colecciones gen-0 por request y una
        # gen-2 cada tanto que re-escaneaba el cache de métricas/snapshots
        # (alocados DESPUÉS del freeze) → p99 de 120-200 ms en los misses.
        # Medido en curves/table corp_hdmep: p99 130 → 31 ms, max 136 → 32.
        # La basura cíclica que no se libera por refcount se junta en la
        # colección periódica del saver de abajo (cada 5 min, en el pool), que
        # vuelve a congelar después de recolectar (`gc_fondo`, 18/12): sin eso
        # cada vuelta recorría todo lo alocado después de ESTE freeze (store,
        # métricas, memo de flujos) con el GIL tomado: 46-142 ms sin atender.
        # Gen-0 en 10k (no 50k): A/B con el benchmark de septiembre 2026 —
        # 50k hacía cada colección gen-0 más pesada y les sumaba 1-3 ms de p95 a
        # las páginas (yas 6,2 → 4,7 · curves 8,5 → 7,1 · mercado 8,8 → 7,5 ·
        # breakeven 8,7 → 5,7 · matriz 10 → 8,4) y ~10 MB de RSS; lo que evita
        # los picos de 120-200 ms es la gen-2 rara (20, 100), que se mantiene.
        gc.set_threshold(10_000, 20, 100)
    except Exception:  # noqa: BLE001
        logger.exception("[main] gc.freeze failed")

    # Latido de las tareas de fondo: cada loop marca "sigo vivo" en su vuelta
    # (los de services/ lo hacen adentro; los de este lifespan, acá abajo).
    from backend.services import latido

    # Saver periódico del snapshot (crash-safe): cada 5 min vuelca el store a
    # disco en el threadpool (JSON ~1 MB, fuera del event loop). De paso, la
    # colección del GC (válvula de los umbrales altos de arriba): recolecta y
    # vuelve a congelar, con una completa por día fuera de rueda (`gc_fondo`).
    from backend.services import gc_fondo

    async def _snapshot_saver() -> None:
        loop = asyncio.get_running_loop()
        while True:
            latido.marcar("store", store_persist.SAVE_EVERY_SECONDS)
            await asyncio.sleep(store_persist.SAVE_EVERY_SECONDS)
            try:
                await loop.run_in_executor(None, gc_fondo.recolectar)
            except Exception:  # noqa: BLE001
                pass
            try:
                await loop.run_in_executor(None, store_persist.save)
            except Exception:  # noqa: BLE001
                logger.exception("[main] periodic snapshot save failed")

    snapshot_task = asyncio.create_task(_snapshot_saver(), name="store-persist")

    # Chequeo de alertas (superuser): cada ~30 s, en el threadpool. Sin alertas
    # activas el pase es un JSON chico + return — costo despreciable, no toca
    # el event loop ni el hot path de requests.
    from backend.services import alertas as alertas_svc

    async def _alertas_checker() -> None:
        loop = asyncio.get_running_loop()
        while True:
            latido.marcar("alertas", alertas_svc.CHECK_EVERY_SECONDS)
            await asyncio.sleep(alertas_svc.CHECK_EVERY_SECONDS)
            try:
                await loop.run_in_executor(None, alertas_svc.check_once)
            except Exception:  # noqa: BLE001
                logger.exception("[main] alertas check failed")

    alertas_task = asyncio.create_task(_alertas_checker(), name="alertas-check")

    # Paneles de equities VIVOS (BYMA Open Data): refresh 1×/día en el pool —
    # BYMA rota la composición Líder/General ~1×/año y publica el universo de
    # CEDEARs; si el refresh trae tickers nuevos, se suscriben al WS en
    # caliente (ws.subscribe es incremental). Sin red → fallback a las listas
    # curadas de equities.py, la app queda igual que siempre.
    async def _paneles_refresher() -> None:
        from backend.services import byma_paneles, equities
        loop = asyncio.get_running_loop()
        await asyncio.sleep(20)                # tras el boot, fuera del camino crítico
        while True:
            latido.marcar("paneles", 24 * 3600)
            try:
                got = await loop.run_in_executor(None, byma_paneles.refresh)
                if got:
                    await ws.subscribe(equities.all_symbols())
            except Exception:  # noqa: BLE001
                logger.exception("[main] refresh de paneles BYMA falló")
            await asyncio.sleep(24 * 3600)

    paneles_task = asyncio.create_task(_paneles_refresher(), name="byma-paneles")

    # Watchdog del feed: mail si el WS del broker cae >N min en horario de
    # rueda (y otro al recuperarse). Chequeo liviano cada 60 s; sólo lee flags.
    watchdog_task = None
    if settings.feed_watchdog:
        from backend.services import watchdog as watchdog_svc

        async def _feed_watchdog() -> None:
            loop = asyncio.get_running_loop()
            wd = watchdog_svc.get_watchdog()
            while True:
                latido.marcar("watchdog", watchdog_svc.CHECK_EVERY_SECONDS)
                await asyncio.sleep(watchdog_svc.CHECK_EVERY_SECONDS)
                try:
                    await loop.run_in_executor(None, wd.check_once)
                except Exception:  # noqa: BLE001
                    logger.exception("[main] feed watchdog check failed")

        watchdog_task = asyncio.create_task(_feed_watchdog(), name="feed-watchdog")

    # Puente HTTPS del add-in de Excel: Office exige https para el runtime de
    # funciones custom (el taskpane tolera http; las celdas =OMS.* no arrancan
    # y quedan #N/D con "iniciando el runtime…"). Con certs presentes
    # (backend/tools/https_local, el .bat los genera) escucha en tls_port y
    # proxya al uvicorn local. Failure-silent: sin certs la app sigue en http.
    from backend.services import tls_bridge
    try:
        await tls_bridge.start_from_settings()
    except Exception:  # noqa: BLE001
        logger.exception("[main] tls bridge start failed (la app sigue por http)")

    # Resumen de una línea: lo que quedó armado y en cuánto tiempo.
    try:
        n_bonos = len(bond_universe.all_codes())
        tls_p = tls_bridge.active_port()
        nube_txt = (f" · ⚠ {datos_nube_st['esenciales']} archivos de datos sin bajar de OneDrive"
                    if datos_nube_st.get("esenciales") else "")
        logger.info("[main] listo en %.1f s · %s bonos · %s · add-in %s · autosave del cierre %s%s",
                    _time.monotonic() - t0, f"{n_bonos:,}".replace(",", "."), feed_txt,
                    f"https://localhost:{tls_p}" if tls_p else "apagado (sin certs)",
                    settings.historico_autosave_hhmm if autosave is not None else "off", nube_txt)
    except Exception:  # noqa: BLE001
        logger.exception("[main] resumen de arranque falló")

    # Plantillas fijas: se compilan TODAS ahora (en un thread: ~1 s de CPU que
    # no tiene por qué demorar el arranque), así este proceso no vuelve a leer
    # ninguna del disco aunque la use por primera vez dentro de dos horas.
    if version_proceso.congelado():
        def _precarga() -> None:
            try:
                n, errores = version_proceso.precargar_plantillas(app.state.templates.env, TEMPLATES_DIR)
                for e in errores[:5]:
                    logger.warning("[main] plantilla que no compila: %s", e)
                logger.debug("[main] %d plantillas precargadas", n)
            except Exception:  # noqa: BLE001
                logger.exception("[main] la precarga de plantillas falló")
        import threading as _threading
        _threading.Thread(target=_precarga, name="precarga-plantillas", daemon=True).start()

    # Latido del servidor: mide cuánto tarda el event loop en atender (10 Hz,
    # µs por muestra) para /salud y el log. Arranca al final: el arranque
    # mismo bloquea el loop varios segundos y no es una demora para nadie.
    try:
        latido.iniciar()
    except Exception:  # noqa: BLE001
        logger.exception("[main] el latido del servidor no arrancó")

    yield

    logger.info("[main] cerrando…")
    version_proceso.parar()
    try:
        await latido.parar()
    except Exception:  # noqa: BLE001
        logger.exception("[main] latido stop failed")
    try:
        # wait_for de cinturón: stop() ya está acotado adentro, pero el
        # shutdown del auto-reload NUNCA puede quedar rehén de esta pieza
        # (el reloader de uvicorn espera al proceso viejo sin timeout).
        await asyncio.wait_for(tls_bridge.stop(), timeout=8.0)
    except Exception:  # noqa: BLE001
        logger.exception("[main] tls bridge stop failed")
    snapshot_task.cancel()
    alertas_task.cancel()
    paneles_task.cancel()
    if watchdog_task is not None:
        watchdog_task.cancel()
    if autosave is not None:
        try:
            await autosave.stop()
        except Exception:  # noqa: BLE001
            logger.exception("[main] historico autosave stop failed")
    try:
        await dolares_svc.get_poller().stop()
    except Exception:  # noqa: BLE001
        logger.exception("[main] SIOPEL poller stop failed")
    try:
        await mae_svc.get_poller().stop()
    except Exception:  # noqa: BLE001
        logger.exception("[main] MAE poller stop failed")
    try:
        await cafci_api_svc.get_poller().stop()
    except Exception:  # noqa: BLE001
        logger.exception("[main] CAFCI API poller stop failed")
    riesgo_pais.stop()
    bna_fx.stop()
    if warmup is not None:
        try:
            await warmup.stop()
        except Exception:  # noqa: BLE001
            logger.exception("[main] warmup stop failed")
    try:
        await ws.stop()
    except Exception:  # noqa: BLE001
        logger.exception("[main] primary WS stop failed")
    try:
        store_persist.save()          # último vuelco: el próximo boot abre poblado
    except Exception:  # noqa: BLE001
        logger.exception("[main] final snapshot save failed")
    # Los ThreadPoolExecutors módulo-level (warmup._pool, curvas._row_pool) NO
    # son daemon: concurrent.futures registra un atexit que JOINEA sus threads,
    # y el reloader de uvicorn espera al proceso viejo sin timeout — con la
    # cola del warmup cargada, tocar un .py demoraba el auto-reload varios
    # segundos. cancel_futures vacía lo encolado; lo que ya corre termina solo.
    try:
        from backend.routes.curves import _row_pool as _rp
        from backend.services.warmup import _pool as _wp
        _rp.shutdown(wait=False, cancel_futures=True)
        _wp.shutdown(wait=False, cancel_futures=True)
    except Exception:  # noqa: BLE001
        logger.exception("[main] executor pools shutdown failed")


def _ruta(request) -> str:
    """Ruta del pedido tal como la usa el ROUTER (`scope["path"]`), no
    `request.url.path`: en Starlette ≤ 1.0.0 `request.url` se arma con el
    header Host crudo, así que `Host: x/static/` hacía que el muro de login
    viera una ruta pública mientras el router servía la privada (una
    instalación vieja no actualiza Starlette sola: el launcher corre pip sólo
    cuando cambia requirements.txt). Revisión 09/12."""
    try:
        return request.scope.get("path") or ""
    except Exception:  # noqa: BLE001
        return request.url.path


def create_app() -> FastAPI:
    # Ring de errores para la tarjeta de /admin: engancha ANTES de todo para
    # capturar también los warnings del arranque. Sólo paga al emitir un
    # WARNING+ (raros) — cero costo en el hot path.
    from backend.services import errores as _errores
    _errores.install()
    app = FastAPI(
        title="Calculadora de Bonos — FastAPI rewrite",
        lifespan=lifespan,
    )

    # ── Guard de arranque: nunca servir SIN muro en un host expuesto ──────────
    # AUTH_ENABLED=0 apaga el login (dev/emergencia) y marca toda request como
    # superuser. Combinado con APP_HOST=0.0.0.0 (escuchar en la red/Tailscale),
    # cualquier peer entraría sin credenciales como superuser y podría cursar
    # órdenes reales. Los dos escape-hatch viven en secrets.txt y se combinan mal.
    # Sólo falla el combo peligroso (muro apagado + host NO loopback); dev local
    # (auth off + 127.0.0.1) y Tailscale con muro puesto (0.0.0.0 + auth on)
    # arrancan normal. Costo: cero en runtime (chequeo único al boot).
    if not settings.auth_enabled:
        _bind_host = (os.environ.get("APP_HOST") or "").strip().lower()
        _loopback = {"", "127.0.0.1", "localhost", "::1", "[::1]"}
        if _bind_host and _bind_host not in _loopback:
            raise RuntimeError(
                f"Config insegura: AUTH_ENABLED=0 (sin muro de login) con "
                f"APP_HOST={_bind_host!r} (host expuesto). Cualquiera en la red "
                f"entraría como superuser y podría cursar órdenes. Poné "
                f"AUTH_ENABLED=1, o bindeá a 127.0.0.1 para dev local.")

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    # Un proceso = una versión (services/version_proceso): la carpeta del código
    # vive en OneDrive y los archivos cambian DEBAJO de una app abierta cuando
    # otra PC actualiza. Con auto_reload, este proceso (Python de una versión)
    # empezaba a servir las plantillas de otra: una barra a medias, o un 500 en
    # todas las pantallas si la plantilla nueva usa algo que este Python no
    # tiene. Las plantillas quedan fijas (el lifespan las precarga todas) y el
    # vigilante avisa cuándo hay que reiniciar.
    _version_fija = version_proceso.congelado()
    templates.env.auto_reload = not _version_fija
    for name, fn in JINJA_FILTERS.items():
        templates.env.filters[name] = fn
    # Cache-busting de estáticos: versión = mtime MÁS NUEVO entre el CSS y los
    # JS servidos, así el browser re-baja CUALQUIERA que cambie. Antes miraba
    # sólo style.css → un cambio en charts.js/app.js SIN tocar el CSS dejaba al
    # cliente con el JS viejo cacheado (p. ej. la etiqueta de la 2ª curva del
    # gráfico "no aparecía" hasta que el CSS cambiaba por otro motivo).
    def _mtime(*parts: str) -> float:
        try:
            return STATIC_DIR.joinpath(*parts).stat().st_mtime
        except OSError:
            return 0.0
    _asset_v = int(max(_mtime("css", "style.css"),
                       _mtime("js", "app.js"),
                       _mtime("js", "charts.js"))) or 1
    templates.env.globals["asset_v"] = _asset_v
    # La misma versión viaja en /market/health: una pestaña que quedó abierta
    # de antes de un deploy (JS viejo contra server nuevo → paneles que "se
    # caen") se entera y ofrece recargar (app.js checkHealth).
    app.state.asset_v = _asset_v
    # Filtro `compact`: saca la indentación entre tags de las tablas live
    # ({% filter compact %} alrededor del loop de filas). Un 22-24 % de los
    # bytes de Mercado/Curvas era whitespace de indentación = ~5.500 nodos de
    # texto que el browser construía en CADA swap por tick. Dentro de un tag
    # (atributos en varias líneas) el salto de línea pasa a UN espacio.
    _re_tag_nl = re.compile(r">\s*\n\s*<")
    _re_nl = re.compile(r"\s*\n\s*")
    templates.env.filters["compact"] = lambda s: Markup(
        _re_nl.sub(" ", _re_tag_nl.sub("><", str(s))))
    # Pestañas de la barra (base.html → {{ nav_html(tabs, activa) }}): el HTML
    # depende sólo de las pestañas del rol (auth.nav_for, la MISMA lista
    # mientras no cambien) y de la pestaña activa → se renderiza
    # partials/_nav.html una vez por par y cada página pega el string (24
    # links con su condicional: ~0,1 ms de Jinja por página que así no se
    # pagan). Se valida por IDENTIDAD de la lista y del template (un cambio de
    # pestañas en /admin re-renderiza solo); acotado: roles × pestañas.
    _nav_memo: dict = {}

    def _nav_html(tabs, active):
        if not tabs:                         # sin sesión / página pública: barra sin pestañas
            return ""
        tpl = templates.env.get_template("partials/_nav.html")
        key = (id(tabs), active)
        hit = _nav_memo.get(key)
        if hit is not None and hit[0] is tabs and hit[1] is tpl:
            return hit[2]
        html = Markup(tpl.render(tabs=tabs, act=active))
        if len(_nav_memo) >= 256:
            _nav_memo.clear()
        _nav_memo[key] = (tabs, tpl, html)
        return html
    templates.env.globals["nav_html"] = _nav_html
    # Horarios de mercado para los relojes de la topbar (configurables por env).
    templates.env.globals["mkt_horarios"] = {"arg": settings.mkt_horario_arg,
                                             "ny": settings.mkt_horario_ny}
    # Versión que corre (pie de página → /novedades): la lee un thread al
    # arrancar (services/novedades); '' hasta entonces o sin git.
    from backend.services import novedades as _novedades
    templates.env.globals["app_version"] = _novedades.version
    app.state.templates = templates

    # .webmanifest no está en el registro de mimetypes de Python → StaticFiles
    # lo serviría como octet-stream; algunos navegadores lo rechazan como PWA.
    import mimetypes
    mimetypes.add_type("application/manifest+json", ".webmanifest")

    # Estáticos con cache fuerte: TODO lo servido bajo /static va versionado
    # (?v={{ asset_v }} en los templates; los vendors llevan la versión en el
    # nombre), así que el browser puede cachear 1 año sin revalidar. Antes,
    # cada cambio de pestaña re-preguntaba por CSS/JS/íconos (~6-8 GETs 304)
    # — RTTs puros que se sentían como lentitud de navegación, sobre todo vía
    # Tailscale/celu. Cambia un archivo ⇒ cambia la URL ⇒ cache nueva.
    # EXCEPCIÓN: los archivos del add-in de Excel (/static/excel/*) los pide el
    # MANIFEST, que no lleva `?v=` → con cache inmutable Office se quedaba un año
    # con la copia vieja y no había forma de actualizar salvo borrar la caché Wef
    # a mano. Peor: podía quedar metadata vieja (functions.json con stream:true)
    # contra código nuevo (Promise) → celdas colgadas en #¡OCUPADO! para siempre.
    # Son 5 archivos chicos que Excel pide una vez por sesión: revalidar es gratis.
    #
    # Los archivos se sirven de la FOTO tomada acá, al crear la app (860 KB en
    # memoria), no del disco: el CSS / JS de un proceso son los de la versión
    # con la que arrancó aunque OneDrive cambie los archivos después (ver
    # version_proceso). Lo que no está en la foto cae al disco como antes.
    _foto_static = version_proceso.foto_estaticos(STATIC_DIR) if _version_fija else {}

    def _cache_de(ruta: str) -> str:
        en_excel = "excel" in ruta.replace("\\", "/").split("/")
        return "no-cache, must-revalidate" if en_excel else "public, max-age=31536000, immutable"

    class _StaticInmutable(StaticFiles):
        def file_response(self, *args, **kwargs):  # noqa: ANN002, ANN003
            resp = super().file_response(*args, **kwargs)
            full = str(kwargs.get("full_path") or (args[0] if args else ""))
            resp.headers["Cache-Control"] = _cache_de(full)
            return resp

        async def get_response(self, path: str, scope):  # noqa: ANN001, ANN201
            ent = _foto_static.get(path.replace("\\", "/")) if scope["method"] in ("GET", "HEAD") else None
            if ent is None:
                return await super().get_response(path, scope)
            cab = {"ETag": ent.etag, "Last-Modified": ent.modificado, "Cache-Control": _cache_de(path)}
            pedido = ""
            for k, v in scope.get("headers") or ():
                if k == b"if-none-match":
                    pedido = v.decode("latin-1")
                    break
            if pedido and (pedido.strip() == "*"
                           or ent.etag in [t.strip().removeprefix("W/") for t in pedido.split(",")]):
                return Response(status_code=304, headers=cab)
            if scope["method"] == "HEAD":
                return Response(status_code=200, media_type=ent.tipo,
                                headers={**cab, "Content-Length": str(len(ent.cuerpo))})
            return Response(ent.cuerpo, media_type=ent.tipo, headers=cab)

    app.state.estaticos_foto = _foto_static          # {ruta: Estatico}; vacío en modo desarrollo
    version_proceso.publicar_estaticos(_foto_static)
    app.mount("/static", _StaticInmutable(directory=str(STATIC_DIR)), name="static")
    app.include_router(auth_router)
    app.include_router(admin_router)
    app.include_router(salud_router)
    app.include_router(prefs_router)
    app.include_router(inicio_router)
    app.include_router(yas_router)
    app.include_router(nueva_router)
    app.include_router(comparador_router)
    app.include_router(conexion_router)
    app.include_router(creditos_router)
    app.include_router(cafci_router)
    app.include_router(breakeven_router)
    app.include_router(curves_router)
    app.include_router(mercado_router)
    app.include_router(forwards_router)
    app.include_router(graficos_router)
    app.include_router(dolares_router)
    app.include_router(futuros_router)
    app.include_router(tasas_router)
    app.include_router(ordenes_router)
    app.include_router(total_return_router)
    app.include_router(escenario_router)
    app.include_router(proyecciones_router)
    app.include_router(historico_router)
    app.include_router(posiciones_router)
    app.include_router(market_router)
    app.include_router(tape_router)
    app.include_router(alertas_router)
    app.include_router(fondos_router)
    app.include_router(portafolio_router)
    app.include_router(excel_router)

    # /.well-known/microsoft-officeaddins-allowed.json: Office lo sondea al
    # cargar el runtime de funciones (allowlist de archivos del add-in). No
    # usamos SSO, pero servirlo con el schema documentado ({"allowed": […]})
    # saca el 404 rojo del log y cubre builds que lo exijan. Listamos el
    # script Y las páginas: el runtime WebView2 carga functions.html, no sólo
    # functions.js. Self-referencial al host del request — sin input de user.
    @app.get("/.well-known/microsoft-officeaddins-allowed.json")
    async def officeaddins_allowed(request: Request) -> JSONResponse:
        base = str(request.base_url).rstrip("/")
        return JSONResponse({"allowed": [f"{base}/static/excel/functions.js",
                                         f"{base}/static/excel/functions.html",
                                         f"{base}/static/excel/taskpane.html"]})

    # ── Login wall + gating por rol ───────────────────────────────────────
    # Público (sin sesión): login/recuperación, estáticos, health, favicon.
    _PUBLIC_EXACT = {"/login", "/logout", "/forgot", "/reset", "/healthz", "/readyz",
                     "/favicon.ico", "/favicon.png"}
    # /.well-known/*: público (sin muro de login) para que Office reciba el
    # JSON de arriba —o un 404 limpio— y no un 302 a /login con HTML adentro.
    _PUBLIC_PREFIX = ("/static/", "/.well-known/")
    # Páginas / endpoints sensibles reservados al superuser (no son pestañas
    # gateables). /ordenes/live (armar el envío REAL al broker) y /ordenes/kill
    # (kill-switch del desk) son operaciones de mesa, no de un usuario cualquiera
    # con la pestaña Órdenes: se restringen a superuser además del gating por tab.
    # /conexion es para TODOS los usuarios logueados (si el feed se cae, cualquiera
    # puede reconectar): la ruta misma limita a los no-superuser a los brokers
    # conocidos (sin URL libre; usuario/clave propios permitidos).
    _SUPERUSER_ONLY = ("/admin", "/ordenes/live", "/ordenes/kill",
                       "/historicos/guardar-base", "/historicos/reconstruir-cierre",
                       "/historicos/ignorar-hueco", "/historicos/aceptar-base",
                       "/historicos/reponer-journal", "/alertas",
                       # patrimonios, flujos y carteras de los fondos de la casa
                       "/fondos",
                       # carteras teóricas: se arman también desde las tenencias de un fondo
                       "/portafolio")
    # Paths gateados por FEATURE (administrable desde /admin, a diferencia de
    # _SUPERUSER_ONLY que es fijo): superuser siempre pasa; premium/básico
    # sólo si el superuser les tildó la feature.
    _FEATURE_PATHS = (("/cafci/fondos", "cafci_fondos"),
                      ("/proyecciones/aplicar", "proyecciones"),
                      ("/proyecciones/deshacer", "proyecciones"),
                      ("/proyecciones/restablecer", "proyecciones"))

    def _is_public(path: str) -> bool:
        return path in _PUBLIC_EXACT or path.startswith(_PUBLIC_PREFIX)

    def _pagina_error(request: Request, codigo: int, titulo: str, detalle: str) -> Response:
        """403 / 404 / 500 con la plantilla de la app (antes un `<h1>403</h1>`
        pelado). Un request de htmx recibe un alert corto que el panel puede
        swapear; el add-in / JSON siguen con JSON. `titulo` / `detalle` se
        escapan (el detalle de un 500 es el mensaje de una excepción, que puede
        repetir texto del request) y la respuesta lleva los headers de
        seguridad: el handler de Exception corre en ServerErrorMiddleware, FUERA
        de _SecurityMiddleware (revisión 08/11)."""
        import html as _html
        t, d = _html.escape(str(titulo)), _html.escape(str(detalle))
        if request.headers.get("hx-request"):
            resp: Response = HTMLResponse(f'<div class="alert alert-error"><b>{codigo} · {t}.</b> {d}</div>',
                                          status_code=codigo)
        elif _ruta(request).startswith(("/excel/", "/api/")) or "application/json" in (request.headers.get("accept") or ""):
            resp = JSONResponse({"error": f"{codigo} {titulo}", "detalle": detalle}, status_code=codigo)
        else:
            try:
                resp = app.state.templates.TemplateResponse(
                    request, "error.html", {"codigo": codigo, "titulo": titulo, "detalle": detalle},
                    status_code=codigo)
            except Exception:  # noqa: BLE001 — la página de error nunca puede fallar
                resp = HTMLResponse(f"<h1>{codigo}</h1><p>{t}. {d}</p>", status_code=codigo)
        for k, v in _SEC_HEADERS:
            resp.headers.setdefault(k.decode("latin-1"), v.decode("latin-1"))
        return resp

    app.state.pagina_error = _pagina_error

    from starlette.exceptions import HTTPException as _StarletteHTTPException

    @app.exception_handler(_StarletteHTTPException)
    async def _http_exc(request: Request, exc: _StarletteHTTPException):
        textos = {403: ("Sin acceso", "No tenés permiso para esta sección."),
                  404: ("No existe", "La página que pediste no está (o cambió de lugar)."),
                  405: ("Método no permitido", "Esa acción no se puede hacer así.")}
        if exc.status_code in textos and not _ruta(request).startswith("/static/"):
            titulo, detalle = textos[exc.status_code]
            if exc.detail and isinstance(exc.detail, str) and exc.detail not in ("Not Found", "Forbidden", "Method Not Allowed"):
                detalle = exc.detail
            return _pagina_error(request, exc.status_code, titulo, detalle)
        from fastapi.exception_handlers import http_exception_handler
        return await http_exception_handler(request, exc)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        # El detalle va al log (y al ring de /admin · Salud); al usuario una
        # página de la app con qué pasó, sin traceback. Starlette re-lanza
        # igual después de responder, así uvicorn lo registra como siempre.
        logging.getLogger("backend.main").exception("500 en %s %s: %s", request.method, _ruta(request), exc)
        # El mensaje de la excepción (rutas absolutas con el usuario de Windows,
        # URLs del broker…) sólo lo ve el superuser; el resto, qué hacer.
        if getattr(request.state, "is_superuser", False):
            detalle = f"{type(exc).__name__}: {str(exc)[:200]}"
        else:
            detalle = "Error interno. Quedó registrado para el superuser (/admin · Salud); probá de nuevo en un momento."
        return _pagina_error(request, 500, "Algo falló", detalle)

    def _needs_login(request: Request) -> Response:
        # htmx (partial/polling): 401 + HX-Redirect para que el cliente navegue
        # a /login sin inyectar la página de login dentro de un panel.
        if request.headers.get("hx-request"):
            r = Response(status_code=401)
            r.headers["HX-Redirect"] = "/login"
            return r
        nxt = _ruta(request)
        return RedirectResponse(url=f"/login?next={quote(nxt, safe='')}", status_code=302)

    @app.middleware("http")
    async def auth_guard(request: Request, call_next):
        from backend.services import auth as auth_svc

        # defaults para los templates (nav/topbar) — siempre presentes
        request.state.user = None
        request.state.nav_tabs = []
        request.state.nav_active = None
        request.state.is_superuser = False    # gatea widgets SU de la topbar (🔔)
        request.state.features = frozenset()  # features del rol (paneles opcionales)

        path = _ruta(request)
        # ── API del add-in de Excel: token por usuario, sin cookie ────────────
        # El superuser habilita/corta cada token desde /admin (deshabilitar
        # invalida al instante). Sin token válido → 401 JSON: el add-in muestra
        # "token inválido" en la celda/taskpane, no hay redirect a /login.
        # El manifest es público (es el instalador del add-in, no expone datos).
        if path.startswith("/excel/") and settings.auth_enabled:
            # Público sin token: el manifest (instalador), la CA local (se
            # confía ANTES de tener conexión), la CRL (schannel la baja sin
            # cookies para validar revocación — sin ella el handshake muere
            # con CRYPT_E_NO_REVOCATION_CHECK) y el beacon de diagnóstico (el
            # runtime reporta justamente cuando el token falta/está roto;
            # sólo escribe una línea sanitizada en el log, no expone datos).
            if path in ("/excel/manifest.xml", "/excel/ca.crt", "/excel/crl",
                        "/excel/v1/beacon"):
                return await call_next(request)
            token = request.headers.get("x-oms-token") or request.query_params.get("token")
            uname = auth_svc.user_for_excel_token(token)
            if uname is None:
                return JSONResponse({"error": "Token de Excel inválido o deshabilitado."},
                                    status_code=401)
            request.state.user = {"username": uname, "role": auth_svc.role_of(uname)}
            auth_svc.marcar_visto(uname)          # el add-in también es uso de esta instancia (writer por rol)
            return await call_next(request)
        if not settings.auth_enabled or _is_public(path):
            if not settings.auth_enabled:
                # sin muro: mostrar todo (dev). Nav = todas las pestañas.
                # state.user TAMBIÉN se puebla: el invariante documentado es
                # "auth off ⇒ todo request = superuser", y los guards de /admin
                # (y cualquier chequeo de rol) leen state.user — sin esto, el
                # panel de control daba 403 en modo dev.
                # "_local" = el mismo pseudo-usuario que ya usan prefs/órdenes
                # sin sesión (escenario._user_key, ordenes) — así el modo dev
                # sigue leyendo/escribiendo el mismo bucket de siempre.
                request.state.user = {"username": "_local", "role": "superuser"}
                request.state.nav_tabs = auth_svc.nav_for("superuser")
                request.state.nav_active = auth_svc.active_tab(path)
                request.state.is_superuser = True
                request.state.features = auth_svc.features_for("superuser")
            return await call_next(request)

        username = request.session.get("user")
        role = auth_svc.role_of(username) if username else None
        if not username or role is None:
            return _needs_login(request)
        # Versión de sesión: una cookie emitida antes de un cambio/reset de
        # contraseña (o de "cerrar sesiones" en /admin) ya no autentica.
        try:
            sv = int(request.session.get("sv") or 0)
        except (TypeError, ValueError):
            sv = -1
        if sv != auth_svc.session_version(username):
            request.session.clear()
            return _needs_login(request)
        # Identidad de la cuenta: una cookie emitida para un usuario que
        # después se borró y se recreó con el mismo nombre (otro uid) no
        # autentica al nuevo. Cookies sin `uid` (anteriores a este campo) se
        # rechazan: un solo re-login.
        uid = request.session.get("uid")
        if uid is None or str(uid) != auth_svc.session_uid(username):
            request.session.clear()
            return _needs_login(request)

        request.state.user = {"username": username, "role": role}
        request.state.nav_tabs = auth_svc.nav_for(role)
        request.state.nav_active = auth_svc.active_tab(path)
        request.state.is_superuser = (role == "superuser")
        request.state.features = auth_svc.features_for(role)
        # Presencia para el writer por rol de la base histórica: quién usó esta
        # instancia hoy decide si escribe la base compartida (~100 ns).
        auth_svc.marcar_visto(username)

        if any(path == p or path.startswith(p + "/") for p in _SUPERUSER_ONLY) and role != "superuser":
            return _pagina_error(request, 403, "Sin acceso", "Sección reservada al superuser.")
        for p, feat in _FEATURE_PATHS:
            if (path == p or path.startswith(p + "/")) and feat not in request.state.features:
                return _pagina_error(request, 403, "Sin acceso", "Panel no habilitado para tu rol.")
        if not auth_svc.can_access_path(role, path):
            return _pagina_error(request, 403, "Sin acceso", "No tenés acceso a esta sección.")
        return await call_next(request)

    # SessionMiddleware se agrega DESPUÉS del guard → queda MÁS AFUERA (Starlette
    # inserta en index 0), así decodifica la cookie ANTES de que corra el guard y
    # `request.session` está disponible adentro. Costo por request: verificar el
    # HMAC de la cookie (sub-µs).
    # Secure: auto-derivado de app_base_url (https ⇒ True) salvo override explícito.
    # En prod detrás de HTTPS la cookie de sesión no debe viajar por http en claro.
    if settings.app_cookie_secure is not None:
        _cookie_secure = bool(settings.app_cookie_secure)
    else:
        _cookie_secure = (settings.app_base_url or "").lower().startswith("https://")
    app.add_middleware(
        SessionMiddleware,
        secret_key=_auth_secret(),
        session_cookie="bonos_session",
        max_age=14 * 24 * 3600,
        same_site="lax",
        https_only=_cookie_secure,
    )
    # Compresión de respuestas: las tablas de curva/mercado/posiciones swapean
    # 70-110 KB de HTML hasta 1×/s por panel. gzip baja eso ~85-90% (100 KB→~10 KB)
    # y con él el tiempo de transferencia en links remotos. minimum_size=1024 deja
    # sin comprimir las respuestas chicas (p. ej. /market/seq, un entero plano),
    # donde el overhead no compensa. Se agrega ÚLTIMO → queda como el middleware
    # más externo y comprime todo lo que sale. compresslevel 6 (el default de
    # Starlette es 9): en tablas de 70-110 KB comprime ~4× más rápido por
    # apenas ~2% más de bytes — CPU que se libera en cada refresh live.
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

    # El SSE de /market/events NO debe pasar por gzip: GZipMiddleware acumula
    # los chunks de un streaming en el buffer de zlib hasta juntar bytes, así
    # que los eventos chiquitos ("data: 123\n\n") quedarían retenidos y el
    # cliente los vería en ráfagas tardías. Este wrapper (más externo que gzip,
    # por agregarse después) le borra el Accept-Encoding al request del SSE →
    # gzip lo deja pasar sin tocar. Versión-proof: no depende de cómo cada
    # versión de Starlette trate content-encoding en streams.
    # Descargas de Históricos · Base: un xlsx / parquet ya viene comprimido
    # (gzip no lo achica y sólo gasta CPU) y el CSV de la base entera (~20 MB)
    # comprimiría ~3× a costa de ~1 s de CPU del server (en las versiones de
    # Starlette de los venvs del desk, inline en el event loop). Van tal
    # cual: el desk descarga por LAN.
    # Descargas ya comprimidas / CSV grande, y los SONDEOS chicos (auditoría
    # 08/11): auth_guard es BaseHTTPMiddleware → toda respuesta sale en
    # streaming y GZipMiddleware ignora minimum_size: /market/seq (4 bytes)
    # viajaba gzipeado a 30 bytes y chunked, ~45 µs de zlib por request.
    _SIN_GZIP = ("/historicos/base/archivo", "/historicos/base/cierre", "/historicos/base.csv",
                 "/historicos/macro.csv", "/historicos/macro.xlsx", "/proyecciones/csv",
                 "/market/seq", "/market/health", "/cierre/chip")

    class _SSESinGzip:
        def __init__(self, app):  # noqa: ANN001
            self.app = app

        async def __call__(self, scope, receive, send):  # noqa: ANN001
            if scope.get("type") == "http" and (scope.get("path") == "/market/events"
                                               or scope.get("path", "").startswith(_SIN_GZIP)):
                scope = dict(scope)
                scope["headers"] = [(k, v) for (k, v) in scope["headers"]
                                    if k != b"accept-encoding"]
            await self.app(scope, receive, send)

    app.add_middleware(_SSESinGzip)

    # ── Security headers + defensa CSRF por Origin (ASGI puro) ────────────────
    # Se agrega ÚLTIMO → queda como el middleware MÁS externo: los headers se
    # aplican a TODA respuesta (incluidas las de SessionMiddleware/estáticos) y
    # el chequeo de Origin corre antes que nada. ASGI puro (no BaseHTTPMiddleware)
    # para no bufferear el SSE y no agregar overhead de coroutine por request.
    #
    # Headers: X-Frame-Options + CSP frame-ancestors 'none' (anti-clickjacking de
    # la UI que cursa órdenes), nosniff, Referrer-Policy. La CSP deja script/style
    # 'unsafe-inline'/'unsafe-eval' PORQUE Alpine.js evalúa expresiones con
    # Function() y hay <script>/<style> inline en los templates — el valor real
    # acá es frame-ancestors/object-src/base-uri, no bloquear inline (el XSS ya
    # está cubierto por el autoescape de Jinja). Todo self-hosted (sin CDNs).
    _CSP = ("default-src 'self'; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self' data:; "
            "connect-src 'self'; object-src 'none'; "
            "base-uri 'self'; frame-ancestors 'none'")
    _SEC_HEADERS = [
        (b"x-frame-options", b"DENY"),
        (b"x-content-type-options", b"nosniff"),
        (b"referrer-policy", b"strict-origin-when-cross-origin"),
        (b"content-security-policy", _CSP.encode("latin-1")),
    ]
    _UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

    def _netloc_of(v: str) -> str:
        """host[:port] en minúsculas de un Origin/Referer ('http://h:p/x' → 'h:p')."""
        v = v.strip()
        i = v.find("://")
        if i != -1:
            v = v[i + 3:]
        for sep in ("/", "?", "#"):
            j = v.find(sep)
            if j != -1:
                v = v[:j]
        return v.lower()

    class _SecurityMiddleware:
        def __init__(self, app):  # noqa: ANN001
            self.app = app

        async def __call__(self, scope, receive, send):  # noqa: ANN001
            if scope.get("type") != "http":
                await self.app(scope, receive, send)
                return
            # El add-in de Excel corre en un iframe/webview de Office: mandarle
            # X-Frame-Options/frame-ancestors rompería el taskpane, y una CSP con
            # script-src 'self' BLOQUEA el CDN de office.js (única lib externa
            # permitida). Se exime de TODO el middleware (headers + CSRF) tanto la
            # API `/excel/*` (token X-OMS-Token, no cookie → sin CSRF) como las
            # PÁGINAS del add-in en `/static/excel/*` (taskpane.html/functions.html
            # que Office framea y que cargan office.js del CDN). Ninguna es
            # superficie de clickjacking (esa es la UI que cursa órdenes).
            _path = scope.get("path", "")
            is_excel = _path.startswith(("/excel/", "/static/excel/"))
            # CSRF: en métodos que mutan y con sesión por cookie, rechazar el
            # cross-site. Si no hay Origin ni Referer (clientes no-browser, tests)
            # se deja pasar; SameSite=Lax ya es la primera línea, esto es
            # defensa-en-profundidad.
            if not is_excel and scope.get("method") in _UNSAFE_METHODS:
                hdrs = {k.decode("latin-1").lower(): v.decode("latin-1")
                        for k, v in scope.get("headers", ())}
                host = (hdrs.get("host") or "").lower()
                src = hdrs.get("origin")
                if src is None:
                    src = hdrs.get("referer")
                if src and host and _netloc_of(src) != host:
                    resp = JSONResponse(
                        {"error": "Origen cruzado no permitido."}, status_code=403)
                    await resp(scope, receive, send)
                    return
            elif not is_excel and scope.get("method") == "GET":
                # GETs que MUTAN estado (los `?refresh=…` que releen Excels /
                # pegan a la API CAFCI, y /logout) quedaban fuera de la defensa
                # CSRF (sólo mira métodos inseguros) y SameSite=Lax los deja
                # pasar en navegación top-level. Cortamos el caso CROSS-SITE
                # comprobable: Sec-Fetch-Site: cross-site (browsers modernos)
                # u Origin/Referer de otro host. La navegación propia
                # (botones ↻, logout de la topbar) es same-origin y pasa;
                # clientes sin esos headers pasan (fail-open, sin regresión).
                q = scope.get("query_string", b"") or b""
                if _path == "/logout" or b"refresh=" in q:
                    hdrs = {k.decode("latin-1").lower(): v.decode("latin-1")
                            for k, v in scope.get("headers", ())}
                    host = (hdrs.get("host") or "").lower()
                    src = hdrs.get("origin") or hdrs.get("referer")
                    cross = ((hdrs.get("sec-fetch-site") or "").lower() == "cross-site"
                             or bool(src and host and _netloc_of(src) != host))
                    if cross:
                        resp = JSONResponse(
                            {"error": "Origen cruzado no permitido."}, status_code=403)
                        await resp(scope, receive, send)
                        return

            if is_excel:
                async def _send_excel(message):  # noqa: ANN001
                    if message["type"] == "http.response.start":
                        hh = message.setdefault("headers", [])
                        have = {k.lower() for k, _ in hh}
                        # SOLO Referrer-Policy (no afecta el framing de Office):
                        # taskpane/functions llevan `?token=` en la URL y cargan
                        # office.js del CDN — un webview legacy con default laxo
                        # mandaría la URL completa (token incluido) en el
                        # Referer del request al CDN.
                        if b"referrer-policy" not in have:
                            hh.append((b"referrer-policy", b"no-referrer"))
                    await send(message)

                await self.app(scope, receive, _send_excel)
                return

            async def _send(message):  # noqa: ANN001
                if message["type"] == "http.response.start":
                    hh = message.setdefault("headers", [])
                    have = {k.lower() for k, _ in hh}
                    for k, v in _SEC_HEADERS:
                        if k not in have:
                            hh.append((k, v))
                await send(message)

            await self.app(scope, receive, _send)

    app.add_middleware(_SecurityMiddleware)

    @app.get("/")
    async def index() -> RedirectResponse:
        return RedirectResponse(url="/inicio", status_code=302)

    def _ready() -> tuple:
        """(ready, motivo): el proceso vive (liveness) ≠ puede operar
        (readiness). Universo vacío = ninguna calculadora anda; el broker
        desconectado NO es un motivo (paper / sin feed es legítimo)."""
        n = len(bond_universe.all_codes())
        if n <= 0:
            return False, "universo de bonos vacío"
        return True, ""

    @app.get("/readyz")
    async def readyz(request: Request) -> Response:
        """Readiness para el deploy / monitoreo: 200 si la app puede operar,
        503 con el motivo si no. /healthz sigue siendo liveness (siempre 200)."""
        ok, motivo = _ready()
        return JSONResponse({"ready": ok, "motivo": motivo or None}, status_code=200 if ok else 503)

    @app.get("/healthz")
    async def healthz(request: Request) -> dict:
        ws = get_ws_client()
        ready, motivo = _ready()
        return {
            "status": "ok",
            "ready": ready,
            "ready_motivo": motivo or None,
            "bonds_loaded": len(bond_universe.all_codes()),
            "broker_authenticated": ws.authenticated,
            # feed_alive ≠ authenticated: la sesión REST puede seguir abierta
            # (cookies válidas) mientras el WS de market data está muerto. Esto
            # dice si los precios son de ahora.
            "feed_alive": ws.feed_alive,
            "ws": ws.stats(),
            "warmup": get_warmup_daemon().stats(),
        }

    return app


app = create_app()
