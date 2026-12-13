"""Diseño de Portafolio — cartera teórica (sólo superuser, 13/12).

El desk arma una cartera en una tabla: bonos por código o por nombre,
acciones / CEDEARs y colocaciones a devengamiento (plazo fijo, caución,
cheque, pagaré). Cada línea se dimensiona por PESO, por VN o por MONTO; la
app levanta el precio y devuelve valuación, TIR y duration del flujo
combinado (el mismo motor de Posiciones · Cashflow combinado,
`services.cashflow_fondo`), riesgo, cashflow y composición.

Acá va lo que NO depende del mercado ni de la web: sanear lo que manda el
navegador, dimensionar, el flujo de una colocación, los shocks de tasa, las
exposiciones y la concentración. Resolver cada línea contra el universo y los
precios vive en `routes.portafolio` (reusa las filas de Curvas y la
clasificación de Posiciones).

**Tamaño de cada línea.** Una línea trae una sola de las tres medidas (la
última que tocó el usuario) y las otras dos salen de ahí:

    monto = VN × precio unitario en la moneda base
    peso  = monto ÷ total de la cartera

El total es el patrimonio si el usuario lo cargó. Sin patrimonio: la suma de
los montos si ninguna línea va por peso; si hay líneas por peso y otras por
monto / VN, el total que hace cerrar las cuentas (fijos ÷ (1 − Σ pesos)); y
con todas por peso, base 100. Lo que el patrimonio tiene y no está asignado es
liquidez sin asignar (negativa = la cartera pide más que el patrimonio).

**Colocaciones a devengamiento** (por 1 de VN, en su moneda, ACT/365, interés
simple, desde la liquidación):

    cheque / pagaré   VN = lo que se cobra al vencimiento
                      precio = 1 ÷ (1 + TNA × días ÷ 365)
    plazo fijo /      VN = capital colocado
    caución           cobra capital × (1 + TNA × plazo ÷ 365)
                      precio = 1 + TNA × días devengados ÷ 365  (1 si arranca hoy)

El cobro va el día hábil siguiente si el vencimiento cae en feriado o fin de
semana, y la TIR es la efectiva anual hasta ese cobro, igual que un bono.
"""
from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

BASES = ("ARS", "USB", "USD")
BASE_TXT = {"ARS": "pesos", "USB": "dólar MEP", "USD": "dólar cable"}
UNIDADES = ("pct", "vn", "monto")
SINT = {"pf": "Plazo fijo", "cau": "Caución", "chq": "Cheque", "pag": "Pagaré"}
# m = activo de mercado (bono / acción por código o nombre) · otro = monto suelto sin flujos
TIPOS_K = ("m",) + tuple(SINT) + ("otro",)
MAX_LINEAS = 300
MAX_TEXTO = 80

# Riesgo de tasa: en qué "curva" está cada línea con flujos
BUCKETS: Tuple[Tuple[str, str, str], ...] = (
    ("ars_fija", "Pesos tasa fija", "Letras y bonos en pesos a tasa fija, plazos fijos, cauciones, cheques y pagarés en pesos"),
    ("ars_var", "Pesos tasa variable", "TAMAR / BADLAR: se revalúan como si el cupón no se ajustara, así que la sensibilidad está sobreestimada"),
    ("cer", "CER / UVA", "Tasa real: el shock es sobre la TIR real"),
    ("dlk", "Dólar linked", "Ajustan por el dólar oficial (A3500)"),
    ("usd", "Dólar", "Hard dollar: pagan en dólar MEP o cable"),
)
BUCKET_TXT = {k: t for k, t, _ in BUCKETS}
SHOCKS_BPS = (-200, -100, -50, 50, 100, 200)
SALTO = 0.10


class PortafolioError(ValueError):
    """Error apto para mostrarle al usuario."""


# ── sanear lo que manda el navegador ─────────────────────────────────────────
def _num(x: Any, positivo: bool = True) -> Optional[float]:
    from backend.locale_ar import parse_ar_num
    if x is None or isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        v = float(x)
        if not math.isfinite(v):
            return None
    else:
        v = parse_ar_num(str(x)[:40])
        if v is None:
            return None
    if positivo and not (v > 0):
        return None
    return v


def _fecha(x: Any) -> Optional[date]:
    if isinstance(x, datetime):
        return x.date()
    if isinstance(x, date):
        return x
    s = str(x or "").strip()[:10]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            d = datetime.strptime(s, fmt).date()
        except ValueError:
            continue
        return d if 1990 <= d.year <= 2200 else None
    return None


