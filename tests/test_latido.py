"""Latido del servidor (10/12): la demora del event loop se mide y se avisa con
throttle, el registro de tareas de fondo detecta una atrasada y no acusa a una
apagada, cada loop marca donde corresponde, y `/salud` lo cuenta en palabras
(más el detalle técnico en `/admin · Salud` y `/market/diag`)."""
from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time

import pytest
from httpx import ASGITransport, AsyncClient

from backend.config import settings
from backend.services import auth, latido, salud


@pytest.fixture(autouse=True)
def _latido_limpio():
    """Registro y medidor propios de cada test (son globales del módulo)."""
    previo = (dict(latido._latidos), latido._M, latido._tarea, latido._detenido)
    latido.olvidar()
    latido._M, latido._tarea, latido._detenido = None, None, False
    latido._memo = (float("-inf"), None)
    yield
    latido._latidos.clear()
    latido._latidos.update(previo[0])
    latido._M, latido._tarea, latido._detenido = previo[1], previo[2], previo[3]
    latido._memo = (float("-inf"), None)


class _Reloj:
    """Reloj falso para la edad de los latidos (el del módulo es perf_counter)."""

    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class _TareaViva:
    def done(self) -> bool:
        return False


class _TareaMuerta:
    def done(self) -> bool:
        return True


def _tarea(nombre: str):
    return next(t for t in latido.tareas() if t["nombre"] == nombre)


def _medidor_con(demoras, cada: float = 0.1):
    """Un medidor "corriendo" con esas demoras (s) ya anotadas, la última ahora."""
    m = latido._Medidor()
    ahora = latido._reloj()
    for i, d in enumerate(demoras):
        latido._anotar(m, ahora - (len(demoras) - 1 - i) * cada, d, 0.0)
    latido._M, latido._tarea, latido._detenido = m, _TareaViva(), False
    latido._memo = (float("-inf"), None)
    return m


def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


# ── registro de latidos ──────────────────────────────────────────────────────
def test_marcar_nunca_tira_y_tareas_tolera_marcas_raras() -> None:
    latido.marcar(["no", "hashable"], 1.0)                 # nombre imposible: se ignora
    latido.apagar({"tampoco": 1}, "x")
    latido.olvidar(["ni", "esto"])
    latido.marcar("rara", "no es un número")               # se guarda, y la lectura la saltea
    latido.marcar("rara2", None)
    latido.marcar("buena", 30)
    nombres = [t["nombre"] for t in latido.tareas()]
    assert nombres == ["buena"]
    assert latido.estado(fresco=True)["atrasadas"] == []
    # barata: es una asignación a un dict (holgado para un runner de CI lento)
    t0 = time.perf_counter()
    for _ in range(20_000):
        latido.marcar("buena", 30.0)
    assert (time.perf_counter() - t0) / 20_000 < 20e-6


