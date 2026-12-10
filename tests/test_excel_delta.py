"""Snapshot por diferencias del add-in de Excel (complemento v29, 10/12).

El add-in bajaba `/excel/v1/snapshot` ENTERO en cada sondeo (~548 KB, 48 KB
gzip, por cada Excel abierto) aunque casi nada cambia de un segundo al otro.
Ahora manda la base que tiene (`?since=<seq>&ts=<ts>`) y recibe sólo las filas
de los símbolos que cambiaron después de esa seq y las secciones chicas cuyo
contenido cambió; lo fusiona sobre lo suyo.

Servidor (`routes/excel`): el delta aplicado sobre el completo de la base da
exactamente el completo de la generación; cada caso que no admite delta cae al
completo de siempre (con el motivo en `X-OMS-Snap`); sin `since` la respuesta
es la de siempre byte a byte; N Excel con la misma base comparten un armado.

Cliente (`functions.js` real en un VM de Node, `excel_delta_harness.cjs`):
fusión, reemplazo entero de la fila, caída a completo, completo periódico,
celdas `=OMS.QUOTE / FX / MACRO` en streaming que se actualizan con un delta y
la hoja cruda (`taskpane.js` real) que escribe OMS_DATA desde lo fusionado.

Medido con el store de bench (2.000 símbolos): completo 547.801 B / 47.994 B
gzip; delta con 30 símbolos cambiados 9.865 B / 2.333 B gzip (÷ 20); armado
por ventana en el server ~20 ms (completo) → ~0,9 ms (generación) + ~0,6 ms
(delta); en el cliente, 4,3 ms de JSON.parse por sondeo → 0,26 ms (parse +
fusión). `python -m backend.tools.bench_tick` (`excel_delta*`,
`burst24_excel_delta` vs `burst24_excel_completo`).
"""
from __future__ import annotations

import copy
import gzip
import json
import random
import shutil
import subprocess
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from backend.routes import excel
from backend.services import marketdata_store as mds

ROOT = Path(__file__).resolve().parent.parent
META = {"seq", "ts", "delta", "base", "base_ts", "quotes", "extras", "drop"}


def _sym(code: str, plazo: str = "24hs") -> str:
    return f"MERV - XMEV - {code} - {plazo}"


def _md(px: float, **extra):
    md = {"LA": {"price": px, "size": 100, "date": "2026-12-10T14:00:00"},
          "CL": {"price": round(px * 0.99, 4), "date": "2026-12-09"},
          "BI": [{"price": round(px - 1, 4), "size": 5000}],
          "OF": [{"price": round(px + 1, 4), "size": 3000}],
          "EV": {"size": px * 1000.0}, "NV": {"size": 100000.0}}
    md.update(extra)
    return md


@pytest.fixture()
def store(monkeypatch):
    """Store propio (los tests no dependen de lo que sembró otro), secciones
    fijas y sin la ventana de 1 s: cada tick da una generación nueva (con la
    seq quieta la generación se comparte, como siempre; `_vence()` la tira)."""
    st = mds.MarketDataStore()
    monkeypatch.setattr(mds, "_store", st)
    secs = {"fx": {"mep": 1400.0, "ccl": 1420.0}, "futuros": {"may": [{"code": "DLR/DIC26", "last": 1500.0}]}}
    monkeypatch.setattr(excel, "_secciones", lambda: copy.deepcopy(secs))
    monkeypatch.setattr(excel, "_MIN_BUILD_INTERVAL", 0.0)
    monkeypatch.setattr(excel, "_STALE_TTL", 3600.0)     # sin ticks no vence sola (un runner lento no cambia el test)
    for i, code in enumerate(("AL30", "GD30", "TX26", "S31M7", "YMCJO", "TZX27")):
        st.update_from_md(_sym(code), _md(50.0 + i))
        st.update_from_md(_sym(code, "CI"), _md(49.5 + i))
    st.update_from_md("MERV - XMEV - MMSCI - 24hs", {"IV": {"price": 2_500_000.0}})   # fila de quotes
    st.update_from_md("I.MERVAL", {"IV": {"price": 2_400_000.0}})                     # extras
    st.update_from_md("DLR/DIC26", {"LA": {"price": 1500.0}})                         # futuro: no viaja suelto
    st.update_from_md(_sym("PESOS", "7D"), {"LA": {"price": 30.0}})                   # caución: ídem
    excel._cache.clear()
    excel._delta_reset()
    st.secs = secs                              # los tests cambian las secciones por acá
    yield st
    excel._cache.clear()
    excel._delta_reset()


