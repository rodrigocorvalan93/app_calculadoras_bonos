"""Emisiones nuevas en el feed (30/11).

El desk cargó en especies.py los bonos de la última licitación (S16F7 / S16L7)
y en la app salían con el tag NUEVO pero sin last / bid / offer, con precio en
Matriz. La app había arrancado ANTES de que BYMA los listara: el broker rechazó
el símbolo, el rechazo fue al cache local de símbolos inválidos por 7 días y
cada arranque posterior ya ni lo pedía.

Un bono recién emitido (o por emitirse) rechazado por el broker no es un
símbolo inválido: no va al cache, se pide de a uno, se reprueba cada 30 min, y
una entrada que ya estuviera en el cache se ignora.
"""
from __future__ import annotations

import inspect
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.locale_ar import TZ_BA
from backend.services import bond_universe, estreno
from backend.services import marketdata_store as mds
from backend.services import primary_ws as pws

S24, SCI = "MERV - XMEV - S16F7 - 24hs", "MERV - XMEV - S16F7 - CI"
BONO, ZZZ = "MERV - XMEV - GD30 - 24hs", "MERV - XMEV - ZZZ - CI"


@pytest.fixture(autouse=True)
def _sin_proveedor():
    pws.set_estreno_provider(None)
    yield
    pws.set_estreno_provider(None)


# ── la lista de emisiones nuevas ─────────────────────────────────────────────
def test_codigos_y_simbolos_por_fecha_de_emision(monkeypatch):
    hoy = date(2026, 11, 30)
    objs = {
        "S16F7": SimpleNamespace(emision=date(2026, 11, 27)),            # emitido hace 3 días
        "S16L7": SimpleNamespace(emision=datetime(2026, 12, 2, 0, 0)),   # se emite pasado mañana (datetime)
        "TXNUEj": SimpleNamespace(emision=date(2026, 11, 20)),           # justo en el borde (10 días), pata j
        "VIEJO": SimpleNamespace(emision=date(2026, 11, 19)),            # 11 días: ya no
        "GD30C": SimpleNamespace(emision=date(2020, 9, 4)),
        "SINFECHA": SimpleNamespace(emision=None),
        "RARO": SimpleNamespace(emision="27/11/2026"),                   # texto: no se adivina
        "SINATTR": SimpleNamespace(),
    }
    monkeypatch.setattr(bond_universe, "_objs", objs)
    assert sorted(estreno.codigos(hoy)) == ["S16F7", "S16L7", "TXNUEj"]
    sims = estreno.simbolos(hoy)
    assert {S24, SCI, "MERV - XMEV - S16L7 - 24hs", "MERV - XMEV - S16L7 - CI"} <= sims
    assert "MERV - XMEV - TXNUE - 24hs" in sims                          # la pata calculada usa el ticker base
    assert not any("VIEJO" in s or "GD30" in s for s in sims) and len(sims) == 6
    # pandas.Timestamp (así llegan algunas fichas)
    pd = pytest.importorskip("pandas")
    monkeypatch.setattr(bond_universe, "_objs", {"X1": SimpleNamespace(emision=pd.Timestamp("2026-11-28"))})
    assert estreno.codigos(hoy) == ["X1"]


def test_sin_universo_no_dispara_la_carga(monkeypatch):
    """Se consulta desde el event loop del feed: importar especies.py son segundos."""
    monkeypatch.setattr(bond_universe, "_objs", None)
    monkeypatch.setattr(bond_universe, "ensure_loaded",
                        lambda: (_ for _ in ()).throw(AssertionError("no debe cargar el universo")))
    assert estreno.codigos() == [] and estreno.simbolos() == frozenset()


def test_universo_real_es_barato_y_bien_formado():
    import time
    bond_universe.ensure_loaded()
    estreno.simbolos()
    t = time.perf_counter()
    sims = estreno.simbolos()
    assert (time.perf_counter() - t) < 0.05
    assert isinstance(sims, frozenset) and all(s.startswith("MERV - XMEV - ") for s in sims)
    # un bono emitido hace años no es estreno
    assert "MERV - XMEV - GD30C - 24hs" not in sims


def test_main_registra_el_proveedor_antes_de_crear_el_cliente():
    import backend.main as main
    src = inspect.getsource(main)
    i, j = src.index("set_estreno_provider(_estreno.simbolos)"), src.index("    ws = get_ws_client()\n")
    assert i < j


