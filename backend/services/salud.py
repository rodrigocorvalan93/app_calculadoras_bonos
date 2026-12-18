"""Salud de la app en lenguaje llano, para TODOS los usuarios (glow-up C,
06/11): `/salud` y el link del estado del feed de la topbar.

/admin · Salud sigue siendo el detalle técnico del superuser (stats del WS,
seq-cache, ring de errores con los mensajes). Acá va lo que cualquier usuario
del desk puede entender y, cuando hay, QUÉ puede hacer: feed del broker
(reconectar), cierre histórico, archivos de OneDrive, carteras, índices BCRA,
MAE, CAFCI, noticias, el add-in de Excel, el latido del servidor (¿se trabó
unos segundos?, ¿alguna tarea de fondo dejó de dar señales? — `latido`) y
cuántos avisos hubo en la última hora. Cada ítem:

    {key, titulo, estado: ok | warn | err | off, texto, detalle,
     accion: {href, label} | None, tab: pestaña que la acción necesita | None}

Todo son lecturas de memoria o un stat (µs); `estado_cierre` y el escaneo de
OneDrive pueden costar decenas de ms el día que algo cambió, por eso la ruta
lo manda al executor igual. Un ítem que falle al leerse NO voltea la página:
queda como `err` con el motivo."""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional

ESTADOS = ("ok", "warn", "err", "off")
_PESO = {"err": 3, "warn": 2, "off": 1, "ok": 0}


def _item(key: str, titulo: str, estado: str, texto: str, detalle: str = "",
          accion: Optional[Dict[str, str]] = None, tab: Optional[str] = None,
          solo: Optional[str] = None) -> Dict[str, Any]:
    """`solo="superuser"`: el ítem entero (no sólo su acción) es de ese rol;
    `routes.salud` lo saca de la lista de los demás."""
    return {"key": key, "titulo": titulo, "estado": estado if estado in ESTADOS else "off",
            "texto": texto, "detalle": detalle, "accion": accion, "tab": tab, "solo": solo}


def _feed() -> Dict[str, Any]:
    from backend.services import feed_health
    h = feed_health.snapshot()
    acc = {"href": "/conexion", "label": "Reconectar"}
    t = "Feed del broker"
    if not h.get("authenticated"):
        return _item("feed", t, "off", "Sin sesión con el broker",
                     "La app no tiene sesión abierta con el feed BYMA: los precios no se mueven. "
                     "Conectá (o revisá usuario/clave del broker).", acc)
    if h.get("feed_down"):
        return _item("feed", t, "err", "Feed caído",
                     "Hay sesión pero el socket del broker está desconectado: los precios que ves están "
                     "congelados. Reconectá o elegí otro broker.", acc)
    if h.get("connecting"):
        return _item("feed", t, "warn", "Conectando al broker…",
                     "Sesión abierta, handshake en curso. Se resuelve solo en segundos; no hace falta "
                     "volver a reconectar.")
    if h.get("warn"):
        return _item("feed", t, "warn", "Precios posiblemente viejos",
                     f"{h['warn']}. Probá otro broker.", acc)
    # El broker rechazó el último re-login automático (clave cambiada / sesión
    # tomada por otra terminal): la app sigue con la sesión anterior y NO lo
    # reintenta sola (bloquearía la cuenta). Los precios pueden seguir
    # llegando, pero una orden puede salir sin sesión: se arregla a mano.
    try:
        from backend.services.primary_ws import get_ws_client
        rech = (get_ws_client().stats() or {}).get("login_rechazado")
    except Exception:  # noqa: BLE001
        rech = None
    if rech:
        return _item("feed", t, "warn", "El broker rechazó el último ingreso automático",
                     f"Hace {_hace(time.time() - float(rech))} la app quiso renovar la sesión y el broker dijo que "
                     "no (¿clave cambiada o sesión abierta en otra terminal?). Sigue con la sesión anterior y no "
                     "lo reintenta sola. Antes de operar, volvé a conectar.", acc)
    age = h.get("data_age_s")
    if h.get("feed_alive"):
        return _item("feed", t, "ok", "En vivo",
                     f"Market data llegando; último tick hace {int(age)} s." if age is not None
                     else "Market data llegando.")
    return _item("feed", t, "ok", "Conectado",
                 "Sesión y socket vivos; " + ("mercado quieto." if h.get("en_rueda")
                                              else "fuera del horario de rueda."))