def _client() -> AsyncClient:
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def _fusionar(base: dict, d: dict) -> dict:
    """La misma fusión que hace `snapFusionar` en functions.js."""
    assert d.get("delta") is True
    for code, por_plazo in d["quotes"].items():
        base["quotes"].setdefault(code, {}).update(por_plazo)      # la fila entera, por (especie, plazo)
    base["extras"].update(d["extras"])
    for k, v in d.items():
        if k not in META:
            base[k] = v
    for k in d.get("drop", []):
        base.pop(k, None)
    base["seq"], base["ts"] = d["seq"], d["ts"]
    return base


def _url(base: dict) -> str:
    return f"/excel/v1/snapshot?since={base['seq']}&ts={base['ts']!r}"


def _persistido(code: str, plazo: str = "24hs", **campos) -> dict:
    """{símbolo: snapshot} como lo guarda `store_persist` (para `restore`)."""
    sym = _sym(code, plazo)
    return {sym: {"symbol": sym, "updated_at": 1.0, **campos}}


def _armados_lentos(monkeypatch) -> dict:
    """Hace que armar una generación / un delta TARDE (0,2 s) y los cuenta: los
    hilos que llegan juntos se encuentran de verdad adentro del armado. Con un
    solo productor por key la cuenta da 1; sin el double-check, uno por hilo."""
    cuenta = {"gen": 0, "delta": 0}
    real_nueva, real_body = excel._gen_nueva, excel._delta_body

    def nueva():
        cuenta["gen"] += 1
        time.sleep(0.2)
        return real_nueva()

    def body(g, base):
        cuenta["delta"] += 1
        time.sleep(0.2)
        return real_body(g, base)

    monkeypatch.setattr(excel, "_gen_nueva", nueva)
    monkeypatch.setattr(excel, "_delta_body", body)
    cuenta["soltar"] = lambda: (monkeypatch.setattr(excel, "_gen_nueva", real_nueva),
                                monkeypatch.setattr(excel, "_delta_body", real_body))
    return cuenta


def _vence() -> None:
    """Vence la ventana: el próximo pedido arma una generación nueva (lo que
    pasa solo al segundo, o a los 5 s con la seq quieta)."""
    excel._cache.pop(excel._GEN_KEY, None)


# ── compatibilidad: sin `since`, lo de siempre ───────────────────────────────
async def test_sin_since_es_el_completo_de_siempre_byte_a_byte(store) -> None:
    async with _client() as ac:
        r = await ac.get("/excel/v1/snapshot")
        d = r.json()
        assert r.status_code == 200 and "delta" not in d and "base" not in d
        assert "x-oms-snap" not in r.headers
        # el mismo dict y el mismo orden de claves que `_build(None)`, serializado igual
        esperado = excel._build(None)
        esperado["ts"] = d["ts"]
        assert r.content == json.dumps(esperado, ensure_ascii=False, separators=(",", ":"),
                                       default=str).encode("utf-8")
        assert list(d)[:4] == ["seq", "ts", "quotes", "extras"] and list(d)[4:] == ["fx", "futuros"]
        assert set(d["quotes"]) == {"AL30", "GD30", "TX26", "S31M7", "YMCJO", "TZX27", "MMSCI"}
        assert set(d["extras"]) == {"I.MERVAL"} and "PESOS" not in d["quotes"]


async def test_el_completo_real_coincide_con_build() -> None:
    """Con las secciones de verdad (fx, mayorista, macro, futuros, …) y el
    store compartido de la suite: los bytes del completo = `_build(None)`."""
    st = mds.get_store()
    st.update_from_md(_sym("GD30"), _md(61.0))
    st.update_from_md("DLR/DIC26M", {"LA": {"price": 1500.0}, "CL": 1490.0})
    excel._cache.clear()
    body, gz = excel._snapshot_entry("")
    d = json.loads(body)
    esperado = excel._build(None)
    assert list(esperado) == list(d)
    for k in esperado:
        if k not in ("seq", "ts"):
            assert excel._dumps(esperado[k]) == excel._dumps(d[k]), k
    assert gz is None or gzip.decompress(gz) == body
    excel._cache.clear()


