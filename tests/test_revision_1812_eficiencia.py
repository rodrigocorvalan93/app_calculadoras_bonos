"""Revisión de eficiencia del 18/12 — lo que no vuelve.

- la colección periódica del GC vuelve a congelar (una pausa de 46-142 ms cada
  5 minutos con el GIL tomado) y hace una completa por día fuera de rueda;
- Escenario / Total Return leen los flujos del memo de pricing (mismos números
  que `Bono.calcula_total_return`, 4,3 → 0,9 ms por bono);
- el warmup calienta también la TIR al cierre que cada fila pide;
- el guardado del store no copia cada snapshot bajo el lock y escribe el JSON
  por tramos;
- el cuadro de todas las curvas se arma fuera del event loop.
(La versión del snapshot de MAE está en test_fuente_externa.)
"""
from __future__ import annotations

import gc
import inspect
import json
import threading
from datetime import datetime, timedelta

import httpx
import pytest

from backend.services import bond_universe, curves, gc_fondo, marketdata_store as mds, pricing
from backend.services import store_persist, symbols as syms, total_return as tr, warmup


def _settle():
    s = pricing.settlement_date_str("24hs")
    return s, datetime.strptime(s, "%d/%m/%Y").date()


# ── GC de fondo ──────────────────────────────────────────────────────────────


def test_gc_de_fondo_recolecta_y_vuelve_a_congelar() -> None:
    import weakref

    class _Nodo:
        pass

    try:
        gc.unfreeze()
        vivos = [[i] for i in range(5000)]               # objetos vivos, sin congelar
        sin_congelar = len(gc.get_objects())
        assert sin_congelar > 5000
        r = gc_fondo.recolectar(completa=False)
        assert r["completa"] is False and r["ms"] >= 0 and r["congelados"] >= 5000
        # la vuelta siguiente sólo ve lo alocado desde el freeze, no todo otra vez
        assert len(gc.get_objects()) < sin_congelar / 5
        # basura CÍCLICA entre objetos ya congelados: una vuelta común no la ve,
        # la completa del día (descongelar → recolectar → congelar) sí
        n = _Nodo()
        n.yo = n
        ref = weakref.ref(n)
        gc.freeze()
        del n
        gc_fondo.recolectar(completa=False)
        assert ref() is not None
        r2 = gc_fondo.recolectar(completa=True)
        assert ref() is None and r2["completa"] is True and r2["liberados"] >= 1
        assert gc.get_freeze_count() >= 5000 and gc_fondo.estado()["completa"] is True
        del vivos
    finally:
        gc.unfreeze()


def test_gc_completa_una_vez_por_dia_y_fuera_de_rueda(monkeypatch) -> None:
    monkeypatch.setattr(gc_fondo, "_ultima_completa", 1000.0)
    casi_un_dia = 1000.0 + gc_fondo.COMPLETA_CADA_S
    assert gc_fondo.toca_completa(ahora=casi_un_dia + 1, hora=3) is True
    assert gc_fondo.toca_completa(ahora=casi_un_dia + 1, hora=21) is True
    assert gc_fondo.toca_completa(ahora=casi_un_dia + 1, hora=11) is False     # en rueda, nunca
    assert gc_fondo.toca_completa(ahora=casi_un_dia + 1, hora=gc_fondo.HORA_HASTA - 1) is False
    assert gc_fondo.toca_completa(ahora=casi_un_dia - 60, hora=3) is False     # todavía no pasó un día
    try:
        gc_fondo.recolectar(completa=True)
        assert gc_fondo.toca_completa(hora=3) is False                         # recién hecha
    finally:
        gc.unfreeze()


def test_el_saver_del_store_usa_la_coleccion_que_vuelve_a_congelar() -> None:
    import backend.main as main

    src = inspect.getsource(main)
    assert "run_in_executor(None, gc_fondo.recolectar)" in src
    assert "run_in_executor(None, gc.collect)" not in src


# ── Total return desde el memo de flujos ─────────────────────────────────────


def _muestra(n_por_curva: int = 3):
    vistos, out = set(), []
    for _k, codes in curves.build_curve_codes().items():
        for c in list(codes)[:n_por_curva]:
            if c not in vistos:
                vistos.add(c)
                out.append(c)
    return out


def test_total_return_del_memo_es_igual_al_de_rentafija(monkeypatch) -> None:
    """Bit a bit: carry, total return real y precio objetivo, en una muestra de
    cada curva (CER, dólar linked y floaters incluidos) a tres plazos."""
    bond_universe.ensure_loaded()
    settle, sd = _settle()
    rapido = tr._tr_desde_memo
    comparados = 0
    for dias in (30, 180, 720):
        terminal = (sd + timedelta(days=dias)).strftime("%d/%m/%Y")
        for code in _muestra():
            a = tr._bond_tr_base(code, 0.09, 0.11, terminal, settle, None, want_duration=False)
            monkeypatch.setattr(tr, "_tr_desde_memo", lambda *x, **k: None)     # el camino de siempre
            b = tr._bond_tr_base(code, 0.09, 0.11, terminal, settle, None, want_duration=False)
            monkeypatch.setattr(tr, "_tr_desde_memo", rapido)
            assert (a is None) == (b is None), (code, dias)
            if a is None:
                continue
            assert a == b, (code, dias)
            comparados += 1
    assert comparados >= 60


