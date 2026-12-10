"""Escritor mínimo de .xlsx — stdlib pura (zipfile + XML armado a mano).

Para las descargas de datos planos (una tabla por hoja: números, fechas y
textos). `pandas.to_excel` con openpyxl arma un objeto por CELDA: el libro de
Históricos · Macro (12 hojas, 77 mil filas) tardaba 4,5-7 s de CPU en el
MISMO proceso que atiende los paneles en vivo. Acá cada columna se formatea
de una pasada y el zip lo comprime zlib (que suelta el GIL): el mismo libro
sale en ~0,2 s. El repo ya tiene el LECTOR equivalente
(`backend/tools/fondos_carteras.leer_xlsx`).

    libro([("Hoja", ["Fecha", "Valor"], [fechas, valores]), ...]) -> bytes

Cada hoja es (nombre, encabezados, COLUMNAS): una lista por columna, todas del
mismo largo. Por celda:

  - `int` / `float`  → número (el `repr` de Python: ida y vuelta exacta);
    NaN / ±inf → celda vacía (como pandas);
  - `date`           → fecha de Excel (serial entero, formato de fecha corta
    del sistema: DD/MM/AAAA en una PC en español);
  - `datetime`       → fecha y hora (sin zona: se escribe la hora tal cual);
    una fecha anterior al 01/03/1900 (Excel no la representa bien) va como
    texto ISO;
  - `str`            → texto (tabla de textos compartidos del libro);
  - `bool`           → VERDADERO / FALSO;  `None` → celda vacía.

Lo que NO hace, a propósito: fórmulas, formatos por celda, celdas combinadas,
imágenes, más de 1.048.576 filas. El encabezado va en negrita y las columnas
con un ancho que deja ver una fecha entera. La salida es determinista (mismo
contenido → mismos bytes: las entradas del zip llevan fecha fija).

`ceder` (opcional) se llama entre hojas y cada `_TRAMO` filas: quien arma el
libro en un hilo de un proceso que atiende pedidos pasa `time.sleep(0)` o una
pausa corta para soltar el GIL entre tramos.
"""
from __future__ import annotations

import io
import math
import re
import zipfile
from datetime import date, datetime
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape

Hoja = Tuple[str, Sequence[str], Sequence[Sequence]]

MAX_FILAS = 1_048_576
MAX_COLS = 16_384
_TRAMO = 2000                                   # filas por tramo (entre tramos se llama a `ceder`)
_EPOCA = date(1899, 12, 30).toordinal()         # serial 0 del sistema de fechas 1900 de Excel
_FECHA_MIN = date(1900, 3, 1)                   # antes, el serial de Excel no coincide (su 29/02/1900 no existió)
_FECHA_ZIP = (1980, 1, 1, 0, 0, 0)              # entradas del zip con fecha fija → salida determinista
# estilos (índices de cellXfs en `_STYLES`)
_S_FECHA, _S_ENCAB, _S_FECHA_HORA = 1, 2, 3
# caracteres que XML 1.0 no admite ni escapados
_RE_CTRL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
_RE_HOJA = re.compile(r"[\[\]:*?/\\]")

_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
_CT = "application/vnd.openxmlformats-officedocument.spreadsheetml."
_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'

_STYLES = (
    _XML + f'<styleSheet xmlns="{_NS}">'
    '<fonts count="2">'
    '<font><sz val="11"/><name val="Calibri"/><family val="2"/></font>'
    '<font><b/><sz val="11"/><name val="Calibri"/><family val="2"/></font>'
    '</fonts>'
    '<fills count="2"><fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill></fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="4">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="14" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'      # fecha corta
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'               # encabezado
    '<xf numFmtId="22" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'      # fecha y hora
    '</cellXfs>'
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    '</styleSheet>'
)


def col_letra(i: int) -> str:
    """0 → A, 25 → Z, 26 → AA…"""
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def serial_fecha(d: date) -> float:
    """Serial de Excel (sistema 1900) de una fecha o fecha-hora sin zona."""
    if isinstance(d, datetime):
        seg = d.hour * 3600 + d.minute * 60 + d.second + d.microsecond / 1e6
        return (d.toordinal() - _EPOCA) + seg / 86400.0
    return d.toordinal() - _EPOCA


def nombres_de_hoja(nombres: Iterable[str]) -> List[str]:
    """Nombres válidos para Excel: sin `[ ] : * ? / \\`, hasta 31 caracteres,
    no vacíos, sin apóstrofo en las puntas y únicos sin distinguir mayúsculas
    (los repetidos llevan ` (2)`, ` (3)`…)."""
    out: List[str] = []
    vistos: set = set()
    for i, n in enumerate(nombres):
        s = _RE_CTRL.sub("", _RE_HOJA.sub("_", str(n if n is not None else ""))).strip().strip("'")[:31].strip()
        s = s or f"Hoja{i + 1}"
        base, k = s, 2
        while s.lower() in vistos:
            suf = f" ({k})"
            s = base[: 31 - len(suf)] + suf
            k += 1
        vistos.add(s.lower())
        out.append(s)
    return out