def test_marcar_desde_varios_hilos_mientras_se_lee() -> None:
    errores: list = []
    fin = threading.Event()

    def _marca(k: int) -> None:
        try:
            for i in range(3000):
                latido.marcar(f"hilo{k}_{i % 40}", 5.0)
                if i % 500 == 0:
                    latido.apagar(f"hilo{k}_off", "prueba")
        except Exception as exc:  # noqa: BLE001
            errores.append(exc)

    def _lee() -> None:
        try:
            while not fin.is_set():
                latido.tareas()
                latido.estado(fresco=True)
        except Exception as exc:  # noqa: BLE001
            errores.append(exc)

    lector = threading.Thread(target=_lee)
    lector.start()
    hilos = [threading.Thread(target=_marca, args=(k,)) for k in range(6)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()
    fin.set()
    lector.join()
    assert not errores
    assert len(latido.tareas()) == 6 * 40 + 6


def test_tarea_atrasada_a_los_tres_periodos_y_apagada_no_se_acusa(monkeypatch) -> None:
    reloj = _Reloj()
    monkeypatch.setattr(latido, "_reloj", reloj)
    latido.marcar("news", 120.0)                # 3 períodos = 360 s
    latido.marcar("proyecciones", 1.0)          # piso de la gracia: 1 + 120
    latido.marcar("paneles", 86400.0)           # techo de la gracia: un día + 1 h
    latido.marcar("autosave", 3600.0, 9300.0)   # gracia explícita
    latido.apagar("bna", "BNA_FX=0")
    assert latido.limite_de(120.0) == 360.0 and latido.limite_de(1.0) == 121.0
    assert latido.limite_de(86400.0) == 90000.0 and latido.limite_de(3600.0, 9300.0) == 12900.0

    reloj.t += 100.0
    assert {t["nombre"]: t["estado"] for t in latido.tareas()} == {
        "news": "ok", "proyecciones": "ok", "paneles": "ok", "autosave": "ok", "bna": "apagada"}
    reloj.t += 30.0                             # 130 s: se atrasó la de 1 s
    assert _tarea("proyecciones")["estado"] == "atrasada" and _tarea("news")["estado"] == "ok"
    latido.marcar("proyecciones", 1.0)          # volvió a marcar: al día
    assert _tarea("proyecciones")["estado"] == "ok"
    reloj.t += 229.0                            # news: 359 s
    assert _tarea("news")["estado"] == "ok"
    reloj.t += 2.0                              # 361 s
    n = _tarea("news")
    assert n["estado"] == "atrasada" and n["titulo"] == "Noticias" and n["hace_s"] == 361.0
    assert n["periodo_s"] == 120.0 and n["limite_s"] == 360.0
    reloj.t += 10 * 86400.0                     # diez días: la apagada sigue apagada
    b = _tarea("bna")
    assert b["estado"] == "apagada" and b["motivo"] == "BNA_FX=0" and b["hace_s"] is None
    e = latido.estado(fresco=True)
    assert "bna" not in e["atrasadas"] and set(e["atrasadas"]) == {"news", "proyecciones", "paneles", "autosave"}
    assert [t["estado"] for t in e["tareas"]][-1] == "apagada"          # atrasadas primero, apagadas al final
    latido.olvidar("news")
    assert "news" not in [t["nombre"] for t in latido.tareas()]


# ── demora del event loop ────────────────────────────────────────────────────
async def test_la_demora_del_loop_se_mide(monkeypatch) -> None:
    monkeypatch.setattr(latido, "INTERVALO_S", 0.01)
    monkeypatch.setenv("LATIDO", "1")
    assert latido.estado(fresco=True)["medidor"] == "nunca"
    assert latido.iniciar() is True
    assert latido.iniciar() is True                       # idempotente: una sola tarea
    tarea = latido._tarea
    await asyncio.sleep(0.06)
    e = latido.estado(fresco=True)
    assert e["medidor"] == "activo" and e["muestras"] >= 2
    time.sleep(0.35)                                      # ← el loop bloqueado a propósito
    await asyncio.sleep(0.05)
    e = latido.estado(fresco=True)
    assert e["max_ms"] >= 300.0                           # 350 ms de bloqueo − 10 ms del intervalo
    assert e["esperas"] >= 1 and e["episodios"] and e["episodios"][0]["ms"] >= 300.0
    assert e["max_hora"] and e["total"]["esperas"] >= 1 and e["total"]["max_ms"] >= 300.0
    assert latido._tarea is tarea
    await latido.parar()
    assert tarea.done() and latido.estado(fresco=True)["medidor"] == "detenido"
    assert salud._servidor() is None                      # detenido a propósito: sin ítem


async def test_latido_0_apaga_el_medidor(monkeypatch) -> None:
    monkeypatch.setenv("LATIDO", "0")
    assert latido.iniciar() is False and latido._tarea is None
    latido.marcar("news", 120.0)                          # las marcas siguen (no cuestan nada)
    assert _tarea("news")["estado"] == "ok"
    assert salud._servidor() is None
    await latido.parar()                                  # sin tarea: no tira


def test_otro_event_loop_arranca_de_nuevo_y_un_loop_cerrado_no_es_una_caida(monkeypatch) -> None:
    monkeypatch.setenv("LATIDO", "1")
    monkeypatch.setattr(latido, "INTERVALO_S", 0.01)

    async def _arrancar():
        assert latido.iniciar() is True
        await asyncio.sleep(0.04)
        return latido._tarea, latido._M

    t1, m1 = asyncio.run(_arrancar())                     # el loop se cierra sin parar()
    assert m1.n >= 1 and latido.estado(fresco=True)["medidor"] == "detenido"
    assert salud._servidor() is None                      # no es "se dejó de medir": el proceso se iba
    t2, m2 = asyncio.run(_arrancar())                     # otro loop: tarea y medidor nuevos
    assert t2 is not t1 and m2 is not m1 and m2.n >= 1

    async def _parar_desde_otro_loop():
        await latido.parar()                              # la tarea es de un loop ya cerrado: no tira ni espera

    asyncio.run(_parar_desde_otro_loop())


async def test_medidor_cancelado_por_afuera_es_caido_y_se_puede_rearrancar(monkeypatch) -> None:
    monkeypatch.setenv("LATIDO", "1")
    monkeypatch.setattr(latido, "INTERVALO_S", 0.01)
    assert latido.iniciar() is True
    vieja = latido._tarea
    vieja.cancel()                                        # nadie debería: no fue parar()
    await asyncio.gather(vieja, return_exceptions=True)
    assert latido.estado(fresco=True)["medidor"] == "caido"
    it = salud._servidor()
    assert it["estado"] == "warn" and "Se dejó de medir" in it["texto"]
    assert latido.iniciar() is True and latido._tarea is not vieja
    await asyncio.sleep(0.03)
    assert latido.estado(fresco=True)["medidor"] == "activo"
    await latido.parar()


def test_warning_al_log_con_throttle_y_resumen(caplog) -> None:
    m = latido._Medidor()
    with caplog.at_level(logging.INFO, logger="backend.latido"):
        latido._anotar(m, 100.0, 0.30, 0.0)               # espera, pero menos de 1 s: sin línea
        assert not caplog.records
        latido._anotar(m, 101.0, 1.84, 0.0)
        assert [r.levelname for r in caplog.records] == ["WARNING"]
        assert "el servidor estuvo 1.840 ms sin atender" in caplog.records[0].getMessage()
        latido._anotar(m, 110.0, 2.5, 0.0)                # dentro del minuto: calladas
        latido._anotar(m, 120.0, 1.2, 0.0)
        latido._anotar(m, 150.0, 0.0, 0.0)
        assert len(caplog.records) == 1 and m.callados == 2
        latido._anotar(m, 161.5, 0.0, 0.0)                # pasó el minuto: UN resumen de las calladas
        assert len(caplog.records) == 2 and m.callados == 0
        assert "otras 2 demoras" in caplog.records[1].getMessage() and "2.500 ms" in caplog.records[1].getMessage()
        latido._anotar(m, 230.0, 3.0, 0.0)                # otro minuto después: línea propia de nuevo
        assert len(caplog.records) == 3 and "3.000 ms" in caplog.records[2].getMessage()
        latido._anotar(m, 240.0, 1.1, 0.0)                # una sola callada: el resumen en singular
        latido._anotar(m, 291.0, 0.0, 0.0)
        assert len(caplog.records) == 4 and "hubo otra demora" in caplog.records[3].getMessage()
        assert "1.100 ms" in caplog.records[3].getMessage()
    assert m.sobre_umbral == 6 and m.sobre_log == 5 and m.max == 3.0


def test_suspension_no_es_demora_y_perdona_los_latidos(monkeypatch, caplog) -> None:
    reloj = _Reloj()
    monkeypatch.setattr(latido, "_reloj", reloj)
    latido.marcar("bna", 3600.0)                          # límite: 2 h
    m = latido._Medidor()
    reloj.t += 8 * 3600.0 + 10.0                          # la notebook durmió 8 h
    assert _tarea("bna")["estado"] == "atrasada"          # así se vería sin descontar la suspensión
    with caplog.at_level(logging.INFO, logger="backend.latido"):
        latido._anotar(m, reloj.t, 8 * 3600.0, 0.4)       # hueco enorme, casi sin CPU: suspensión
    assert m.pausas == 1 and m.n == 0 and m.sobre_log == 0
    assert [r.levelname for r in caplog.records] == ["INFO"] and "sin correr" in caplog.records[0].getMessage()
    b = _tarea("bna")
    assert b["estado"] == "ok" and b["hace_s"] == 10.0
    # el mismo hueco con el proceso quemando CPU es un BLOQUEO de verdad
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="backend.latido"):
        latido._anotar(m, reloj.t + 1, 200.0, 150.0)
    assert m.pausas == 1 and m.n == 1 and m.sobre_log == 1
    assert [r.levelname for r in caplog.records] == ["WARNING"]