def test_total_return_no_regenera_los_flujos_si_hay_memo(monkeypatch) -> None:
    bond_universe.ensure_loaded()
    settle, sd = _settle()
    terminal = (sd + timedelta(days=90)).strftime("%d/%m/%Y")
    code = next(c for c in _muestra(2)
                if tr._bond_tr_base(c, 0.09, 0.11, terminal, settle, None, want_duration=False) is not None)
    import rentafija

    llamadas = {"tr": 0, "gen": 0}
    orig_tr, orig_gen = rentafija.Bono.calcula_total_return, rentafija.Bono.generate_cashflows

    def cuenta_tr(self, *a, **k):
        llamadas["tr"] += 1
        return orig_tr(self, *a, **k)

    def cuenta_gen(self, *a, **k):
        llamadas["gen"] += 1
        return orig_gen(self, *a, **k)

    monkeypatch.setattr(rentafija.Bono, "calcula_total_return", cuenta_tr)
    monkeypatch.setattr(rentafija.Bono, "generate_cashflows", cuenta_gen)
    assert tr._bond_tr_base(code, 0.10, 0.12, terminal, settle, None, want_duration=False) is not None
    assert llamadas == {"tr": 0, "gen": 0}                 # flujos del memo: ni una generación
    # el memo de flujos compartido no se toca: una TIR posterior da lo de siempre
    m1 = pricing.compute_metrics(code, "tir", 0.10, settle=settle, include_cashflows=False)
    pricing._flujos_cache.clear()
    m2 = pricing.compute_metrics(code, "tir", 0.10, settle=settle, include_cashflows=False)
    assert m1["precio"] == m2["precio"] and m1["duration"] == m2["duration"]


# ── Warmup: también la TIR al cierre ─────────────────────────────────────────


def test_warmup_calienta_tambien_el_cierre(monkeypatch) -> None:
    bond_universe.ensure_loaded()
    monkeypatch.setattr(warmup, "_GIL_YIELD_S", 0.0)
    settle, _ = _settle()
    code = next(c for c in curves.build_curve_codes().get("lecap", [])
                if not pricing.compute_metrics(c, "precio", 101.337, settle=settle, include_cashflows=False).get("error"))
    st = mds.get_store()
    st.update_from_md(syms.md_symbol(code, "24hs"), {"LA": {"price": 101.337, "size": 10, "date": 0},
                                                     "CL": {"price": 100.913},
                                                     "BI": [{"price": 101.211, "size": 1}],
                                                     "OF": [{"price": 101.489, "size": 1}]})
    assert warmup._warm_code(code, "24hs", settle) is True
    calculos = []
    orig = pricing.compute_metrics
    monkeypatch.setattr(pricing, "compute_metrics", lambda *a, **k: calculos.append(a) or orig(*a, **k))
    for px in (101.337, 100.913, 101.211, 101.489):       # último, CIERRE y puntas: todo caliente
        assert pricing.metrics_for_market_price(code, px, settle) is not None
    assert calculos == []


# ── Guardado del store ───────────────────────────────────────────────────────


def test_el_guardado_del_store_por_tramos_da_el_mismo_contenido(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("MARKET_SNAPSHOT_PATH", str(tmp_path / "snap.json"))
    st = mds.get_store()
    for i in range(250):                                    # varios tramos de 100
        st.update_from_md(f"MERV - XMEV - TRAMO{i:03d}ñ - 24hs",
                          {"LA": {"price": 100 + i / 7, "size": i, "date": 0}, "CL": {"price": 99.5},
                           "BI": [{"price": 99 + i / 9, "size": 10}], "OF": [{"price": 101.0, "size": 5}]})
    esperado = st.to_persist()
    assert store_persist.save() is True
    j = json.loads((tmp_path / "snap.json").read_text(encoding="utf-8"))
    assert isinstance(j["saved_at"], float) and j["symbols"] == json.loads(json.dumps(esperado))
    assert len(j["symbols"]) >= 250
    # el lock se toma sólo para listar: no hay una copia por símbolo adentro
    src = inspect.getsource(mds.MarketDataStore.to_persist)
    assert "list(self._data.items())" in src and "copy.copy" not in src.split('"""')[2]


def test_un_snapshot_publicado_ya_lleva_su_seq() -> None:
    """Se lee sin lock: la seq se pone ANTES de publicar el snapshot."""
    src = inspect.getsource(mds.MarketDataStore.update_from_md)
    assert src.index("snap.seq = self._updates") < src.index("self._data[symbol] = snap")
    st = mds.get_store()
    s = st.update_from_md("MERV - XMEV - SEQTEST - 24hs", {"LA": {"price": 1.0, "size": 1, "date": 0}})
    assert st.get("MERV - XMEV - SEQTEST - 24hs") is s and s.seq == st.seq()


# ── Cuadro de todas las curvas: fuera del event loop ─────────────────────────


@pytest.mark.asyncio
async def test_graficos_multi_se_arma_en_el_pool(monkeypatch) -> None:
    from backend.main import create_app
    from backend.routes import curves as cr

    bond_universe.ensure_loaded()
    st = mds.get_store()
    for i, c in enumerate(curves.build_curve_codes().get("lecap", [])):
        st.update_from_md(syms.md_symbol(c, "24hs"), {"LA": {"price": 100.0 + i, "size": 10}, "CL": {"price": 99.5 + i}})
    hilos = []
    orig = cr._multi_cerrar
    monkeypatch.setattr(cr, "_multi_cerrar", lambda curvas: hilos.append(threading.current_thread().name) or orig(curvas))
    del_loop = threading.current_thread().name
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/graficos/multi", params={"dmax": "97"})      # parámetros propios: sin cache
    assert r.status_code == 200 and "curvas" in r.json()
    assert hilos and all(h != del_loop and h.startswith("curve-rows") for h in hilos)