def _cierre() -> Dict[str, Any]:
    from backend.services import historico_writer
    e = historico_writer.estado_cierre()
    est = e.get("estado") or "sin_base"
    mapa = {"ok": "ok", "pendiente": "warn", "capturado": "warn", "falta": "err",
            "regresion": "err", "sin_base": "off"}
    texto = (e.get("texto") or "").lstrip("✓⚠ ").strip()
    if not texto:
        texto = "Carpeta Delta Bases no montada" if est == "sin_base" else est
    texto = texto[:1].upper() + texto[1:]
    detalle = e.get("detalle") or ("La base histórica vive en Delta Bases (OneDrive) y en esta máquina "
                                   "no está montada: Históricos y Posiciones quedan sin datos."
                                   if est == "sin_base" else "")
    acc = {"href": "/historicos", "label": "Ver la base"} if est != "sin_base" else None
    return _item("cierre", "Cierre histórico", mapa.get(est, "off"), texto, detalle, acc, "historicos")


def _datos() -> Optional[Dict[str, Any]]:
    from backend.services import datos_nube
    s = datos_nube.status()
    if not s.get("activo"):
        return None                      # Mac / Linux / sin OneDrive: no aplica
    t = "Archivos de datos (OneDrive)"
    if s.get("error"):
        return _item("datos", t, "err", "Faltan archivos esenciales", str(s["error"]))
    pend = int(s.get("sin bajar") or 0)
    carpetas = str(s.get("carpetas") or "")
    if pend:
        return _item("datos", t, "warn", f"{pend} archivos sin bajar",
                     "Nada esencial falta; OneDrive baja el resto en segundo plano (carpetas fijadas). "
                     + carpetas)
    return _item("datos", t, "ok", "Todo bajado", carpetas)


def _carteras() -> Dict[str, Any]:
    from backend.services import positions
    s = positions.status()
    t = "Carteras (Posiciones / Matriz)"
    if s.get("loaded"):
        asof = s.get("asof")
        return _item("carteras", t, "ok", f"{s.get('n_holdings', 0)} tenencias · {s.get('n_fondos_pn', 0)} fondos",
                     f"Delta_Composicion.xlsx · {asof}" if asof else "Delta_Composicion.xlsx leída.",
                     {"href": "/posiciones", "label": "Ver posiciones"}, "posiciones")
    return _item("carteras", t, "err", "No se cargaron las carteras", str(s.get("error") or "sin detalle"),
                 {"href": "/posiciones?refresh=1", "label": "Releer carteras"}, "posiciones")


def _fondos() -> Optional[Dict[str, Any]]:
    """Datos de la pestaña Fondos (sólo superuser). No lee disco ni dispara la
    carga: si nadie abrió la pestaña en esta instancia, no hay ítem."""
    from backend.services import fondos, fondos_attr
    e = fondos.estado()
    t = "Fondos (cuotapartes y benchmarks)"
    acc = {"href": "/fondos", "label": "Ver fondos"}
    if not e.get("cargado"):
        if e.get("error"):
            return _item("fondos", t, "err", "No se cargaron los datos de fondos", str(e["error"]), acc, "fondos", "superuser")
        return None
    fuentes = " · ".join(f"{f['archivo']}{' al ' + f['hasta'] if f.get('hasta') else ''}"
                         for f in e.get("fuentes") or [] if f.get("archivo"))
    a = fondos_attr.estado()
    if a.get("cargando"):
        p = a.get("progreso") or {}
        fuentes += f" · armando la historia de carteras ({p.get('hechos', 0)} de {p.get('total', 0)} días)"
    texto = f"{e.get('fondos', 0)} fondos · cuotaparte al {e.get('hasta')}"
    avisos = list(e.get("avisos") or []) + ([str(a["error"])] if a.get("error") else [])
    if avisos:
        return _item("fondos", t, "warn", texto + f" · {len(avisos)} aviso(s)",
                     (" | ".join(avisos) + " · " + fuentes)[:700], acc, "fondos", "superuser")
    if (e.get("atraso_dias") or 0) > fondos._VIEJO_DIAS:
        return _item("fondos", t, "warn", texto + " · atrasada",
                     f"La última cuotaparte tiene {e['atraso_dias']} días: el proceso de la mañana no regeneró "
                     "Delta_VCP.txt (o OneDrive no lo bajó en esta máquina). " + fuentes, acc, "fondos", "superuser")
    return _item("fondos", t, "ok", texto, fuentes, acc, "fondos", "superuser")