def test_la_ventana_son_los_ultimos_diez_minutos(monkeypatch) -> None:
    reloj = _Reloj(50_000.0)
    monkeypatch.setattr(latido, "_reloj", reloj)
    m = latido._Medidor()
    assert m.cap == 6000
    latido._M = m
    latido._anotar(m, reloj.t - 900.0, 2.0, 0.0)          # hace 15 min: fuera de la ventana
    for i in range(50):
        latido._anotar(m, reloj.t - 500.0 + i, 0.002 + 0.0001 * i, 0.0)
    latido._anotar(m, reloj.t - 30.0, 0.40, 0.0)
    e = latido.estado(fresco=True)
    assert e["muestras"] == 51 and e["max_ms"] == 400.0 and e["esperas"] == 1 and e["esperas_1s"] == 0
    assert e["total"]["esperas"] == 2 and e["total"]["esperas_1s"] == 1 and e["total"]["max_ms"] == 2000.0
    assert [x["ms"] for x in e["episodios"]] == [400.0]
    assert 2.0 <= e["p99_ms"] <= 400.0 and e["ultima_hace_s"] == 30.0
    # anillo lleno: da la vuelta sin crecer y sigue contando sólo la ventana
    for i in range(m.cap + 25):
        latido._anotar(m, reloj.t - 10.0 + i * 0.001, 0.001, 0.0)
    e = latido.estado(fresco=True)
    assert len(m.t) == len(m.d) == 6000 and e["muestras"] == 6000 and e["max_ms"] == 1.0 and e["esperas"] == 0
    # memo de 1 s: N pestañas comparten la cuenta
    assert latido.estado() is latido.estado()


