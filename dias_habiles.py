#%%
from utils import *

#%%

#Last version
# Obtener feriados argentinos 90-2151

# Lazy initialization: se generan los feriados en el primer uso, no al importar
_ar_holidays = None
_us_holidays = None

# Días festivos adicionales (se agregan al inicializar)
_additional_holidays = {
    "2023-11-06": "Día del bancario 2023",
    "2024-03-28": "Jueves Santo",
    "2024-04-01": "Dia Feriado Turístico",
    "2024-06-21": "Dia Feriado Turístico",
    "2024-10-11": "Dia Feriado Turístico",
    "2024-11-06": "Día del bancario",
    "2025-11-06": "Día del bancario",
    "2025-11-21": "Feriado Puente",
    "2026-11-06": "Día del bancario",
    # Decretado el 22/09/2026 (visita del papa León XIV): `holidays` 0.90 / 0.104
    # no lo traen. Corre al 10/11 el pago de los cupones del 09/11 (TX26, etc.).
    "2026-11-09": "Feriado Puente (visita del Papa)",
    "2026-12-31": "Día no hábil de fin de año",
    "2027-11-06": "Día del bancario"
}

# Ruedas SIN liquidación: BYMA abre (horario reducido) pero no se liquida nada
# ese día. NO son feriados: hay rueda, se guarda el cierre y cuentan como día
# hábil para el lag de los índices. Lo único que cambia es la FECHA DE
# LIQUIDACIÓN de lo que se opera: el 24 hs del 23/12/2026 liquida el lunes
# 28/12 (el 25 es feriado), no el 24. Sin esto la TIR de ese día descontaba 4
# días de más: una LECAP a un mes quedaba más de 100 bps abajo (revisión
# 18/12). Fuente: calendario bursátil de BYMA (el 31/12, sin negociación ni
# liquidación, va arriba como feriado). Cargar cada año cuando BYMA lo publica.
_sin_liquidacion = {
    "2026-12-24": "Nochebuena: rueda sin liquidación (BYMA)",
}


def _ensure_holidays():
    global _ar_holidays, _us_holidays
    if _ar_holidays is None:
        _ar_holidays = holidays.Argentina(years=list(range(1993, 2130)))
        _us_holidays = holidays.US(years=list(range(1993, 2130)))
        _ar_holidays.update(_additional_holidays)


def __getattr__(name):
    """Backward compat: permite acceder a dias_habiles.ar_holidays / us_holidays."""
    if name == "ar_holidays":
        _ensure_holidays()
        return _ar_holidays
    if name == "us_holidays":
        _ensure_holidays()
        return _us_holidays
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# Función auxiliar para convertir a datetime.date
def convertir_a_date(fecha):
    if isinstance(fecha, np.datetime64):
        return pd.to_datetime(fecha).date()
    elif isinstance(fecha, datetime):
        return fecha.date()
    elif isinstance(fecha, pd.Timestamp):
        return fecha.date()
    elif isinstance(fecha, date):
        return fecha
    else:
        raise TypeError(f"Tipo de fecha no reconocido: {type(fecha)}")

# Función para encontrar el siguiente día hábil en Argentina
def siguiente_dia_habil_ar(fecha):
    _ensure_holidays()
    fecha = convertir_a_date(fecha)
    while fecha.weekday() >= 5 or fecha in _ar_holidays:  # 5 y 6 son sábado y domingo
        fecha = (pd.Timestamp(fecha) + BDay(1)).date()
    return fecha

# Función para encontrar el siguiente día hábil en EE.UU.
def siguiente_dia_habil_us(fecha):
    _ensure_holidays()
    fecha = convertir_a_date(fecha)
    while fecha.weekday() >= 5 or fecha in _us_holidays:  # 5 y 6 son sábado y domingo
        fecha = (pd.Timestamp(fecha) + BDay(1)).date()
    return fecha

# Función para encontrar n días hábiles

def n_dias_laborales(fecha, n):
    """n días hábiles (AR) desde `fecha` (date/datetime/Timestamp/datetime64).
    Memoizado por (date, n): rentafija la llama una vez por cupón en cada
    generate_cashflows (×3 por cálculo) y cada iteración armaba un
    pd.Timestamp + BDay — era el 59 % del tiempo de una TIR CER. Función pura
    una vez cargado el calendario, así que el cache es exacto."""
    return _n_dias_laborales_cached(convertir_a_date(fecha), int(n))


from functools import lru_cache as _lru_cache


@_lru_cache(maxsize=8192)
def _n_dias_laborales_cached(fecha, n):
    _ensure_holidays()
    if n > 0:
        while n > 0:
            fecha = (pd.Timestamp(fecha) + BDay(1)).date()  # Añade un día hábil
            while fecha.weekday() >= 5 or fecha in _ar_holidays:
                fecha = (pd.Timestamp(fecha) + BDay(1)).date()  # Añade días hasta que sea un día hábil
            n -= 1
    elif n < 0:
        while n < 0:
            fecha = (pd.Timestamp(fecha) - BDay(1)).date()  # Resta un día hábil
            while fecha.weekday() >= 5 or fecha in _ar_holidays:
                fecha = (pd.Timestamp(fecha) - BDay(1)).date()  # Resta días hasta que sea un día hábil
            n += 1

    return fecha


def sin_liquidacion(fecha):
    """Motivo si `fecha` es una rueda en la que no se liquida (ver
    `_sin_liquidacion`); None en cualquier otro día."""
    return _sin_liquidacion.get(convertir_a_date(fecha).isoformat())