# Un bono CER valúa con el CER OBSERVADO de (liquidación − 10 ruedas): el lag
# de los soberanos. `indices.main()` corta la serie en hoy, así que el margen
# normal son 10 ruedas; cada rueda que el BCRA no responde lo achica y en 0
# `rentafija.generate_cashflows` tira KeyError para TODOS los CER base (10/12:
# reproducido con el backup al 13/11; nada lo avisaba).
_CER_LAG_RUEDAS = 10
_CER_MARGEN_AVISO = 5         # ruedas de margen por debajo de las cuales se avisa


def _cer_margen(hoy: Any = None) -> Optional[Dict[str, Any]]:
    """{ultimo, margen, corta}: último CER observado que usa la valuación,
    cuántas ruedas (contando la de hoy) siguen valuando los CER a 24 hs sin un
    dato nuevo, y la primera rueda en que dejarían de valuar. None si los
    índices no están cargados (NO dispara la carga) o no hay serie. Lecturas de
    memoria + el calendario memoizado de `dias_habiles` (µs)."""
    import rentafija
    inp = rentafija.inputs
    if not getattr(inp, "_loaded", False):
        return None
    cer = dict.get(inp, "CER")                 # sin `_ensure_loaded`
    if cer is None or not len(cer):
        return None
    from dias_habiles import liquidacion, n_dias_laborales, siguiente_dia_habil_ar
    from backend.locale_ar import hoy_ba
    ultimo = cer.index[-1]
    rueda = siguiente_dia_habil_ar(hoy or hoy_ba())      # hoy, o la próxima rueda
    tope = _CER_LAG_RUEDAS + 2
    for k in range(tope):
        dia = n_dias_laborales(rueda, k) if k else rueda
        liq = liquidacion(dia, 1)                         # liquidación 24 hs de esa rueda
        if n_dias_laborales(liq, -_CER_LAG_RUEDAS) > ultimo:
            return {"ultimo": ultimo, "margen": k, "corta": dia}
    return {"ultimo": ultimo, "margen": tope, "corta": None}


def _macro() -> Dict[str, Any]:
    from backend.services import historico
    h = historico.status()
    t = "Índices BCRA"
    if not h.get("loaded"):
        return _item("macro", t, "err", "Índices sin cargar", str(h.get("error") or "sin detalle"))
    base = "A3500, CER, UVA, TAMAR, BADLAR…: backup local que se refresca a las 11:00 y 15:30."
    try:
        m = _cer_margen()
    except Exception:  # noqa: BLE001 — el aviso de atraso no puede voltear el ítem
        m = None
    if m is None:
        return _item("macro", t, "ok", f"{h.get('n', 0)} series en memoria", base)
    al = f"{m['ultimo']:%d/%m}"
    if m["margen"] <= 0:
        return _item("macro", t, "err", f"Los bonos CER no valúan · CER al {al}",
                     f"El último CER que tiene la app es del {m['ultimo']:%d/%m/%Y} y una liquidación de hoy "
                     f"necesita uno más nuevo ({_CER_LAG_RUEDAS} ruedas antes de la liquidación): el BCRA no "
                     "responde hace varios días. Se reintenta solo (11:00, 15:30 y al cambiar el día); las "
                     "patas proyectadas (j) y los UVA siguen valuando.")
    if m["margen"] <= _CER_MARGEN_AVISO:
        hasta = f" (el {m['corta']:%d/%m})" if m.get("corta") else ""
        return _item("macro", t, "warn", f"CER atrasado · al {al}",
                     f"El BCRA no responde hace varias ruedas: el último CER es del {m['ultimo']:%d/%m/%Y}. "
                     f"Si sigue así, en {m['margen']} rueda(s){hasta} los bonos CER dejan de valuar. "
                     "Se reintenta solo (11:00, 15:30 y al cambiar el día).")
    return _item("macro", t, "ok", f"{h.get('n', 0)} series en memoria · CER al {al}", base)