# ── /salud ───────────────────────────────────────────────────────────────────
def test_item_servidor_en_cada_estado(monkeypatch) -> None:
    assert salud._servidor() is None                      # sin medidor (tests / herramientas): no hay ítem
    assert "servidor" not in [i["key"] for i in salud.resumen()]

    _medidor_con([0.0004, 0.012, 0.0007])
    latido.marcar("news", 120.0)
    latido.marcar("warmup", 8.0)
    latido.apagar("bna", "BNA_FX=0")
    it = salud._servidor()
    assert it["key"] == "servidor" and it["estado"] == "ok" and it["texto"] == "Responde normal"
    assert "Peor demora de los últimos 10 minutos: 12 ms" in it["detalle"]
    assert "2 tareas de fondo al día" in it["detalle"] and it["accion"] is None
    assert "servidor" in [i["key"] for i in salud.resumen()]

    # una o dos esperas sueltas de menos de 1 s: se dicen, sin alarmar
    _medidor_con([0.0, 0.31, 0.0])
    it = salud._servidor()
    assert it["estado"] == "ok" and "310 ms a las " in it["detalle"] and "1 momento de más de 250 ms" in it["detalle"]

    # repetidas (3 o más de 250 ms) → aviso con la peor y la hora
    _medidor_con([0.0, 0.31, 0.26, 0.0, 0.40, 0.0])
    it = salud._servidor()
    assert it["estado"] == "warn" and it["texto"].startswith("Hubo 3 momentos de espera; el peor de 400 ms a las ")
    assert "más de 250 ms en atender 3 veces" in it["detalle"] and "pantallas y el Excel" in it["detalle"]
    assert it["accion"] == {"href": "/admin", "label": "Ver el detalle"} and it["tab"] == "admin"

    # una sola de más de 1 s alcanza
    _medidor_con([0.0, 1.84, 0.0])
    it = salud._servidor()
    assert it["estado"] == "warn" and it["texto"].startswith("Hubo 1 momento de espera de 1.840 ms a las ")
    assert "1 vez (1 de más de 1 segundo)" in it["detalle"]

    # tarea de fondo atrasada (y la apagada no se acusa)
    with monkeypatch.context() as mp:
        _medidor_con([0.0004, 0.002])
        reloj = _Reloj(latido._reloj())
        mp.setattr(latido, "_reloj", reloj)
        latido.olvidar()
        latido.marcar("news", 120.0)
        latido.apagar("bna", "BNA_FX=0")
        reloj.t += 12 * 60 + 5
        latido.marcar("warmup", 8.0)
        latido._anotar(latido._M, reloj.t, 0.0005, 0.0)
        it = salud._servidor()
        assert it["estado"] == "warn" and it["texto"] == "Sin actividad: Noticias"
        assert "Noticias: sin actividad hace 12 min (lo normal: cada 2 min)" in it["detalle"]
        assert "BNA" not in it["texto"] + it["detalle"] and "responde normal" in it["detalle"]
        assert salud.titular([it])["estado"] == "warn"

    # demoras Y tareas atrasadas: las dos cosas en el mismo ítem
    with monkeypatch.context() as mp:
        _medidor_con([0.0, 2.0, 0.0])
        reloj = _Reloj(latido._reloj())
        mp.setattr(latido, "_reloj", reloj)
        latido.olvidar()
        for nombre in ("news", "mae", "cafci", "riesgo_pais"):
            latido.marcar(nombre, 20.0)
        reloj.t += 400.0
        latido._anotar(latido._M, reloj.t, 0.0, 0.0)
        it = salud._servidor()
        assert it["estado"] == "warn" and "Hubo 1 momento de espera de 2.000 ms" in it["texto"]
        assert "Sin actividad: " in it["texto"] and it["texto"].endswith(" y 1 más")

    # el medidor se cayó solo: se avisa (no desaparece el ítem)
    latido.olvidar()
    _medidor_con([0.001])
    latido._tarea = _TareaMuerta()
    latido._memo = (float("-inf"), None)
    assert latido.estado(fresco=True)["medidor"] == "caido"
    it = salud._servidor()
    assert it["estado"] == "warn" and "Se dejó de medir" in it["texto"]


