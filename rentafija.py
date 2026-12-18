#%%
import threading as _threading
import warnings

import indices
from dias_habiles import (
    convertir_a_date,
    days360,
    liquidacion,
    n_dias_laborales,
    siguiente_dia_habil_ar,
    siguiente_dia_habil_us,
)
from utils import *

warnings.filterwarnings("error", category=RuntimeWarning)

from zoneinfo import ZoneInfo

_TZ_BA = ZoneInfo("America/Argentina/Buenos_Aires")


def hoy_ar():
    """Fecha de HOY en Buenos Aires. `date.today()` usa el reloj del server:
    corriendo en UTC, a las 21:00 BA ya devuelve "mañana" y el settlement
    default salta un día hábil de más (sesgo de carry/TIR de un día en letras
    cortas para todo uso vespertino). Todo lo fecha-sensible usa esto."""
    return datetime.now(_TZ_BA).date()

# Lazy inputs: evita llamar indices.main() (6+ HTTP requests) al importar el módulo.
# Se inicializa en el primer acceso a inputs[key].
class _LazyInputs(dict):
    """Dict que carga indices.main() en el primer acceso, no en import time."""
    _loaded = False
    _loading = False
    _load_lock = _threading.RLock()

    def _ensure_loaded(self):
        # `_loading` corta la recursión (si indices.main() accediera a inputs)
        # SIN marcar el dict como cargado. Antes se seteaba `_loaded = True` antes
        # del call: si indices.main() fallaba (BCRA caído un instante), el dict
        # quedaba vacío y marcado como cargado PARA SIEMPRE → todo el proceso
        # priceaba sin índices. Ahora sólo marca `_loaded` si la carga trajo datos,
        # y un fallo transitorio se reintenta en el próximo acceso.
        #
        # El RLock arregla la carrera multi-thread del arranque: antes, un thread
        # que llegaba DURANTE la carga de otro (warmup en curso + primer request
        # de curvas) veía `_loading=True`, retornaba sin esperar y pegaba
        # KeyError sobre el dict vacío — que el cache de errores de pricing
        # congelaba 120 s en guiones. Ahora los otros threads ESPERAN el lock y
        # salen con el dict poblado; la reentrada del MISMO thread (recursión
        # vía indices.main) pasa el RLock y la corta `_loading`, como siempre.
        if self._loaded:
            return
        with self._load_lock:
            if self._loaded or self._loading:
                return
            self._loading = True
            return self._load_locked()

    def _load_locked(self):
        try:
            data = indices.main()
            if isinstance(data, dict) and data:
                self.update(data)
                self._loaded = True
        except Exception:
            # Fallo transitorio (BCRA caído sin backup usable): NO marcamos
            # loaded ni propagamos una excepción cruda en medio de un pricing —
            # el próximo acceso reintenta. No usamos warnings.warn: este módulo
            # tiene filterwarnings("error", RuntimeWarning), lo convertiría en
            # excepción. El fallo queda visible en el log del warmup (refresh) y
            # en el prime del boot.
            pass
        finally:
            self._loading = False

    def refresh(self) -> bool:
        """Re-corre indices.main() y actualiza las claves in-place. Para que un
        server de larga vida no quede priceando con el CER/UVA/A3500 del boot
        (drift silencioso de ~0,05-0,1%/día en los ajustados). Cada
        dict.__setitem__ es atómico bajo el GIL, así que un lector sin lock nunca
        ve corrupción (a lo sumo una mezcla transitoria viejo/nuevo, aceptable en
        índices que cambian lento). Devuelve True si trajo datos.

        Los cupones proyectados de floaters (TAMAR/BADLAR) se fijan en
        Bono.__init__ y NO se reconstruyen acá: el caller (warmup del backend)
        debe invocar `Bono.recalcula_cupon_variable()` sobre cada singleton
        después de un refresh exitoso. El ajuste de capital CER/UVA/A3500 sí se
        lee dinámico de inputs y se actualiza solo. Debe correr en un thread
        (indices.main hace HTTP bloqueante)."""
        try:
            data = indices.main()
        except Exception:  # noqa: BLE001
            return False
        if isinstance(data, dict) and data:
            self.update(data)
            self._loaded = True
            return True
        return False

    def __getitem__(self, key):
        self._ensure_loaded()
        return super().__getitem__(key)

    def get(self, key, default=None):
        self._ensure_loaded()
        return super().get(key, default)

    def __contains__(self, key):
        self._ensure_loaded()
        return super().__contains__(key)

    def __iter__(self):
        self._ensure_loaded()
        return super().__iter__()

    def keys(self):
        self._ensure_loaded()
        return super().keys()

    def values(self):
        self._ensure_loaded()
        return super().values()

    def items(self):
        self._ensure_loaded()
        return super().items()

    def __len__(self):
        self._ensure_loaded()
        return super().__len__()

    def __repr__(self):
        if not self._loaded:
            return "<LazyInputs: not loaded yet>"
        return super().__repr__()


inputs = _LazyInputs()


# ── Helpers vectorizados para cálculos de precio/tir/duration ──

def _cf_yearfracs(cf_fechas, settlement_date):
    """Calcula fracciones de año desde settlement a cada fecha de cashflow (vectorizado)."""
    return np.array([(f - settlement_date).days / 365.0 for f in cf_fechas], dtype=np.float64)


def _pv_vec(totals, t_years, tasa):
    """Valor presente vectorizado: sum(cf_i / (1+r)^t_i)."""
    return float(np.sum(totals * np.power(1.0 + tasa, -t_years)))


def sensibilidades_de_flujos(cf, fecha_settlement, tasa, completo=True):
    """Duration de Macaulay, duration modificada, convexidad y average life en
    UNA pasada sobre flujos ya generados (04/12).

    `cf` = filas de `cashflow_cpn` posteriores a la liquidación; `tasa` = TIREA
    (efectiva anual, fracción). Con P(y) = Σ CF_i · (1+y)^(−t_i) y t en años
    (ACT/365 hasta la fecha HÁBIL de pago, igual que la TIR):

        Macaulay   D   = Σ t_i · PV_i / P                     (años)
        Modificada MD  = −(1/P) · dP/dy   = D / (1 + y)
        Convexidad C   =  (1/P) · d²P/dy² = Σ t_i·(t_i+1)·PV_i / (P · (1+y)²)
        Average life   = Σ t_i · K_i / Σ K_i   (K = amortización; no depende de y)

    de donde  ΔP/P ≈ −MD·Δy + ½·C·Δy²  (Δy en fracción: 100 bps = 0,01). MD y C
    son respecto de la TIREA: la misma tasa que muestra la app. La duration
    sale con las mismas operaciones y en el mismo orden que `calcula_duration`
    (bit a bit). Devuelve (D, MD, C, average_life); average life NaN si no
    queda capital por cobrar. `completo=False` (filas de Curvas / Mercado, un
    cálculo por precio y por tick) devuelve sólo D y MD, con C y average life
    en NaN: MD es una división, las otras dos cuestan ~40 µs que ahí nadie
    mira."""
    y = float(np.real(tasa))
    totals = cf['Total'].to_numpy(dtype=np.float64)
    fechas = cf['FechaPago'] if 'FechaPago' in cf.columns else cf['Fechas']
    t_years = _cf_yearfracs(fechas, fecha_settlement)
    pv = totals * np.power(1.0 + y, -t_years)
    precio = float(np.sum(pv))
    pvt = pv * t_years
    duration = float(np.sum(pvt)) / precio
    modified = duration / (1.0 + y)
    if not completo:
        return duration, modified, float('nan'), float('nan')
    convexity = float(np.sum(pvt * (t_years + 1.0))) / (precio * (1.0 + y) ** 2)
    capital = cf['Amortización'].to_numpy(dtype=np.float64)
    k = float(np.sum(capital))
    average_life = float(np.sum(capital * t_years)) / k if k > 0 else float('nan')
    return duration, modified, convexity, average_life


#Last version 12.17 16/5
#%%
def uva_sin_publicar(fecha):
    """UVA de una fecha que el BCRA todavía no publicó (liquidación 24 hs con
    lag 0: la API llega hasta hoy). El UVA sigue al CER día a día, así que es
    el último UVA publicado (<= fecha) por el crecimiento del CER entre las
    dos fechas, con `cer_proyectado` (observado + proyectado con la inflación
    ya publicada), redondeado a 2 decimales como lo publica el BCRA. NZC3O
    liq. 20/11/2026: 2.201,98 (18/11) -> 2.205,18; 1816 usa 2.205,17. Tomar
    el último publicado a secas daba 0,07 % menos por día sin publicar, y
    `uva_proyectado` (CER x 2,5217) 0,07 % menos. Sin CER para esas fechas:
    `uva_proyectado`; sin nada: KeyError como antes."""
    uva = inputs['UVA']
    cer = inputs.get('cer_proyectado')
    previas = uva.index[uva.index <= fecha]
    if len(previas):
        t0 = previas[-1]
        if cer is not None and t0 in cer.index and fecha in cer.index:
            base = float(cer.loc[t0, 'CER'])
            if base > 0:
                return round(float(uva.loc[t0, 'UVA']) * float(cer.loc[fecha, 'CER']) / base, 2)
    proy = inputs.get('uva_proyectado')
    if proy is not None and fecha in proy.index:
        return float(proy.loc[fecha, 'UVA'])
    return uva.loc[fecha]['UVA']



def _raiz_por_biseccion(vp, iteraciones=200):
    """Raíz de `vp(r)` en (-1, ∞) por bisección sobre log(1+r), o None si no
    hay cambio de signo. `vp` es el valor presente neto de los flujos menos el
    precio: +∞ cuando r → -1 y decreciente en r con flujos positivos. Sólo la
    usa `calcula_tirea` cuando Newton no llegó a una raíz."""
    import math as _m

    def f(x):
        v = vp(_m.expm1(x))
        return v if v == v else None          # NaN → None; +inf cuenta como positivo

    lo, hi = _m.log(1e-12), _m.log(2.0)
    f_lo = f(lo)
    if f_lo is None or f_lo <= 0.0:
        return None
    f_hi = f(hi)
    while f_hi is not None and f_hi > 0.0 and hi < 40.0:
        hi += 2.0
        f_hi = f(hi)
    if f_hi is None or f_hi > 0.0:
        return None
    for _ in range(iteraciones):
        mid = 0.5 * (lo + hi)
        f_mid = f(mid)
        if f_mid is None:
            return None
        if f_mid > 0.0:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-14:
            break
    return _m.expm1(0.5 * (lo + hi))