# ── el delta ─────────────────────────────────────────────────────────────────
async def test_delta_trae_solo_lo_que_cambio_y_fusionado_da_el_completo(store) -> None:
    async with _client() as ac:
        base = (await ac.get("/excel/v1/snapshot")).json()
        store.update_from_md(_sym("GD30"), {"LA": {"price": 77.0, "size": 10, "date": "2026-12-10T15:00:00"}})
        store.update_from_md(_sym("TX26", "CI"), {"BI": [{"price": 51.2, "size": 900}]})
        r = await ac.get(_url(base))
        d = r.json()
        assert r.headers["x-oms-snap"] == "delta"
        # deja claro que es un delta y desde qué base
        assert d["delta"] is True and d["base"] == base["seq"] and d["base_ts"] == base["ts"]
        assert d["seq"] == store.seq() > base["seq"]
        # sólo los dos símbolos que cambiaron, cada uno con su plazo
        assert d["quotes"].keys() == {"GD30", "TX26"}
        assert d["quotes"]["GD30"].keys() == {"24hs"} and d["quotes"]["TX26"].keys() == {"CI"}
        assert d["extras"] == {}
        # la fila viaja ENTERA (todos sus campos), no sólo el campo que se movió
        fila = d["quotes"]["GD30"]["24hs"]
        assert fila == excel._q(store.get(_sym("GD30")))
        assert fila["last"] == 77.0 and fila["bid"] == 50.0 and fila["close"] == base["quotes"]["GD30"]["24hs"]["close"]
        # las secciones chicas no cambiaron: no viajan
        assert set(d) == META - {"drop"}
        # fusionado sobre la base = el completo de esa misma generación
        completo = (await ac.get("/excel/v1/snapshot")).json()
        assert _fusionar(base, d) == completo
        assert len(r.content) < len(json.dumps(completo)) / 4


async def test_un_campo_que_desaparece_no_queda_del_snapshot_anterior(store) -> None:
    """`_q` omite los None. La fila del delta reemplaza a la anterior entera:
    un campo que pasó a no tener dato no puede quedar con el valor viejo."""
    async with _client() as ac:
        base = (await ac.get("/excel/v1/snapshot")).json()
        assert "vwap" in base["quotes"]["AL30"]["24hs"]
        store.update_from_md(_sym("AL30"), {"EV": {"size": 0.0}})      # sin efectivo → sin VWAP
        d = (await ac.get(_url(base))).json()
        fila = d["quotes"]["AL30"]["24hs"]
        assert "vwap" not in fila and fila["vol"] == 0.0 and "last" in fila
        fusion = _fusionar(base, d)
        assert "vwap" not in fusion["quotes"]["AL30"]["24hs"]
        assert fusion == (await ac.get("/excel/v1/snapshot")).json()


async def test_simbolo_nuevo_extras_y_los_que_no_viajan_sueltos(store) -> None:
    async with _client() as ac:
        base = (await ac.get("/excel/v1/snapshot")).json()
        store.update_from_md(_sym("NUEVO"), _md(10.0))                      # especie que no estaba
        store.update_from_md("I.MERVAL", {"IV": {"price": 2_450_000.0}})    # extras
        store.update_from_md("DLR/DIC26", {"LA": {"price": 1510.0}})        # futuro: va en su sección
        store.update_from_md(_sym("PESOS", "7D"), {"LA": {"price": 31.0}})  # caución: ídem
        d = (await ac.get(_url(base))).json()
        assert d["quotes"].keys() == {"NUEVO"} and d["extras"].keys() == {"I.MERVAL"}
        assert d["extras"]["I.MERVAL"]["last"] == 2_450_000.0
        assert _fusionar(base, d) == (await ac.get("/excel/v1/snapshot")).json()


async def test_secciones_chicas_solo_si_cambiaron_y_las_que_se_van(store) -> None:
    secs = store.secs
    async with _client() as ac:
        base = (await ac.get("/excel/v1/snapshot")).json()
        # nada cambió → delta vacío (ni filas ni secciones)
        d0 = (await ac.get(_url(base))).json()
        assert d0["delta"] is True and d0["quotes"] == {} and set(d0) == META - {"drop"}
        estado = _fusionar(copy.deepcopy(base), d0)
        # cambia UNA sección y aparece otra
        secs["fx"]["mep"] = 1401.5
        secs["health"] = {"warn": "sin market data"}
        _vence()
        d1 = (await ac.get(_url(estado))).json()
        assert d1["fx"] == {"mep": 1401.5, "ccl": 1420.0} and d1["health"] == {"warn": "sin market data"}
        assert "futuros" not in d1 and "drop" not in d1 and d1["quotes"] == {}
        _fusionar(estado, d1)
        con_health = copy.deepcopy(estado)                # un Excel que se queda parado acá
        # la sección deja de existir → viaja en `drop`
        del secs["health"]
        _vence()
        d2 = (await ac.get(_url(estado))).json()
        assert d2["drop"] == ["health"] and "health" not in d2 and "fx" not in d2
        _fusionar(estado, d2)
        assert estado == (await ac.get("/excel/v1/snapshot")).json() and "health" not in estado
        # un cliente que quedó en la PRIMERA base recibe todo lo acumulado
        secs["futuros"]["may"][0]["last"] = 1505.0
        _vence()
        d3 = (await ac.get(_url(base))).json()
        assert d3["fx"]["mep"] == 1401.5 and d3["futuros"]["may"][0]["last"] == 1505.0
        assert _fusionar(base, d3) == (await ac.get("/excel/v1/snapshot")).json()
        # …y vuelve a aparecer: deja de estar en `drop`
        secs["health"] = {"warn": "otra vez"}
        _vence()
        d4 = (await ac.get(_url(estado))).json()
        assert d4["health"] == {"warn": "otra vez"} and "drop" not in d4
        # …tampoco para el que nunca se enteró de que se había ido (si viajara
        # en `drop`, el cliente borraría la sección que acaba de recibir)
        d5 = (await ac.get(_url(con_health))).json()
        assert d5["health"] == {"warn": "otra vez"} and "drop" not in d5
        assert _fusionar(con_health, d5) == (await ac.get("/excel/v1/snapshot")).json()