def liquidacion(fecha, n=1):
    """Fecha en que liquida lo operado en `fecha` a `n` ruedas (0 = contado
    inmediato, 1 = 24 hs): `n_dias_laborales(fecha, n)` corrido al próximo día
    hábil en que SÍ se liquida. En un día común es exactamente
    `n_dias_laborales`; sólo cambia alrededor de una rueda sin liquidación."""
    d = n_dias_laborales(fecha, n)
    while d.isoformat() in _sin_liquidacion:
        d = n_dias_laborales(d, 1)
    return d


# Implementación de la función days360


# DIAS 360  
# Implementación basada en: https://github.com/tfeldmann/days360/blob/main/days360/days360.py
#
# ---------------------------------------------------------------------------
# Este módulo provee tres variantes del cómputo “30/360” (calendario de 360 días)
# ampliamente usado en finanzas para calcular intereses y cupones:
#
#   • US  / 30US/360   – Método estadounidense (NASD) tal como lo implementa Excel.  
#   • US_NASD         – Mismo método pero sin replicar el “bug” de Excel.  
#   • EU  / 30E/360    – Método europeo.  
#
# Todas las funciones aceptan y devuelven objetos `datetime.date` (formato
# AAAA-MM-DD) y retornan un entero con la cantidad de días “30/360”.
#
# IMPORTANTE ▸ No se modifican los nombres ni la firma de las funciones;
#              sólo se añaden comentarios en castellano para mayor claridad.
# ---------------------------------------------------------------------------

from datetime import date as Date  # se usan instancias de datetime.date
from datetime import timedelta     # necesario para restar días
from typing import Literal

# Literal para restringir los métodos válidos
Method = Literal["US", "US_NASD", "EU"]


def is_last_day_of_february(date: Date) -> bool:
    """
    Devuelve `True` si la fecha recibida es el último día de febrero
    (considera años bisiestos).

    Parámetros
    ----------
    date : datetime.date
        Fecha a evaluar (AAAA-MM-DD).
    """
    # El 1 de marzo menos un día ⇒ último día de febrero del mismo año
    last_february_day_in_given_year = Date(date.year, 3, 1) - timedelta(days=1)
    return date == last_february_day_in_given_year


def days360_US(
    date_a: Date,
    date_b: Date,
    preserve_excel_compatibility: bool = True,
) -> int:
    """
    Calcula la diferencia de días entre `date_a` y `date_b`
    usando el método 30US/360 (EE. UU.).

    ► Para reproducir 100 % el resultado de Microsoft Excel/Calc,
      deje `preserve_excel_compatibility=True` (valor por defecto).
      Excel arrastra un “bug” histórico que se mantiene por
      compatibilidad retroactiva; Open Office lo imitó.

    ► Si se desea la versión “de referencia” del estándar,
      pase `preserve_excel_compatibility=False`.

    Parámetros
    ----------
    date_a, date_b : datetime.date
        Fechas en formato AAAA-MM-DD.
    preserve_excel_compatibility : bool, opcional
        Mantener compatibilidad con Excel; por defecto `True`.

    Retorna
    -------
    int
        Cantidad de días expresados bajo la convención 30/360.
    """
    day_a = date_a.day
    day_b = date_b.day

    # Paso 1  (omitido si queremos compatibilidad con Excel)
    # (1) Si A y B caen ambos en el último día de febrero,
    #     entonces B se reemplaza por 30 del mismo mes.
    if (
        not preserve_excel_compatibility
        and is_last_day_of_february(date_a)
        and is_last_day_of_february(date_b)
    ):
        day_b = 30

    # Paso 2
    # (2) Si A es 31 de cualquier mes *o* último de febrero,
    #     se cambia A al día 30.
    if day_a == 31 or is_last_day_of_february(date_a):
        day_a = 30

    # Paso 3
    # (3) Si después del paso 2, A es 30 y B es 31,
    #     se cambia B al día 30.
    if day_a == 30 and day_b == 31:
        day_b = 30

    # Fórmula estándar 30/360
    days = (
        (date_b.year - date_a.year) * 360
        + (date_b.month - date_a.month) * 30
        + (day_b - day_a)
    )
    return days


def days360_US_NASD(date_a: Date, date_b: Date) -> int:
    """
    Versión NASD “pura” (sin el bug de Excel) del método 30US/360.
    Internamente llama a `days360_US` desactivando la compatibilidad.
    """
    return days360_US(date_a, date_b, preserve_excel_compatibility=False)


def days360_EU(date_a: Date, date_b: Date) -> int:
    """
    Método europeo 30E/360.

    Reglas clave
    ------------
    • Si cualquiera de las dos fechas cae en *31*, se reemplaza por 30.  
    • Si `date_b` es el último día de febrero, *no* se ajusta (se usa tal cual).  
    """
    day_a = date_a.day
    day_b = date_b.day

    if day_a == 31:
        day_a = 30
    if day_b == 31:
        day_b = 30

    days = (
        (date_b.year - date_a.year) * 360
        + (date_b.month - date_a.month) * 30
        + (day_b - day_a)
    )
    return days


def days360(date_a: Date, date_b: Date, method: Method = "US") -> int:
    """
    Función de conveniencia que expone los tres métodos:

    Parameters
    ----------
    date_a, date_b : datetime.date
        Fechas (AAAA-MM-DD).
        d1 = date.fromisoformat("YYYY-MM-DD")           → datetime.date(2025, 5, 28)
        d2 = datetime.strptime("YYYY-MM-DD", "%d/%m/%Y").date()
    method : {"US", "US_NASD", "EU"}, opcional
        Método a utilizar; por defecto "US".

    Returns
    -------
    int
        Diferencia de días 30/360 según el método elegido.
    """
    if method == "US":
        return days360_US(date_a, date_b)
    elif method == "US_NASD":
        return days360_US_NASD(date_a, date_b)
    elif method == "EU":
        return days360_EU(date_a, date_b)
    else:
        raise ValueError(f"Unknown method: {method}")

