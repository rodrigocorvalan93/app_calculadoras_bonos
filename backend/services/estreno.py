"""Emisiones nuevas: bonos recién emitidos o todavía por emitirse (30/11).

El desk carga en `especies.py` los bonos de una licitación apenas sale el
resultado, y BYMA los lista recién el día de la liquidación. Si la app arranca
entre medio, el broker rechaza el símbolo: no es un símbolo inválido, es un
bono que TODAVÍA no está listado. El feed (`primary_ws`) usa esta lista para
no mandar ese rechazo al cache local de 7 días — S16F7 / S16L7 quedaron mudos
toda su primera semana, con precio en Matriz y sin last / bid / offer acá.

Stdlib + lectura de memoria: no dispara la carga del universo (importar
`especies.py` son segundos y esto se consulta desde el event loop del feed).
"""
from __future__ import annotations

from datetime import date, datetime
from typing import FrozenSet, List, Optional

# Días desde la emisión en los que un rechazo del broker se lee como "todavía
# no listado" (se reprueba cada 30 min) y no como "símbolo inválido" (cache de
# 7 días). Una emisión futura también cuenta. Pasada la ventana, un símbolo que
# el broker sigue sin listar cae a la regla de siempre.
ESTRENO_DIAS = 10


def _fecha(x) -> Optional[date]:
    if isinstance(x, datetime):
        return x.date()
    if isinstance(x, date):
        return x
    f = getattr(x, "date", None)            # pandas.Timestamp
    if callable(f):
        try:
            d = f()
            return d if isinstance(d, date) else None
        except Exception:  # noqa: BLE001
            return None
    return None


def codigos(hoy: Optional[date] = None) -> List[str]:
    """Códigos del universo emitidos hace ≤ `ESTRENO_DIAS` días (o a emitirse).
    Lista vacía si el universo todavía no cargó."""
    from backend.locale_ar import hoy_ba
    from backend.services import bond_universe

    objs = bond_universe._objs
    if not objs:
        return []
    hoy = hoy or hoy_ba()
    out: List[str] = []
    for code, obj in list(objs.items()):
        emis = _fecha(getattr(obj, "emision", None))
        if emis is not None and (hoy - emis).days <= ESTRENO_DIAS:
            out.append(code)
    return out


def simbolos(hoy: Optional[date] = None) -> FrozenSet[str]:
    """Símbolos de mercado (24 hs y CI) de las emisiones nuevas."""
    from backend.services import symbols as syms

    out = set()
    for code in codigos(hoy):
        out.add(syms.md_symbol(code, "24hs"))
        out.add(syms.md_symbol(code, "CI"))
    return frozenset(out)