def _mae() -> Dict[str, Any]:
    from backend.services import dolares, mae
    s = mae.status()
    t = "MAE (OTC)"
    if not s.get("enabled"):
        return _item("mae", t, "off", "Sin token MAE",
                     "Las tasas y cauciones MAE no se consultan en esta instancia (MAE_API_KEY en secrets.txt).")
    try:
        sio = dolares.siopel_estado()
    except Exception:  # noqa: BLE001 — el ítem se arma igual sin el dato de SIOPEL
        sio = {}
    txt = f"{s.get('n_rentafija', 0)} renta fija · {s.get('n_cauciones', 0)} cauciones"
    err = s.get("error")
    caidos = [c for c in str(s.get("caidos") or "").split(", ") if c]
    if err and 0 < len(caidos) < 3:
        # Responde, pero no todo (p. ej. repo con HTTP 500): no es "MAE caído".
        return _item("mae", t, "warn", f"MAE responde a medias · sin {' ni '.join(caidos)}",
                     f"{txt}. No llega: {err}. Se reintenta solo.")
    if err:
        # MAE no contesta (15/12: antes este ítem decía "ok · snapshot fresco"
        # con cero filas, porque el sello se pisaba también al fallar).
        hace = s.get("sin_responder") or "un momento"
        desde = "desde que arrancó la app" if not float(s.get("ultimo_ok") or 0.0) else f"hace {hace}"
        falta = "cauciones, repo y renta fija de MAE"
        if sio.get("error"):
            falta += ", y el dólar mayorista intradía (los dólar linked valúan con el DLR spot o el último A3500)"
        return _item("mae", t, "warn", f"MAE no responde {desde}",
                     f"Motivo: {err}. Mientras tanto faltan {falta}; el resto de la app no depende de MAE. "
                     "Se reintenta solo cada minuto y avisa en el log cuando vuelve. Si dura, es del lado de "
                     "MAE o de la red de esta PC (probar otra red o avisar a MAE).")
    ts = float(s.get("ts") or 0.0)
    if not ts:
        return _item("mae", t, "warn", "Sin datos todavía", "El poller MAE no trajo nada desde el arranque.")
    if sio.get("error"):
        return _item("mae", t, "warn", "Sin dólar mayorista (SIOPEL)",
                     f"{txt}, pero la cotización del mayorista no llega: {sio['error']}. Los dólar linked "
                     "valúan con el DLR spot o el último A3500. Se reintenta solo.")
    if s.get("fresh"):
        return _item("mae", t, "ok", txt, "Snapshot fresco.")
    edad = int((time.time() - (float(s.get("ultimo_ok") or 0.0) or ts)) // 60)
    return _item("mae", t, "warn", f"Último dato hace {edad} min", txt + ". MAE no responde o no publica.")


def _cafci() -> Dict[str, Any]:
    from backend.services import cafci_api
    s = cafci_api.status()
    t = "CAFCI"
    if not s.get("enabled"):
        return _item("cafci", t, "off", "Sin credenciales CAFCI", "La API de CAFCI no se consulta en esta instancia.")
    if s.get("auth_error"):
        return _item("cafci", t, "err", "CAFCI rechazó las credenciales", str(s["auth_error"]))
    if s.get("error"):
        return _item("cafci", t, "warn", "CAFCI con errores", str(s["error"]))
    return _item("cafci", t, "ok", f"{s.get('n_funds', 0)} fondos",
                 f"Vector del {s['funds_fecha']}." if s.get("funds_fecha") else "")


def _noticias() -> Dict[str, Any]:
    from backend.services import news
    s = news.status()
    n = int(s.get("items") or 0)
    fuentes = s.get("fuentes") or []
    ok = sum(1 for f in fuentes if f.get("status") in ("ok", "304"))
    if not n:
        return _item("news", "Noticias", "warn", "Sin titulares",
                     "Ninguna fuente RSS respondió todavía (red, proxy o primer ciclo).")
    return _item("news", "Noticias", "ok", f"{n} titulares", f"{ok} de {len(fuentes)} fuentes respondiendo.")


_addin_v_memo: Dict[str, Any] = {}


def _addin_version() -> str:
    """Versión corta del complemento que sirve ESTA app (`OMS_V` de
    functions.js), memo por mtime; "" si no se puede leer. Con la versión fija
    (`version_proceso`) sale del functions.js que este proceso SIRVE (la foto
    del arranque), no del que haya ahora en disco."""
    import re
    from pathlib import Path

    try:
        from backend.services import version_proceso
        ent = version_proceso.estatico("excel/functions.js")
    except Exception:  # noqa: BLE001
        ent = None
    if ent is not None:
        if _addin_v_memo.get("firma") != ent.etag:
            m = re.search(r'var OMS_BUILD = "(v\d{1,6})\b', ent.cuerpo[:4000].decode("utf-8", "replace"))
            _addin_v_memo.update(firma=ent.etag, v=m.group(1) if m else "")
        return _addin_v_memo.get("v") or ""
    p = Path(__file__).resolve().parents[1] / "static" / "excel" / "functions.js"
    try:
        firma = p.stat().st_mtime_ns
    except OSError:
        return ""
    if _addin_v_memo.get("firma") != firma:
        try:
            m = re.search(r'var OMS_BUILD = "(v\d{1,6})\b', p.read_text(encoding="utf-8")[:4000])
        except OSError:
            m = None
        _addin_v_memo.update(firma=firma, v=m.group(1) if m else "")
    return _addin_v_memo.get("v") or ""


def _hace(seg: float) -> str:
    if seg < 90:
        return f"hace {int(seg)} s"
    if seg < 5400:
        return f"hace {int(seg // 60)} min"
    return f"hace {int(seg // 3600)} h"


_EXCEL_CONECTADO_S = 20.0     # un Excel con fórmulas OMS sondea 1 vez por segundo
_EXCEL_PASOS = ("Para arreglarlo: cerrá la app y abrila con el lanzador (reinstala el certificado), "
                "cerrá TODOS los Excel y volvé a abrir el libro. En una celda vacía, =OMS.PING() "
                "tiene que contestar la versión y el servidor; si queda pensando, el complemento "
                "no está llegando a esta app.")


def _excel() -> Dict[str, Any]:
    """Add-in de Excel: ¿está el puente https?, ¿hay un Excel conectado?, ¿con
    qué versión?, ¿falla el saludo seguro? Un Excel que no confía en el
    certificado (o apunta a otro servidor) deja las celdas en #¡OCUPADO! sin
    que el log del server diga nada: acá es donde se ve (09/12)."""
    from backend.routes import excel as excel_routes
    from backend.services import tls_bridge

    t = "Add-in de Excel"
    port = tls_bridge.active_port()
    if not port:
        return _item("excel", t, "off", "Puente https apagado",
                     "Sin el puente las funciones =OMS.* de Excel no arrancan (las celdas quedan pensando). "
                     "Se prende solo cuando la app arranca con el lanzador y existen los certificados.")
    now = time.time()
    act = excel_routes.actividad()
    sal = tls_bridge.saludos()
    cert = tls_bridge.cert_info()
    partes = [f"Puente en https://localhost:{port}"]
    if cert:
        partes.append(f"certificado hasta {cert['vence']:%d/%m/%Y}")
    if cert and cert["dias"] < 0:
        return _item("excel", t, "err", "Certificado vencido",
                     " · ".join(partes) + ". " + _EXCEL_PASOS)
    edad = (now - act["sondeo_ts"]) if act["sondeo_ts"] else None
    conectado = edad is not None and edad <= _EXCEL_CONECTADO_S
    if act["calc_ts"]:
        partes.append(f"último cálculo {_hace(now - act['calc_ts'])} "
                      f"({act['calc_items']} celda{'s' if act['calc_items'] != 1 else ''}, {act['calc_ms']:.0f} ms)")
    else:
        partes.append("ningún cálculo pedido desde que arrancó la app")
    # Saludos seguros que fallan y nadie conectado: el caso que antes no se veía.
    if sal["fallidos"] and not conectado:
        pidio = ", ".join(sal["hosts"]) or "sin nombre"
        cubre = ", ".join(cert["hosts"]) if cert else "?"
        return _item("excel", t, "err",
                     f"Excel intenta conectarse y falla ({sal['fallidos']} intentos en 10 min)",
                     f"El saludo seguro (https) no se completa: Excel no confía en el certificado de esta PC, "
                     f"o entra con un nombre que el certificado no cubre (pidió: {pidio}; cubre: {cubre}). "
                     + _EXCEL_PASOS + " " + " · ".join(partes) + ".")
    if conectado:
        actual = _addin_version()
        build = act.get("build") or "-"
        if actual and build != actual:
            return _item("excel", t, "warn", "Excel conectado con una versión vieja del complemento",
                         f"Este Excel usa {'una versión anterior a v28' if build == '-' else build} y la app sirve {actual}: "
                         "quedó en la caché de Office. Cerrá TODOS los Excel y volvé a abrir el libro. "
                         + " · ".join(partes) + ".")
        return _item("excel", t, "ok", f"Excel conectado · complemento {build}", " · ".join(partes) + ".")
    if edad is None:
        return _item("excel", t, "off", "Ningún Excel conectado desde que arrancó la app",
                     " · ".join(partes) + ". Si tenés un Excel abierto con fórmulas OMS y las celdas quedan "
                     "pensando, ese Excel no está llegando a esta app. " + _EXCEL_PASOS)
    return _item("excel", t, "off", f"Sin Excel conectado · último contacto {_hace(edad)}",
                 " · ".join(partes) + ". Si tenés un Excel abierto con fórmulas OMS, dejó de llegar a esta app. "
                 + _EXCEL_PASOS)


_SERVIDOR_REPETIDAS = 3       # esperas de más de 250 ms en 10 min para avisar (una de más de 1 s, siempre)


def _version() -> Optional[Dict[str, Any]]:
    """¿El código en disco sigue siendo el de este proceso? La carpeta de la
    app vive en OneDrive: cuando otra PC actualiza, los archivos cambian debajo
    de una app abierta, que sigue con la versión con la que arrancó
    (`version_proceso`). Sin el vigilante (desarrollo, herramientas, tests sin
    lifespan) no hay ítem."""
    from backend.services import version_proceso as vp

    e = vp.estado()
    if not e["activo"] and not e["cambio"]:
        return None
    t = "Versión de la app"
    if e["cambio"]:
        from datetime import datetime
        from backend.locale_ar import TZ_BA
        hora = datetime.fromtimestamp(float(e["desde"]), TZ_BA).strftime("%H:%M")
        return _item("version", t, "warn", "Hay una versión nueva: cerrá y volvé a abrir la app",
                     f"El código de esta PC cambió a las {hora} ({e['n']} archivo(s): {vp.nombres_cortos(e['ejemplos'])}): "
                     "otra PC actualizó la app y OneDrive trajo los archivos, o se actualizó acá. Esta app sigue "
                     "funcionando con la versión con la que arrancó; para tomar la nueva, cerrá la ventana de la app "
                     "(la negra) y volvé a abrirla.")
    return _item("version", t, "ok", "Al día con el disco de esta PC",
                 "Esta app corre la misma versión del código que hay en esta PC. Si otra PC actualiza, acá va a "
                 "avisar que hay que cerrar y volver a abrir.")


def _servidor() -> Optional[Dict[str, Any]]:
    """Latido del servidor (10/12): ¿el proceso se trabó unos segundos? (demora
    del event loop, medida 10 veces por segundo) y ¿alguna tarea de fondo dejó
    de dar señales? Es el dato que faltaba cuando alguien dice "a veces anda
    lento". Sin el medidor corriendo (herramientas / tests sin lifespan, o
    `LATIDO=0`) no hay ítem."""
    from backend.services import latido

    e = latido.estado()
    if e["medidor"] not in ("activo", "caido"):
        return None
    t = "Servidor"
    acc = {"href": "/admin", "label": "Ver el detalle"}
    tareas = e.get("tareas") or []
    atras = [x for x in tareas if x["estado"] == "atrasada"]
    vivas = sum(1 for x in tareas if x["estado"] == "ok")
    n, n1 = int(e.get("esperas") or 0), int(e.get("esperas_1s") or 0)
    peor, hora = latido.ms_txt(e.get("max_ms") or 0.0), str(e.get("max_hora") or "")[:5]
    textos: List[str] = []
    detalles: List[str] = []
    if e["medidor"] == "caido":
        textos.append("Se dejó de medir la demora del servidor")
        detalles.append("El medidor se detuvo solo (no debería): los datos de demora de abajo quedaron viejos. "
                        "Se arregla reiniciando la app; avisale al administrador.")
    if n >= _SERVIDOR_REPETIDAS or n1 >= 1:
        textos.append(f"Hubo {n} momentos de espera; el peor de {peor} a las {hora}" if n != 1
                      else f"Hubo 1 momento de espera de {peor} a las {hora}")
        detalles.append(f"En los últimos 10 minutos el servidor tardó más de {e['umbral_ms']} ms en atender "
                        f"{n} {'vez' if n == 1 else 'veces'}"
                        + (f" ({n1} de más de 1 segundo)" if n1 else "")
                        + ": mientras dura, las pantallas y el Excel quedan esperando. Si se repite, "
                        "pasale la hora al administrador: el registro de la app dice cuánto duró cada una.")
    if atras:
        nombres = [x["titulo"] for x in atras]
        textos.append("Sin actividad: " + ", ".join(nombres[:3])
                      + (f" y {len(nombres) - 3} más" if len(nombres) > 3 else ""))
        detalles.append("Tareas de fondo que dejaron de dar señales — "
                        + " · ".join(f"{x['titulo']}: sin actividad hace {latido.duracion(x['hace_s'])} "
                                     f"(lo normal: cada {latido.duracion(x['periodo_s'])})" for x in atras)
                        + ". Lo que esa tarea actualiza puede estar viejo; reiniciar la app la vuelve a arrancar.")
    fondo = f"{vivas} tarea{'s' if vivas != 1 else ''} de fondo al día" if vivas else ""
    if textos:
        if not (n >= _SERVIDOR_REPETIDAS or n1 >= 1) and e.get("muestras"):
            detalles.append(f"El servidor responde normal (peor demora de los últimos 10 minutos: {peor}).")
        return _item("servidor", t, "warn", " · ".join(textos), " ".join(detalles), acc, "admin")
    if not e.get("muestras"):
        return _item("servidor", t, "ok", "Responde normal",
                     "Midiendo la demora del servidor…" + (f" {fondo[:1].upper()}{fondo[1:]}." if fondo else ""))
    det = f"Peor demora de los últimos 10 minutos: {peor}"
    if n:                                           # alguna espera suelta: se dice, sin alarmar
        det += f" a las {hora} ({n} momento{'s' if n != 1 else ''} de más de {e['umbral_ms']} ms)"
    return _item("servidor", t, "ok", "Responde normal", det + (f" · {fondo}." if fondo else "."))


def _errores() -> Dict[str, Any]:
    from backend.services import errores
    corte = time.time() - 3600.0
    recientes = [e for e in errores.ultimos(120) if float(e.get("t") or 0.0) >= corte]
    t = "Avisos del proceso"
    if not recientes:
        return _item("errores", t, "ok", "Sin errores en la última hora", "",
                     {"href": "/admin", "label": "Ver el detalle"}, "admin")
    mods = sorted({str(e.get("logger") or "?") for e in recientes})
    graves = sum(1 for e in recientes if e.get("level") in ("ERROR", "CRITICAL"))
    return _item("errores", t, "err" if graves else "warn",
                 f"{len(recientes)} avisos en la última hora" + (f" ({graves} errores)" if graves else ""),
                 "Módulos: " + ", ".join(mods[:6]) + (" …" if len(mods) > 6 else "")
                 + ". El superuser ve los mensajes en /admin.",
                 {"href": "/admin", "label": "Ver el detalle"}, "admin")


_FUENTES = ("_feed", "_cierre", "_datos", "_carteras", "_fondos", "_macro", "_mae", "_cafci", "_noticias",
            "_excel", "_version", "_servidor", "_errores")


def resumen() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for nombre in _FUENTES:
        fn: Callable[[], Optional[Dict[str, Any]]] = globals()[nombre]     # resuelto al llamar (parcheable)
        try:
            it = fn()
        except Exception as exc:  # noqa: BLE001 — un lector roto no voltea la página
            key = nombre.strip("_")
            it = _item(key, key.capitalize(), "err", "No se pudo leer", f"{type(exc).__name__}: {exc}"[:300])
        if it:
            out.append(it)
    return out


def titular(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Una línea para el encabezado: el peor estado y cuántos ítems no están ok."""
    peor = max((it["estado"] for it in items), key=lambda e: _PESO.get(e, 0), default="ok")
    n = sum(1 for it in items if it["estado"] in ("warn", "err"))
    if peor == "err":
        texto = f"{n} cosa{'s' if n != 1 else ''} para mirar"
    elif peor == "warn":
        texto = f"{n} aviso{'s' if n != 1 else ''}"
    else:
        texto = "Todo en orden"
    return {"estado": peor, "texto": texto, "n": n}