class Bono:
    def __init__(self, data):
        self.nombre_security = data.get("Nombre Security")
        self.codigo = data.get("Código")
        self.isin = data.get("ISIN")
        self.calificacion = data.get("Calificación")
        self.pais = data.get("País")
        self.clasificacion = data.get("Clasificación")
        self.industria = data.get("Industria")
        self.legislacion = data.get("Legislación")
        self.moneda = data.get("Moneda")
        self.plazo_habitual_liquidacion = data.get("Plazo habitual de liquidación: t +")
        self.emision = datetime.strptime(data.get("Emisión"), '%d/%m/%Y').date()
        self.vencimiento = datetime.strptime(data.get("Vencimiento"), '%d/%m/%Y').date()
        self.fecha_primer_cupon = datetime.strptime(data.get("Fecha Primer Cupón"), '%d/%m/%Y') if data.get("Fecha Primer Cupón") is not None else None
        self.cupon_spread = data.get("Cupón / Spread")
        self.step_up = data.get("Step-up")
        self.frecuencia_pago_cupon = data.get("Frecuencia de pago de cupón anual")
        self.convencion_fechas_pago = data.get("Convención fechas de pago")
        self.convencion_devengamiento = data.get("Convención de devengamiento")
        self.convencion_base = data.get("Convención Base")
        self.tipo_amortizacion = data.get("Tipo de Amortización")
        self.tipo_tasa_interes = data.get("Tipo Tasa Interés")
        self.index = data.get("Index")
        self.dias_lag_indice_desde = data.get("Días Lag índice desde inc")
        self.dias_lag_indice_hasta = data.get("Días Lag índice hasta inc")
        self.valor_nominal = data.get("Valor Nominal")
        self.quote_price_cnv = data.get("Quote Price Convention")
        self.ajuste_sobre_capital = data.get("Ajuste sobre Capital")
        self.factor_capitalizacion = data.get("Factor Capitalización")
        self.dias_lag_ajuste_base = data.get("Días lag Ajuste base")
        self.dias_lag_ajuste = data.get("Días lag Ajuste")
        # self.fechas_cupon = [datetime.strptime(fecha, '%d/%m/%Y') for fecha in data.get("Fechas de cupón")] Old que traia datetime
        self.fechas_cupon = [datetime.strptime(fecha, '%d/%m/%Y').date() for fecha in data.get("Fechas de cupón")]
        self.cupones = len(self.fechas_cupon)
        fechas_cupon_numpy = np.array(self.fechas_cupon)

        self.callable = data.get("Callable")
        self.tipo_call = data.get("Tipo de Call")
        self.fecha_call = datetime.strptime(data.get("Fecha Call"), '%d/%m/%Y') if data.get("Fecha Call") is not None else None
        self.precio_call = data.get("Precio Call")
        self.aviso_resultados = data.get("Aviso Resultados")
        self.suplemento_prospecto = data.get("Suplemento Prospecto")
        self.comentario = data.get("Comentario")


        #  Si no se aclara se pone por defecto "Convención de Quote Price" Dirty
        if self.quote_price_cnv == None:
           self.quote_price_cnv = 'DIRTY'
        else:
            pass

        if self.frecuencia_pago_cupon not in (1,2,4,6,12,48,365): # verifica si A no es regular con frecuencias 2,4,6,12,48,365
            self.cnv_tna = 'plazo remanente'
        else:
            self.cnv_tna = 360/self.frecuencia_pago_cupon #Antes:self.convencion_base/self.frecuencia_pago_cupon



        # Crea automáticamente las amortizaciones sólo si es bullet, siempre en % cada 100
        if self.tipo_amortizacion == 'BULLET':
           self.amortizacion = np.array([0] * (self.cupones-1) + [100])
        else:
           self.amortizacion = np.array(data.get("Amortización"))

        # Error de amortización
        if round(sum(self.amortizacion),8) != self.valor_nominal:
            raise ValueError("Error de amortización: La suma de la lista de amortización no es igual a 100 o al Valor Nominal Inicial")

        # Fechas de pago efectivo hábil: crea variable de fechas de pago posta con dia habil, si paga pesos o dolar local es considerando feriados arg sino con feriados us
        if self.moneda == 'ARS' or self.moneda == 'USB':  # Feriados ARG
            fechas_pago_cupon_habil = [siguiente_dia_habil_ar(date) for date in self.fechas_cupon]
        else:  # Feriados US
            fechas_pago_cupon_habil = [siguiente_dia_habil_us(date) for date in self.fechas_cupon]

        self.fechas_pago_cupon_habil = np.array(fechas_pago_cupon_habil)


        # Dias entre cpn: Agregar la fecha de emisión al inicio de la lista de fechas de cupón
        auxiliar_fechas_cpn_con_emision = [self.emision] + self.fechas_cupon
        aux_fechas_cupon_con_emision_numpy = np.array(auxiliar_fechas_cpn_con_emision)

        # Fechas de periodo de devengamiento de intereses offseteado
        fechas_devengo_intereses_habil = np.array([n_dias_laborales(pd.to_datetime(date),self.dias_lag_indice_desde) for date in aux_fechas_cupon_con_emision_numpy])
        self.fechas_devengo_intereses_habil = fechas_devengo_intereses_habil

        if self.convencion_devengamiento == "Actual":
            dias_entre_cupones = np.diff(aux_fechas_cupon_con_emision_numpy)
            dias_entre_cupones = np.array([delta.days for delta in dias_entre_cupones])
        elif self.convencion_devengamiento == "ISMA-30":
            dias_entre_cupones = np.array([days360(aux_fechas_cupon_con_emision_numpy[i], aux_fechas_cupon_con_emision_numpy[i+1],"EU") for i in range(len(aux_fechas_cupon_con_emision_numpy) - 1)])
        elif self.convencion_devengamiento == "NASD-30":
            dias_entre_cupones = np.array([days360(aux_fechas_cupon_con_emision_numpy[i], aux_fechas_cupon_con_emision_numpy[i+1],"US_NASD") for i in range(len(aux_fechas_cupon_con_emision_numpy) - 1)])

        # Variable para calcular el cupón Dias / dias en el año segun la base
        dias_entre_cupones_anual = dias_entre_cupones / self.convencion_base
        self.dias_entre_cupones_anual = dias_entre_cupones_anual  # para aplica_sendero_tamar (backend)
        self.dias_entre_cupones = dias_entre_cupones # QUITAR!!
        

        # Valor Residual: cálculo de valores residuales
        amortizacion = self.amortizacion
        self._valor_nominal_adj = self.valor_nominal * self.factor_capitalizacion
        valor_residual_pivot = self.valor_nominal # variable pivot para el list comprehension
        valores_residuales = np.array([valor_residual_pivot := valor_residual_pivot - amort if amort != 0 else valor_residual_pivot for amort in amortizacion[:-1]])
        valores_residuales = np.insert(valores_residuales, 0, self.valor_nominal)
        self.valores_residuales = valores_residuales


        # Cálculo de intereses

        # Cálculo del premio sobre spread en interés variable

        if self.step_up == True:
            self.intereses = data.get("Intereses")
        else:
            if self.tipo_tasa_interes == "FIJA":
                index_premium = [0] * self.cupones
            elif self.tipo_tasa_interes == 'VARIABLE' and self.index == "BADLAR":
                # Calcular el promedio de la serie badlar para cada intervalo de fechas de pago (fechas_devengo_intereses_habil tiene 29 incluye emision para promediar)
                index_premium = []
                for i in range(len(fechas_devengo_intereses_habil) - 1):
                    inicio = fechas_devengo_intereses_habil[i]
                    fin = fechas_devengo_intereses_habil[i + 1]
                    promedio = inputs['badlar_proyectado'][(inputs['badlar_proyectado'].index >= inicio) & (inputs['badlar_proyectado'].index < fin)]['BADLAR'].mean() # se puede mejorar a una version donde la proyeccion sea segun el settlement
                    index_premium.append(promedio)
            elif self.tipo_tasa_interes == 'VARIABLE' and self.index == "TAMAR":
                # Calcular el promedio de la serie badlar para cada intervalo de fechas de pago (fechas_devengo_intereses_habil tiene 29 incluye emision para promediar)
                index_premium = []
                for i in range(len(fechas_devengo_intereses_habil) - 1):
                    inicio = fechas_devengo_intereses_habil[i]
                    fin = fechas_devengo_intereses_habil[i + 1]
                    promedio = inputs['tamar_proyectado'][(inputs['tamar_proyectado'].index >= inicio) & (inputs['tamar_proyectado'].index < fin)]['TAMAR'].mean() # se puede mejorar a una version donde la proyeccion sea segun el settlement
                    index_premium.append(promedio)
            elif self.tipo_tasa_interes == "VARIABLE_CAP" and self.index == "TAMAR":
                # Calcula capitalizacion de interes para tamar
                index_premium = []
                for i in range(len(fechas_devengo_intereses_habil) - 1):
                    inicio = fechas_devengo_intereses_habil[i]
                    fin = fechas_devengo_intereses_habil[i + 1]
                    promedio = inputs['tamar_proyectado'][(inputs['tamar_proyectado'].index >= inicio) & (inputs['tamar_proyectado'].index < fin)]['TAMAR'].mean() # se puede mejorar a una version donde la proyeccion sea segun el settlement
                    tamar_tem_100 = 100 * ((((1+(((promedio+self.cupon_spread)/100)/(365/32)))**(365/32))**(1/12))-1)
                    index_premium.append(tamar_tem_100)
                    self.tamar_tem = index_premium #para chequear quitar quitar

            else:
                # Calcular el promedio de la serie badlar para cada intervalo de fechas de pago (fechas_devengo_intereses_habil tiene 29 incluye emision para promediar)
                index_premium = []
                for i in range(len(fechas_devengo_intereses_habil) - 1):
                    inicio = fechas_devengo_intereses_habil[i]
                    fin = fechas_devengo_intereses_habil[i + 1]
                    promedio = inputs['badlar_proyectado'][(inputs['badlar_proyectado'].index >= inicio) & (inputs['badlar_proyectado'].index < fin)]['BADLAR'].mean() # se puede mejorar a una version donde la proyeccion sea segun el settlement
                    index_premium.append(promedio)

            if self.tipo_tasa_interes == "VARIABLE_CAP" and self.index == "TAMAR":
                cupon_aplicable = ((1+tamar_tem_100/100)**(dias_entre_cupones_anual*12))-1
                intereses = cupon_aplicable * valores_residuales 
                self.intereses = intereses
            else:
                cupon_aplicable = [tasavar + self.cupon_spread for tasavar in index_premium] #este es el importante
                intereses = dias_entre_cupones_anual * (cupon_aplicable) / 100 * valores_residuales # cuenta vectorial
                self.intereses = intereses




        # Cálculo de paridad



    def aplica_sendero_tamar(self, niveles_mensuales, settle_date):
        """Recomputa self.intereses de un floater TAMAR con un sendero de niveles
        TNA MENSUALES (lista, en %) en vez de inputs['tamar_proyectado'].
        niveles[i] = TAMAR del mes i contado desde `settle_date`; se extiende el
        último para meses posteriores. Réplica de la lógica de __init__ para
        VARIABLE / VARIABLE_CAP TAMAR.

        No-op si el bono no es floater TAMAR o el sendero está vacío. Lo usa el
        backend SOBRE LA COPIA per-request del bono (mismo patrón que
        _a3500_override): el cupón se congela en __init__, así que sin esto un
        override de TAMAR no pegaría. No muta el global ni el singleton."""
        if not niveles_mensuales:
            return
        if not (getattr(self, "index", None) == "TAMAR"
                and self.tipo_tasa_interes in ("VARIABLE", "VARIABLE_CAP")):
            return
        niveles = [float(x) for x in niveles_mensuales]
        n = len(niveles)
        s0 = pd.Timestamp(settle_date)
        fechas = self.fechas_devengo_intereses_habil
        dca = self.dias_entre_cupones_anual
        vr = self.valores_residuales

        def _nivel(fecha):                       # nivel TNA del mes en que cae el cupón
            meses = (pd.Timestamp(fecha) - s0).days / 30.4375
            idx = int(meses) if meses >= 0 else 0
            return niveles[min(idx, n - 1)]

        if self.tipo_tasa_interes == "VARIABLE":
            index_premium = [_nivel(fechas[i]) for i in range(len(fechas) - 1)]
            cupon_aplicable = np.array([tv + self.cupon_spread for tv in index_premium])
            self.intereses = dca * cupon_aplicable / 100 * vr
        else:                                    # VARIABLE_CAP: capitaliza al TEM (= legacy)
            tamar_tem_100 = 0.0
            for i in range(len(fechas) - 1):
                promedio = _nivel(fechas[i])
                tamar_tem_100 = 100 * ((((1 + (((promedio + self.cupon_spread) / 100) / (365 / 32))) ** (365 / 32)) ** (1 / 12)) - 1)
            cupon_aplicable = ((1 + tamar_tem_100 / 100) ** (dca * 12)) - 1
            self.intereses = cupon_aplicable * vr

    def recalcula_cupon_variable(self):
        """Recomputa `self.intereses` de un floater desde `inputs` FRESCO.

        El cupón de VARIABLE / VARIABLE_CAP se congela en __init__ con la
        proyección TAMAR/BADLAR vigente al importar `especies`; `inputs.refresh()`
        actualiza las series pero NO este atributo, así que un server de varios
        días seguía priceando floaters con la proyección del boot. El backend
        llama esto sobre cada singleton tras cada refresh de índices (bajo el
        lock per-code de pricing). Réplica exacta de las ramas de __init__
        (mismo orden de matching, mismo fallback BADLAR del `else`). No-op para
        FIJA / step-up."""
        if self.step_up or self.tipo_tasa_interes not in ("VARIABLE", "VARIABLE_CAP"):
            return
        serie, col = self._serie_variable()
        self._cupon_desde_serie(inputs[serie], col)

    def _serie_variable(self):
        """(clave en `inputs`, columna) de la serie proyectada que pricea este
        floater — mismo matching que __init__ (TAMAR; cualquier otro → BADLAR)."""
        return (('tamar_proyectado', 'TAMAR')
                if self.index == "TAMAR" else ('badlar_proyectado', 'BADLAR'))

    def _cupon_desde_serie(self, s, col, idx64=None):
        """Recomputa `self.intereses` desde la serie proyectada `s` (DataFrame
        con la columna `col`). Réplica exacta de las ramas de __init__: promedio
        de la serie en cada período de devengo + spread (VARIABLE) o
        capitalización al TEM (VARIABLE_CAP TAMAR).

        Los cortes por período salen de `searchsorted` sobre el índice en ns
        (`idx64`, se calcula si no viene): con el índice ordenado son los
        MISMOS elementos que la máscara `(s.index >= inicio) & (s.index < fin)`
        y el mismo `.mean()` de pandas → resultado bit a bit idéntico, sin
        recorrer 14k fechas por período (11 ms → 3 ms por what-if de YAS). Con
        el índice desordenado se usa la máscara de siempre."""
        fechas = self.fechas_devengo_intereses_habil
        dca = self.dias_entre_cupones_anual
        vr = self.valores_residuales
        es_tamar_cap = self.tipo_tasa_interes == "VARIABLE_CAP" and self.index == "TAMAR"
        if idx64 is None:
            idx64 = pd.to_datetime(s.index).values
        ordenado = len(idx64) < 2 or bool(np.all(idx64[1:] >= idx64[:-1]))
        vals = s[col]
        index_premium = []
        tamar_tem_100 = 0.0
        for i in range(len(fechas) - 1):
            inicio, fin = fechas[i], fechas[i + 1]
            if ordenado:
                lo = int(np.searchsorted(idx64, pd.Timestamp(inicio).to_datetime64(), "left"))
                hi = int(np.searchsorted(idx64, pd.Timestamp(fin).to_datetime64(), "left"))
                promedio = vals.iloc[lo:hi].mean()
            else:
                promedio = s[(s.index >= inicio) & (s.index < fin)][col].mean()
            if es_tamar_cap:
                tamar_tem_100 = 100 * ((((1 + (((promedio + self.cupon_spread) / 100) / (365 / 32))) ** (365 / 32)) ** (1 / 12)) - 1)
                index_premium.append(tamar_tem_100)
            else:
                index_premium.append(promedio)
        if es_tamar_cap:
            self.tamar_tem = index_premium
            cupon_aplicable = ((1 + tamar_tem_100 / 100) ** (dca * 12)) - 1
            self.intereses = cupon_aplicable * vr
        else:
            cupon_aplicable = np.array([tv + self.cupon_spread for tv in index_premium])
            self.intereses = dca * cupon_aplicable / 100 * vr

    def aplica_nivel_variable(self, nivel_pct, desde=None):
        """What-if de la TAMAR / BADLAR aplicable (YAS): recomputa `self.intereses`
        con la serie proyectada reemplazada por `nivel_pct` (TNA en %) a partir
        de `desde` (default: el día siguiente a la ÚLTIMA OBSERVACIÓN de la serie
        real). Es exactamente lo que hace indices.py al proyectar la serie a 30
        años con el "aplicable" (promedio de las últimas 5 ruedas), pero con el
        nivel que elige el usuario: con `nivel_pct` = ese promedio el cupón queda
        idéntico al de siempre. Los períodos ya devengados con dato observado no
        cambian. Sólo floaters TAMAR / BADLAR (VARIABLE / VARIABLE_CAP); en el
        resto no hace nada. Devuelve True si aplicó.

        Lo usa el backend sobre la COPIA per-request del bono (mismo patrón que
        `_a3500_override` y `aplica_sendero_tamar`): la serie se copia, así no
        muta `inputs` ni el singleton."""
        if self.step_up or self.tipo_tasa_interes not in ("VARIABLE", "VARIABLE_CAP"):
            return False
        if self.index not in ("TAMAR", "BADLAR"):
            return False
        serie, col = self._serie_variable()
        s = inputs[serie][[col]].copy()
        if desde is None:
            real = inputs.get('tamar' if self.index == "TAMAR" else 'badlar')
            desde = real.index[-1] if real is not None and len(real.index) else None
        idx64 = pd.to_datetime(s.index).values
        if desde is None:
            mask = np.ones(len(s), dtype=bool)
        else:
            mask = np.asarray(idx64 > pd.Timestamp(desde).to_datetime64(), dtype=bool)
        s.loc[mask, col] = float(nivel_pct)
        self._cupon_desde_serie(s, col, idx64)
        return True

    def generate_cashflows(self, settlement_date=None):
        '''
        Calcula y genera los flujos de caja para un instrumento financiero, considerando
            diferentes tipos de ajustes sobre el capital y las fechas de los cupones y pagos.

        Parámetros:
        - settlement_date (opcional): La fecha de liquidación del instrumento financiero.
        Si no se proporciona, se calcula automáticamente utilizando la función n_dias_laborales.

        Proceso:
        1. Establecimiento de la Fecha de Liquidación:
        - Si settlement_date no se proporciona, se calcula usando n_dias_laborales.
        2. Cálculo de Ajustes Sobre el Capital:
        - Dependiendo de self.ajuste_sobre_capital, se calculan los ajustes aplicables.
            Los tipos pueden incluir 'None', 'CER', 'CER PROYECTADO', 'A3500', 'A3500 PROYECTADO'.
        - Se utilizan distintas estrategias de cálculo para cada tipo de ajuste.
        3. Generación de Flujos de Caja:
        - Se crean y almacenan dos conjuntos de flujos de caja, cf_cpn y cf_pmt, que incluyen
            fechas, intereses, amortización, ajustes y totales.
        - Se filtran para incluir solo aquellos después de self.fecha_settlement.
        - Se crea el valor residual hasta el momento

        Retorna:
        - Imprime y retorna los DataFrames self.cashflow_cpn y self.cashflow_pmt, representando
        los flujos de caja filtrados desde la fecha de liquidación.
        '''
        if settlement_date is None:
            # `liquidacion` = n_dias_laborales salvo alrededor de una rueda sin
            # liquidación (24/12: lo del 23 liquida el 28), ver dias_habiles.
            settlement_date = liquidacion(hoy_ar(), self.plazo_habitual_liquidacion)
        else:
            settlement_date = datetime.strptime(settlement_date, '%d/%m/%Y').date()

        self.fecha_settlement = settlement_date
        # Ajustes sobre el capital CER y proyección: none, cer, cer_proyectado, a3500, a3500 proyectado
        if self.ajuste_sobre_capital== None:
            ajuste_aplicable = [1] * self.cupones
        elif self.ajuste_sobre_capital == "CER":
            ajuste_aplicable = []
            # Fechas de ratio offseteado
            fecha_cer_base = n_dias_laborales(pd.to_datetime(self.emision),self.dias_lag_ajuste_base)
            ajuste_base = inputs['CER'].loc[fecha_cer_base, 'CER']
            self.ajuste_base = ajuste_base
            fecha_ajuste_si_no_hay_dato = n_dias_laborales(settlement_date, self.dias_lag_ajuste)
            # What-if del índice (YAS "CER a mano"): override POR-OBJETO sobre la
            # copia per-request, mismo patrón que `_a3500_override`. Reemplaza el
            # CER de la liquidación (el que ajusta los cupones cuya fecha todavía
            # no está publicada); los ya publicados no cambian. Sin override
            # seteado el comportamiento es idéntico al de siempre.
            _indice_ov = getattr(self, '_indice_override', None)
            for i in range(self.cupones):
                fecha_ajuste_actual = n_dias_laborales(self.fechas_cupon[i],self.dias_lag_ajuste)
                ajuste_actual = inputs['CER'].loc[fecha_ajuste_actual, 'CER'] if fecha_ajuste_actual in inputs['CER'].index else (_indice_ov if _indice_ov is not None else inputs['CER'].loc[fecha_ajuste_si_no_hay_dato]['CER'])
                ratio_aplicable = ajuste_actual / ajuste_base
                ajuste_aplicable.append(ratio_aplicable)

            self.fecha_ajuste_actual = fecha_ajuste_actual #aca
            self.ajuste_actual = ajuste_actual #aca 
            self.fecha_cer_base = fecha_cer_base
            self.ajuste_aplicable = ajuste_aplicable

        elif self.ajuste_sobre_capital == "CER PROYECTADO":
            ajuste_aplicable = []
            indice_aplicable = []
            # Fechas de ratio offseteado
            fecha_cer_base = n_dias_laborales(pd.to_datetime(self.emision),self.dias_lag_ajuste_base)
            ajuste_base = inputs['cer_proyectado'].loc[fecha_cer_base, 'CER']
            self.ajuste_base = ajuste_base
            fecha_ajuste_si_no_hay_dato = n_dias_laborales(settlement_date, self.dias_lag_ajuste)
            for i in range(self.cupones):
                fecha_ajuste_actual = n_dias_laborales(self.fechas_cupon[i],self.dias_lag_ajuste)
                ajuste_actual = inputs['cer_proyectado'].loc[fecha_ajuste_actual, 'CER'] if fecha_ajuste_actual in inputs['cer_proyectado'].index else inputs['cer_proyectado'].loc[fecha_ajuste_si_no_hay_dato]['CER']
                ratio_aplicable = ajuste_actual / ajuste_base
                ajuste_aplicable.append(ratio_aplicable)
                indice_aplicable.append((fecha_ajuste_actual,ajuste_actual))

            self.indice_aplicable = indice_aplicable
            self.fecha_cer_base = fecha_cer_base
            self.ajuste_aplicable = ajuste_aplicable

        elif self.ajuste_sobre_capital == "UVA PROYECTADO":
            ajuste_aplicable = []
            indice_aplicable = []
            # Fechas de ratio offseteado
            fecha_uva_base = n_dias_laborales(pd.to_datetime(self.emision),self.dias_lag_ajuste_base)
            ajuste_base = inputs['uva_proyectado'].loc[fecha_uva_base, 'UVA']
            self.ajuste_base = ajuste_base
            fecha_ajuste_si_no_hay_dato = n_dias_laborales(settlement_date, self.dias_lag_ajuste)
            for i in range(self.cupones):
                fecha_ajuste_actual = n_dias_laborales(self.fechas_cupon[i],self.dias_lag_ajuste)
                ajuste_actual = inputs['uva_proyectado'].loc[fecha_ajuste_actual, 'UVA'] if fecha_ajuste_actual in inputs['uva_proyectado'].index else inputs['uva_proyectado'].loc[fecha_ajuste_si_no_hay_dato]['UVA']
                ratio_aplicable = ajuste_actual #/ ajuste_base
                ajuste_aplicable.append(ratio_aplicable)
                indice_aplicable.append((fecha_ajuste_actual,ajuste_actual))

            self.indice_aplicable = indice_aplicable
            self.fecha_uva_base = fecha_uva_base
            self.ajuste_aplicable = ajuste_aplicable

        elif self.ajuste_sobre_capital == "UVA":
            ajuste_aplicable = []
            # Fechas de ratio offseteado
            fecha_uva_base = n_dias_laborales(pd.to_datetime(self.emision),self.dias_lag_ajuste_base)
            ajuste_base = inputs['UVA'].loc[fecha_uva_base, 'UVA']
            self.ajuste_base = ajuste_base
            fecha_ajuste_si_no_hay_dato = n_dias_laborales(settlement_date, self.dias_lag_ajuste)
            # UVA de la liquidación (con su lag). El BCRA publica hasta HOY y
            # la serie observada se corta ahí (indices.main): con lag 0 y
            # liquidación 24 hs esa fecha todavía no está (antes, KeyError).
            # Ahí va el último UVA publicado llevado con el CER (ver
            # `uva_sin_publicar`); con la fecha publicada, el de siempre.
            # What-if del índice (YAS "UVA a mano"): override POR-OBJETO sobre la
            # copia per-request (`_indice_override`, como `_a3500_override`):
            # reemplaza el UVA de la liquidación; los cupones con UVA ya
            # publicado no cambian. Sin override, lo de siempre.
            _indice_ov = getattr(self, '_indice_override', None)
            if _indice_ov is not None:
                uva_liquidacion = _indice_ov
            elif fecha_ajuste_si_no_hay_dato in inputs['UVA'].index:
                uva_liquidacion = inputs['UVA'].loc[fecha_ajuste_si_no_hay_dato]['UVA']
            else:
                uva_liquidacion = uva_sin_publicar(fecha_ajuste_si_no_hay_dato)
            for i in range(self.cupones):
                fecha_ajuste_actual = n_dias_laborales(self.fechas_cupon[i],self.dias_lag_ajuste)
                ajuste_actual = inputs['UVA'].loc[fecha_ajuste_actual, 'UVA'] if fecha_ajuste_actual in inputs['UVA'].index else uva_liquidacion
                ratio_aplicable = ajuste_actual #/ ajuste_base
                ajuste_aplicable.append(ratio_aplicable)

            self.fecha_uva_base = fecha_uva_base
            self.fecha_ajuste_liquidacion = fecha_ajuste_si_no_hay_dato
            self.ajuste_liquidacion = uva_liquidacion
            self.ajuste_aplicable = ajuste_aplicable

        elif self.ajuste_sobre_capital == "A3500":
            ajuste_aplicable = []
            for i in range(self.cupones):
                fecha_ajuste_actual = n_dias_laborales(self.fechas_cupon[i],self.dias_lag_ajuste)
                # A3500 "actual" (FX corriente) para cupones futuros. Override what-if
                # POR-OBJETO (`_a3500_override`, seteado en la copia per-request) en vez
                # de mutar el global `inputs['a3500']` (eso corrompía el A3500 de todo el
                # proceso). Sin override seteado el comportamiento es idéntico al previo.
                _a3500_cur = self._a3500_override if getattr(self, '_a3500_override', None) is not None else inputs['a3500'].iloc[-1]['tca3500']
                ajuste_actual = inputs['a3500'].loc[fecha_ajuste_actual, 'tca3500'] if fecha_ajuste_actual in inputs['a3500'].index else _a3500_cur
                ratio_aplicable = ajuste_actual
                ajuste_aplicable.append(ratio_aplicable)
        elif self.ajuste_sobre_capital == "A3500 PROYECTADO":
            ajuste_aplicable = []
            for i in range(self.cupones):
                fecha_ajuste_actual = n_dias_laborales(self.fechas_cupon[i],self.dias_lag_ajuste)
                ajuste_actual = inputs['a3500_proyectado'].loc[fecha_ajuste_actual, 'tca3500'] if fecha_ajuste_actual in inputs['a3500_proyectado'].index else inputs['a3500_proyectado'].iloc[-1]['tca3500']
                ratio_aplicable = ajuste_actual
                ajuste_aplicable.append(ratio_aplicable)

        self.numero_ajuste_sobre_capital = np.array(ajuste_aplicable) * self.factor_capitalizacion


        cf_cpn = {
            "Fechas": self.fechas_cupon,
            # Fecha HÁBIL de pago de la misma fila (la de cashflow_pmt): TIR,
            # precio, duration, convexidad y TR descuentan a ESTA fecha — la
            # plata entra el día hábil de pago, no en la fecha nominal del cupón
            # (mismo criterio que 1816 / la mesa). Los montos, el devengamiento
            # y el filtro por liquidación siguen por la fecha de cupón.
            "FechaPago": self.fechas_pago_cupon_habil,
            "Intereses": self.intereses,
            "Amortización": self.amortizacion,
            "Ajuste": self.numero_ajuste_sobre_capital,
            "Total": (self.intereses + self.amortizacion)*self.numero_ajuste_sobre_capital / self.valor_nominal
        }
        cf_pmt = {
            "Fechas": self.fechas_pago_cupon_habil,
            "Intereses": self.intereses,
            "Amortización": self.amortizacion,
            "Ajuste": self.numero_ajuste_sobre_capital,
            "Total": (self.intereses + self.amortizacion)*self.numero_ajuste_sobre_capital / self.valor_nominal

        }


        self.cashflow_cpn_full = pd.DataFrame(cf_cpn)
        self.cashflow_pmt_full = pd.DataFrame(cf_pmt)
        self.cashflow_cpn = self.cashflow_cpn_full[self.cashflow_cpn_full['Fechas'] > self.fecha_settlement].copy()
        self.cashflow_pmt = self.cashflow_pmt_full[self.cashflow_pmt_full['Fechas'] > self.fecha_settlement].copy()

        self.valor_residual = self.valor_nominal - sum(self.cashflow_cpn_full['Amortización'][self.cashflow_cpn_full['Fechas'] <= self.fecha_settlement]) # cada 100 o %

        # Días desde la liquidación hasta el PAGO hábil del último flujo remanente:
        # es el plazo que anualiza la TNA "plazo remanente" (LECAPs / bullets),
        # consistente con la TIR que descuenta a FechaPago. Los flujos remanentes
        # son la cola cronológica del cronograma, así que el último pago es el
        # último del array (numpy directo: el .max() del Series de objetos
        # costaba ~25 µs por cálculo).
        self.dias_al_pago = (int((self.fechas_pago_cupon_habil[-1] - self.fecha_settlement).days) if len(self.cashflow_cpn)
                             else int((self.vencimiento - self.fecha_settlement).days))

        #return print(self.cashflow_cpn,"\n" ,self.cashflow_pmt)

    def calcula_intereses_corridos(self, settlement_date=None, _flujos_generados=False):
        """
        Calcula los intereses corridos del bono desde el último pago de cupón hasta la fecha actual
        o una fecha de liquidación especificada.

        Parámetros:
        - settlement_date (opcional): La fecha hasta la cual se calcularán los intereses corridos.
          Si no se proporciona, se utilizará la fecha actual.
        - _flujos_generados (interno): True cuando el caller ACABA de correr
          generate_cashflows(settlement_date) sobre este mismo objeto (calcula_tirea /
          calcula_precio): se reutilizan esos flujos en vez de regenerarlos. Cada
          valuación generaba los cashflows dos veces (~la mitad del costo del
          cálculo); el resultado es idéntico porque son los mismos flujos para la
          misma fecha. Default False = comportamiento de siempre.

        Retorna:
        - Los intereses corridos del bono.
        """
        if not _flujos_generados:
            self.generate_cashflows(settlement_date)

        # Sobre los arrays que armaron cashflow_cpn_full (mismos valores): cada
        # máscara + .loc de pandas costaba ~150 µs por cálculo, y acá había tres
        # (más el min/max). Semántica idéntica: emisión si la liquidación es
        # anterior o igual al primer cupón; si no, el último cupón <= liquidación;
        # siguiente = el primer cupón > liquidación (NaT si no queda ninguno,
        # como el .min() vacío de antes).
        _fechas = np.asarray(self.fechas_cupon)
        _s = self.fecha_settlement
        _pas = _fechas[_fechas <= _s]
        _fut = _fechas[_fechas > _s]
        fecha_ultimo_cpn = self.emision if _s <= min(_fechas) else max(_pas)
        if not len(_fut):
            # Antes esto moría más abajo con un AttributeError críptico
            # ('float' object has no attribute 'day'): el bono ya venció a esa
            # liquidación. Mismo efecto (excepción → error por item / #N/A en
            # el add-in), mensaje legible.
            raise ValueError(f"Sin flujos remanentes: {self.codigo} ya venció a la liquidación {_s:%d/%m/%Y}")
        fecha_siguiente_cpn = min(_fut)

        # Calcular días transcurridos desde el último pago de cupón según la convención que corresponda
        if self.convencion_devengamiento == "Actual":
            dias_transcurridos = (self.fecha_settlement - fecha_ultimo_cpn).days
        elif self.convencion_devengamiento == "ISMA-30":
            dias_transcurridos = days360(fecha_ultimo_cpn, self.fecha_settlement, 'EU')
        elif self.convencion_devengamiento == "NASD-30":
            dias_transcurridos = days360(fecha_ultimo_cpn, self.fecha_settlement, 'US_NASD')

        # Calcular días entre cupones (no utilizo la frecuencia )
        if self.convencion_devengamiento == "Actual":
            dias_entre_cpn_total = (fecha_siguiente_cpn - fecha_ultimo_cpn).days
        elif self.convencion_devengamiento == "ISMA-30":
            dias_entre_cpn_total = days360(fecha_ultimo_cpn, fecha_siguiente_cpn, 'EU')
        elif self.convencion_devengamiento == "NASD-30":
            dias_entre_cpn_total = days360(fecha_ultimo_cpn, fecha_siguiente_cpn, 'US_NASD')

        # Calcular días remanentes
        if self.cupones == 1:
            # Bullet / LECAP: hasta el PAGO hábil, no la fecha nominal — es el
            # plazo de la TNA días/365 y el que descuenta la TIR (FechaPago).
            _fecha_pago_sig = self.fechas_pago_cupon_habil[int(np.flatnonzero(_fechas == fecha_siguiente_cpn)[0])]
            dias_remanentes = (_fecha_pago_sig - self.fecha_settlement).days
        else:
            if self.convencion_devengamiento == "Actual":
                dias_remanentes = (fecha_siguiente_cpn - self.fecha_settlement).days
            elif self.convencion_devengamiento == "ISMA-30":
                dias_remanentes = days360(self.fecha_settlement, fecha_siguiente_cpn, 'EU')
            elif self.convencion_devengamiento == "NASD-30":
                dias_remanentes = days360(self.fecha_settlement, fecha_siguiente_cpn, 'US_NASD')

        # Fila del próximo cupón (la primera con esa fecha, como el .loc[].iloc[0])
        _idx_sig = int(np.flatnonzero(_fechas == fecha_siguiente_cpn)[0])
        interes_aplicable_corrido = self.intereses[_idx_sig]
        ajuste_aplicable_corrido = self.numero_ajuste_sobre_capital[_idx_sig]

        # Calcular los intereses corridos
        # `numero_ajuste_sobre_capital` YA trae el factor de capitalización (ver
        # generate_cashflows). Hasta el 18/12 se multiplicaba otra vez acá y se
        # dividía al armar el valor técnico: el valor técnico salía bien pero
        # los corridos quedaban inflados por el factor (DICP ×1,27, CUAP ×1,39),
        # y con ellos el precio clean y el interés / principal del ticket.
        intereses_corridos = interes_aplicable_corrido * (dias_transcurridos / dias_entre_cpn_total) * ajuste_aplicable_corrido / self.valor_nominal  # dias pasados/dias año

        self.intereses_corridos = intereses_corridos
        self.dias_corridos = dias_transcurridos
        self.dias_remanentes = dias_remanentes
        self.ultimo_cupon = fecha_ultimo_cpn
        self.proximo_cupon = fecha_siguiente_cpn
        self._ajuste_aplicable_corrido = ajuste_aplicable_corrido
        self.valor_tecnico = self.valor_residual * (self._ajuste_aplicable_corrido) / self.valor_nominal + self.intereses_corridos


        return intereses_corridos


    def calcula_tirea(self, precio, settlement_date=None, _flujos_generados=False):
        """
        Calcula la tasa interna de retorno efectiva anual (TIREA) de un instrumento financiero,
        utilizando el método de Newton-Raphson para encontrar la tasa de descuento que iguala
        el valor presente neto de los flujos de caja al precio dado.

        Parámetros:
        - precio: El precio actual del instrumento financiero.
        - settlement_date (opcional): La fecha de liquidación para el cálculo de los flujos de caja.
        Si no se proporciona, se calcula automáticamente.

        Proceso:
        1. Validación del Precio:
        - Verifica que el precio proporcionado sea mayor que cero.
        2. Generación de Flujos de Caja:
        - Utiliza el método generate_cashflows para generar los flujos de caja del instrumento.
        3. Preparación de Datos para el Cálculo:
        - Filtra los flujos de caja desde la fecha de liquidación y ajusta con el precio.
        4. Cálculo de la TIREA:
        - Utiliza el método de Newton-Raphson (damped) para encontrar la tasa de descuento.
          Incluye el cálculo del valor presente neto y su derivada fusionados en una sola
          llamada a np.power por iteración. El damping protege contra pasos que caerían
          en zona inválida (1+r <= 0), típico en bonos con paridad extrema.
        - Realiza iteraciones hasta alcanzar la precisión deseada o el máximo de iteraciones.
        5. Calcula TNA según convención

        Retorna:
        - La tasa interna de retorno efectiva anual (TIREA) del instrumento financiero.

        Nota:
        - Este método asume una comprensión básica del método de Newton-Raphson,
        más detalles en: https://es.wikipedia.org/wiki/M%C3%A9todo_de_Newton
        - _flujos_generados (interno): True cuando el caller YA dejó sobre este
          objeto los flujos + intereses corridos de ESTA liquidación (memo de
          cashflows de backend.services.pricing): se salta la generación, que
          no depende del precio y era ~60 % del costo de cada TIR. Default
          False = comportamiento de siempre.
        """
        if not _flujos_generados:
            self.generate_cashflows(settlement_date)
            self.calcula_intereses_corridos(settlement_date, _flujos_generados=True)
        if precio <= 0:
            raise ValueError("No se ingresó un precio válido")
        if self.quote_price_cnv == 'CLEAN':
            self.precio = precio * (self.valor_residual / self.valor_nominal) + self.intereses_corridos
            self.precio_clean = precio
        else:
            self.precio = precio
            self.precio_clean = (precio - self.intereses_corridos) / (self.valor_residual / self.valor_nominal)
        # adjunto calculo de paridad
        self.paridad = self.precio / self.valor_tecnico

        cf = self.cashflow_cpn[self.cashflow_cpn['Fechas'] > self.fecha_settlement]
        nueva_fila = {
            'Fechas': self.fecha_settlement,
            'FechaPago': self.fecha_settlement,
            'Intereses': 0,
            'Amortización': 0,
            'Ajuste': 0,
            'Total': - self.precio
        }
        cf = pd.concat([pd.DataFrame([nueva_fila]), cf], ignore_index=True)

        # Pre-extraer arrays para Newton-Raphson vectorizado (evita iterrows en el loop).
        # Descuento a la fecha HÁBIL de pago (FechaPago), no a la del cupón.
        _totals = cf['Total'].to_numpy(dtype=np.float64)
        _t_years = _cf_yearfracs(cf['FechaPago'], self.fecha_settlement)

        # VP y derivada fusionados: una sola llamada a np.power por iteración.
        # VP(r)   = Σ cf · (1+r)^(-t)
        # VP'(r)  = -Σ cf · t · (1+r)^(-t-1) = -(1/(1+r)) · Σ cf · t · (1+r)^(-t)
        def vp_y_derivada(tasa):
            base = 1.0 + tasa
            if not np.isfinite(tasa) or base <= 0.0:
                return np.nan, np.nan
            with np.errstate(invalid="ignore", divide="ignore"):
                df = np.power(base, -_t_years)      # (1+r)^(-t) — UNA sola potencia
                cf_df = _totals * df
                vp = float(np.sum(cf_df))
                dvp = -float(np.sum(cf_df * _t_years)) / base
            return vp, dvp

        # Método de Newton-Raphson https://es.wikipedia.org/wiki/M%C3%A9todo_de_Newton (me aproximo usando la pendiente derivada)
        # Semilla por paridad: TIR típica según zona de precio del bono en Argentina.
        tasa_actual = (
            0.3755 if 0.2 <= self.paridad < 0.3 else
            0.3255 if 0.3 <= self.paridad < 0.4 else
            0.2754 if 0.4 <= self.paridad < 0.5 else
            0.2253 if 0.5 <= self.paridad < 0.6 else
            0.1947 if 0.6 <= self.paridad < 0.7 else
            0.1391 if 0.7 <= self.paridad < 0.8 else
            0.0835 if 0.8 <= self.paridad < 0.9 else
            0.0501 if 0.9 <= self.paridad < 1.0 else
            -0.1201 if 1.0 <= self.paridad < 1.1 else
            -0.3000 if 1.1 <= self.paridad < 1.2 else
            -0.7000 if 1.2 <= self.paridad < 1.3 else
            -0.7500 if 1.3 <= self.paridad < 1.4 else
            -0.8000 if 1.4 <= self.paridad < 1.5 else
            -0.900000 if 1.5 <= self.paridad < 1.6 else
            -0.95 if 1.6 <= self.paridad < 1.7 else
            -0.99 if 1.7 <= self.paridad < 1.8 else
            -0.999 if 1.8 <= self.paridad < 1.9 else
            -0.9999 if 1.9 <= self.paridad < 2.0 else
            -0.99999 if self.paridad >= 2 else 0.01
        )

        precision = 1e-4
        max_iteraciones = 100  # Newton cuadrático con damping no necesita más

        for _ in range(max_iteraciones):
            vp_actual, derivada_actual = vp_y_derivada(tasa_actual)

            # Guard: si VP o derivada son inválidos o la derivada es cero, cortamos
            if not np.isfinite(vp_actual) or not np.isfinite(derivada_actual) or derivada_actual == 0.0:
                break

            paso = vp_actual / derivada_actual
            tasa_nueva = tasa_actual - paso

            # Damped Newton: si el paso cae en zona inválida (1+r <= 0), halving hasta zona válida.
            # En el caso normal este loop no se ejecuta (overhead cero).
            damping = 0
            while (not np.isfinite(tasa_nueva) or tasa_nueva <= -1.0) and damping < 30:
                paso *= 0.5
                tasa_nueva = tasa_actual - paso
                damping += 1

            # Si ni siquiera con damping se recuperó, cortamos
            if not np.isfinite(tasa_nueva) or tasa_nueva <= -1.0:
                break

            if abs(tasa_nueva - tasa_actual) < precision:
                tasa_actual = tasa_nueva
                break

            tasa_actual = tasa_nueva

        # Red de seguridad (18/12). El corte de arriba es por tamaño del PASO, y
        # cerca de -100 % el paso de Newton es ≈ (1+r)/t: con las semillas de
        # paridad ≥ 1,8 (-99,9 % o más abajo) el primer paso ya es < 1e-4 y el
        # loop "convergía" en la semilla. Un bono largo de cupón alto a paridad
        # 1,9 mostraba -99,99 % con la raíz real en +6,9 %. Si lo que quedó no
        # es raíz, se busca por bisección; en una convergencia normal el
        # residuo es ~1e-8 del precio y esto no corre (mismo resultado, bit a bit).
        vp_fin, _d = vp_y_derivada(tasa_actual)
        if not np.isfinite(vp_fin) or abs(vp_fin) > 1e-4 * abs(self.precio):
            raiz = _raiz_por_biseccion(lambda r: vp_y_derivada(r)[0])
            if raiz is not None:
                tasa_actual = raiz

        # Defensivo: si por cualquier razón tasa_actual fuese complejo, quedarse con la parte real.
        self.tirea = float(np.real(tasa_actual))

        # Cálculo TNA según cnv
        if self.cnv_tna == 'plazo remanente':
            # Hasta el PAGO hábil del último flujo (consistente con la TIR)
            dias_al_vto = getattr(self, 'dias_al_pago', None) or (self.vencimiento - self.fecha_settlement).days
            self.tna = tir_a_tna(self.tirea, dias_al_vto, self.convencion_base)
        else:
            self.tna = tir_a_tna(self.tirea, self.cnv_tna, self.convencion_base)

        return self.tirea

    def calcula_precio(self, tasa_descuento, settlement_date=None, _flujos_generados=False):
        '''
        Calcula el precio de un instrumento financiero utilizando una tasa de descuento dada.
        El precio se calcula como el valor presente de los flujos de caja futuros del instrumento.

        Parámetros:
        - tasa_descuento: La tasa de descuento a utilizar para el cálculo del precio. Siempre TIREA
        - settlement_date (opcional): La fecha de liquidación para el cálculo de los flujos de caja.
        Si no se proporciona, se calcula automáticamente.

        Proceso:
        1. Generación de Flujos de Caja:
        - Utiliza el método generate_cashflows para generar los flujos de caja del instrumento.
        2. Cálculo del Precio:
        - Calcula el valor presente de los flujos de caja utilizando la tasa de descuento proporcionada.
        - Filtra los flujos de caja desde la fecha de liquidación.

        Retorna:
        - El precio del instrumento financiero, basado en la tasa de descuento dada.
        - _flujos_generados: ver calcula_tirea.
        '''
        # Generar los flujos de caja (una sola vez: intereses corridos los reutiliza)
        if not _flujos_generados:
            self.generate_cashflows(settlement_date)
            self.calcula_intereses_corridos(settlement_date, _flujos_generados=True)

        # Almacena nueva tasa:
        self.tirea = tasa_descuento.real
        # Almacena nueva tasa en versión TNA
        if self.cnv_tna == 'plazo remanente':
            dias_al_vto = getattr(self, 'dias_al_pago', None) or (self.vencimiento - self.fecha_settlement).days
            self.tna = tir_a_tna(tasa_descuento.real,dias_al_vto,self.convencion_base)
        else:
            self.tna = tir_a_tna(tasa_descuento.real,self.cnv_tna,self.convencion_base)



        # Filtrar los flujos de caja desde la fecha de liquidación
        cf = self.cashflow_cpn[self.cashflow_cpn['Fechas'] > self.fecha_settlement]

        # Calcular el valor presente de los flujos de caja (vectorizado), descontando
        # a la fecha hábil de pago
        _totals = cf['Total'].to_numpy(dtype=np.float64)
        _t_years = _cf_yearfracs(cf['FechaPago'], self.fecha_settlement)
        precio = _pv_vec(_totals, _t_years, tasa_descuento.real)

        self.precio = precio
        self.precio_clean = (precio - self.intereses_corridos) / (self.valor_residual / self.valor_nominal)
        # Adjunto cálculo de paridad
        self.paridad = self.precio / self.valor_tecnico

        if self.quote_price_cnv == 'CLEAN':
            show_px = self.precio_clean
        else:
            show_px = self.precio

        return round(show_px, 8)
    
    def calcula_average_life(self, settlement_date=None):
        """
        Average Life (WAL) = sum(capital_t * t_t) / sum(capital_t),
        donde t_t son años desde settlement a cada pago de capital.
        Calcula la vida promedio ponderada de un bono, que es una medida del tiempo promedio,
        es independiente de la tasa de descuento, hasta que se reciben los pagos de capital.
        Parámetros:
        - settlement_date (opcional): La fecha de liquidación para el cálculo de los flujos de caja.
        Si no se proporciona, se calcula automáticamente.
        Retorna:
        - La vida promedio ponderada (WAL) del bono, que es una medida del tiempo promedio ponderado
            hasta que se reciben los pagos de capital.
        """
        # Genera los flujos de caja
        self.generate_cashflows(settlement_date)

        # Filtrar los flujos de caja desde la fecha de liquidación
        cf = self.cashflow_cpn[self.cashflow_cpn['Fechas'] > self.fecha_settlement]

        # WAL (vectorizado), en años hasta la fecha hábil de pago
        capital = cf['Amortización'].to_numpy(dtype=np.float64)
        _t_years = _cf_yearfracs(cf['FechaPago'], self.fecha_settlement)
        al = float(np.sum(capital * _t_years) / np.sum(capital))


        self.average_life = al
        return al



    def calcula_duration(self, tasa_descuento, settlement_date=None):
        """
        Calcula la duración de un bono utilizando una tasa de descuento dada.
        La duración se calcula como la suma ponderada de los tiempos hasta cada flujo de caja,
        dividida por el precio del bono.

        Parámetros:
        - tasa_descuento: La tasa de descuento a utilizar para el cálculo de la duración. Siempre TIREA
        - settlement_date (opcional): La fecha de liquidación para el cálculo de los flujos de caja.
            Si no se proporciona, se calcula automáticamente.

        Retorna:
        - La duración del bono, que es una medida del tiempo promedio ponderado hasta la recepción
            de los flujos de caja.
        """
        # Generar los flujos de caja
        self.generate_cashflows(settlement_date)

        # Filtrar los flujos de caja desde la fecha de liquidación
        cf = self.cashflow_cpn[self.cashflow_cpn['Fechas'] > self.fecha_settlement]

        # Calcular precio y duración (vectorizado), t = años hasta la fecha hábil de pago
        _totals = cf['Total'].to_numpy(dtype=np.float64)
        _t_years = _cf_yearfracs(cf['FechaPago'], self.fecha_settlement)
        _df = np.power(1.0 + tasa_descuento.real, -_t_years)
        _pv = _totals * _df

        precio = float(np.sum(_pv))
        duration = float(np.sum(_pv * _t_years)) / precio

        self.duration = duration
        return duration

    def calcula_modified_duration(self, tasa_descuento, settlement_date=None):
        """
        Calcula la duración modificada de un bono utilizando una tasa de descuento dada.
        La duración modificada mide la sensibilidad del precio del bono a los cambios en las tasas de interés.

        Parámetros:
        - tasa_descuento: La tasa de descuento a utilizar para el cálculo de la duración modificada. Siempre TIREA
        - settlement_date (opcional): La fecha de liquidación para el cálculo de los flujos de caja.
          Si no se proporciona, se calcula automáticamente.

        Retorna:
        - La duración modificada del bono.
        """
        # Primero, calcular la duración de Macaulay
        duracion_macaulay = self.calcula_duration(tasa_descuento.real, settlement_date)

        # Calcular la duración modificada
        modified_duration = duracion_macaulay / (1 + tasa_descuento.real)

        self.modified_duration = modified_duration

        return modified_duration

    def calcula_convexity(self, tasa_descuento, settlement_date=None):
        """
        Convexidad del bono respecto de la TIREA: C = (1/P) · d²P/dy².

        Con P(y) = Σ CF_i · (1+y)^(−t_i):  d²P/dy² = Σ CF_i · t_i·(t_i+1) · (1+y)^(−t_i−2),
        o sea  C = Σ t_i·(t_i+1)·PV_i / (P · (1+y)²).  Es la que cierra
        ΔP/P ≈ −MD·Δy + ½·C·Δy² (verificado contra el precio exacto en
        tests/test_sensibilidades.py). Hasta el 04/12 la fórmula usaba t² en vez
        de t·(t+1) y dividía dos veces por (1+y)²: un bullet a 1 año al 30 %
        daba 0,35 en vez de 1,18 (nadie la consumía; el comentario decía
        "parece falso").

        Parámetros:
        - tasa_descuento: TIREA (efectiva anual, fracción).
        - settlement_date (opcional): La fecha de liquidación para el cálculo de los flujos de caja.
          Si no se proporciona, se calcula automáticamente.

        Retorna:
        - La convexidad del bono (en años²; Bloomberg la muestra dividida por 100).
        """
        return self.calcula_sensibilidades(tasa_descuento, settlement_date)['convexity']

    def calcula_sensibilidades(self, tasa_descuento, settlement_date=None, _flujos_generados=False):
        """
        Duration de Macaulay, duration modificada, convexidad y average life
        con UNA generación de flujos y una pasada (`sensibilidades_de_flujos`).
        Deja `self.duration`, `self.modified_duration`, `self.convexity` y
        `self.average_life`, igual que los cuatro métodos sueltos.

        `_flujos_generados=True`: reutiliza los cashflows que `calcula_tirea` /
        `calcula_precio` acaban de generar para ESTA liquidación (mismo patrón
        que `calcula_intereses_corridos`).

        Retorna un dict {duration, modified_duration, convexity, average_life}.
        """
        if not _flujos_generados:
            self.generate_cashflows(settlement_date)
        cf = self.cashflow_cpn[self.cashflow_cpn['Fechas'] > self.fecha_settlement]
        duration, modified, convexity, average_life = sensibilidades_de_flujos(
            cf, self.fecha_settlement, tasa_descuento)
        self.duration = duration
        self.modified_duration = modified
        self.convexity = convexity
        self.average_life = average_life
        return {'duration': duration, 'modified_duration': modified,
                'convexity': convexity, 'average_life': average_life}

    def calcula_total_return(self, tirea_inicial, tirea_final, terminal_date,settlement_date=None):
        # Identificar y sumar los cupones cobrados
        self.generate_cashflows(settlement_date)
        terminal_dt = datetime.strptime(terminal_date, '%d/%m/%Y').date()
        fechas_cpn_cobrados = (self.cashflow_cpn_full['Fechas'] > self.fecha_settlement) & (self.cashflow_cpn_full['Fechas'] <= terminal_dt)
        cupones_cobrados = self.cashflow_cpn_full.loc[fechas_cpn_cobrados, 'Total'].sum()

        # Calcula el precio final del bono usando la tirea_final (vectorizado)
        cf_final = self.cashflow_cpn[self.cashflow_cpn['Fechas'] > terminal_dt]
        _totals_f = cf_final['Total'].to_numpy(dtype=np.float64)
        _t_years_f = _cf_yearfracs(cf_final['FechaPago'], terminal_dt)
        precio_final = _pv_vec(_totals_f, _t_years_f, tirea_final)

        # Calcula el precio inicial del bono usando la tirea_inicial (vectorizado)
        cf_inicial = self.cashflow_cpn[self.cashflow_cpn['Fechas'] > self.fecha_settlement]
        _totals_i = cf_inicial['Total'].to_numpy(dtype=np.float64)
        _t_years_i = _cf_yearfracs(cf_inicial['FechaPago'], self.fecha_settlement)
        precio_inicial = _pv_vec(_totals_i, _t_years_i, tirea_inicial)

        # precio_inicial = self.calcula_precio(tasa_descuento=tirea_inicial, settlement_date=settlement_date)

        # Calcular ganancia/pérdida de capital
        ganancia_capital = precio_final - precio_inicial


        # Calcular el total return
        total_return = (ganancia_capital + cupones_cobrados) / precio_inicial
        inverse_pnl = (1 / (1+total_return))- 1

        # Formatear 'total_return' como un porcentaje con 6 decimales
        total_return_formatted = "{:.6%}".format(total_return)
        inverse_pnl_formatted = "{:.6%}".format(inverse_pnl)


        trdf = pd.DataFrame({
        'Fecha Inicial': [self.fecha_settlement.strftime("%d/%m/%Y")],
        'Fecha Terminal': [terminal_date],
        'Px inicial': [precio_inicial],
        'Px final': [precio_final],
        'P&L Capital': [ganancia_capital],
        'Cupones Cobrados': [cupones_cobrados],
        'Total Return': [total_return_formatted],
        'Inverse P&L': [inverse_pnl_formatted]

            })

        trdf_vertical = trdf.transpose()
        trdf_vertical.columns = ['Total Return Valores']

        return trdf_vertical

    def genera_ticket(self, precio_ticket, nominales_ticket=1000000, settlement_date=None, tipo_de_cambio_aplicable=None):
        """
        Genera un ticket con el precio de mercado.

        Parámetros:
        - precio_ticket: Precio de mercado según convención.
        - nominales_ticket: Nominales del ticket (por defecto 1,000,000).
        - settlement_date: Fecha de liquidación (opcional).
        - tipo_de_cambio_aplicable (exclusivo para DLK)

        Retorna:
        - ticket en formato DataFrame vertical.
        """
        # Fx aplicable ad hoc para instrumentos dlk actualiza ultimo fx a3500
        if tipo_de_cambio_aplicable is not None:
            fecha_especifica_override = hoy_ar().isoformat()  # Formato 'YYYY-MM-DD' (fecha BA)
            a3500_override = tipo_de_cambio_aplicable  # USBMEPSIOPEL0MAY Valor que desea establecer
            inputs['a3500'].loc[fecha_especifica_override, 'tca3500'] = a3500_override

        # Calcular interés corrido y TIREA
        self.calcula_tirea(precio_ticket, settlement_date)
        self.calcula_intereses_corridos(settlement_date)

        # Badlar aplicable
        badlar_aplicable = inputs['badlar'].tail(5)["BADLAR"].mean()
        cnv_dias_al_vto = (self.vencimiento - self.fecha_settlement).days if self.cnv_tna == 'plazo remanente' else self.cnv_tna
        # Tamar aplicable
        tamar_aplicable = inputs['tamar'].tail(5)["TAMAR"].mean()
        cnv_dias_al_vto = (self.vencimiento - self.fecha_settlement).days if self.cnv_tna == 'plazo remanente' else self.cnv_tna

        # Definir valores comunes del ticket
        ticket = {
            'Nombre': self.codigo,
            'Vencimiento:': self.vencimiento.strftime('%d-%m-%Y'),
            'Fecha Liquidación': self.fecha_settlement.strftime('%d-%m-%Y'),
            'Precio': self.precio,
            'VN ticket': int(nominales_ticket),
            'Monto Total': nominales_ticket * self.precio,
            'Principal': nominales_ticket * self.precio_clean * self.valor_residual / self.valor_nominal,
            'Interés': nominales_ticket * self.intereses_corridos,
            'Días Devengados': self.dias_corridos,
            'TIREA': self.tirea,
            'TNA': self.tna,
            'TEM': (1 + self.tirea) ** (30 / 360) - 1,
            'Convención TNA': f'{int(cnv_dias_al_vto)}/{int(self.convencion_base)}',
            'Paridad': f'{round(self.paridad * 100, 2)}%',
            'Duration': f'{round(self.calcula_sensibilidades(self.tirea, settlement_date)["duration"],4)}',
            'Modified Duration': f'{round(self.modified_duration,4)}',
            'Convexity': f'{round(self.convexity,4)}',
            'Average Life': f'{round(self.average_life,4)}',
            'Valor Residual': f'{round(self.valor_residual, 2)}%',
            'Callable': f'{self.callable}',
            'Calificación': f'{self.calificacion}'
        }

        # Añadir detalles específicos si la tasa es variable
        if self.tipo_tasa_interes == "VARIABLE" and self.index == "BADLAR":
            ticket.update({
                'Tasa Aplicable': f'{self.index} {badlar_aplicable}%',
                'Margen TNA': self.tna - badlar_aplicable / 100
            })
        if self.tipo_tasa_interes == "VARIABLE" and self.index == "TAMAR":
            ticket.update({
                'Tasa Aplicable': f'{self.index} {tamar_aplicable}%',
                'Margen TNA': self.tna - tamar_aplicable / 100
            })
        if self.tipo_tasa_interes == "VARIABLE_CAP" and self.index == "TAMAR":
            ticket.update({
            'Tasa Aplicable': f'{self.index}: {tamar_aplicable}%',
            'Margen TNA': ((1 + self.tirea )**(32/365)-1) * (365/32) - tamar_aplicable / 100
        })


        # Convertir a DataFrame y formatear
        ticket_pd = pd.DataFrame([ticket]).transpose()
        ticket_pd.columns = ['Valores']

        # Función auxiliar de formateo
        def format_value(value, is_percent=False):
            return "{:,.2f}".format(value).replace(",", "X").replace(".", ",").replace("X", ".") if not is_percent else "{:.4%}".format(value)

        # Aplicar formateo
        for key in ['VN ticket', 'Monto Total', 'Principal', 'Interés']:
            ticket_pd.loc[key, 'Valores'] = format_value(ticket_pd.loc[key, 'Valores'])

        for key in ['TIREA', 'TNA', 'TEM']:
            ticket_pd.loc[key, 'Valores'] = format_value(ticket_pd.loc[key, 'Valores'], is_percent=True)

        if self.tipo_tasa_interes == "VARIABLE":
            ticket_pd.loc['Margen TNA', 'Valores'] = "{:.2%}".format(ticket_pd.loc['Margen TNA', 'Valores'])

        if self.tipo_tasa_interes == "VARIABLE_CAP":
            ticket_pd.loc['Margen TNA', 'Valores'] = "{:.2%}".format(ticket_pd.loc['Margen TNA', 'Valores'])


        # Asignar el último ticket y retornar
        self.ultimo_ticket = ticket_pd
        return ticket_pd