async def test_fusion_encadenada_al_azar_siempre_da_el_completo(store) -> None:
    """Propiedad: después de cualquier tanda de ticks, lo que el cliente armó
    fusionando deltas es igual al snapshot completo de esa generación."""
    rnd = random.Random(1012)
    codes = ["AL30", "GD30", "TX26", "S31M7", "YMCJO", "TZX27", "MMSCI"] + [f"ON{i:02d}" for i in range(30)]
    secs = store.secs
    async with _client() as ac:
        estado = (await ac.get("/excel/v1/snapshot")).json()
        deltas = 0
        for ronda in range(40):
            for _ in range(rnd.randint(0, 6)):
                code, plazo = rnd.choice(codes), rnd.choice(("24hs", "CI"))
                md = rnd.choice(({"LA": {"price": rnd.uniform(10, 90), "size": 5}},
                                 {"BI": [{"price": rnd.uniform(10, 90), "size": 7}]},
                                 {"EV": {"size": rnd.choice((0.0, 5e6))}}, {"CL": {"price": rnd.uniform(10, 90)}}))
                store.update_from_md(_sym(code, plazo), md)
            if rnd.random() < 0.3:
                store.update_from_md(rnd.choice(("I.MERVAL", "DLR/DIC26")), {"LA": {"price": rnd.uniform(1, 9)}})
            if rnd.random() < 0.25:
                secs["fx"]["mep"] = round(rnd.uniform(1300, 1500), 2)
            if rnd.random() < 0.15:
                secs["health"] = {"warn": f"aviso {ronda}"}
            elif rnd.random() < 0.15:
                secs.pop("health", None)
            _vence()
            r = await ac.get(_url(estado))
            d = r.json()
            assert r.headers["x-oms-snap"] == "delta" and d["base"] == estado["seq"]
            deltas += 1
            _fusionar(estado, d)
            assert estado == (await ac.get("/excel/v1/snapshot")).json(), ronda
        assert deltas == 40


# ── casos que caen al snapshot completo ──────────────────────────────────────
async def _es_el_completo(ac: AsyncClient, r, motivo: str) -> dict:
    d = r.json()
    assert r.status_code == 200 and "delta" not in d, d.get("delta")
    assert r.headers["x-oms-snap"] == "completo:" + motivo
    assert r.content == (await ac.get("/excel/v1/snapshot")).content     # los bytes de siempre
    return d


async def test_since_ilegible_desconocido_o_de_otro_proceso_va_completo(store) -> None:
    async with _client() as ac:
        base = (await ac.get("/excel/v1/snapshot")).json()
        store.update_from_md(_sym("GD30"), _md(70.0))
        seq, ts = base["seq"], base["ts"]
        # `since` sin `ts`, o cualquiera de los dos ilegible: nunca un 422
        for q in (f"since={seq}", f"since={seq}&ts=", f"since=abc&ts={ts!r}", f"since={seq}&ts=nan",
                  f"since=&ts={ts!r}", f"since={seq}.5&ts={ts!r}", f"since={seq}&ts=1e999"):
            await _es_el_completo(ac, await ac.get("/excel/v1/snapshot?" + q), "sin_base")
        # la seq coincide pero el ts no: esa base no la entregó este proceso
        await _es_el_completo(ac, await ac.get(f"/excel/v1/snapshot?since={seq}&ts={ts + 5.0!r}"), "desconocida")
        await _es_el_completo(ac, await ac.get(f"/excel/v1/snapshot?since={seq + 1}&ts={ts!r}"), "desconocida")
        # una seq anterior a la más vieja que se recuerda
        await _es_el_completo(ac, await ac.get(f"/excel/v1/snapshot?since={seq - 1}&ts={ts!r}"), "vieja")
        # la base buena sigue sirviendo (el ts con otro formato también: se compara con tolerancia)
        assert (await ac.get(_url(base))).json()["delta"] is True
        assert (await ac.get(f"/excel/v1/snapshot?since={seq}&ts={ts:.4f}")).json()["delta"] is True