def _txt(x: Any, n: int = MAX_TEXTO) -> str:
    """Texto de una línea, de un renglón y sin caracteres de control."""
    s = "".join(ch if ch.isprintable() else " " for ch in str(x or ""))
    return " ".join(s.split())[:n]


def normalizar(raw: Any) -> Dict[str, Any]:
    """Lo que manda el navegador → una cartera limpia. Nunca confía en tipos
    ni en tamaños; una línea vacía se conserva (el resultado va por posición)."""
    if not isinstance(raw, dict):
        raise PortafolioError("La cartera no tiene el formato esperado.")
    lineas_raw = raw.get("lineas")
    if lineas_raw is None:
        lineas_raw = []
    if not isinstance(lineas_raw, list):
        raise PortafolioError("La cartera no tiene el formato esperado.")
    if len(lineas_raw) > MAX_LINEAS:
        raise PortafolioError(f"La cartera tiene más de {MAX_LINEAS} líneas.")
    lineas: List[Dict[str, Any]] = []
    for l in lineas_raw:
        if not isinstance(l, dict):
            l = {}
        k = l.get("k") if l.get("k") in TIPOS_K else "m"
        u = l.get("u") if l.get("u") in UNIDADES else "pct"
        lineas.append({
            "k": k,
            "code": _txt(l.get("code"), 40),
            "nombre": _txt(l.get("nombre")),
            # categoría de un monto suelto que viene de las tenencias de un fondo (Liquidez, FCI…)
            "cat": _txt(l.get("cat"), 40),
            "u": u,
            "x": _num(l.get("x")),
            "px": _num(l.get("px")),
            "mon": l.get("mon") if l.get("mon") in BASES else "ARS",
            "vto": _fecha(l.get("vto")),
            "ini": _fecha(l.get("ini")),
            "tna": _num(l.get("tna"), positivo=False),
        })
    base = raw.get("base") if raw.get("base") in BASES else "ARS"
    plazo = "CI" if str(raw.get("plazo") or "").upper().startswith("CI") else "24hs"
    return {"nombre": _txt(raw.get("nombre")), "base": base, "plazo": plazo, "pn": _num(raw.get("pn")),
            "ccl": _num(raw.get("ccl")), "mep": _num(raw.get("mep")), "lineas": lineas}


def a_json(spec: Dict[str, Any]) -> Dict[str, Any]:
    """La cartera limpia lista para guardar / devolver al navegador (fechas ISO)."""
    out = dict(spec)
    out["lineas"] = [dict(l, vto=l["vto"].isoformat() if l.get("vto") else "",
                          ini=l["ini"].isoformat() if l.get("ini") else "") for l in spec.get("lineas") or []]
    return out


def linea_vacia(l: Dict[str, Any]) -> bool:
    if l["k"] == "m":
        return not l["code"]
    if l["k"] == "otro":
        return not l["nombre"] and l["x"] is None
    return l["vto"] is None and l["tna"] is None and l["x"] is None


# ── colocaciones a devengamiento ─────────────────────────────────────────────
def _habil(d: date) -> date:
    try:
        from dias_habiles import siguiente_dia_habil_ar
        h = siguiente_dia_habil_ar(d)
        return h if isinstance(h, date) else d
    except Exception:  # noqa: BLE001 — sin calendario: la fecha tal cual
        return d