class _Textos:
    """Tabla de textos compartidos del libro (sharedStrings.xml)."""

    def __init__(self) -> None:
        self.idx: Dict[str, int] = {}
        self.usos = 0

    def de(self, s: str) -> int:
        self.usos += 1
        i = self.idx.get(s)
        if i is None:
            i = self.idx[s] = len(self.idx)
        return i

    def xml(self) -> str:
        cuerpo = "".join(f'<si><t xml:space="preserve">{escape(_RE_CTRL.sub("", s))}</t></si>' for s in self.idx)
        return f'{_XML}<sst xmlns="{_NS}" count="{self.usos}" uniqueCount="{len(self.idx)}">{cuerpo}</sst>'


def _celda(letra: str, r: int, v, sst: _Textos) -> str:
    """Una celda cualquiera (camino general: columnas de tipos mezclados)."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return f'<c r="{letra}{r}" t="b"><v>{int(v)}</v></c>'
    if isinstance(v, str):
        return f'<c r="{letra}{r}" t="s"><v>{sst.de(v)}</v></c>'
    if isinstance(v, date):
        if v.toordinal() < _FECHA_MIN.toordinal():
            return f'<c r="{letra}{r}" t="s"><v>{sst.de(v.isoformat())}</v></c>'
        if isinstance(v, datetime):
            return f'<c r="{letra}{r}" s="{_S_FECHA_HORA}"><v>{serial_fecha(v)!r}</v></c>'
        return f'<c r="{letra}{r}" s="{_S_FECHA}"><v>{v.toordinal() - _EPOCA}</v></c>'
    if isinstance(v, int):                          # entero de cualquier tamaño: sin pasar por float
        return f'<c r="{letra}{r}"><v>{v}</v></c>'
    try:
        f = float(v)                                # numpy, Decimal, Fraction…
    except (TypeError, ValueError, OverflowError):
        return f'<c r="{letra}{r}" t="s"><v>{sst.de(str(v))}</v></c>'
    if not math.isfinite(f):
        return ""
    return f'<c r="{letra}{r}"><v>{f!r}</v></c>'


def _columna(letra: str, vals: Sequence, r0: int, sst: _Textos) -> List[str]:
    """Las celdas de un tramo de columna (fila `r0` en adelante), ya en XML.
    Las columnas de UN tipo (lo normal en una tabla de datos) van por una
    comprensión especializada; el resto, celda por celda."""
    tipos = set(map(type, vals))
    nada = type(None)
    con_nulos = nada in tipos
    tipos.discard(nada)
    if not tipos:
        return [""] * len(vals)
    if tipos == {float}:
        fin = math.isfinite
        if con_nulos:
            return [f'<c r="{letra}{r}"><v>{v!r}</v></c>' if (v is not None and fin(v)) else ""
                    for r, v in enumerate(vals, r0)]
        return [f'<c r="{letra}{r}"><v>{v!r}</v></c>' if fin(v) else "" for r, v in enumerate(vals, r0)]
    if tipos == {int}:
        return [f'<c r="{letra}{r}"><v>{v}</v></c>' if v is not None else "" for r, v in enumerate(vals, r0)]
    if tipos == {date} and min(v for v in vals if v is not None) >= _FECHA_MIN:
        e, s = _EPOCA, _S_FECHA
        if con_nulos:
            return [f'<c r="{letra}{r}" s="{s}"><v>{v.toordinal() - e}</v></c>' if v is not None else ""
                    for r, v in enumerate(vals, r0)]
        return [f'<c r="{letra}{r}" s="{s}"><v>{v.toordinal() - e}</v></c>' for r, v in enumerate(vals, r0)]
    if tipos == {str}:
        de = sst.de
        return [f'<c r="{letra}{r}" t="s"><v>{de(v)}</v></c>' if v is not None else ""
                for r, v in enumerate(vals, r0)]
    return [_celda(letra, r, v, sst) for r, v in enumerate(vals, r0)]


def _hoja_xml(encabezados: Sequence[str], columnas: Sequence[Sequence], sst: _Textos,
              ceder: Optional[Callable[[], None]]) -> bytes:
    ncol = max(len(encabezados), len(columnas))
    if ncol > MAX_COLS:
        raise ValueError(f"demasiadas columnas para una hoja de Excel ({ncol})")
    n = len(columnas[0]) if columnas else 0
    if any(len(c) != n for c in columnas):
        raise ValueError("las columnas de una hoja tienen que tener el mismo largo")
    if n + 1 > MAX_FILAS:
        raise ValueError(f"demasiadas filas para una hoja de Excel ({n})")
    letras = [col_letra(i) for i in range(ncol)]
    partes: List[str] = [f'{_XML}<worksheet xmlns="{_NS}">']
    if ncol:
        partes.append(f'<dimension ref="A1:{letras[-1]}{n + 1}"/>')
        anchos = []
        for i in range(ncol):
            titulo = str(encabezados[i]) if i < len(encabezados) and encabezados[i] is not None else ""
            anchos.append(f'<col min="{i + 1}" max="{i + 1}" width="{max(13, min(40, len(titulo) + 3))}" customWidth="1"/>')
        partes.append("<cols>" + "".join(anchos) + "</cols>")
    partes.append("<sheetData>")
    if encabezados:
        partes.append('<row r="1">' + "".join(
            f'<c r="{letras[i]}1" t="s" s="{_S_ENCAB}"><v>{sst.de(str(h))}</v></c>'
            for i, h in enumerate(encabezados) if h is not None) + "</row>")
    for a in range(0, n, _TRAMO):
        r0 = a + 2
        cols = [_columna(letras[i], c[a:a + _TRAMO], r0, sst) for i, c in enumerate(columnas)]
        if len(cols) == 1:
            partes.extend(f'<row r="{r}">{x}</row>' for r, x in enumerate(cols[0], r0))
        elif len(cols) == 2:
            partes.extend(f'<row r="{r}">{x}{y}</row>' for r, (x, y) in enumerate(zip(*cols), r0))
        elif len(cols) == 3:
            partes.extend(f'<row r="{r}">{x}{y}{z}</row>' for r, (x, y, z) in enumerate(zip(*cols), r0))
        else:
            partes.extend(f'<row r="{r}">{"".join(cs)}</row>' for r, cs in enumerate(zip(*cols), r0))
        if ceder is not None:
            ceder()
    partes.append("</sheetData></worksheet>")
    return "".join(partes).encode("utf-8")


def libro(hojas: Iterable[Hoja], ceder: Optional[Callable[[], None]] = None, nivel: int = 6) -> bytes:
    """El .xlsx (bytes) con una hoja por elemento de `hojas`:
    (nombre, encabezados, columnas). Ver el docstring del módulo."""
    hojas = list(hojas)
    if not hojas:
        raise ValueError("un libro de Excel necesita al menos una hoja")
    nombres = nombres_de_hoja(h[0] for h in hojas)
    sst = _Textos()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=nivel) as z:
        def poner(ruta: str, datos) -> None:
            zi = zipfile.ZipInfo(ruta, _FECHA_ZIP)
            zi.create_system = 0                    # igual en Windows / Mac / Linux
            z.writestr(zi, datos, compress_type=zipfile.ZIP_DEFLATED, compresslevel=nivel)

        n = len(hojas)
        poner("[Content_Types].xml", (
            f'{_XML}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{_CT}sheet.main+xml"/>'
            + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="{_CT}worksheet+xml"/>'
                      for i in range(1, n + 1))
            + f'<Override PartName="/xl/styles.xml" ContentType="{_CT}styles+xml"/>'
            f'<Override PartName="/xl/sharedStrings.xml" ContentType="{_CT}sharedStrings+xml"/>'
            '</Types>'))
        poner("_rels/.rels", (
            f'{_XML}<Relationships xmlns="{_NS_PKG}">'
            f'<Relationship Id="rId1" Type="{_NS_R}/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'))
        poner("xl/workbook.xml", (
            f'{_XML}<workbook xmlns="{_NS}" xmlns:r="{_NS_R}"><sheets>'
            + "".join(f'<sheet name="{escape(nom, {chr(34): "&quot;"})}" sheetId="{i}" r:id="rId{i}"/>'
                      for i, nom in enumerate(nombres, 1))
            + '</sheets></workbook>'))
        poner("xl/_rels/workbook.xml.rels", (
            f'{_XML}<Relationships xmlns="{_NS_PKG}">'
            + "".join(f'<Relationship Id="rId{i}" Type="{_NS_R}/worksheet" Target="worksheets/sheet{i}.xml"/>'
                      for i in range(1, n + 1))
            + f'<Relationship Id="rId{n + 1}" Type="{_NS_R}/styles" Target="styles.xml"/>'
            f'<Relationship Id="rId{n + 2}" Type="{_NS_R}/sharedStrings" Target="sharedStrings.xml"/>'
            '</Relationships>'))
        poner("xl/styles.xml", _STYLES)
        for i, (_nom, encabezados, columnas) in enumerate(hojas, 1):
            poner(f"xl/worksheets/sheet{i}.xml", _hoja_xml(encabezados, columnas, sst, ceder))
            if ceder is not None:
                ceder()
        poner("xl/sharedStrings.xml", sst.xml())       # al final: la tabla se llena al armar las hojas
    return buf.getvalue()