# ── el memo del proveedor ────────────────────────────────────────────────────
def test_proveedor_memo_y_errores(monkeypatch):
    assert pws.simbolos_en_estreno() == frozenset()                       # nadie registrado
    llamadas = []

    def prov():
        llamadas.append(1)
        return [S24, SCI]

    pws.set_estreno_provider(prov)
    assert pws.simbolos_en_estreno() == {S24, SCI} and pws.simbolos_en_estreno() == {S24, SCI}
    assert len(llamadas) == 1                                             # memo: una consulta
    # vencido el memo se vuelve a preguntar; un proveedor que tira deja la lista anterior
    monkeypatch.setattr(pws, "_estreno_memo", (-1e18, pws._estreno_memo[1]))
    monkeypatch.setattr(pws, "_estreno_fn", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert pws.simbolos_en_estreno() == {S24, SCI}
    # una lista vacía (sin estrenos, o el universo todavía sin cargar) se memoiza POCO: al
    # arrancar hay cientos de rechazos seguidos y cada uno pregunta, pero a los 5 s se re-pregunta
    vacio = []
    pws.set_estreno_provider(lambda: vacio.append(1) or [])
    import time as _t
    assert pws.simbolos_en_estreno() == frozenset() and pws.simbolos_en_estreno() == frozenset()
    assert len(vacio) == 1
    # (t + 5,0) − t no da 5,0 exacto en coma flotante: con el reloj grueso de Windows las dos
    # lecturas caen en el mismo tick y la resta daba 5,000000000000114 (CI, 21/12).
    assert 0 < pws._estreno_memo[0] - _t.monotonic() <= pws._ESTRENO_TTL_VACIA_S + 1e-6
    assert pws._ESTRENO_TTL_VACIA_S < pws._ESTRENO_TTL_S
    monkeypatch.setattr(pws, "_estreno_memo", (_t.monotonic() - 1.0, frozenset()))
    assert pws.simbolos_en_estreno() == frozenset() and len(vacio) == 2


# ── el feed ──────────────────────────────────────────────────────────────────
class _FakeWS:
    def __init__(self, sent):
        self.sent = sent

    async def send(self, raw: str) -> None:
        self.sent.append([p["symbol"] for p in json.loads(raw)["products"]])


@pytest.mark.asyncio
async def test_emision_nueva_rechazada_no_va_al_cache_y_se_reprueba(tmp_path, monkeypatch):
    path = tmp_path / "rechazados.json"
    monkeypatch.setenv("PRIMARY_REJECTED_CACHE", str(path))
    hoy = date.today().isoformat()
    # el cache de la semana pasada: la app arrancó antes de que el broker listara la letra
    path.write_text(json.dumps({"broker-a.invalid": {S24: hoy, SCI: hoy, ZZZ: hoy}}), encoding="utf-8")
    pws.set_estreno_provider(lambda: [S24, SCI])
    client = pws.PrimaryWS("https://broker-a.invalid/", store=mds.MarketDataStore())
    assert client._rejected == {ZZZ}                                      # la emisión nueva no queda muda

    sent: list = []
    fixed = datetime(2026, 11, 30, 11, 0, tzinfo=TZ_BA)
    client._dia_diario = fixed.date()
    client._subscriptions.update([S24, SCI, BONO, ZZZ])
    client._connected, client._ws = True, _FakeWS(sent)
    await client._send_in_chunks(client._ws, [S24, SCI, BONO, ZZZ])
    assert sent == [[BONO], [S24], [SCI]]                                 # de a uno: su rechazo no voltea el lote
    assert client.stats()["estreno"] == sorted([S24, SCI])
    # el broker todavía no la lista: cooldown, nada al cache de 7 días
    client._recover_from_error(pws._subscribe_payload([S24]))
    assert S24 not in client._rejected and S24 in client._rechazo_diario
    assert client.stats()["rechazados_hoy"] == [S24] and client.stats()["rejected"] == 1
    await client._flush_rechazados()
    assert S24 not in json.loads(path.read_text(encoding="utf-8")).get("broker-a.invalid", {})
    sent.clear()
    await client._send_in_chunks(client._ws, [S24, SCI])
    assert sent == [[SCI]]                                                # en cooldown no se insiste
    # pasado el cooldown se vuelve a pedir sola (el día que BYMA la lista, levanta precio).
    # El de una emisión nueva es de 1 hora (pedido del desk): a los 30 min todavía no.
    assert pws.REPROBAR_ESTRENO_S == 3600.0 > pws.REPROBAR_DIARIO_S
    assert await client.reprobar_pendientes(now_fn=lambda: fixed) == []
    client._rechazo_diario[S24] -= pws.REPROBAR_DIARIO_S
    assert await client.reprobar_pendientes(now_fn=lambda: fixed) == []
    await client._send_in_chunks(client._ws, [S24])
    assert sent == [[SCI]]
    client._rechazo_diario[S24] -= pws.REPROBAR_ESTRENO_S - pws.REPROBAR_DIARIO_S
    sent.clear()
    assert await client.reprobar_pendientes(now_fn=lambda: fixed) == [S24]
    assert sent == [[S24]] and S24 not in client._rechazo_diario
    # al cambiar el día se piden de nuevo
    manana = fixed + timedelta(days=1)
    sent.clear()
    assert sorted(await client.reprobar_pendientes(now_fn=lambda: manana)) == sorted([S24, SCI])
    # pasada la ventana de estreno vuelve la regla de siempre: un rechazo es un símbolo inválido
    pws.set_estreno_provider(lambda: [])
    client._recover_from_error(pws._subscribe_payload([S24]))
    assert S24 in client._rejected
    await client.stop()
    assert S24 in json.loads(path.read_text(encoding="utf-8"))["broker-a.invalid"]


@pytest.mark.asyncio
async def test_cache_viejo_se_purga_aunque_la_lista_llegue_despues(tmp_path, monkeypatch):
    """El cliente puede crearse antes de que el universo cargue (lista vacía):
    la purga corre de nuevo en cada suscripción y en cada pasada de reprueba."""
    path = tmp_path / "rechazados.json"
    monkeypatch.setenv("PRIMARY_REJECTED_CACHE", str(path))
    hoy = date.today().isoformat()
    path.write_text(json.dumps({"broker-a.invalid": {S24: hoy, ZZZ: hoy}}), encoding="utf-8")
    client = pws.PrimaryWS("https://broker-a.invalid/", store=mds.MarketDataStore())
    assert client._rejected == {S24, ZZZ}                                 # sin lista: como siempre
    sent: list = []
    fixed = datetime(2026, 11, 30, 11, 0, tzinfo=TZ_BA)
    client._dia_diario = fixed.date()
    client._subscriptions.update([S24, BONO, ZZZ])
    client._connected, client._ws = True, _FakeWS(sent)
    await client._send_in_chunks(client._ws, [S24, BONO, ZZZ])
    assert sent == [[BONO]]
    # (a) llega la lista con el proceso arriba y conectado: la pasada de reprueba la saca del cache y la pide
    pws.set_estreno_provider(lambda: [S24])
    sent.clear()
    assert await client.reprobar_pendientes(now_fn=lambda: fixed) == [S24]
    assert sent == [[S24]] and client._rejected == {ZZZ}
    assert await client.reprobar_pendientes(now_fn=lambda: fixed) == []   # una sola vez
    await client._flush_rechazados()
    assert set(json.loads(path.read_text(encoding="utf-8"))["broker-a.invalid"]) == {ZZZ}
    # (b) fuera de la ventana horaria queda pendiente y sale en la primera pasada en ventana
    client._rejected.add(S24)
    client._rejected_fecha[S24] = hoy
    sent.clear()
    assert await client.reprobar_pendientes(now_fn=lambda: fixed.replace(hour=22)) == []
    assert sent == [] and S24 not in client._rejected
    assert await client.reprobar_pendientes(now_fn=lambda: fixed) == [S24]
    # (c) y la suscripción al conectar también purga
    client._rejected.add(S24)
    client._rejected_fecha[S24] = hoy
    sent.clear()
    await client._send_in_chunks(client._ws, [S24, BONO, ZZZ])
    assert sent == [[BONO], [S24]] and client._rejected == {ZZZ}
    await client.stop()


@pytest.mark.asyncio
async def test_sin_proveedor_todo_sigue_igual(tmp_path, monkeypatch):
    path = tmp_path / "rechazados.json"
    monkeypatch.setenv("PRIMARY_REJECTED_CACHE", str(path))
    client = pws.PrimaryWS("https://broker-a.invalid/", store=mds.MarketDataStore())
    sent: list = []
    client._connected, client._ws = True, _FakeWS(sent)
    await client._send_in_chunks(client._ws, [S24, BONO])
    assert sent == [[BONO, S24]]                                          # en lote, como cualquier bono
    client._recover_from_error(pws._subscribe_payload([S24]))
    assert S24 in client._rejected and client.stats()["estreno"] == []
    await client.stop()