def sintetico(k: str, mon: str, vto: Optional[date], tna: Optional[float], settle: date,
              ini: Optional[date] = None) -> Dict[str, Any]:
    """Flujo por 1 de VN de una colocación (ver el docstring del módulo).
    Devuelve `{error}` o `{fl, pu, tir, pago, dias, final}`; `fl` tiene la
    forma de `cashflow_fondo.flujos_ficha`."""
    if k not in SINT:
        return {"error": "tipo de colocación desconocido"}
    if vto is None:
        return {"error": "falta el vencimiento"}
    if tna is None:
        return {"error": "falta la tasa"}
    if not (-50.0 <= tna <= 5000.0):
        return {"error": "tasa fuera de rango"}
    dias_vto = (vto - settle).days
    if dias_vto <= 0:
        return {"error": "vence antes de la liquidación (probá con contado inmediato)"}
    pago = _habil(vto)
    dias = (pago - settle).days
    r = tna / 100.0
    if k in ("chq", "pag"):
        den = 1.0 + r * dias_vto / 365.0
        if den <= 0:
            return {"error": "tasa fuera de rango"}
        pu, renta, amort = 1.0 / den, 0.0, 1.0
    else:
        ini = ini if (ini is not None and ini <= settle) else settle
        plazo = (vto - ini).days
        renta, amort = r * plazo / 365.0, 1.0
        pu = 1.0 + r * (settle - ini).days / 365.0
        if pu <= 0 or renta + amort <= 0:
            return {"error": "tasa fuera de rango"}
    final = renta + amort
    try:
        tir = (final / pu) ** (365.0 / dias) - 1.0
    except (OverflowError, ZeroDivisionError):
        return {"error": "tasa fuera de rango"}
    if not math.isfinite(tir):
        return {"error": "tasa fuera de rango"}
    o = np.array([pago.toordinal()], dtype=np.int64)
    rb, ab = np.array([renta], dtype=float), np.array([amort], dtype=float)
    fl = {"error": None, "moneda": mon, "kind": "", "fin": None, "indice": "", "pago": o, "cupon": o,
          "rb": rb, "ab": ab, "rp": rb, "ap": ab, "fuera": np.zeros(1, dtype=bool)}
    return {"error": None, "fl": fl, "pu": pu, "tir": tir, "pago": pago, "dias": dias, "final": final}


# ── medidas de una línea ─────────────────────────────────────────────────────
def medidas_linea(fl: Dict[str, Any], y: Optional[float], settle: date) -> Dict[str, Any]:
    """Duration de Macaulay, modificada, convexidad y average life de UNA
    línea a su TIR (las mismas definiciones que `cashflow_fondo.medidas`),
    más el valor presente por 1 de VN."""
    out: Dict[str, Any] = {"pv": None, "dur": None, "md": None, "conv": None, "al": None}
    if fl is None or not len(fl["pago"]):
        return out
    t = np.maximum((fl["pago"] - settle.toordinal()).astype(float) / 365.0, 0.0)
    k = float(np.sum(fl["ab"]))
    if k > 0:
        out["al"] = float(np.sum(t * fl["ab"]) / k)
    if y is None or not math.isfinite(y) or y <= -0.99:
        return out
    pv = (fl["rb"] + fl["ab"]) * np.power(1.0 + y, -t)
    p = float(np.sum(pv))
    if p > 0:
        d = float(np.sum(t * pv) / p)
        out.update(pv=p, dur=d, md=d / (1.0 + y), conv=float(np.sum(t * (t + 1.0) * pv) / (p * (1.0 + y) ** 2)))
    return out


# ── tamaño: peso / VN / monto ────────────────────────────────────────────────
def dimensionar(lineas: List[Dict[str, Any]], pn: Optional[float]) -> Dict[str, Any]:
    """Completa en cada línea `monto` (moneda base), `vn` y `peso`. Lee `u`,
    `x` y `pu` (precio unitario en la moneda base; None si no hay precio o
    tipo de cambio). Ver el docstring del módulo para las reglas."""
    fijos = 0.0
    pct_sum = 0.0
    hay_pct = False
    for l in lineas:
        l["monto"] = l["vn"] = l["peso"] = None
        x, u, pu = l.get("x"), l.get("u"), l.get("pu")
        if x is None or not (x > 0):
            continue
        if u == "monto":
            l["monto"] = float(x)
        elif u == "vn":
            l["vn"] = float(x)
            l["monto"] = float(x) * pu if pu else None
        else:
            hay_pct = True
            pct_sum += float(x)
        if u != "pct" and l["monto"]:
            fijos += l["monto"]
    base100 = False
    aviso = ""
    if pn and pn > 0:
        total: Optional[float] = float(pn)
    elif not hay_pct:
        total = fijos if fijos > 0 else None
    elif fijos <= 0:
        total, base100 = 100.0, True
    elif pct_sum < 100.0 - 1e-9:
        total = fijos / (1.0 - pct_sum / 100.0)
    else:
        total = None
        aviso = ("Los pesos suman 100 % o más y además hay líneas por monto o VN: "
                 "cargá el patrimonio para poder calcular los montos.")
    invertido = 0.0
    for l in lineas:
        x, u, pu = l.get("x"), l.get("u"), l.get("pu")
        if x is None or not (x > 0):
            continue
        if u == "pct" and total:
            l["monto"] = float(x) / 100.0 * total
        if l["monto"] is not None:
            invertido += l["monto"]
            if l["vn"] is None and pu:
                l["vn"] = l["monto"] / pu
            if total:
                l["peso"] = l["monto"] / total
    liquidez = (total - invertido) if total else None
    if liquidez is not None and abs(liquidez) < 1e-9 * max(total or 1.0, 1.0):
        liquidez = 0.0
    return {"total": total, "invertido": invertido, "liquidez": liquidez, "base100": base100,
            "con_pn": bool(pn and pn > 0), "pct_sum": pct_sum if hay_pct else None, "aviso": aviso}