async def test_salud_body_muestra_el_item_servidor() -> None:
    _medidor_con([0.0004, 0.012])
    latido.marcar("news", 120.0)
    async with _client() as ac:
        r = await ac.get("/salud/body")
        assert r.status_code == 200
        assert 'data-key="servidor"' in r.text and "Responde normal" in r.text
        assert "Peor demora de los últimos 10 minutos: 12 ms" in r.text
        _medidor_con([0.0, 1.5, 0.3, 0.0])
        r = await ac.get("/salud/body")
        assert 'class="sl-item sl-warn" data-key="servidor"' in r.text
        assert "Hubo 2 momentos de espera; el peor de 1.500 ms a las " in r.text
        assert 'href="/admin"' in r.text                                   # sin muro: superuser
        # tarea atrasada, en la página completa
        _medidor_con([0.0004])
        latido._latidos["news"] = (latido._reloj() - 730.0, 120.0, None)
        r = await ac.get("/salud")
        assert "Sin actividad: Noticias" in r.text and "sin actividad hace 12 min" in r.text


async def test_salud_del_basico_ve_el_item_sin_el_link_de_admin(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "app_users_path", str(tmp_path / "store.json"))
    auth.refresh()
    auth.ensure_bootstrapped()
    try:
        _medidor_con([0.0, 1.5, 0.0])
        async with _client() as su:
            await su.post("/login", data={"username": "su_test", "password": "clave-de-test-2026!", "next": "/inicio"})
            await su.post("/admin/users", data={"username": "nico", "password": "clave123", "role": "basico"})
            r = await su.get("/salud/body")
            assert 'data-key="servidor"' in r.text and "Ver el detalle" in r.text
            adm = await su.get("/admin/salud")
            assert adm.status_code == 200 and "Servidor (demora del event loop)" in adm.text
        async with _client() as ac:
            await ac.post("/login", data={"username": "nico", "password": "clave123", "next": "/inicio"})
            r = await ac.get("/salud/body")
            assert 'data-key="servidor"' in r.text and "Hubo 1 momento de espera de 1.500 ms" in r.text
            servidor = r.text.split('data-key="servidor"', 1)[1].split('<div class="sl-item', 1)[0]
            assert "sl-accion" not in servidor                             # /admin no es para un básico
            assert (await ac.get("/admin/salud")).status_code in (302, 303, 401, 403)
    finally:
        auth.refresh()