async def test_reinicio_del_server_la_seq_volvio_a_empezar(store, monkeypatch) -> None:
    async with _client() as ac:
        base = (await ac.get("/excel/v1/snapshot")).json()
        # proceso nuevo: store vacío, la seq arranca de cero y el cliente llega con la vieja
        nuevo = mds.MarketDataStore()
        monkeypatch.setattr(mds, "_store", nuevo)
        nuevo.update_from_md(_sym("GD30"), _md(80.0))
        assert base["seq"] > nuevo.seq()
        d = await _es_el_completo(ac, await ac.get(_url(base)), "reinicio")
        assert set(d["quotes"]) == {"GD30"} and d["seq"] == nuevo.seq()
        # el proceso nuevo ya PASÓ la seq vieja: `since` ≤ seq actual, pero esa base no es suya
        for i in range(base["seq"] + 5):
            nuevo.update_from_md(_sym("AL30"), {"LA": {"price": 40.0 + i}})
        assert nuevo.seq() > base["seq"]
        d = await _es_el_completo(ac, await ac.get(_url(base)), "desconocida")
        # y desde el completo nuevo sigue por diferencias
        nuevo.update_from_md(_sym("GD30"), {"LA": {"price": 81.0}})
        r = await ac.get(_url(d))
        assert r.headers["x-oms-snap"] == "delta" and r.json()["quotes"].keys() == {"GD30"}


async def test_base_demasiado_vieja_va_completo(store, monkeypatch) -> None:
    monkeypatch.setattr(excel, "_bases", deque(maxlen=3))
    async with _client() as ac:
        base = (await ac.get("/excel/v1/snapshot")).json()
        estado = copy.deepcopy(base)
        for i in range(4):                                   # 4 generaciones más: la primera sale del registro
            store.update_from_md(_sym("GD30"), {"LA": {"price": 60.0 + i}})
            r = await ac.get(_url(estado))
            assert r.headers["x-oms-snap"] == "delta"
            _fusionar(estado, r.json())
        assert len(excel._bases) == 3
        store.update_from_md(_sym("AL30"), {"LA": {"price": 44.0}})
        d = await _es_el_completo(ac, await ac.get(_url(base)), "vieja")
        assert d["quotes"]["AL30"]["24hs"]["last"] == 44.0
        # el que venía al día sigue recibiendo deltas
        assert (await ac.get(_url(estado))).headers["x-oms-snap"] == "delta"


async def test_simbolo_restaurado_del_disco_va_completo(store) -> None:
    """`restore()` repone símbolos con seq 0: ningún delta puede llevarlos
    (0 nunca es mayor que la base), así que la base anterior va a completo."""
    async with _client() as ac:
        base = (await ac.get("/excel/v1/snapshot")).json()
        assert "REST1" not in base["quotes"]
        n = store.restore({**_persistido("REST1", last=12.5, close=12.0, seq=800_001),
                           **_persistido("REST2", "CI", last=8.0)})
        assert n == 2 and store.get(_sym("REST1")).seq == 0 and store.seq() == base["seq"]
        _vence()                                 # el restore no mueve la seq: la generación vence por tiempo
        d = await _es_el_completo(ac, await ac.get(_url(base)), "restore")
        assert d["quotes"]["REST1"]["24hs"]["last"] == 12.5 and d["quotes"]["REST2"]["CI"]["last"] == 8.0
        # desde el completo nuevo, otra vez por diferencias (los seq 0 ya están en la base)
        store.update_from_md(_sym("GD30"), {"LA": {"price": 71.0}})
        r = await ac.get(_url(d))
        assert r.headers["x-oms-snap"] == "delta" and r.json()["quotes"].keys() == {"GD30"}
        estado = _fusionar(d, r.json())
        # un restaurado que recibe su primer tick sale de seq 0: viaja como cualquier otro
        store.update_from_md(_sym("REST1"), {"LA": {"price": 13.0}})
        r = await ac.get(_url(estado))
        assert r.headers["x-oms-snap"] == "delta" and r.json()["quotes"]["REST1"]["24hs"]["last"] == 13.0
        assert _fusionar(estado, r.json()) == (await ac.get("/excel/v1/snapshot")).json()


async def test_restaurado_que_ya_recibio_un_tick_viaja_en_el_delta(store) -> None:
    """Si el símbolo repuesto ya operó antes del próximo pedido, tiene una seq
    mayor que la base: el delta lo lleva y no hace falta el completo."""
    async with _client() as ac:
        base = (await ac.get("/excel/v1/snapshot")).json()
        assert store.restore(_persistido("REST3", last=5.0)) == 1
        store.update_from_md(_sym("REST3"), {"LA": {"price": 5.5}})
        r = await ac.get(_url(base))
        assert r.headers["x-oms-snap"] == "delta" and r.json()["quotes"]["REST3"]["24hs"]["last"] == 5.5
        assert _fusionar(base, r.json()) == (await ac.get("/excel/v1/snapshot")).json()