# ── riesgo de tasa: revaluación exacta ───────────────────────────────────────
def shocks(items: List[Dict[str, Any]], settle: date, denom: Optional[float],
           bps: Tuple[int, ...] = SHOCKS_BPS) -> Dict[str, Any]:
    """Movimiento paralelo de la TIR de cada línea, con REVALUACIÓN EXACTA
    (cada flujo descontado a su TIR + el shock), no la aproximación por
    duration. `items`: `{fl, vn, tir, a_base, bucket}` — sólo líneas con
    flujos y TIR. Montos en la moneda base; los % son sobre `denom` (el total
    de la cartera, con lo que no tiene flujos)."""
    s_ord = settle.toordinal()
    por: Dict[str, Dict[str, Any]] = {}
    for it in items:
        fl, y, vn, a = it["fl"], it.get("tir"), it.get("vn"), it.get("a_base")
        if fl is None or y is None or not vn or not a or not math.isfinite(y) or y <= -0.95:
            continue
        t = np.maximum((fl["pago"] - s_ord).astype(float) / 365.0, 0.0)
        cf = (fl["rb"] + fl["ab"]) * (vn * a)
        v0 = float(np.sum(cf * np.power(1.0 + y, -t)))
        if not (v0 > 0):
            continue
        b = por.setdefault(it.get("bucket") or "ars_fija", {"valor": 0.0, "dv": 0.0, "deltas": [0.0] * len(bps), "n": 0})
        b["valor"] += v0
        b["n"] += 1
        # −dV/dy = Σ t·CF·(1+y)^−(t+1): la duration modificada en plata
        b["dv"] += float(np.sum(t * cf * np.power(1.0 + y, -(t + 1.0))))
        for j, x in enumerate(bps):
            yy = max(y + x / 10000.0, -0.95)
            b["deltas"][j] += float(np.sum(cf * np.power(1.0 + yy, -t))) - v0
    filas = []
    tot = {"valor": 0.0, "dv": 0.0, "deltas": [0.0] * len(bps), "n": 0}
    for key, titulo, ayuda in BUCKETS:
        b = por.get(key)
        if b is None:
            continue
        tot["valor"] += b["valor"]
        tot["dv"] += b["dv"]
        tot["n"] += b["n"]
        tot["deltas"] = [p + q for p, q in zip(tot["deltas"], b["deltas"])]
        filas.append(_fila_shock(key, titulo, ayuda, b, denom))
    return {"bps": list(bps), "filas": filas,
            "total": _fila_shock("total", "Toda la cartera", "", tot, denom) if filas else None}


def _fila_shock(key: str, titulo: str, ayuda: str, b: Dict[str, Any], denom: Optional[float]) -> Dict[str, Any]:
    v = b["valor"]
    return {"key": key, "titulo": titulo, "ayuda": ayuda, "valor": v, "n": b["n"],
            "pct": (v / denom) if denom else None,
            "md": (b["dv"] / v) if v > 0 else None,
            # lo que se pierde, en plata, si las tasas suben 1 punto básico
            "dv01": b["dv"] * 1e-4,
            "deltas": b["deltas"],
            # el mismo shock como % del total de la cartera y como % de ESTE tramo
            "deltas_pct": [(d / denom) if denom else None for d in b["deltas"]],
            "deltas_propio": [(d / v) if v > 0 else None for d in b["deltas"]]}