# ── detalle técnico: /admin · Salud y /market/diag ───────────────────────────
async def test_detalle_en_admin_salud_y_market_diag(monkeypatch) -> None:
    _medidor_con([0.0004, 0.4, 0.0007])
    reloj = _Reloj(latido._reloj())
    monkeypatch.setattr(latido, "_reloj", reloj)
    latido.marcar("news", 120.0)
    latido.apagar("mae", "sin MAE_API_KEY")
    reloj.t += 45.0
    latido._anotar(latido._M, reloj.t, 0.0, 0.0)
    assert latido.pills_tareas() == {"Noticias": "hace 45 s · cada 2 min",
                                     "MAE (tasas y cauciones)": "apagada (sin MAE_API_KEY)"}
    p = latido.pills_loop()
    assert p["medidor"] == "activo" and p["peor 10 min"].startswith("400 ms (") and p["esperas > 250 ms (10 min)"] == 1
    assert p["última"] == "0,0 ms" and "1 esperas" in p["desde el arranque"]
    async with _client() as ac:
        d = (await ac.get("/market/diag")).json()["latido"]
        assert d["medidor"] == "activo" and d["esperas"] == 1 and d["umbral_ms"] == 250
        por_nombre = {t["nombre"]: t for t in d["tareas"]}
        assert por_nombre["news"]["estado"] == "ok" and por_nombre["news"]["periodo_s"] == 120.0
        assert por_nombre["mae"]["estado"] == "apagada" and d["atrasadas"] == []
        reloj.t += 400.0
        latido._memo = (float("-inf"), None)
        assert (await ac.get("/market/diag")).json()["latido"]["atrasadas"] == ["news"]
        adm = await ac.get("/admin/salud")
        assert adm.status_code == 200
        assert "Servidor (demora del event loop)" in adm.text and "Tareas de fondo (último latido)" in adm.text
        assert "ATRASADA · hace 7 min · cada 2 min" in adm.text and "apagada (sin MAE_API_KEY)" in adm.text
    assert latido.pills_tareas()["Noticias"].startswith("ATRASADA")
    latido.olvidar()
    latido._memo = (float("-inf"), None)
    assert latido.pills_tareas() == {"tareas": "ninguna marcó todavía"}