async def test_delta_demasiado_grande_va_completo(store, monkeypatch) -> None:
    monkeypatch.setattr(excel, "_DELTA_MIN_FILAS", 2)
    async with _client() as ac:
        base = (await ac.get("/excel/v1/snapshot")).json()
        for code in ("AL30", "GD30", "TX26", "S31M7", "YMCJO", "TZX27"):       # 12 de 16 símbolos
            store.update_from_md(_sym(code), {"LA": {"price": 33.0}})
            store.update_from_md(_sym(code, "CI"), {"LA": {"price": 32.0}})
        d = await _es_el_completo(ac, await ac.get(_url(base)), "grande")
        assert d["quotes"]["TZX27"]["CI"]["last"] == 32.0
        # la decisión queda cacheada: el segundo Excel con esa base no vuelve a barrer
        antes = excel.delta_stats()["deltas_armados"]
        await _es_el_completo(ac, await ac.get(_url(base)), "grande")
        assert excel.delta_stats()["deltas_armados"] == antes
        # pocas filas → delta aunque la proporción sea alta en un store chico
        store.update_from_md(_sym("GD30"), {"LA": {"price": 34.0}})
        assert (await ac.get(_url(d))).headers["x-oms-snap"] == "delta"


# ── carga del server: un armado por ventana, bytes compartidos ───────────────
async def test_n_excel_con_la_misma_base_comparten_un_armado(store, monkeypatch) -> None:
    async with _client() as ac:
        base = (await ac.get("/excel/v1/snapshot")).json()
        store.update_from_md(_sym("GD30"), _md(72.0))
        _vence()
        monkeypatch.setattr(excel, "_MIN_BUILD_INTERVAL", 60.0)       # una generación para todos
        s0 = excel.delta_stats()
        cuenta = _armados_lentos(monkeypatch)
        with ThreadPoolExecutor(8) as pool:
            res = list(pool.map(lambda _: excel._delta_entry(base["seq"], base["ts"]), range(8)))
        cuenta["soltar"]()
        s1 = excel.delta_stats()
        assert cuenta["gen"] == 1 and cuenta["delta"] == 1                    # un productor; los otros 7 esperaron
        assert {r[2] for r in res} == {"delta"}
        assert all(r[0] is res[0][0] and r[1] is res[0][1] for r in res)      # los MISMOS bytes
        assert gzip.decompress(res[0][1]) == res[0][0]
        assert s1["generaciones"] - s0["generaciones"] == 1 and s1["deltas_armados"] - s0["deltas_armados"] == 1
        assert s1["completos_armados"] == s0["completos_armados"]             # nadie armó el JSON completo
        # por HTTP: lo ya armado sale sin pasar por el pool (camino del event loop)
        llamadas = []
        real = excel._delta_entry

        def espia(since, ts, solo_cache=False):
            llamadas.append(solo_cache)
            return real(since, ts, solo_cache)

        monkeypatch.setattr(excel, "_delta_entry", espia)
        rg = await ac.get(_url(base), headers={"Accept-Encoding": "gzip"})
        ri = await ac.get(_url(base), headers={"Accept-Encoding": "identity"})
        assert llamadas == [True, True] and rg.content == ri.content == res[0][0]
        assert rg.headers["content-encoding"] == "gzip" and "content-encoding" not in ri.headers
        assert excel.delta_stats()["deltas_armados"] == s1["deltas_armados"]


