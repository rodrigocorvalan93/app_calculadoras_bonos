#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""export_credit_scores.py

Exporta la hoja "Output (2)" del Excel de analistas a credit_scores.json y
dice qué entró: cuántos emisores hay por balance, cuáles quedaron atrasados,
cuáles se saltearon (y por qué) y qué cambió contra el JSON anterior.

Correr cada vez que los analistas actualicen el Excel (guardado desde Excel
de escritorio: se leen los valores ya calculados, no las fórmulas).

Uso:
    python export_credit_scores.py                   # ruta estándar de OneDrive
    python export_credit_scores.py "ruta\\libro.xlsm"  # otro libro
    python export_credit_scores.py --revisar         # sólo el informe, no escribe
    python export_credit_scores.py --detalle         # listas completas

El JSON se genera en el mismo directorio que este script (= directorio de la
app de bonos). La app lo lee una sola vez: después de exportar hay que
cerrarla y volver a abrirla.
"""

import argparse
import calendar
import json
import os
import sys
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

import openpyxl
from openpyxl.utils.exceptions import InvalidFileException

HOJA = "Output (2)"

# Un balance cuenta como disponible a los GRACIA_DIAS del cierre: margen por
# encima de los plazos de presentación (trimestral ~42 días, anual ~70).
GRACIA_DIAS = 75

_MESES = ("ene", "feb", "mar", "abr", "may", "jun",
          "jul", "ago", "sep", "oct", "nov", "dic")
_LISTA_MAX = 12          # tickers por renglón sin --detalle


def _find_excel() -> str:
    """Busca el Excel en la ruta OneDrive estándar."""
    user_profile = os.environ.get("USERPROFILE", os.path.expanduser("~"))
    candidates = [
        Path(user_profile) / "DELTA ASSET MANAGEMENT S.A" / "Inversiones - Documentos"
        / "Equipo RV" / "9 - Otros" / "Corporativos Argentina - USD - Valores.xlsm",
    ]
    # macOS: el OneDrive del equipo vive en ~/Library/CloudStorage/... — el
    # mismo resolvedor multiplataforma que usa la app para las bases.
    try:
        from backend.services import deltapaths
        mac = deltapaths.expand(
            r"%USERPROFILE%\DELTA ASSET MANAGEMENT S.A\Inversiones - Documentos\Equipo RV\9 - Otros"
            r"\Corporativos Argentina - USD - Valores.xlsm", want="file")
        if mac:
            candidates.append(Path(mac))
    except Exception:  # noqa: BLE001 — sin backend a mano: sólo la ruta clásica
        pass
    for p in candidates:
        if p.exists():
            return str(p)
    raise FileNotFoundError(
        "No se encontró el Excel de crédito en:\n"
        + "\n".join(f"  {p}" for p in candidates)
    )


# ──────────────────────────────────────────────────────────────────────
# Lectura de la hoja
# ──────────────────────────────────────────────────────────────────────

def _es_error(v) -> bool:
    """Celda con un error de Excel (#N/A, #VALUE!, #REF!, #DIV/0!, #NAME?…)."""
    return isinstance(v, str) and v.strip().startswith("#")


def _safe_float(v):
    if v is None or _es_error(v):
        return None
    try:
        return round(float(v), 6)
    except Exception:  # noqa: BLE001
        return None


class HojaFaltante(Exception):
    """El libro no tiene la hoja que lee la app."""


def leer(excel_path: str):
    """Lee la hoja → (emisores, info).

    `emisores` es la lista que va al JSON (mismo formato de siempre). `info`
    es lo que el informe necesita y el JSON no lleva: en qué fila está cada
    ticker, las filas salteadas con su motivo y los tickers repetidos.
    """
    wb = openpyxl.load_workbook(excel_path, read_only=True, data_only=True)
    try:
        if HOJA not in wb.sheetnames:
            raise HojaFaltante(
                f"El libro no tiene la hoja \"{HOJA}\", que es la que lee la app.\n"
                f"Hojas que tiene: {', '.join(wb.sheetnames[:12])}"
                + (" …" if len(wb.sheetnames) > 12 else ""))
        ws = wb[HOJA]
        data, salteados, fila_de = [], [], {}
        for n, row in enumerate(
                ws.iter_rows(min_row=7, max_row=200, min_col=1, max_col=40, values_only=True),
                start=7):
            if row[2] is None:
                continue
            compania = str(row[2]).strip()

            ticker = row[37] if len(row) > 37 else None
            if _es_error(ticker):
                salteados.append({
                    "fila": n, "compania": compania,
                    "motivo": f"la compañía no está en la hoja Resumen (ticker {str(ticker).strip()})"})
                continue
            if ticker is None or str(ticker).strip() == "":
                salteados.append({"fila": n, "compania": compania,
                                  "motivo": "sin ticker (columna AL vacía)"})
                continue
            ticker = str(ticker).strip().lower()

            last_q = row[0]
            if last_q and hasattr(last_q, "strftime"):
                last_q = last_q.strftime("%Y-%m-%d")
            else:
                last_q = None

            r = {
                "ticker": ticker,
                "compania": compania,
                "sector": str(row[1]).strip() if row[1] else None,
                "last_q": last_q,
                "score": _safe_float(row[11]),
                "score_solvencia": _safe_float(row[16]),
                "score_liquidez": _safe_float(row[20]),
                "net_debt_ebitda": _safe_float(row[4]),
                "ebitda_net_interest": _safe_float(row[5]),
                "ebitda_capex_net_interest": _safe_float(row[6]),
                "current_ratio": _safe_float(row[7]),
                "pasivo_pn": _safe_float(row[8]),
                "liquidity_ratio": _safe_float(row[9]),
                "pct_st_debt": _safe_float(row[10]),
                "deuda_fin_neta_usd": _safe_float(row[28]),
                "ebitda_usd": _safe_float(row[29]),
                "comentario": str(row[33]).strip() if row[33] else None,
            }
            r = {k: v for k, v in r.items() if v is not None}
            data.append((n, r))
    finally:
        wb.close()

    # Dedup por ticker (queda la primera fila)
    emisores, duplicados = [], []
    for n, r in data:
        t = r["ticker"]
        if t in fila_de:
            duplicados.append({"fila": n, "ticker": t, "compania": r["compania"],
                               "primera": fila_de[t]})
            continue
        fila_de[t] = n
        emisores.append(r)
    return emisores, {"salteados": salteados, "duplicados": duplicados, "fila_de": fila_de}


# ──────────────────────────────────────────────────────────────────────
# Informe
# ──────────────────────────────────────────────────────────────────────

def _fecha(iso):
    try:
        return datetime.strptime(str(iso)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _etiqueta(d) -> str:
    return f"{_MESES[d.month - 1]}-{d.year % 100:02d}" if d else "sin fecha"


def _sumar_meses(d: date, n: int) -> date:
    """Fin del mes que queda n meses después de d (los cierres son a fin de mes)."""
    m = d.month - 1 + n
    anio, mes = d.year + m // 12, m % 12 + 1
    return date(anio, mes, calendar.monthrange(anio, mes)[1])


def trimestres_atraso(last_q: date, hoy: date, gracia: int = GRACIA_DIAS) -> int:
    """Cuántos balances más nuevos que `last_q` ya deberían estar disponibles."""
    k = 0
    while k < 400 and _sumar_meses(last_q, 3 * (k + 1)) + timedelta(days=gracia) <= hoy:
        k += 1
    return k


def _cambios(emisores, previo):
    antes = {r.get("ticker"): r for r in previo if isinstance(r, dict) and r.get("ticker")}
    ahora = {r["ticker"]: r for r in emisores}
    balance_nuevo, balance_viejo, score = [], [], []
    for t, r in ahora.items():
        p = antes.get(t)
        if p is None:
            continue
        q0, q1 = _fecha(p.get("last_q")), _fecha(r.get("last_q"))
        if q0 != q1:
            (balance_nuevo if (q1 and (q0 is None or q1 > q0)) else balance_viejo).append(
                {"ticker": t, "antes": _etiqueta(q0), "ahora": _etiqueta(q1)})
        s0, s1 = p.get("score"), r.get("score")
        if isinstance(s0, (int, float)) and isinstance(s1, (int, float)) and abs(s1 - s0) >= 0.005:
            score.append({"ticker": t, "antes": s0, "ahora": s1, "delta": s1 - s0})
        elif (s0 is None) != (s1 is None):
            score.append({"ticker": t, "antes": s0, "ahora": s1, "delta": None})
    score.sort(key=lambda c: -abs(c["delta"] or 99))
    nuevos = sorted(t for t in ahora if t not in antes)
    quitados = sorted(t for t in antes if t not in ahora)
    return {
        "nuevos": nuevos, "quitados": quitados,
        "balance_nuevo": balance_nuevo, "balance_viejo": balance_viejo, "score": score,
        "sin_cambios": not (nuevos or quitados or balance_nuevo or balance_viejo or score),
    }


def informe(emisores, info, hoy=None, previo=None, gracia: int = GRACIA_DIAS) -> dict:
    """Qué entró: por balance, atrasados, sin score, salteados, repetidos y
    (si hay un JSON anterior) qué cambió."""
    hoy = hoy or date.today()
    por, atrasados, sin_fecha, sin_score, fuera = {}, [], [], [], []
    for r in emisores:
        q = _fecha(r.get("last_q"))
        if q is None:
            sin_fecha.append(r["ticker"])
        else:
            k = trimestres_atraso(q, hoy, gracia)
            por.setdefault(q, []).append(r["ticker"])
            if k:
                atrasados.append({"ticker": r["ticker"], "compania": r.get("compania", ""),
                                  "last_q": _etiqueta(q), "fecha": q.isoformat(), "trimestres": k})
        s = r.get("score")
        if s is None:
            sin_score.append(r["ticker"])
        elif not 1 <= s <= 5:
            fuera.append({"ticker": r["ticker"], "score": s})
    por_balance = [{"balance": _etiqueta(q), "fecha": q.isoformat(), "n": len(ts),
                    "trimestres": trimestres_atraso(q, hoy, gracia), "tickers": ts}
                   for q, ts in sorted(por.items(), reverse=True)]
    return {
        "hoy": hoy.isoformat(), "gracia": gracia, "n": len(emisores),
        "por_balance": por_balance,
        "al_dia": len(emisores) - len(atrasados) - len(sin_fecha),
        "atrasados": sorted(atrasados, key=lambda a: (-a["trimestres"], a["ticker"])),
        "sin_fecha": sin_fecha, "sin_score": sin_score, "fuera_de_rango": fuera,
        "salteados": info.get("salteados", []), "duplicados": info.get("duplicados", []),
        "fila_de": info.get("fila_de", {}),
        "cambios": _cambios(emisores, previo) if previo is not None else None,
    }


def _num(x, dec: int = 2) -> str:
    return "—" if x is None else f"{x:.{dec}f}".replace(".", ",")


def _lista(items, detalle: bool) -> str:
    items = list(items)
    if detalle or len(items) <= _LISTA_MAX:
        return ", ".join(items)
    return ", ".join(items[:_LISTA_MAX]) + f" … y {len(items) - _LISTA_MAX} más (--detalle los lista)"


def _plural(n: int, uno: str, varios: str) -> str:
    return f"{n} {uno if n == 1 else varios}"


def texto_informe(inf: dict, detalle: bool = False) -> str:
    hoy = _fecha(inf["hoy"])
    out = [f"ÚLTIMO BALANCE CARGADO (al {hoy.strftime('%d/%m/%Y')})"]
    for g in inf["por_balance"]:
        nota = ("al día" if not g["trimestres"] else
                ("falta " if g["trimestres"] == 1 else "faltan ")
                + _plural(g["trimestres"], "trimestre", "trimestres"))
        out.append(f"  {g['balance']:<10}{g['n']:>4}   {nota}")
    if inf["sin_fecha"]:
        out.append(f"  {'sin fecha':<10}{len(inf['sin_fecha']):>4}   {_lista(inf['sin_fecha'], detalle)}")
    out.append(f"  Al día: {inf['al_dia']} de {inf['n']}.  Atrasados: {len(inf['atrasados'])}."
               f"  (un balance cuenta como disponible a los {inf['gracia']} días del cierre)")

    if inf["atrasados"]:
        out += ["", "ATRASADOS: ya debería haber un balance más nuevo"]
        por_k = {}
        for a in inf["atrasados"]:
            por_k.setdefault(a["trimestres"], []).append(f"{a['ticker']} ({a['last_q']})")
        for k in sorted(por_k, reverse=True):
            out.append(f"  {_plural(k, 'trimestre', 'trimestres')} ({len(por_k[k])}): "
                       f"{_lista(por_k[k], detalle)}")

    if inf["salteados"]:
        out += ["", f"SALTEADOS: no entran a la app ({len(inf['salteados'])})"]
        out += [f"  fila {s['fila']:<4} {s['compania'][:34]:<34}  {s['motivo']}" for s in inf["salteados"]]
    if inf["sin_score"]:
        con_fila = [f"{t} (fila {inf['fila_de'].get(t, '?')})" for t in inf["sin_score"]]
        out += ["", f"SIN SCORE: entran a la app sin puntaje ({len(con_fila)})",
                f"  {_lista(con_fila, detalle)}"]
    if inf["fuera_de_rango"]:
        out += ["", "SCORE FUERA DE 1 A 5: revisar la fila",
                "  " + ", ".join(f"{f['ticker']} = {_num(f['score'])}" for f in inf["fuera_de_rango"])]
    if inf["duplicados"]:
        out += ["", f"REPETIDOS: quedó la primera fila ({len(inf['duplicados'])})"]
        out += [f"  {d['ticker']} en las filas {d['primera']} y {d['fila']}" for d in inf["duplicados"]]

    c = inf["cambios"]
    if c is not None:
        out += ["", "CAMBIOS CONTRA EL JSON ANTERIOR"]
        if c["sin_cambios"]:
            out.append("  Ninguno: mismos emisores, mismos balances y mismos puntajes.")
            out.append("  Si cargaste datos nuevos, revisá que el Excel se haya guardado después de pegar.")
        else:
            if c["balance_nuevo"]:
                out.append(f"  Balance más nuevo ({len(c['balance_nuevo'])}): " + _lista(
                    (f"{b['ticker']} {b['antes']} -> {b['ahora']}" for b in c["balance_nuevo"]), detalle))
            else:
                out.append("  Balance más nuevo: ninguno.")
            if c["balance_viejo"]:
                out.append(f"  Balance MÁS VIEJO que antes ({len(c['balance_viejo'])}): " + _lista(
                    (f"{b['ticker']} {b['antes']} -> {b['ahora']}" for b in c["balance_viejo"]), detalle))
            if c["score"]:
                out.append(f"  Puntaje que cambió ({len(c['score'])}): " + _lista(
                    (f"{s['ticker']} {_num(s['antes'])} -> {_num(s['ahora'])}" for s in c["score"]), detalle))
            if c["nuevos"]:
                out.append(f"  Emisores nuevos ({len(c['nuevos'])}): {_lista(c['nuevos'], detalle)}")
            if c["quitados"]:
                out.append(f"  Ya no están ({len(c['quitados'])}): {_lista(c['quitados'], detalle)}")
    return "\n".join(out)


# ──────────────────────────────────────────────────────────────────────
# Exportar
# ──────────────────────────────────────────────────────────────────────

def _leer_previo(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else None
    except (OSError, ValueError):
        return None


def export(excel_path: str = None, output_path: str = None, revisar: bool = False,
           detalle: bool = False, hoy: date = None, gracia: int = GRACIA_DIAS) -> dict:
    """Exporta y devuelve el informe. Con `revisar` no escribe nada."""
    if excel_path is None:
        excel_path = _find_excel()
    if output_path is None:
        output_path = str(Path(__file__).parent / "credit_scores.json")

    print(f"Leyendo: {excel_path}")
    try:
        guardado = datetime.fromtimestamp(os.path.getmtime(excel_path))
        print(f"         guardado el {guardado.strftime('%d/%m/%Y %H:%M')}")
    except OSError:
        pass

    emisores, info = leer(excel_path)
    inf = informe(emisores, info, hoy=hoy, previo=_leer_previo(output_path), gracia=gracia)
    inf["escrito"] = False
    inf["salida"] = output_path

    if not emisores:
        # Nunca pisar el JSON de la app con una lista vacía.
        print("\nNo se exportó nada: la hoja no tiene ningún emisor con ticker.")
        print("Lo más común: el libro se guardó sin valores calculados. Abrilo en Excel de")
        print("escritorio, dejá que recalcule y guardalo.")
        if inf["salteados"]:
            print("\n" + texto_informe(inf, detalle))
        return inf

    print()
    if revisar:
        print(f"Revisión: {len(emisores)} emisores. No se escribió nada.")
    else:
        tmp = f"{output_path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(emisores, f, indent=2, ensure_ascii=False)
        os.replace(tmp, output_path)
        inf["escrito"] = True
        tam = f"{os.path.getsize(output_path):,}".replace(",", ".")
        print(f"Exportados: {len(emisores)} emisores -> {output_path} ({tam} bytes)")

    print("\n" + texto_informe(inf, detalle))
    if inf["escrito"]:
        print("\nPara verlo en la app: cerrala y volvé a abrirla (lee el JSON una sola vez).")
    return inf


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Exporta el score de crédito del Excel de analistas a credit_scores.json.")
    ap.add_argument("excel", nargs="?", help="ruta del libro (default: la de OneDrive)")
    ap.add_argument("--salida", help="dónde escribir el JSON (default: carpeta de la app)")
    ap.add_argument("--revisar", action="store_true", help="sólo el informe: no escribe el JSON")
    ap.add_argument("--detalle", action="store_true", help="listas completas, sin recortar")
    ap.add_argument("--gracia", type=int, default=GRACIA_DIAS,
                    help=f"días desde el cierre para contar un balance como disponible ({GRACIA_DIAS})")
    args = ap.parse_args(argv)
    try:                                   # salida redirigida en Windows (cp1252)
        sys.stdout.reconfigure(errors="replace")
    except Exception:  # noqa: BLE001
        pass
    try:
        inf = export(args.excel, args.salida, revisar=args.revisar,
                     detalle=args.detalle, gracia=args.gracia)
    except (FileNotFoundError, HojaFaltante) as exc:
        print(f"\n{exc}")
        return 1
    except (zipfile.BadZipFile, InvalidFileException) as exc:
        print(f"\nNo se pudo abrir el libro (tiene que ser .xlsx o .xlsm): {exc}")
        return 1
    return 0 if inf["n"] else 1


if __name__ == "__main__":
    sys.exit(main())
