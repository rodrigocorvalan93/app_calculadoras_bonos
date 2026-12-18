"""YAS · calculadora de celdas editables (16/12).

Pedido del desk, con la calculadora de 1816 de referencia: en vez del
selector de modo, una celda por magnitud (precio dirty, precio clean,
paridad, TIREA, TNA, margen); se escribe en cualquiera y las demás se
recalculan. Además: poder cambiar el CER / UVA / dólar con que se valúa,
el ticket al centavo y el «monto a gastar» (importe → nominales).

Qué se fija acá:
- los modos nuevos de `compute_metrics` (`dirty`, `clean`, `paridad`) son
  ida y vuelta exacta con la TIR, en una muestra de cada curva;
- `idx_override` (CER / UVA de la liquidación a mano): mismo índice = mismo
  precio bit a bit, +1 % de índice = +1 % de precio, las fichas PROYECTADO
  lo ignoran, y un CER sin dato para la liquidación valúa con el índice a
  mano;
- el ticket al centavo (principal + interés = importe exacto, medio centavo
  para arriba) y el importe → nominales;
- el caso de la captura de 1816 (SNEAO, liq. 17/12/2026, A3500 1.622, precio
  82.500): importe 825.000.000,00 · principal 777.859.791,78 · interés
  corrido 47.140.208,22 · clean 91.512,92 · paridad 57,86 %;
- el contrato HTTP de la pantalla (`u=pct`, `#yas-cells`, `sim=importe`,
  eco de lo tipeado) y que el contrato de siempre (sin `u`) no cambió;
- la lógica del formulario en el navegador (`yas_celdas_harness.cjs`).
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import shutil
import subprocess
import time
from decimal import Decimal
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

import rentafija
from backend.locale_ar import parse_ar_num
from backend.routes import yas as ryas
from backend.services import bond_universe, curves, pricing

ROOT = Path(__file__).resolve().parents[1]


def _client():
    from backend.main import app
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def _cells(html: str) -> dict:
    m = re.search(r'<script type="application/json" id="yas-cells">(.*?)</script>', html, re.S)
    assert m, "la respuesta no trae #yas-cells"
    return json.loads(m.group(1))


def _num(txt: str) -> float:
    v = parse_ar_num(txt)
    assert v is not None, txt
    return v


def _muestra() -> list[str]:
    """Un bono de cada curva (los que hoy valúan) + una ficha que cotiza CLEAN."""
    bond_universe.ensure_loaded()
    vistos: list[str] = []
    for codes in curves.build_curve_codes().values():
        for c in codes[:1]:
            if c not in vistos:
                vistos.append(c)
    clean = next((c for c in bond_universe.all_codes()
                  if str(pricing.bond_meta(c).get("quote_price_cnv")).upper() == "CLEAN"
                  and pricing.compute_metrics(c, "tir", 0.09)["error"] is None), None)
    if clean and clean not in vistos:
        vistos.append(clean)
    return vistos


def _con_ajuste(ajuste: str) -> str:
    """Primer bono vivo con ese `ajuste_sobre_capital` (se elige de la ficha:
    un ticker fijo vence y el test muere solo)."""
    bond_universe.ensure_loaded()
    for c in bond_universe.all_codes():
        if pricing.bond_meta(c).get("ajuste_sobre_capital") == ajuste:
            if pricing.compute_metrics(c, "tir", 0.08)["error"] is None:
                return c
    pytest.skip(f"sin bonos {ajuste} que valúen hoy")


def _cortar_serie(monkeypatch, clave: str, serie) -> None:
    """Reemplaza una serie de `rentafija.inputs` por el test y olvida lo que
    estaba memoizado con la anterior (huella de índices con TTL de 2 s + memo
    de flujos): sin eso el cálculo siguiente sale del memo."""
    monkeypatch.setitem(rentafija.inputs, clave, serie)
    pricing._index_val_cache.clear()
    pricing._flujos_cache.clear()


@pytest.fixture(autouse=True)
def _memos_limpios_al_salir():
    yield
    pricing._index_val_cache.clear()
    pricing._flujos_cache.clear()


# ── Motor: modos nuevos ──────────────────────────────────────────────────


def test_dirty_clean_y_paridad_son_ida_y_vuelta_con_la_tir() -> None:
    probados = 0
    for code in _muestra():
        base = pricing.compute_metrics(code, "tir", 0.11)
        if base["error"]:
            continue
        probados += 1
        for mode, valor in (("dirty", base["precio_pct"]),
                            ("clean", base["precio_clean_pct"]),
                            ("paridad", base["paridad"])):
            m = pricing.compute_metrics(code, mode, valor)
            assert m["error"] is None, (code, mode, m["error"])
            assert m["precio"] == pytest.approx(base["precio"], rel=1e-10), (code, mode)
            assert m["precio_clean_pct"] == pytest.approx(base["precio_clean_pct"], rel=1e-9), (code, mode)
            assert m["paridad"] == pytest.approx(base["paridad"], rel=1e-10), (code, mode)
            assert m["tirea"] == pytest.approx(0.11, abs=2e-6), (code, mode)
    assert probados >= 8, probados


def test_el_modo_precio_de_siempre_es_la_celda_de_la_convencion_de_la_ficha() -> None:
    """`precio` = cotización de la ficha: en una DIRTY es la celda dirty (bit a
    bit) y en una CLEAN la celda clean."""
    for code in _muestra():
        quote = str(pricing.bond_meta(code).get("quote_price_cnv")).upper()
        base = pricing.compute_metrics(code, "tir", 0.11)
        if base["error"]:
            continue
        if quote == "CLEAN":
            v = base["precio_clean_pct"]
            a = pricing.compute_metrics(code, "precio", v)
            b = pricing.compute_metrics(code, "clean", v)
            assert a["tirea"] == pytest.approx(b["tirea"], abs=1e-9), code
        else:
            v = base["precio_pct"]
            a = pricing.compute_metrics(code, "precio", v)
            b = pricing.compute_metrics(code, "dirty", v)
            assert a["tirea"] == b["tirea"] and a["precio"] == b["precio"], code


def test_paridad_es_precio_sobre_valor_tecnico_y_rechaza_lo_que_no_es_precio() -> None:
    code = _muestra()[0]
    m = pricing.compute_metrics(code, "paridad", 0.60)
    assert m["error"] is None
    assert m["paridad"] == pytest.approx(0.60, rel=1e-12)
    assert m["precio"] == pytest.approx(0.60 * m["valor_tecnico"], rel=1e-12)
    for mode, v in (("paridad", 0.0), ("dirty", -5.0), ("paridad", float("nan"))):
        assert pricing.compute_metrics(code, mode, v)["error"], (mode, v)


# ── Motor: CER / UVA de la liquidación a mano ────────────────────────────


@pytest.mark.parametrize("ajuste", ["CER", "UVA"])
def test_indice_a_mano_mismo_valor_mismo_precio_y_un_uno_por_ciento(ajuste: str) -> None:
    code = _con_ajuste(ajuste)
    base = pricing.compute_metrics(code, "tir", 0.08)
    ia = base["index_applied"]
    assert ia["kind"] == ajuste and ia["editable"] and ia["param"] == "idx" and not ia["custom"]
    indice = ia["value"]
    # el mismo índice que usa la app → el mismo precio, bit a bit
    igual = pricing.compute_metrics(code, "tir", 0.08, idx_override=indice)
    assert igual["precio"] == base["precio"] and igual["valor_tecnico"] == base["valor_tecnico"]
    assert igual["idx_custom"] and igual["index_applied"]["custom"]
    assert igual["index_applied"]["auto"] == pytest.approx(indice)
    # +1 % de índice: los flujos por cobrar valen 1 % más (a la misma TIR real)
    mas = pricing.compute_metrics(code, "tir", 0.08, idx_override=indice * 1.01)
    assert mas["precio"] == pytest.approx(base["precio"] * 1.01, rel=1e-9)
    assert mas["valor_tecnico"] == pytest.approx(base["valor_tecnico"] * 1.01, rel=1e-9)
    assert mas["index_applied"]["value"] == pytest.approx(indice * 1.01)
    # y al revés: al mismo precio, la TIR real sube
    al_precio = pricing.compute_metrics(code, "dirty", base["precio_pct"], idx_override=indice * 1.01)
    assert al_precio["tirea"] > base["tirea"]
    # la copia no contamina: el cálculo siguiente sin override es el de antes
    otra = pricing.compute_metrics(code, "tir", 0.08)
    assert otra["precio"] == base["precio"] and not otra["idx_custom"]
    # un valor que no es un índice no se aplica
    for malo in (0.0, -3.0, float("nan")):
        m = pricing.compute_metrics(code, "tir", 0.08, idx_override=malo)
        assert m["precio"] == base["precio"] and not m["idx_custom"], malo


def test_indice_a_mano_no_toca_proyectados_ni_bonos_sin_indice() -> None:
    for ajuste in ("CER PROYECTADO", "UVA PROYECTADO"):
        code = _con_ajuste(ajuste)
        base = pricing.compute_metrics(code, "tir", 0.08)
        m = pricing.compute_metrics(code, "tir", 0.08, idx_override=base["index_applied"]["value"] * 2)
        assert m["precio"] == base["precio"] and not m["idx_custom"], code
        assert m["index_applied"]["editable"] is False and not m["index_applied"]["custom"]
    lecap = curves.build_curve_codes()["lecap"][0]
    base = pricing.compute_metrics(lecap, "tir", 0.30)
    m = pricing.compute_metrics(lecap, "tir", 0.30, idx_override=999.0)
    assert m["precio"] == base["precio"] and not m["idx_custom"]


def test_cer_sin_dato_para_la_liquidacion_valua_con_el_indice_a_mano(monkeypatch) -> None:
    """Si la serie del BCRA quedó atrás, un CER no valúa (KeyError de
    rentafija). Con el CER de la liquidación a mano, sí."""
    code = _con_ajuste("CER")
    ok = pricing.compute_metrics(code, "tir", 0.08)
    cer = rentafija.inputs["CER"]
    f_liq = ok["index_applied"]["fecha"]
    _cortar_serie(monkeypatch, "CER", cer[cer.index < f_liq])
    sin = pricing.compute_metrics(code, "tir", 0.08)
    assert sin["error"] and "KeyError" in sin["error"]
    con = pricing.compute_metrics(code, "tir", 0.08, idx_override=ok["index_applied"]["value"])
    assert con["error"] is None
    assert con["precio"] == pytest.approx(ok["precio"], rel=1e-12)
    # el mensaje que ve el usuario dice qué falta y cómo seguir
    legible = ryas._error_legible(sin, pricing.bond_meta(code))["error"]
    assert legible.startswith(f"Falta el CER del {f_liq:%d/%m/%Y}") and "Valores para la valuación" in legible
    assert ryas._error_legible({"error": "otra cosa"}, {})["error"] == "otra cosa"


def test_contexto_de_valuacion_sin_precio() -> None:
    code = _con_ajuste("A3500")
    ctx = pricing.contexto_valuacion(code)
    assert ctx["index_applied"]["kind"] == "FX" and ctx["index_applied"]["param"] == "fx"
    assert ctx["valor_tecnico"] > 0 and ctx["tna_convention_label"]
    con = pricing.contexto_valuacion(code, fx_override=2000.0)
    assert con["index_applied"]["custom"] and con["index_applied"]["value"] == 2000.0
    assert con["valor_tecnico"] > ctx["valor_tecnico"]
    assert pricing.contexto_valuacion("NOEXISTE") == {}
    assert pricing.contexto_valuacion(code, settle="99/99/9999") == {}


# ── Ticket al centavo ────────────────────────────────────────────────────


def test_ticket_al_centavo_suma_exacto_y_redondea_comercial() -> None:
    # medio centavo: 50 × 0,7063 = 35,315 → 35,32 (el float daba 35,31)
    t = pricing.ticket_rows({"precio": 0.7063, "intereses_corridos": 0.0}, 50)
    assert t["monto_total"] == 35.32 and t["principal"] == 35.32 and t["interes"] == 0.0
    # principal + interés = importe, exacto, en precios con muchos decimales
    for i in range(400):
        precio = 0.31 + i * 0.0137911
        ic = 0.001 + (i % 17) * 0.00091237
        vn = 1 + i * 7919
        t = pricing.ticket_rows({"precio": precio, "intereses_corridos": ic}, vn)
        monto, prin, inte = (Decimal(repr(t[k])) for k in ("monto_total", "principal", "interes"))
        assert prin + inte == monto, (precio, ic, vn)
        assert monto == monto.quantize(Decimal("0.01")) and inte == inte.quantize(Decimal("0.01"))
        assert abs(float(monto) - vn * precio) <= 0.005 + 1e-9
    # sin precio: como siempre, NaN
    t = pricing.ticket_rows({"precio": float("nan"), "intereses_corridos": float("nan")}, 1000)
    assert math.isnan(t["monto_total"]) and math.isnan(t["principal"]) and t["vn_ticket"] == 1000


def test_importe_a_gastar_da_los_nominales_que_entran() -> None:
    m = {"precio": 825.0, "intereses_corridos": 47.140208219178085}
    t = pricing.ticket_rows(m, importe=1_000_000)
    assert t["vn_ticket"] == 1212 and t["monto_total"] == 999_900.0 and t["resto"] == 100.0
    assert t["importe_objetivo"] == 1_000_000.0
    assert Decimal(repr(t["principal"])) + Decimal(repr(t["interes"])) == Decimal(repr(t["monto_total"]))
    justo = pricing.ticket_rows(m, importe=825_000_000)
    assert justo["vn_ticket"] == 1_000_000 and justo["resto"] == 0.0
    poco = pricing.ticket_rows(m, importe=100)
    assert poco["vn_ticket"] == 0 and poco["monto_total"] == 0.0 and poco["resto"] == 100.0
    # nunca se pasa del importe, y un nominal más ya no entra
    for imp in (1.0, 999.99, 123_456.78, 5_000_000_000.0):
        t = pricing.ticket_rows({"precio": 0.706333, "intereses_corridos": 0.01}, importe=imp)
        assert 0 <= t["resto"] < 0.706333 + 0.01 and t["monto_total"] <= imp


def test_caso_de_la_captura_de_1816_al_centavo(monkeypatch) -> None:
    """SNEAO en 1816: liquidación 17/12/2026, A3 spot 1.622, precio dirty
    82.500 → importe 825.000.000,00 · principal 777.859.791,78 · interés
    corrido 47.140.208,22 · precio clean 91.512,92 · paridad 57,86 % ·
    duración 1,84. La TEA de 1816 es 43,45 % y la nuestra 43,43 %: 1816
    devenga los dos últimos cupones hasta el día hábil de pago y la ficha
    los tiene en la fecha nominal (por eso la TIREA va con un rango)."""
    bond_universe.ensure_loaded()
    if "SNEAO" not in bond_universe.all_codes():
        pytest.skip("SNEAO ya no está en el universo")
    # La serie del A3500 se corta donde estaba el día de la captura: los
    # cupones por cobrar ajustan por el dólar a mano, aunque el backup del
    # BCRA siga creciendo.
    a = rentafija.inputs["a3500"]
    _cortar_serie(monkeypatch, "a3500", a[a.index <= dt.date(2026, 11, 12)])
    m = pricing.compute_metrics("SNEAO", "dirty", 82_500.0, settle="17/12/2026",
                                fx_override=1622.0, sens=True)
    assert m["error"] is None, m["error"]
    t = pricing.ticket_rows(m, 1_000_000)
    assert t["monto_total"] == 825_000_000.00
    assert t["principal"] == 777_859_791.78
    assert t["interes"] == 47_140_208.22
    assert round(m["precio_clean_pct"], 2) == 91_512.92
    assert round(m["paridad"] * 100, 2) == 57.86
    assert round(m["duration"], 2) == 1.84
    assert 0.4340 < m["tirea"] < 0.4347
    assert m["tna_convention_label"].startswith("90/360")
    # y al revés: gastar 825 millones compra el millón de nominales, sin resto
    inv = pricing.ticket_rows(m, importe=825_000_000)
    assert inv["vn_ticket"] == 1_000_000 and inv["resto"] == 0.0
    # con el dólar de la app (sin el 1.622) el interés corrido es otro
    sin = pricing.compute_metrics("SNEAO", "dirty", 82_500.0, settle="17/12/2026")
    assert sin["intereses_corridos"] != m["intereses_corridos"]


# ── Ruta: lo que entra y lo que vuelve ───────────────────────────────────


def test_entrada_en_porcentaje_y_contrato_de_siempre() -> None:
    assert ryas._entrada("tir", "43,45", "", "pct") == ("tir", 0.4345, "ok")       # exacto, no 0.43450000000000005
    assert ryas._entrada("paridad", "57,86", "", "pct") == ("paridad", 0.5786, "ok")
    assert ryas._entrada("tir", "0,4345", "") == ("tir", 0.4345, "ok")              # sin u: decimal
    assert ryas._entrada("dirty", "82.500", "", "pct") == ("dirty", 82500.0, "ok")  # un precio no se divide
    # el crudo del autofill sólo vale en celdas de precio
    assert ryas._entrada("clean", "96,1235", "96.123456", "pct")[1] == 96.123456
    assert ryas._entrada("tir", "96,1235", "96.123456", "pct")[1] == pytest.approx(0.961235)
    assert ryas._entrada("tir", "", "", "pct")[1:] == (None, "vacio")
    assert ryas._entrada("tir", "abc", "", "pct")[1:] == (None, "invalido")
    assert ryas._entrada("", "10", "")[0] == "precio"


def test_texto_prolijo_vuelve_a_parsear_al_mismo_numero() -> None:
    casos = {82500: "82.500", 43.45: "43,45", 1622.0: "1.622", 0.5: "0,5", 1234567.891: "1.234.567,891",
             -12.5: "-12,5", 100.0: "100", 1e-7: "0,0000001"}
    for v, txt in casos.items():
        assert ryas._canon(v) == txt, v
    for i in range(500):
        v = round((i * 7919.137 + 0.013) / (1 + i % 13), i % 7)
        assert parse_ar_num(ryas._canon(v)) == v, v
    assert ryas._canon(float("nan")) == "" and ryas._canon("x") == "" and ryas._canon(None) == ""
    # una tasa fuera de escala no llena la celda con 22 dígitos
    assert ryas._pct_txt(1.8e19) == "" and ryas._pct_txt(float("inf")) == "" and ryas._pct_txt(0.4345) == "43,4500"


@pytest.mark.asyncio
async def test_recompute_devuelve_las_celdas_y_coincide_con_el_motor() -> None:
    code = _con_ajuste("A3500")
    settle = pricing.settlement_date_str("24hs")
    async with _client() as ac:
        r = await ac.post("/yas/recompute", data={"code": code, "mode": "tir", "value": "12,5", "u": "pct",
                                                  "nominales": "250.000", "plazo": "24hs", "sim": "nominales"})
        assert r.status_code == 200
        j = _cells(r.text)
        m = pricing.compute_metrics(code, "tir", 0.125, settle=settle, sens=True)
        t = pricing.ticket_rows(m, 250_000)
        assert j["estado"] == "ok" and j["mode"] == "tir"
        assert _num(j["c"]["dirty"]) == pytest.approx(m["precio_pct"], abs=5e-5)
        assert _num(j["c"]["clean"]) == pytest.approx(m["precio_clean_pct"], abs=5e-5)
        assert _num(j["c"]["paridad"]) == pytest.approx(m["paridad"] * 100, abs=5e-5)
        assert _num(j["c"]["tir"]) == pytest.approx(12.5, abs=5e-5)
        assert _num(j["c"]["tna"]) == pytest.approx(m["tna"] * 100, abs=5e-5)
        assert j["c"]["margen"] == "" and j["has_margen"] is False
        assert _num(j["sim"]["importe"]) == t["monto_total"]
        assert _num(j["sim"]["principal"]) == t["principal"] and _num(j["sim"]["interes"]) == t["interes"]
        assert j["sim"]["nominales"] == "250.000" and j["sim"]["nota"] == ""
        assert j["val"]["kind"] == "FX" and j["val"]["param"] == "fx" and j["val"]["editable"] and not j["val"]["custom"]
        assert j["eco"] == {"value": ["12,5", "12,5"], "nominales": ["250.000", "250.000"]}
        assert "TIREA a mano" in r.text                                   # la línea de ayuda (OOB)
        # el contrato de siempre (sin u): la tasa en decimal da lo mismo
        viejo = await ac.post("/yas/recompute", data={"code": code, "mode": "tir", "value": "0,125",
                                                      "nominales": "250.000", "plazo": "24hs"})
        assert _cells(viejo.text)["c"] == j["c"]
        assert "efectiva anual" in viejo.text and "TIREA a mano" not in viejo.text

        # precio dirty → mismas celdas (ida y vuelta por HTTP), y el texto que
        # tipeó el usuario vuelve con separador de miles
        dirty_txt = f"{m['precio_pct']:.6f}".replace(".", ",")
        r2 = await ac.post("/yas/recompute", data={"code": code, "mode": "dirty", "value": dirty_txt, "u": "pct",
                                                   "plazo": "24hs"})
        j2 = _cells(r2.text)
        assert _num(j2["c"]["tir"]) == pytest.approx(12.5, abs=2e-3)
        assert j2["eco"]["value"][0] == dirty_txt and parse_ar_num(j2["eco"]["value"][1]) == parse_ar_num(dirty_txt)
        # paridad en %: 60 = 60 %
        r3 = await ac.post("/yas/recompute", data={"code": code, "mode": "paridad", "value": "60", "u": "pct",
                                                   "plazo": "24hs"})
        j3 = _cells(r3.text)
        mp = pricing.compute_metrics(code, "paridad", 0.60, settle=settle)
        assert _num(j3["c"]["dirty"]) == pytest.approx(mp["precio_pct"], abs=5e-5)
        assert _num(j3["c"]["tir"]) == pytest.approx(mp["tirea"] * 100, abs=5e-5)
        assert "Paridad" in r3.text and "ingresado" in r3.text


@pytest.mark.asyncio
async def test_recompute_importe_a_gastar_y_valores_de_valuacion() -> None:
    code = _con_ajuste("A3500")
    settle = pricing.settlement_date_str("24hs")
    base = {"code": code, "mode": "tir", "value": "12,5", "u": "pct", "plazo": "24hs"}
    async with _client() as ac:
        # importe → nominales enteros, con lo que sobra
        r = await ac.post("/yas/recompute", data={**base, "sim": "importe", "importe": "1000000", "nominales": "7"})
        j = _cells(r.text)
        m = pricing.compute_metrics(code, "tir", 0.125, settle=settle)
        t = pricing.ticket_rows(m, importe=1_000_000)
        assert _num(j["sim"]["nominales"]) == t["vn_ticket"] and float(t["vn_ticket"]).is_integer()
        assert _num(j["sim"]["importe"]) == t["monto_total"] <= 1_000_000
        assert j["eco"]["importe"] == ["1000000", "1.000.000,00"] and "nominales" not in j["eco"]
        assert "Entran" in j["sim"]["nota"]
        assert "Importe a gastar" in r.text and "Nominales que entran" in r.text
        # sin sim=importe el importe no manda (aunque viaje el campo)
        r = await ac.post("/yas/recompute", data={**base, "importe": "1000000", "nominales": "7"})
        assert _cells(r.text)["sim"]["nominales"] == "7"

        # dólar a mano: sube el valor técnico y la celda queda marcada
        fx = m["index_applied"]["value"]
        r = await ac.post("/yas/recompute", data={**base, "fx_override": f"{fx * 1.05:.4f}".replace(".", ",")})
        j = _cells(r.text)
        assert j["val"]["custom"] and j["val"]["sub"].startswith("la app usaría")
        assert _num(j["c"]["dirty"]) > m["precio_pct"]
        assert "fx" in j["eco"]

        # CER a mano por HTTP
        cer = _con_ajuste("CER")
        mc = pricing.compute_metrics(cer, "tir", 0.08, settle=settle)
        ind = mc["index_applied"]["value"]
        r = await ac.post("/yas/recompute", data={"code": cer, "mode": "tir", "value": "8", "u": "pct",
                                                  "plazo": "24hs", "idx_override": repr(ind * 1.01)})
        j = _cells(r.text)
        assert j["val"]["kind"] == "CER" and j["val"]["param"] == "idx" and j["val"]["custom"]
        assert _num(j["c"]["dirty"]) == pytest.approx(mc["precio_pct"] * 1.01, rel=1e-6)

        # floater: celda de margen y tasa a mano
        tamar = curves.build_curve_codes()["corp_tamar"][0]
        r = await ac.post("/yas/recompute", data={"code": tamar, "mode": "margen", "value": "5", "u": "pct",
                                                  "plazo": "24hs"})
        j = _cells(r.text)
        assert j["has_margen"] and j["index"] in ("TAMAR", "BADLAR")
        assert _num(j["c"]["margen"]) == pytest.approx(5.0, abs=1e-3)
        assert j["val"]["kind"] == "BENCH" and j["val"]["param"] == "bench"
        r = await ac.post("/yas/recompute", data={"code": tamar, "mode": "margen", "value": "5", "u": "pct",
                                                  "plazo": "24hs", "bench_override": "30"})
        j2 = _cells(r.text)
        assert j2["val"]["custom"] and _num(j2["c"]["tna"]) == pytest.approx(35.0, abs=1e-3)


@pytest.mark.asyncio
async def test_recompute_vacio_invalido_y_error_legible(monkeypatch) -> None:
    code = _con_ajuste("A3500")
    async with _client() as ac:
        r = await ac.post("/yas/recompute", data={"code": code, "mode": "tir", "value": "", "u": "pct", "plazo": "24hs"})
        j = _cells(r.text)
        assert j["estado"] == "vacio" and all(v == "" for v in j["c"].values())
        assert j["val"]["kind"] == "FX" and j["val"]["txt"]            # el bloque de valuación igual se llena
        assert j["tna_label"] and "empty-state" in r.text and "alert-error" not in r.text
        r = await ac.post("/yas/recompute", data={"code": code, "mode": "tir", "value": "abc", "u": "pct", "plazo": "24hs"})
        assert _cells(r.text)["estado"] == "invalido" and "is-invalid" in r.text
        # CER sin dato: el aviso dice qué falta y el bloque queda editable
        cer = _con_ajuste("CER")
        serie = rentafija.inputs["CER"]
        f_liq = pricing.compute_metrics(cer, "tir", 0.08)["index_applied"]["fecha"]
        _cortar_serie(monkeypatch, "CER", serie[serie.index < f_liq])
        r = await ac.post("/yas/recompute", data={"code": cer, "mode": "tir", "value": "8", "u": "pct", "plazo": "24hs"})
        j = _cells(r.text)
        assert j["estado"] == "error" and "Falta el CER del" in r.text and "KeyError" not in r.text
        assert j["val"] == {"kind": "CER", "param": "idx", "titulo": "CER de la liquidación", "txt": "",
                            "sub": "sin dato para esa liquidación · escribilo para valuar",
                            "custom": False, "editable": True}
        r = await ac.post("/yas/recompute", data={"code": cer, "mode": "tir", "value": "8", "u": "pct",
                                                  "plazo": "24hs", "idx_override": "900"})
        j = _cells(r.text)
        assert j["estado"] == "ok" and j["c"]["dirty"] and j["val"]["custom"]


@pytest.mark.asyncio
async def test_pagina_sin_selector_de_modo_y_con_las_celdas() -> None:
    from backend.services import marketdata_store as mds, symbols as syms
    code = curves.build_curve_codes()["lecap"][0]
    mds.get_store().update_from_md(syms.md_symbol(code, "24hs"), {"LA": {"price": 96.123456, "size": 10}})
    async with _client() as ac:
        pg = await ac.get(f"/yas?code={code}")
        html = pg.text
        assert pg.status_code == 200
        assert 'name="mode"' in html and "<select name=\"mode\"" not in html and 'x-model="mode"' not in html
        for k in ryas.CELDAS:
            assert f'data-cell="{k}"' in html, k
        assert 'name="mode" value="dirty"' in html and 'name="u" value="pct"' in html
        assert 'name="value" value="96,1235"' in html and 'name="value_raw" value="96.123456"' in html
        for campo in ("fx_override", "idx_override", "bench_override", "nominales", "importe", "sim"):
            assert f'name="{campo}"' in html, campo
        assert "Valores para la valuación" in html and "Datos de operación" in html and "Simulación de operación" in html
        assert 'hx-trigger="yas-calc, load"' in html
        # ficha que cotiza CLEAN: arranca mandando la celda clean
        clean = next(c for c in bond_universe.all_codes()
                     if str(pricing.bond_meta(c).get("quote_price_cnv")).upper() == "CLEAN")
        pg = await ac.get(f"/yas?code={clean}")
        assert 'name="mode" value="clean"' in pg.text
        snap = (await ac.get(f"/market/snapshot/{clean}")).json()
        assert snap["quote"] == "CLEAN"
        assert (await ac.get(f"/market/snapshot/{code}")).json()["quote"] == "DIRTY"
        # «en uso»: la celda de precio de la ficha con el último de mercado
        r = await ac.get("/yas/market", params={"code": code, "plazo": "24hs", "mode": "dirty",
                                                "value": "96,1235", "value_raw": "96.123456"})
        assert "en uso" in r.text
        r = await ac.get("/yas/market", params={"code": code, "plazo": "24hs", "mode": "clean", "value": "96,1235"})
        assert "en uso" not in r.text


@pytest.mark.asyncio
async def test_total_return_con_la_tasa_de_salida_en_porcentaje() -> None:
    code = curves.build_curve_codes()["lecap"][0]
    async with _client() as ac:
        nuevo = await ac.post("/yas/tr", data={"code": code, "mode": "tir", "value": "30", "u": "pct",
                                               "plazo": "24hs", "tasa_salida": "28"})
        viejo = await ac.post("/yas/tr", data={"code": code, "mode": "tir", "value": "0,30",
                                               "plazo": "24hs", "tasa_salida": "0,28"})
        assert nuevo.status_code == 200 and "TR período" in nuevo.text
        limpio = lambda t: re.sub(r'value="[^"]*"', "", t)             # noqa: E731 — el form repite lo tipeado
        assert limpio(nuevo.text) == limpio(viejo.text)


@pytest.mark.asyncio
async def test_recompute_de_la_pantalla_nueva_sigue_rapido() -> None:
    code = _con_ajuste("A3500")
    data = {"code": code, "mode": "dirty", "value": "100", "u": "pct", "nominales": "1000000",
            "plazo": "24hs", "sim": "nominales"}
    async with _client() as ac:
        await ac.post("/yas/recompute", data=data)
        t0 = time.perf_counter()
        for i in range(30):
            await ac.post("/yas/recompute", data={**data, "value": f"{100 + i * 0.01:.2f}".replace(".", ",")})
        ms = (time.perf_counter() - t0) * 1000 / 30
        assert ms < 50, ms


# ── El formulario en el navegador (lógica de Alpine, en Node) ────────────


# ── revisión del 17/12 (cinco casos reproducidos antes de corregir) ───────────
def test_ticket_con_cantidades_absurdas_no_revienta() -> None:
    """Un nominal o un importe de 1e30 (tecla trabada, pegado de otra celda)
    tiraba `decimal.InvalidOperation` → 500 en YAS y en el add-in. Ahora el
    ticket queda sin monto."""
    m = pricing.compute_metrics(_con_ajuste("A3500"), "tir", 0.125)
    for nom in (1e30, float("9" * 28), 1e300):
        t = pricing.ticket_rows(m, nominales=nom)
        assert t["monto_total"] != t["monto_total"] and t["principal"] != t["principal"]
    t = pricing.ticket_rows(m, importe=1e30)
    assert t["monto_total"] != t["monto_total"]
    t = pricing.ticket_rows(m, importe=1e300)
    assert t["monto_total"] != t["monto_total"]
    # lo normal sigue al centavo
    t = pricing.ticket_rows(m, nominales=1_000_000)
    assert round(t["principal"] + t["interes"], 2) == t["monto_total"] > 0


def test_dolar_a_mano_en_cero_o_negativo_no_se_aplica() -> None:
    """Antes un dólar a mano en 0 o negativo entraba a los flujos (precio cero
    o negativo) mientras el CER / UVA en 0 se ignoraba: una sola regla."""
    code = _con_ajuste("A3500")
    base = pricing.compute_metrics(code, "tir", 0.125)
    for malo in (0.0, -10.0, float("nan"), float("inf")):
        m = pricing.compute_metrics(code, "tir", 0.125, fx_override=malo)
        assert m["precio_pct"] == base["precio_pct"] and not m["index_applied"].get("custom"), malo
    m = pricing.compute_metrics(code, "tir", 0.125, fx_override=base["index_applied"]["value"] * 1.01)
    assert m["index_applied"]["custom"] is True
    assert m["precio_pct"] == pytest.approx(base["precio_pct"] * 1.01, rel=1e-9)


@pytest.mark.asyncio
async def test_recompute_valores_a_mano_que_no_valen_se_avisan() -> None:
    cer, dlk = _con_ajuste("CER"), _con_ajuste("A3500")
    async with _client() as ac:
        async def pedir(code, **d):
            r = await ac.post("/yas/recompute", data={"code": code, "u": "pct", "mode": "tir", "value": "12,5",
                                                      "nominales": "1000000", **d})
            assert r.status_code == 200
            return _cells(r.text)
        b_cer, b_dlk = await pedir(cer), await pedir(dlk)
        for campo, code, b in (("idx_override", cer, b_cer), ("fx_override", dlk, b_dlk)):
            for malo in ("0", "-10", "abc"):
                j = await pedir(code, **{campo: malo})
                v = j["val"]
                assert v["rechazado"] is True and v["custom"] is False, (campo, malo)
                assert v["sub"] == f"No vale (tiene que ser un número mayor que cero). Se usa {b['val']['txt']}."
                assert v["txt"] == b["val"]["txt"] and j["c"]["dirty"] == b["c"]["dirty"]     # valuó con el de la app
                assert not any(k in j["eco"] for k in ("idx", "fx"))                           # no se "emprolija"
        # un valor que sí vale no lleva la marca
        assert "rechazado" not in (await pedir(dlk, fx_override="1622"))["val"]
        # la tasa (TNA %) puede ser 0, no negativa
        floater = _floater()
        if floater:
            assert "rechazado" not in (await pedir(floater, bench_override="0"))["val"]
            v = (await pedir(floater, bench_override="-1"))["val"]
            assert v["rechazado"] is True and "cero o más" in v["sub"]


def _floater() -> str | None:
    bond_universe.ensure_loaded()
    for code in bond_universe.all_codes():
        m = pricing.bond_meta(code) or {}
        if m.get("tipo_tasa_interes") == "VARIABLE" and str(m.get("index") or "").upper() in ("TAMAR", "BADLAR") \
                and not pricing.compute_metrics(code, "tir", 0.3).get("error"):
            return code
    return None


@pytest.mark.asyncio
async def test_recompute_error_de_calculo_no_vacia_el_bloque_de_valuacion() -> None:
    """Precio 0 o negativo en un CER: el cálculo falla pero el índice de la
    liquidación está. El bloque decía «sin dato para esa liquidación»."""
    cer = _con_ajuste("CER")
    async with _client() as ac:
        ok = _cells((await ac.post("/yas/recompute", data={"code": cer, "u": "pct", "mode": "tir",
                                                           "value": "12,5", "nominales": "1000"})).text)
        for malo in ("0", "-5"):
            j = _cells((await ac.post("/yas/recompute", data={"code": cer, "u": "pct", "mode": "dirty",
                                                              "value": malo, "nominales": "1000"})).text)
            assert j["estado"] == "error"
            assert j["val"]["txt"] == ok["val"]["txt"] != "" and j["val"]["sub"] == ok["val"]["sub"]
            assert "sin dato" not in j["val"]["sub"]


@pytest.mark.asyncio
async def test_recompute_sin_cantidad_valida_no_inventa_un_millon() -> None:
    """Celdas: nominales vacíos / 0 / negativos / texto, o un importe que no
    vale, dejan la simulación vacía (antes se calculaba con 1.000.000, o con
    los nominales anteriores, mientras la celda decía otra cosa). El contrato
    de siempre conserva su default."""
    code = _con_ajuste("A3500")
    base = {"code": code, "u": "pct", "mode": "tir", "value": "12,5"}
    vacia = {"nominales": "", "importe": "", "principal": "", "interes": "", "nota": ""}
    async with _client() as ac:
        for nom in ("0", "", "-5", "abc"):
            r = await ac.post("/yas/recompute", data={**base, "nominales": nom})
            j = _cells(r.text)
            assert r.status_code == 200 and j["estado"] == "ok" and j["sim"] == vacia, nom
            assert "nominales" not in j["eco"] and j["c"]["dirty"] != ""          # las tasas y el precio sí
        for imp in ("0", "", "abc", "-3"):
            j = _cells((await ac.post("/yas/recompute", data={**base, "nominales": "500", "sim": "importe",
                                                              "importe": imp})).text)
            assert j["sim"] == vacia, imp
        for campo in ("nominales", "importe"):
            d = {**base, "nominales": "500", campo: "1e30"}
            if campo == "importe":
                d["sim"] = "importe"
            r = await ac.post("/yas/recompute", data=d)
            j = _cells(r.text)
            assert r.status_code == 200 and j["sim"] == {**vacia, "nota": "Cantidad fuera de escala."}, campo
            assert campo not in j["eco"]
        # contrato de siempre (sin u): sin cantidad, 1.000.000
        r = await ac.post("/yas/recompute", data={"code": code, "mode": "tir", "value": "0,125"})
        assert r.status_code == 200 and "1.000.000" in r.text


def test_indice_a_mano_avisa_cuando_el_proximo_cupon_ya_tiene_su_indice() -> None:
    """En las ~10 ruedas antes de un pago el próximo cupón de un CER ya tiene
    su índice publicado: el valor a mano no lo toca (ni al valor técnico) y el
    precio se mueve menos que el índice. Tiene que decirlo."""
    bond_universe.ensure_loaded()
    vistos = {True: 0, False: 0}
    for code in bond_universe.all_codes():
        meta = pricing.bond_meta(code) or {}
        if str(meta.get("ajuste_sobre_capital") or "").upper() != "CER":
            continue
        b = pricing.compute_metrics(code, "tir", 0.08)
        if b.get("error") or not math.isfinite(b.get("precio_pct", float("nan"))):
            continue
        idx = b["index_applied"]["value"]
        m = pricing.compute_metrics(code, "tir", 0.08, idx_override=idx * 1.01)
        ia = m["index_applied"]
        assert ia["custom"] is True and "prox_publicado" in ia, code
        # lo que dice la marca es lo que pasa con el valor técnico
        obj = pricing._bond_obj_copy(code)
        obj.generate_cashflows(None)
        obj.calcula_intereses_corridos(None, _flujos_generados=True)
        publicado = rentafija.n_dias_laborales(obj.proximo_cupon, int(obj.dias_lag_ajuste)) in rentafija.inputs["CER"].index
        assert ia["prox_publicado"] is bool(publicado), code
        vt = m["valor_tecnico"] / b["valor_tecnico"]
        if ia["prox_publicado"]:
            assert vt == pytest.approx(1.0, abs=1e-12), code
            assert m["precio_pct"] / b["precio_pct"] < 1.01 - 1e-9, code
        else:
            assert vt == pytest.approx(1.01, rel=1e-9), code
            assert m["precio_pct"] / b["precio_pct"] == pytest.approx(1.01, rel=1e-9), code
        vistos[bool(ia["prox_publicado"])] += 1
        sub = ryas._val_bloque(ia)["sub"]
        assert ("ya tiene su CER publicado" in sub) is bool(ia["prox_publicado"]), code
    assert vistos[False] > 0                      # el caso común está cubierto; el otro depende del día
    # sin valor a mano no se calcula nada de más
    assert "prox_publicado" not in pricing.compute_metrics(_con_ajuste("CER"), "tir", 0.08)["index_applied"]


@pytest.mark.asyncio
async def test_formulario_de_celdas_en_node(tmp_path) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("sin node")
    from backend.services import marketdata_store as mds, symbols as syms
    code = _con_ajuste("A3500")
    # último de mercado = el precio que rinde 12,5 % (una TIR sana para las celdas)
    last = round(pricing.compute_metrics(code, "tir", 0.125)["precio_pct"], 2)
    txt, crudo = ryas._fmt_input(last), repr(float(last))
    mds.get_store().update_from_md(syms.md_symbol(code, "24hs"), {"LA": {"price": last, "size": 10}})
    base = {"code": code, "u": "pct", "plazo": "24hs", "nominales": "1000000"}
    async with _client() as ac:
        pg = await ac.get(f"/yas?code={code}")
        m = re.search(r"<script>\s*(function yasForm\(\).*?)</script>", pg.text, re.S)
        assert m, "la página no trae yasForm()"
        payloads = {
            "ok_dirty": _cells((await ac.post("/yas/recompute", data={**base, "mode": "dirty", "value": txt,
                                                                     "value_raw": crudo})).text),
            "ok_tir": _cells((await ac.post("/yas/recompute", data={**base, "mode": "tir", "value": "30"})).text),
            "ok_importe": _cells((await ac.post("/yas/recompute", data={**base, "mode": "dirty", "value": txt,
                                                                       "sim": "importe", "importe": "1000000"})).text),
            "invalido": _cells((await ac.post("/yas/recompute", data={**base, "mode": "tir", "value": "abc"})).text),
            "rechazado": _cells((await ac.post("/yas/recompute", data={**base, "mode": "dirty", "value": txt,
                                                                      "fx_override": "0"})).text),
            "importe_cero": _cells((await ac.post("/yas/recompute", data={**base, "mode": "dirty", "value": txt,
                                                                         "sim": "importe", "importe": "0"})).text),
            "nominales_cero": _cells((await ac.post("/yas/recompute", data={**base, "mode": "dirty", "value": txt,
                                                                           "nominales": "0"})).text),
        }
    js = tmp_path / "yas_form.js"
    js.write_text(m.group(1), encoding="utf-8")
    pj = tmp_path / "payloads.json"
    pj.write_text(json.dumps(payloads), encoding="utf-8")
    # encoding explícito: en Windows `text=True` decodifica con cp1252 y rompe
    # los acentos del JSON que imprime Node (utf-8).
    res = subprocess.run([node, str(ROOT / "tests" / "yas_celdas_harness.cjs"), str(js), str(pj)],
                         capture_output=True, encoding="utf-8", timeout=60)
    assert res.returncode == 0, res.stderr
    o = json.loads(res.stdout)
    ok = payloads["ok_dirty"]

    # arranca con el último de mercado en la celda de precio de la ficha
    assert o["inicio"]["drv"] == "dirty" and o["inicio"]["c"]["dirty"] == txt and o["inicio"]["valueRaw"] == crudo
    # una respuesta llena las otras cinco y NO toca la que manda
    assert o["aplicar"]["c"]["dirty"] == txt
    for k in ("clean", "paridad", "tir", "tna"):
        assert o["aplicar"]["c"][k] == ok["c"][k] != "", k
    assert o["aplicar"]["importe"] == ok["sim"]["importe"]
    assert o["aplicar"]["sim"]["principal"] == ok["sim"]["principal"]
    assert o["aplicar"]["val"]["txt"] == ok["val"]["txt"] and o["aplicar"]["val"]["custom"] is False
    assert o["aplicar"]["info"]["tna_label"] == ok["tna_label"]
    # escribir en la TIREA: pasa a mandar, se olvida el crudo, pide UN cálculo
    assert o["edit"]["drv"] == "tir" and o["edit"]["valueRaw"] == "" and o["edit"]["pedidos"] == ["yas-calc"]
    assert o["edit"]["esperas"] and max(o["edit"]["esperas"]) <= 200          # respiro corto mientras se tipea
    assert o["edit_resp"]["c"]["tir"] == "30" and o["edit_resp"]["c"]["dirty"] == payloads["ok_tir"]["c"]["dirty"]
    # eco: nunca mientras la celda tiene el foco; después sí; no si cambió
    assert o["eco"] == {"conFoco": "82500", "sinFoco": "82.500", "cambio": "825"}
    assert o["eco_sim"] == {"nominales": "2.500.000", "importe": "1.000.000,00"}
    # valor de valuación: viaja sólo a mano, en SU campo, y no se arrastra de bono
    assert o["val"]["antes"] == ["", "", ""] and o["val"]["param"] == "fx"
    assert o["val"]["despues"] == {"fx": "1622", "idx": "", "bench": ""}
    assert o["val"]["conservado"] == {"txt": "1622", "custom": True, "sub": "la app usaría X"}
    assert o["val"]["trasCambio"] == {"custom": False, "ov": ""}
    # simulación
    imp = payloads["ok_importe"]["sim"]
    # (el importe tipeado vuelve emprolijado: la celda no tenía el foco)
    assert o["sim_importe"] == {"nominales": imp["nominales"], "importe": "1.000.000,00", "nota": imp["nota"]}
    assert o["sim_nominales"] == {"nominales": "500", "importe": ok["sim"]["importe"]}
    # margen que deja de aplicar → vuelve a mandar el precio
    assert o["margen"]["drv"] == "dirty"
    # inválido: se vacían los resultados, queda lo tipeado y el bloque de valuación
    assert o["invalido"]["estado"] == "invalido" and o["invalido"]["c"]["tir"] == "abc"
    assert all(o["invalido"]["c"][k] == "" for k in ("dirty", "clean", "paridad", "tna"))
    assert o["invalido"]["importe"] == "" and o["invalido"]["val"] == ok["val"]["txt"]
    # autofill
    assert o["autofill_clean"]["drv"] == "clean" and o["autofill_clean"]["c"]["clean"] == "96,1235"
    assert o["autofill_clean"]["c"]["tir"] == "" and o["autofill_clean"]["valueRaw"] == "96.123456"
    assert o["autofill_clean"]["pedidos"] == 1
    assert o["autofill_sin_precio"] == {"drv": "dirty", "valueRaw": "",
                                        "c": {k: "" for k in ("dirty", "clean", "paridad", "tir", "tna", "margen")}}
    # sin tipo de cambio el server manda last_native vacío: el último crudo en
    # pesos NO entra a la ficha en dólares (18/12); sin el campo, vale el crudo
    assert o["autofill_sin_fx"] == {"drv": "dirty", "valueRaw": "",
                                    "c": {k: "" for k in ("dirty", "clean", "paridad", "tir", "tna", "margen")}}
    assert o["autofill_sin_campo"]["c"]["dirty"] == "96,5" and o["autofill_sin_campo"]["valueRaw"] == "96.5"
    assert o["fmt"] == ["70,6333", "100", "0,14", "82500"]
    # valor de valuación rechazado: queda el texto, sin «a mano», con el motivo, y sigue viajando
    rch = payloads["rechazado"]["val"]
    assert rch["rechazado"] is True and rch["custom"] is False and rch["sub"].startswith("No vale")
    assert o["rechazado"] == {"txt": "0", "custom": True, "rechazado": True, "sub": rch["sub"], "ov": "0"}
    assert o["rechazado_corregido"] == {"custom": True, "rechazado": False}
    assert o["rechazado_ajeno"] == {"custom": False, "rechazado": False, "txt": rch["txt"]}
    # simulación sin cantidad válida: nada de números de una cuenta anterior
    assert o["sim_importe_cero"]["antes"] == imp["nominales"] != ""
    assert o["sim_importe_cero"] == {"antes": imp["nominales"], "nominales": "", "importe": "0", "principal": ""}
    assert o["sim_nominales_cero"] == {"nominales": "0", "importe": "", "principal": ""}
    # cambio de bono: celdas vacías al instante; lo tipeado mientras llega el precio manda
    car = o["autofill_carrera"]
    assert all(v == "" for v in car["alCambiar"]["c"].values()) and car["alCambiar"]["valueRaw"] == ""
    assert car["drv"] == "tir" and car["c"]["tir"] == "30" and car["c"]["dirty"] == "" and car["valueRaw"] == ""
    assert car["pedidos"] == 1                               # sólo el cálculo de lo que tipeó