async def test_el_que_ya_tiene_la_generacion_vigente_no_espera_otra_ventana(store, monkeypatch) -> None:
    """La ventana (1 s desde el armado) y el sondeo del Excel (1 s) duran lo
    mismo: por unos ms la generación seguía vigente un sondeo de cada dos y el
    Excel recibía un delta vacío — las celdas se movían cada 2 s. El que ya
    tiene la generación vigente y vuelve con la seq más adelante recibe una
    nueva; el que viene de una base anterior comparte la que hay."""
    monkeypatch.setattr(excel, "_MIN_BUILD_INTERVAL", 60.0)      # la generación queda "en ventana" todo el test
    monkeypatch.setattr(excel, "_DELTA_REFRESCO_MIN", 0.0)
    async with _client() as ac:
        base = (await ac.get("/excel/v1/snapshot")).json()
        g0 = excel.delta_stats()["generaciones"]
        # sin ticks: el cliente ya está al día → delta vacío, la misma generación
        d = (await ac.get(_url(base))).json()
        assert d["quotes"] == {} and d["seq"] == base["seq"] and excel.delta_stats()["generaciones"] == g0
        # la seq avanzó y el que pregunta ya tiene la generación vigente → generación nueva
        store.update_from_md(_sym("GD30"), _md(73.0))
        d1 = (await ac.get(_url(base))).json()
        assert d1["quotes"].keys() == {"GD30"} and d1["seq"] == store.seq()
        assert excel.delta_stats()["generaciones"] == g0 + 1
        al_dia = _fusionar(copy.deepcopy(base), d1)
        # otro Excel que sigue en la base anterior comparte ESA generación (no arma otra)…
        store.update_from_md(_sym("AL30"), _md(41.0))
        d2 = (await ac.get(_url(base))).json()
        assert d2["seq"] == d1["seq"] and d2["quotes"].keys() == {"GD30"}
        assert excel.delta_stats()["generaciones"] == g0 + 1
        # …y el que ya la tiene, al volver, se lleva la siguiente
        d3 = (await ac.get(_url(al_dia))).json()
        assert d3["quotes"].keys() == {"AL30"} and excel.delta_stats()["generaciones"] == g0 + 2
        assert _fusionar(al_dia, d3) == (await ac.get("/excel/v1/snapshot")).json()
        # varios Excel en fase, todos parados en la vigente: UNA generación nueva para todos
        store.update_from_md(_sym("TX26"), _md(52.5))
        cuenta = _armados_lentos(monkeypatch)
        with ThreadPoolExecutor(8) as pool:
            res = list(pool.map(lambda _: excel._delta_entry(al_dia["seq"], al_dia["ts"]), range(8)))
        cuenta["soltar"]()
        assert cuenta["gen"] == 1 and cuenta["delta"] == 1
        assert {r[2] for r in res} == {"delta"} and all(r[0] is res[0][0] for r in res)
        assert json.loads(res[0][0])["quotes"].keys() == {"TX26"}
        assert excel.delta_stats()["generaciones"] == g0 + 3
        # el piso: pegado al armado no se arma otra (un cliente que sondea de más no multiplica los armados)
        monkeypatch.setattr(excel, "_DELTA_REFRESCO_MIN", 3600.0)
        nuevo = _fusionar(al_dia, json.loads(res[0][0]))
        store.update_from_md(_sym("TX26"), _md(52.6))
        d4 = (await ac.get(_url(nuevo))).json()
        assert d4["quotes"] == {} and excel.delta_stats()["generaciones"] == g0 + 3


async def test_una_generacion_por_ventana_y_delta_vacio_adentro(store, monkeypatch) -> None:
    monkeypatch.setattr(excel, "_MIN_BUILD_INTERVAL", 60.0)
    monkeypatch.setattr(excel, "_DELTA_REFRESCO_MIN", 3600.0)    # acá se prueba la ventana, no el refresco
    async with _client() as ac:
        base = (await ac.get("/excel/v1/snapshot")).json()
        g0 = excel.delta_stats()["generaciones"]
        store.update_from_md(_sym("GD30"), _md(73.0))          # la seq avanzó, la ventana no venció
        for _ in range(5):
            d = (await ac.get(_url(base))).json()
            # el cliente ya está en esa generación: delta vacío, misma base
            assert d["delta"] is True and d["seq"] == base["seq"] and d["quotes"] == {}
        assert excel.delta_stats()["generaciones"] == g0
        monkeypatch.setattr(excel, "_MIN_BUILD_INTERVAL", 0.0)   # venció: generación nueva, delta de verdad
        d = (await ac.get(_url(base))).json()
        assert d["quotes"].keys() == {"GD30"} and excel.delta_stats()["generaciones"] == g0 + 1


async def test_cache_de_deltas_y_registro_de_bases_acotados(store, monkeypatch) -> None:
    monkeypatch.setattr(excel, "_DELTA_BASES_MAX", 3)
    async with _client() as ac:
        bases = [(await ac.get("/excel/v1/snapshot")).json()]
        for i in range(7):                                   # 7 generaciones más = 8 bases distintas
            store.update_from_md(_sym("GD30"), {"LA": {"price": 60.0 + i}})
            bases.append(_fusionar(copy.deepcopy(bases[-1]), (await ac.get(_url(bases[-1]))).json()))
        store.update_from_md(_sym("AL30"), {"LA": {"price": 45.0}})
        _vence()
        monkeypatch.setattr(excel, "_MIN_BUILD_INTERVAL", 60.0)
        completo = None
        for b in bases:                                      # 8 Excel, cada uno parado en una base distinta
            r = await ac.get(_url(b))
            assert r.headers["x-oms-snap"] == "delta"
            completo = completo or (await ac.get("/excel/v1/snapshot")).json()
            assert _fusionar(copy.deepcopy(b), r.json()) == completo
        g = excel._cache[excel._GEN_KEY]
        assert isinstance(g, excel._Gen) and len(g.deltas) == 3
        assert len(excel._bases) <= excel._BASES_MAX and excel._bases.maxlen == excel._BASES_MAX