# ── cada loop marca donde corresponde ────────────────────────────────────────
def test_cada_loop_de_fondo_tiene_su_marca() -> None:
    """Contrato de código: la marca vive ADENTRO del loop de cada tarea (si
    alguien reescribe el loop y la pierde, la tarea desaparece de /salud)."""
    from backend import main
    from backend.services import (bna_fx, cafci_api, datos_nube, dolares, historico_writer, mae, news,
                                  primary_ws, proyecciones, riesgo_pais, ust, warmup)

    donde = [
        (primary_ws.PrimaryWS._run_loop, 'latido.marcar("feed"'),
        (primary_ws.PrimaryWS._reprobar_loop, 'latido.marcar("feed"'),
        (warmup.WarmupDaemon._run, 'latido.marcar("warmup"'),
        (news._loop, 'latido.marcar("news"'),
        (mae._Poller._loop, 'latido.marcar("mae"'),
        (dolares._MaePoller._loop, 'latido.marcar("siopel"'),
        (cafci_api._Poller._loop, 'latido.marcar("cafci"'),
        (riesgo_pais._loop, 'latido.marcar("riesgo_pais"'),
        (bna_fx._loop, 'latido.marcar("bna"'),
        # la espera del autosave va en tramos (revisa huecos entre uno y otro):
        # la marca del loop vive en ese helper, una por tramo
        (historico_writer.HistoricoAutosave._dormir_hasta, 'latido.marcar("autosave"'),
        (proyecciones.start_vigilante, 'latido.marcar("proyecciones"'),
        (datos_nube._vigilar_hasta_que_baje, 'latido.marcar("datos_nube"'),
        (ust._fetch_loop, '_latido("ust"'),
        (main.lifespan, 'latido.marcar("store"'),
        (main.lifespan, 'latido.marcar("watchdog"'),
        (main.lifespan, 'latido.marcar("alertas"'),
        (main.lifespan, 'latido.marcar("paneles"'),
    ]
    for fn, marca in donde:
        fuente = inspect.getsource(fn)
        assert marca in fuente, f"{fn.__qualname__} perdió su marca {marca}"
        cuerpo = fuente.rsplit(marca, 1)[0]
        assert "while " in cuerpo, f"{fn.__qualname__}: la marca {marca} tiene que ir adentro del loop"
    # cada nombre que marca tiene su título en palabras
    for _fn, marca in donde:
        assert marca.split('"')[1] in latido.TITULOS
    # el medidor arranca al final del arranque y para primero al cerrar
    fuente = inspect.getsource(main.lifespan)
    antes, despues = fuente.split("\n    yield\n", 1)
    assert "latido.iniciar()" in antes and "latido.iniciar()" not in despues
    assert "await latido.parar()" in despues
    # el autosave duerme hasta las 17:01 y después trabaja ~2 h sin marcar: gracia propia
    assert historico_writer._LATIDO_GRACIA_S >= (historico_writer._VENTANA_MIN + 30) * 60
    assert latido.limite_de(3600.0, historico_writer._LATIDO_GRACIA_S) == 3600.0 + historico_writer._LATIDO_GRACIA_S