# ── saltos del dólar y del CER ───────────────────────────────────────────────
def saltos(lineas: List[Dict[str, Any]], base: str, denom: Optional[float], s: float = SALTO) -> List[Dict[str, Any]]:
    """Efecto de primer orden sobre el valor de la cartera, en la moneda base,
    de un salto de `s` en el dólar financiero, el dólar oficial o el CER, con
    las tasas quietas. Cada línea trae `monto` y `expo` ∈ {"fin", "ofi",
    "cer", "pesos", ""}:

      fin    su valor en pesos acompaña al dólar financiero (hard dollar, CEDEARs)
      ofi    acompaña al dólar oficial (dollar linked)
      cer    acompaña al CER / UVA
      pesos  pesos nominales

    Con base en pesos el salto del financiero suma en las `fin`; con base en
    dólares resta en todo lo que vale pesos (pesos, CER y dollar linked)."""
    if not denom:
        return []
    w = {"fin": 0.0, "ofi": 0.0, "cer": 0.0, "pesos": 0.0}
    for l in lineas:
        m = l.get("monto")
        e = l.get("expo") or ""
        if m and e in w:
            w[e] += m / denom
    en_pesos = w["ofi"] + w["cer"] + w["pesos"]
    if base == "ARS":
        fin = {"titulo": f"Dólar financiero +{s:.0%}", "peso": w["fin"], "delta": w["fin"] * s,
               "nota": "Lo que paga en dólares y los CEDEARs valen más en pesos."}
    else:
        fin = {"titulo": f"Dólar financiero +{s:.0%}", "peso": en_pesos, "delta": en_pesos * (1.0 / (1.0 + s) - 1.0),
               "nota": "Lo que vale pesos (pesos, CER y dólar linked) vale menos en dólares."}
    return [
        fin,
        {"titulo": f"Dólar oficial +{s:.0%}", "peso": w["ofi"], "delta": w["ofi"] * s,
         "nota": "Los dólar linked ajustan por el A3500, con el financiero quieto."},
        {"titulo": f"CER +{s:.0%}", "peso": w["cer"], "delta": w["cer"] * s,
         "nota": "Inflación acumulada extra sobre los bonos CER / UVA."},
    ]


# ── concentración ────────────────────────────────────────────────────────────
def concentracion(lineas: List[Dict[str, Any]], denom: Optional[float]) -> Dict[str, Any]:
    """Las posiciones más grandes, el índice de Herfindahl sobre lo invertido
    (y su inversa, el «número efectivo» de posiciones) y los emisores con más
    peso. `lineas`: `{rotulo, monto, emisor}`."""
    con = [l for l in lineas if l.get("monto") and l["monto"] > 0]
    inv = sum(l["monto"] for l in con)
    if not con or inv <= 0:
        return {"n": 0, "top": [], "hhi": None, "n_ef": None, "emisores": [], "top5": None}
    den = denom or inv
    orden = sorted(con, key=lambda l: -l["monto"])
    hhi = sum((l["monto"] / inv) ** 2 for l in con)
    em: Dict[str, float] = {}
    for l in con:
        e = l.get("emisor") or ""
        if e:
            em[e] = em.get(e, 0.0) + l["monto"]
    return {
        "n": len(con),
        "top": [{"rotulo": l["rotulo"], "peso": l["monto"] / den} for l in orden[:5]],
        "top5": sum(l["monto"] for l in orden[:5]) / den,
        "hhi": hhi, "n_ef": 1.0 / hhi,
        "emisores": [{"emisor": e, "peso": v / den} for e, v in sorted(em.items(), key=lambda kv: -kv[1])[:5]],
    }


# ── composición ──────────────────────────────────────────────────────────────
def componer(filas: List[Tuple[Dict[str, str], float]], denom: Optional[float],
             orden: Optional[Dict[str, Any]] = None) -> Dict[str, List[Dict[str, Any]]]:
    """`filas`: (valores por dimensión, monto). Devuelve, por dimensión, las
    filas `{cat, monto, pct}` que espera `partials/composicion_resumen.html`.
    `orden[dim]` = clave de orden de esa dimensión (por default, por monto)."""
    grupos: Dict[str, Dict[str, float]] = {}
    for dims, monto in filas:
        if not monto:
            continue
        for dim, cat in dims.items():
            g = grupos.setdefault(dim, {})
            g[cat] = g.get(cat, 0.0) + monto
    out: Dict[str, List[Dict[str, Any]]] = {}
    for dim, d in grupos.items():
        total = sum(d.values())
        den = denom if denom else (total if total > 0 else None)
        rows = [{"cat": k, "monto": v, "pct": (v / den) if den else None} for k, v in d.items()]
        clave = (orden or {}).get(dim)
        rows.sort(key=(lambda r: clave(r["cat"])) if clave else (lambda r: -abs(r["monto"])))
        out[dim] = rows
    return out