async def test_codes_sigue_andando_e_ignora_since(store) -> None:
    async with _client() as ac:
        base = (await ac.get("/excel/v1/snapshot")).json()
        store.update_from_md(_sym("GD30"), _md(74.0))
        r = await ac.get("/excel/v1/snapshot?codes=gd30,al30")
        d = r.json()
        assert set(d["quotes"]) == {"GD30", "AL30"} and d["extras"] == {} and d["quotes"]["GD30"]["24hs"]["last"] == 74.0
        r2 = await ac.get(_url(base) + "&codes=gd30,al30")
        assert "x-oms-snap" not in r2.headers and "delta" not in r2.json()
        assert set(r2.json()["quotes"]) == {"GD30", "AL30"}


async def test_delta_exige_token_como_el_resto(tmp_path, monkeypatch, store) -> None:
    from backend.config import settings
    from backend.services import auth

    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "app_users_path", str(tmp_path / "store.json"))
    auth.refresh()
    try:
        assert auth.ensure_bootstrapped()["created"]
        auth.create_user("mesa_delta", "clave123", "basico")
        tok = auth.set_excel_access("mesa_delta", True)
        async with _client() as ac:
            assert (await ac.get("/excel/v1/snapshot?since=1&ts=1.0")).status_code == 401
            base = (await ac.get("/excel/v1/snapshot", headers={"X-OMS-Token": tok})).json()
            store.update_from_md(_sym("GD30"), _md(75.0))
            r = await ac.get(_url(base), headers={"X-OMS-Token": tok})
            assert r.status_code == 200 and r.json()["delta"] is True
    finally:
        auth.refresh()


def test_clasificar_es_la_regla_del_snapshot_de_siempre() -> None:
    c = excel._clasificar
    assert c("MERV - XMEV - GD30 - 24hs") == ("GD30", "24hs") and c("MERV - XMEV - GD30 - CI") == ("GD30", "CI")
    assert c("DLR/DIC26") is None and c("MERV - XMEV - PESOS - 7D") is None and c("MERV - XMEV - DOLAR - 1D") is None
    assert c("I.MERVAL") == (None, "I.MERVAL")
    assert c("MERV - XMEV - GD30 - 48hs") == (None, "MERV - XMEV - GD30 - 48hs")     # plazo no estándar → extras
    assert c("ROFX - XMEV - GD30 - 24hs") == (None, "ROFX - XMEV - GD30 - 24hs")


# ── cliente: el functions.js real en Node ────────────────────────────────────
@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_cliente_fusiona_deltas_en_node() -> None:
    r = subprocess.run([shutil.which("node"), str(ROOT / "tests" / "excel_delta_harness.cjs")],
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert r.returncode in (0, 1), r.stderr
    out = json.loads(r.stdout)
    malos = {k: v for k, v in out.items() if isinstance(v, dict) and not v.get("ok")}
    assert not malos, malos
    assert out["ok"] and len([k for k in out if isinstance(out[k], dict)]) >= 17
    for caso in ("fusion", "reemplazo_entero", "caida_a_completo", "completo_periodico", "celda_streaming", "hoja_cruda"):
        assert out[caso]["ok"], caso
    # el `ts` que serializa Python vuelve del cliente como texto de JS: el mismo número
    assert [float(t) for t in out["ts_texto"]] == [1765400000.1234567, 1765400000.0, 1765400000.9999998,
                                                   1765399999.5, 1765400000.000001]


def test_sello_v29_y_el_poller_pide_por_diferencias() -> None:
    js = (ROOT / "backend" / "static" / "excel" / "functions.js").read_text(encoding="utf-8")
    assert js.split('OMS_BUILD = "')[1].startswith("v29 · 2026-12-10 (")
    build = js.split('OMS_BUILD = "')[1].split('";')[0]
    for v in ("Antes v28:", "Antes v27:", "Antes v26:", "Antes v25:"):      # conserva el historial
        assert v in build, v
    assert int(js.split('OMS_BUILD = "v')[1].split(" ")[0]) >= 29
    assert '"?since=" + base.seq + "&ts=" + encodeURIComponent(String(base.ts))' in js
    assert "function snapFusionar(base, d)" in js and "FULL_EVERY_MS" in js
    assert js.count('"X-OMS-Build": OMS_V') == 3                    # la versión sigue viajando en cada pedido