def test_loops_de_hilo_marcan_y_los_apagados_figuran_apagados(monkeypatch) -> None:
    from backend.services import bna_fx, datos_nube, news, proyecciones, riesgo_pais

    class _Corte(BaseException):                          # el loop atrapa Exception: esto lo corta
        pass

    def _cortar(*_a, **_k):
        raise _Corte

    # noticias: la marca va al empezar la vuelta, antes del refresh
    monkeypatch.setattr(news, "_refresh", _cortar)
    with pytest.raises(_Corte):
        news._loop()
    assert _tarea("news")["estado"] == "ok" and _tarea("news")["periodo_s"] == news._INTERVAL

    class _Stop:
        def is_set(self) -> bool:
            return False

        def wait(self, _t=None) -> bool:
            return True                                   # "stop" durante la espera: una sola vuelta

    for mod, nombre in ((bna_fx, "bna"), (riesgo_pais, "riesgo_pais")):
        monkeypatch.setattr(mod, "refresh", lambda: False)
        monkeypatch.setattr(mod, "_stop", _Stop())
        mod._loop()
        t = _tarea(nombre)
        assert t["estado"] == "ok" and t["periodo_s"] == mod._REFRESH_OK_S
        # apagada por configuración: figura apagada con el motivo, nunca atrasada
        monkeypatch.setattr(mod, "habilitado", lambda: False)
        mod.start()
        t = _tarea(nombre)
        assert t["estado"] == "apagada" and "=0" in t["motivo"]

    monkeypatch.setenv("PROYECCIONES_WATCH", "0")
    assert proyecciones.start_vigilante() is False
    assert _tarea("proyecciones")["estado"] == "apagada"

    # el vigilante de OneDrive TERMINA solo (todo bajó / 8 h): queda apagado, no atrasado
    monkeypatch.setattr(datos_nube, "_vigilar_hasta_que_baje", lambda: latido.marcar("datos_nube", 60.0))
    datos_nube._vigilar()
    assert _tarea("datos_nube")["estado"] == "apagada"
    monkeypatch.setattr(datos_nube, "_vigilar_hasta_que_baje", lambda: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        datos_nube._vigilar()
    assert _tarea("datos_nube")["estado"] == "apagada"


async def test_vigilante_de_proyecciones_marca_en_cada_vuelta(monkeypatch) -> None:
    from backend.services import proyecciones

    monkeypatch.setenv("PROYECCIONES_WATCH", "1")
    monkeypatch.setattr(proyecciones, "instalar_desde_archivo", lambda *a, **k: False)
    monkeypatch.setattr(proyecciones, "_vig_thread", None)
    monkeypatch.setattr(proyecciones, "_instalada_sig", proyecciones._instalada_sig)
    try:
        assert proyecciones.start_vigilante(0.01) is True
        for _ in range(200):
            if any(t["nombre"] == "proyecciones" for t in latido.tareas()):
                break
            await asyncio.sleep(0.01)
        t = _tarea("proyecciones")
        assert t["estado"] == "ok" and t["titulo"] == "Vigilante de proyecciones"
    finally:
        proyecciones.stop_vigilante()
        hilo = proyecciones._vig_thread
        if hilo is not None:
            hilo.join(timeout=2.0)


async def test_pollers_asyncio_marcan_y_sin_token_figuran_apagados(monkeypatch) -> None:
    from backend.services import cafci_api, dolares, mae

    casos = ((mae, mae._Poller, "refresh", "mae", "enabled"),
             (dolares, dolares._MaePoller, "refresh_mae", "siopel", "_mae_enabled"),
             (cafci_api, cafci_api._Poller, "refresh", "cafci", "enabled"))
    for mod, cls, refresh, nombre, enabled in casos:
        vueltas = []
        monkeypatch.setattr(mod, refresh, lambda v=vueltas: v.append(1))
        monkeypatch.setattr(mod, enabled, lambda: True)
        p = cls(interval=0.01)
        await p.start()
        for _ in range(200):
            if len(vueltas) >= 2:
                break
            await asyncio.sleep(0.01)
        await p.stop()
        t = _tarea(nombre)
        assert len(vueltas) >= 2 and t["estado"] == "ok" and t["periodo_s"] == 0.0
        # sin token: no arranca y figura apagada
        monkeypatch.setattr(mod, enabled, lambda: False)
        p2 = cls(interval=0.01)
        await p2.start()
        assert p2._task is None
        t = _tarea(nombre)
        assert t["estado"] == "apagada" and t["motivo"].startswith("sin ")


async def test_feed_el_latido_del_lector_lo_da_el_loop_de_reprueba(monkeypatch) -> None:
    from backend.services import marketdata_store as mds, primary_ws as pws

    monkeypatch.setattr(pws, "REPROBAR_CHECK_S", 0.01)
    c = pws.PrimaryWS("https://example.invalid/", store=mds.MarketDataStore())

    async def _nada():
        return []

    monkeypatch.setattr(c, "reprobar_pendientes", _nada)
    c._task = asyncio.ensure_future(asyncio.sleep(30))    # el "lector": vivo, esperando un mensaje
    rep = asyncio.ensure_future(c._reprobar_loop())
    try:
        for _ in range(200):
            if latido.tareas():
                break
            await asyncio.sleep(0.01)
        assert _tarea("feed")["estado"] == "ok" and _tarea("feed")["titulo"] == "Feed del broker"
        # el lector murió en silencio: el loop de reprueba deja de marcar por él
        c._task.cancel()
        await asyncio.gather(c._task, return_exceptions=True)
        await asyncio.sleep(0.03)
        latido.olvidar()
        await asyncio.sleep(0.05)
        assert latido.tareas() == []
    finally:
        c._stop_evt.set()
        await asyncio.wait_for(rep, timeout=2.0)

    # stop() de un cliente que corría: apagada (no atrasada); el de un candidato
    # que nunca arrancó no toca el latido del cliente vivo
    latido.marcar("feed", 60.0)
    cand = pws.PrimaryWS("https://candidato.invalid/", store=mds.MarketDataStore())
    await cand.stop()
    assert _tarea("feed")["estado"] == "ok"
    c._task = asyncio.ensure_future(asyncio.sleep(0))
    await c.stop()
    f = _tarea("feed")
    assert f["estado"] == "apagada" and f["motivo"] == "cliente detenido"