# last update genera ticket tir
    def genera_ticket_tir(self, tir_ticket, nominales_ticket=1000000, settlement_date=None, tipo_de_cambio_aplicable=None):
        """
        Genera un ticket en base a la Tasa Nominal Anual (TNA) según la convención del bono.

        Parámetros:
        - tna_ticket: TNA según convención.
        - nominales_ticket: Nominales del ticket (por defecto 1,000,000).
        - settlement_date: Fecha de liquidación (opcional).

        Retorna:
        - ticket en formato DataFrame vertical.
        """
        #
        if tipo_de_cambio_aplicable is not None:
            fecha_especifica_override = hoy_ar().isoformat()  # Formato 'YYYY-MM-DD' (fecha BA)
            a3500_override = tipo_de_cambio_aplicable  # USBMEPSIOPEL0MAY Valor que desea establecer
            inputs['a3500'].loc[fecha_especifica_override, 'tca3500'] = a3500_override

        # Calcular interés corrido y precio
        self.calcula_intereses_corridos(settlement_date)
        badlar_aplicable = inputs['badlar'].tail(5)["BADLAR"].mean()
        tamar_aplicable = inputs['tamar'].tail(5)["TAMAR"].mean()
        cnv_dias_al_vto = (self.vencimiento - self.fecha_settlement).days if self.cnv_tna == 'plazo remanente' else self.cnv_tna

        # Calcular TIR y precio
        tir = tir_ticket
        precio = self.calcula_precio(tir, settlement_date)

        # Definir valores comunes del ticket
        ticket = {
            'Nombre': self.codigo,
            'Vencimiento:': self.vencimiento.strftime('%d-%m-%Y'),
            'Fecha Liquidación': self.fecha_settlement.strftime('%d-%m-%Y'),
            'Precio': precio,
            'VN ticket': int(nominales_ticket),
            'Monto Total': nominales_ticket * self.precio,
            'Principal': nominales_ticket * self.precio_clean * self.valor_residual / self.valor_nominal,
            'Interés': nominales_ticket * self.intereses_corridos,
            'Días Devengados': self.dias_corridos,
            'TIREA': tir,
            'TNA': self.tna,
            'TEM': (1 + tir) ** (30 / 360) - 1,
            'Convención TNA': f'{int(cnv_dias_al_vto)}/{int(self.convencion_base)}',
            'Paridad': f'{round(self.paridad * 100, 2)}%',
            'Duration': f'{round(self.calcula_sensibilidades(tir, settlement_date)["duration"],4)}',
            'Modified Duration': f'{round(self.modified_duration,4)}',
            'Convexity': f'{round(self.convexity,4)}',
            'Average Life': f'{round(self.average_life,4)}',
            'Valor Residual': f'{round(self.valor_residual, 2)}%',
            'Callable': f'{self.callable}',
            'Calificación': f'{self.calificacion}'
            }

        # Añadir detalles específicos si la tasa es variable
        if self.tipo_tasa_interes == "VARIABLE" and self.index == "BADLAR":
            ticket.update({
                'Tasa Aplicable': f'{self.index} {badlar_aplicable}%',
                'Margen TNA': self.tna - badlar_aplicable / 100
            })
        if self.tipo_tasa_interes == "VARIABLE" and self.index == "TAMAR":
            ticket.update({
                'Tasa Aplicable': f'{self.index} {tamar_aplicable}%',
                'Margen TNA': self.tna - tamar_aplicable / 100
            })
        
        # Convertir a DataFrame y formatear
        ticket_pd = pd.DataFrame([ticket]).transpose()
        ticket_pd.columns = ['Valores']

        # Función auxiliar de formateo
        def format_value(value, is_percent=False):
            return "{:,.2f}".format(value).replace(",", "X").replace(".", ",").replace("X", ".") if not is_percent else "{:.4%}".format(value)

        # Aplicar formateo
        for key in ['VN ticket', 'Monto Total', 'Principal', 'Interés']:
            ticket_pd.loc[key, 'Valores'] = format_value(ticket_pd.loc[key, 'Valores'])

        for key in ['TIREA', 'TNA', 'TEM']:
            ticket_pd.loc[key, 'Valores'] = format_value(ticket_pd.loc[key, 'Valores'], is_percent=True)

        if self.tipo_tasa_interes == "VARIABLE":
            ticket_pd.loc['Margen TNA', 'Valores'] = "{:.2%}".format(ticket_pd.loc['Margen TNA', 'Valores'])

        # Asignar el último ticket y retornar
        self.ultimo_ticket = ticket_pd
        return ticket_pd


    def genera_ticket_tna(self, tna_ticket, nominales_ticket=1000000, settlement_date=None, tipo_de_cambio_aplicable=None):
        """
        Genera un ticket en base a la Tasa Nominal Anual (TNA) según la convención del bono.

        Parámetros:
        - tna_ticket: TNA según convención.
        - nominales_ticket: Nominales del ticket (por defecto 1,000,000).
        - settlement_date: Fecha de liquidación (opcional).

        Retorna:
        - ticket en formato DataFrame vertical.
        """
        #
        if tipo_de_cambio_aplicable is not None:
            fecha_especifica_override = hoy_ar().isoformat()  # Formato 'YYYY-MM-DD' (fecha BA)
            a3500_override = tipo_de_cambio_aplicable  # USBMEPSIOPEL0MAY Valor que desea establecer
            inputs['a3500'].loc[fecha_especifica_override, 'tca3500'] = a3500_override

        # Calcular interés corrido y precio
        self.calcula_intereses_corridos(settlement_date)
        badlar_aplicable = inputs['badlar'].tail(5)["BADLAR"].mean()
        tamar_aplicable = inputs['tamar'].tail(5)["TAMAR"].mean()
        cnv_dias_al_vto = (self.vencimiento - self.fecha_settlement).days if self.cnv_tna == 'plazo remanente' else self.cnv_tna

        # Calcular TIR y precio
        tir = tna_a_tir(tna_ticket, int(cnv_dias_al_vto), int(self.convencion_base))
        precio = self.calcula_precio(tir, settlement_date)

        # Definir valores comunes del ticket
        ticket = {
            'Nombre': self.codigo,
            'Vencimiento:': self.vencimiento.strftime('%d-%m-%Y'),
            'Fecha Liquidación': self.fecha_settlement.strftime('%d-%m-%Y'),
            'Precio': precio,
            'VN ticket': int(nominales_ticket),
            'Monto Total': nominales_ticket * self.precio,
            'Principal': nominales_ticket * self.precio_clean * self.valor_residual / self.valor_nominal,
            'Interés': nominales_ticket * self.intereses_corridos,
            'Días Devengados': self.dias_corridos,
            'TIREA': tir,
            'TNA': tna_ticket,
            'TEM': (1 + tir) ** (30 / 360) - 1,
            'Convención TNA': f'{int(cnv_dias_al_vto)}/{int(self.convencion_base)}',
            'Paridad': f'{round(self.paridad * 100, 2)}%',
            'Duration': f'{round(self.calcula_sensibilidades(tir, settlement_date)["duration"],4)}',
            'Modified Duration': f'{round(self.modified_duration,4)}',
            'Convexity': f'{round(self.convexity,4)}',
            'Average Life': f'{round(self.average_life,4)}',
            'Valor Residual': f'{round(self.valor_residual, 2)}%',
            'Callable': f'{self.callable}',
            'Calificación': f'{self.calificacion}'
            }

        # Añadir detalles específicos si la tasa es variable
        if self.tipo_tasa_interes == "VARIABLE" and self.index == "BADLAR":
            ticket.update({
                'Tasa Aplicable': f'{self.index} {badlar_aplicable}%',
                'Margen TNA': self.tna - badlar_aplicable / 100
            })
        if self.tipo_tasa_interes == "VARIABLE" and self.index == "TAMAR":
            ticket.update({
                'Tasa Aplicable': f'{self.index} {tamar_aplicable}%',
                'Margen TNA': self.tna - tamar_aplicable / 100
            })
        
        # Convertir a DataFrame y formatear
        ticket_pd = pd.DataFrame([ticket]).transpose()
        ticket_pd.columns = ['Valores']

        # Función auxiliar de formateo
        def format_value(value, is_percent=False):
            return "{:,.2f}".format(value).replace(",", "X").replace(".", ",").replace("X", ".") if not is_percent else "{:.4%}".format(value)

        # Aplicar formateo
        for key in ['VN ticket', 'Monto Total', 'Principal', 'Interés']:
            ticket_pd.loc[key, 'Valores'] = format_value(ticket_pd.loc[key, 'Valores'])

        for key in ['TIREA', 'TNA', 'TEM']:
            ticket_pd.loc[key, 'Valores'] = format_value(ticket_pd.loc[key, 'Valores'], is_percent=True)

        if self.tipo_tasa_interes == "VARIABLE":
            ticket_pd.loc['Margen TNA', 'Valores'] = "{:.2%}".format(ticket_pd.loc['Margen TNA', 'Valores'])

        # Asignar el último ticket y retornar
        self.ultimo_ticket = ticket_pd
        return ticket_pd

    def genera_ticket_tna_margen(self, tna_margen_ticket, nominales_ticket=1000000, settlement_date=None):
        """
        Genera un ticket en base a la Tasa Nominal Anual (TNA) según la convención del bono. (SOLO FUNCIONA CON BADLAR)

        Parámetros:
        - tna_ticket: TNA MARGEN BADLAR según convención.
        - nominales_ticket: Nominales del ticket (por defecto 1,000,000).
        - settlement_date: Fecha de liquidación (opcional).

        Retorna:
        - ticket en formato DataFrame vertical.
        """
        # Calcular interés corrido y precio
        self.calcula_intereses_corridos(settlement_date)
        ajuste_aplicable = None
        if self.tipo_tasa_interes == "VARIABLE" and self.index == "BADLAR":
           ajuste_aplicable = inputs['badlar'].tail(5)["BADLAR"].mean()
        if self.tipo_tasa_interes == "VARIABLE" and self.index == "TAMAR":
           ajuste_aplicable = inputs['tamar'].tail(5)["TAMAR"].mean()
        

        tna_ticket = ajuste_aplicable / 100 + tna_margen_ticket
        cnv_dias_al_vto = (self.vencimiento - self.fecha_settlement).days if self.cnv_tna == 'plazo remanente' else self.cnv_tna

        # Calcular TIR y precio
        tir = tna_a_tir(tna_ticket, int(cnv_dias_al_vto), int(self.convencion_base))
        precio = self.calcula_precio(tir, settlement_date)

        # Definir valores comunes del ticket
        ticket = {
            'Nombre': self.codigo,
            'Vencimiento:': self.vencimiento.strftime('%d-%m-%Y'),
            'Fecha Liquidación': self.fecha_settlement.strftime('%d-%m-%Y'),
            'Precio': precio,
            'VN ticket': int(nominales_ticket),
            'Monto Total': nominales_ticket * self.precio,
            'Principal': nominales_ticket * self.precio_clean * self.valor_residual / self.valor_nominal,
            'Interés': nominales_ticket * self.intereses_corridos,
            'Días Devengados': self.dias_corridos,
            'TIREA': tir,
            'TNA': tna_ticket,
            'TEM': (1 + tir) ** (30 / 360) - 1,
            'Convención TNA': f'{int(cnv_dias_al_vto)}/{int(self.convencion_base)}',
            'Paridad': f'{round(self.paridad * 100, 2)}%',
            'Duration': f'{round(self.calcula_sensibilidades(tir, settlement_date)["duration"],4)}',
            'Modified Duration': f'{round(self.modified_duration,4)}',
            'Convexity': f'{round(self.convexity,4)}',
            'Average Life': f'{round(self.average_life,4)}',
            'Valor Residual': f'{round(self.valor_residual, 2)}%',
            'Callable': f'{self.callable}',
            'Calificación': f'{self.calificacion}'
            }

        # Añadir detalles específicos si la tasa es variable
        if self.tipo_tasa_interes == "VARIABLE":
            ticket.update({
                'Tasa Aplicable': f'{self.index} {ajuste_aplicable}%',
                'Margen TNA': self.tna - ajuste_aplicable / 100
            })

        # Convertir a DataFrame y formatear
        ticket_pd = pd.DataFrame([ticket]).transpose()
        ticket_pd.columns = ['Valores']

        # Función auxiliar de formateo
        def format_value(value, is_percent=False):
            return "{:,.2f}".format(value).replace(",", "X").replace(".", ",").replace("X", ".") if not is_percent else "{:.4%}".format(value)

        # Aplicar formateo
        for key in ['VN ticket', 'Monto Total', 'Principal', 'Interés']:
            ticket_pd.loc[key, 'Valores'] = format_value(ticket_pd.loc[key, 'Valores'])

        for key in ['TIREA', 'TNA', 'TEM']:
            ticket_pd.loc[key, 'Valores'] = format_value(ticket_pd.loc[key, 'Valores'], is_percent=True)

        if self.tipo_tasa_interes == "VARIABLE":
            ticket_pd.loc['Margen TNA', 'Valores'] = "{:.2%}".format(ticket_pd.loc['Margen TNA', 'Valores'])

        # Asignar el último ticket y retornar
        self.ultimo_ticket = ticket_pd
        return ticket_pd


    def genera_ticket_blotter(self, fondo, operacion, contraparte, precio_ticket, nominales_ticket=1000000, settlement_date=None):
        """
        Método para generar el ticket

        Parámetros:
        - precio_ticket: El precio según convención
        - nominales_ticket: nominales según convención. Int
        - settlement_date (opcional): La fecha de liquidación para el cálculo de los flujos de caja.
          Si no se proporciona, se calcula automáticamente.

        Retorna:
        - ticket
        """
        # Calcula interés corrido y tir
        self.calcula_tirea(precio_ticket, settlement_date)
        self.calcula_intereses_corridos(settlement_date)

        fondos_cnv = {
            "Acciones": 505,
            "Ahorro": 506,
            "Ahorro Plus": 606,
            "Cohen Pesos": 583,
            "Crecimiento": 722,
            "CRF DOL": 1025,
            "FEDERAL I": 605,
            "Gestion I": 624,
            "Gestion II": 625,
            "Gestion III": 749,
            "Gestion IV": 533,
            "Gestion IX": 1089,
            "Gestion Pyme": 1263,
            "Gestion V": 815,
            "Gestión VI": 816,
            "Gestion VII": 962,
            "Gestion VIII": 963,
            "Gestion X": 1090,
            "Gestion XI": 1228,
            "Internacional": 532,
            "Latinoamerica": 504,
            "Moneda": 534,
            "Multimercado I": 607,
            "MULTIMERCADO II": 998,
            "Patrimonio I": 996,
            "Performance": 748,
            "Pesos": 536,
            "PLUS": 616,
            "Pyme": 589,
            "PYMES": 598,
            "Recursos": 535,
            "Renta": 503,
            "Renta Dolares": 849,
            "DOLARES PLUS": 997,
            "Select": 531
        }

        # Función para obtener el número CNV basado en el nombre del fondo
        def obtener_cnv(fondo):
            return fondos_cnv.get(fondo, "Fondo no encontrado")


        ticket = {
            'Fecha': hoy_ar().strftime("%d/%m/%Y"),
            'Fondo': fondo,
            'CNV': obtener_cnv(fondo),
            'Operacion': operacion,
            'Contraparte': contraparte,
            'Codigo': self.codigo,
            'VN': "{:,.0f}".format(int(nominales_ticket)),
            'Plazo': (self.fecha_settlement - hoy_ar()).days,
            'Moneda ': self.moneda,
            'Precio Full': self.precio,
            'Producido': "{:,.2f}".format(nominales_ticket * self.precio).replace(",", "X").replace(".", ",").replace("X", "."),
            'Tasa Referencia': {"TIR":"{:.2f}%".format(self.tirea * 100),"TNA":"{:.2f}%".format(self.tna * 100),"Cnv TNA": f'{int(self.cnv_tna)}/{int(self.convencion_base)}'},
            'Fecha Liquidación': self.fecha_settlement.strftime("%d/%m/%Y"),
            'Monto Total': "{:,.2f}".format(nominales_ticket * self.precio),
            'Principal': "{:,.2f}".format(nominales_ticket * self.precio_clean * self.valor_residual/self.valor_nominal),
            'Interés': nominales_ticket * self.intereses_corridos,
            'Días Devengados': self.dias_corridos,
        }
        ticket_pd = pd.DataFrame([ticket])

        return ticket_pd

    def comparar_precio(self, bono2, precio_ticket_1, precio_ticket_2, nominales_ticket=1000000, settlement_date=None):
        """
        Método para comparar rendimientos entre bonos

        Parámetros:
        - bono2: ticker bono 2
        - precio_ticket_1: El precio según convención del bono 1
        - precio_ticket_2: El precio según convención del bono 2
        - nominales_ticket: Por defecto en 1mm
        - settlement_date (opcional): La fecha de liquidación para el cálculo de los flujos de caja.
          Si no se proporciona, se calcula automáticamente t+convención.

        Retorna:
        - tabla comparando bonos
        """
        # Calcula interés corrido y tir
        ticket1 = self.genera_ticket(precio_ticket_1, nominales_ticket, settlement_date)

        bono2.calcula_tirea(precio_ticket_2)
        px_dirty2 = bono2.precio # para calcular los VN de la otra pata
        ticket2 = bono2.genera_ticket(precio_ticket_2, nominales_ticket*self.precio/px_dirty2, settlement_date)

        return pd.concat((ticket1, ticket2),axis=1)

    def comparar_tna(self, bono2, tna_ticket_1, tna_ticket_2, nominales_ticket=1000000, settlement_date=None):
        """
        Método para comparar rendimientos entre bonos

        Parámetros:
        - bono2: ticker bono 2
        - tna_ticket_1: El tna según convención del bono 1
        - tna_ticket_2: El tna según convención del bono 2
        - nominales_ticket: Por defecto en 1mm
        - settlement_date (opcional): La fecha de liquidación para el cálculo de los flujos de caja.
          Si no se proporciona, se calcula automáticamente t+convención.

        Retorna:
        - tabla comparando bonos
        """
        if settlement_date is None:
            settlement_date_dt = liquidacion(hoy_ar(), bono2.plazo_habitual_liquidacion)
        else:
            settlement_date_dt = datetime.strptime(settlement_date, '%d/%m/%Y').date()

        if bono2.cnv_tna == 'plazo remanente': # verifica si A no es regular con frecuencias 2,4,6,12,48,365
            cnv_dias_al_vto_2 = (bono2.vencimiento - settlement_date_dt).days
        else:
            cnv_dias_al_vto_2 = self.cnv_tna


        # Calcula interés corrido y tir
        ticket1 = self.genera_ticket_tna(tna_ticket_1, nominales_ticket, settlement_date)

        bono2.calcula_precio(tna_a_tir(tna_ticket_2, int(cnv_dias_al_vto_2), int(bono2.convencion_base)))
        px_dirty2 = bono2.precio # para calcular los VN de la otra pata
        ticket2 = bono2.genera_ticket_tna(tna_ticket_2, nominales_ticket*self.precio/px_dirty2, settlement_date)

        return pd.concat((ticket1, ticket2),axis=1)




        ticket2 = bono2.genera_ticket_tna(tna_ticket_2, nominales_ticket*self.precio/px_dirty2, settlement_date)

        return pd.concat((ticket1, ticket2),axis=1)




