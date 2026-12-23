# Conventions for Claude

## Performance — hard target

Any user-facing endpoint in the FastAPI rewrite (`backend/`) **must stay
under 50 ms p95 server-side** for the warm-cache path. This applies to
every phase, not just YAS.

- Measure with a 50- to 100-call sweep against the warmed endpoint
  before declaring a change done. Report `avg / p50 / p95 / p99`.
- If a change pushes p95 past 50 ms, fix it (cache, precompute,
  batch, drop the feature) before pushing.
- The numbers to beat as of Fase 1 finish: YAS `/yas/recompute`
  p50 ≈ 9 ms, p95 ≈ 10 ms, p99 ≈ 11 ms. Don't regress without a reason
  stated in the commit.

## Repo branch policy

Develop on the branch supplied by the session prompt (default:
`claude/laughing-turing-yG3tA`). Never push to `main` directly — always
open a PR. Don't create the PR unless the user explicitly asks for one.

## Don't touch unless necessary

- `rentafija.py`, `utils.py`, `indices.py`, `OMSapi.py`,
  `OMSmktdata.py`, `OMSprices.py` — legacy but correct. Reuse, don't
  rewrite. Fix bugs in place when needed.
- `especies.py` — **NO modificar sin permiso EXPLÍCITO del usuario**
  (regla del 10/09/2026; antes se permitía fix-in-place). Vale también
  para ISINs/fichas: proponer el cambio y esperar el OK.
- `OMSweb_app.py` — Streamlit legacy. Read-only reference for porting
  business logic. Don't import from `backend/`.

## Thread-safety pattern for `rentafija.Bono`

The bond singletons in `especies.py` mutate state on every calc
(`calcula_tirea`, `genera_ticket`, etc.). Always go through
`backend.services.pricing._bond_obj_copy(code)` (per-code lock +
`copy.copy`) before mutating, the same pattern the legacy uses in
`OMSweb_app._bond_obj_copy`.

## Descuento a fecha de pago hábil (23/09)

`generate_cashflows` deja en `cashflow_cpn` la columna `FechaPago` (la fecha
hábil de `cashflow_pmt`, misma fila) y TIR / precio / duration / convexidad /
TR / `pricing._duration_desde_cashflows` / `ust.flujos_bono` descuentan a ESA
fecha: la plata entra el día hábil de pago, igual que 1816 (TX26 a 746,90 con
liq. 24/09/2026 = 3,59 %, no el 3,67 % que daba descontar al cupón del 09/11).
Los MONTOS, el devengamiento y el filtro `Fechas > settlement` siguen por
fecha de cupón. En bullets (`cupones == 1`) `dias_remanentes` y la TNA
"plazo remanente" (`dias_al_pago`) cuentan hasta el pago hábil. Feriados que
`holidays` (pineado 0.90) no trae van a `dias_habiles._additional_holidays`
(09/11/2026: visita papal). Regresión: `tests/test_descuento_fecha_pago.py`.

## Duration de Macaulay, modificada, convexidad y average life (04/12)

Pedido del desk: distinguir Macaulay (Dur) de la modificada (MD), sumar la
average life y la convexidad en YAS, el Comparador y los tickets de rentafija,
verificado contra la variación de precio. Con P(y) = Σ CF_i·(1+y)^(−t_i), y =
TIREA y t en años ACT/365 hasta la fecha hábil de pago (los mismos de la TIR):

| Medida | Fórmula | Clave en `compute_metrics` |
|---|---|---|
| Macaulay (eje de las curvas) | D = Σ t·PV / P | `duration` |
| Modificada | MD = −(1/P)·dP/dy = D / (1 + y) | `mduration` |
| Convexidad | C = (1/P)·d²P/dy² = Σ t·(t+1)·PV / (P·(1+y)²) | `convexity` |
| Average life | Σ t·K / Σ K (K = amortización) | `average_life` |

ΔP/P ≈ −MD·Δy + ½·C·Δy² con Δy en fracción (100 bps = 0,01). MD y C son
respecto de la **TIREA** (no de la TNA de la convención); la convexidad va en
años², sin dividir por 100 (Bloomberg la muestra ÷ 100). En CER / UVA / DLK y
floaters los flujos son los proyectados de la ficha, como la duration de
siempre. **Una sola función**: `rentafija.sensibilidades_de_flujos(cf,
settle, tasa, completo=True)` (una pasada, la duration bit a bit igual a
`calcula_duration`); la usan `Bono.calcula_sensibilidades(tasa, settle,
_flujos_generados=False)` (deja `duration` / `modified_duration` /
`convexity` / `average_life`) y `pricing._sens_desde_cashflows` (sobre los
flujos que el cálculo ya generó: sólo LEE el frame, lo comparten las copias
del memo). `calcula_convexity` tenía otra fórmula (t² en vez de t·(t+1) y
dividida dos veces por (1+y)²; su comentario decía "parece falso"; nadie la
consumía): corregida en el lugar.

- **Eficiencia: opt-in.** `compute_metrics(..., sens=True)` (YAS, Comparador)
  calcula convexidad y average life; sin el flag quedan en NaN y sólo se
  suma la MD (una división). Las cuatro juntas cuestan ~40 µs más por cálculo
  que la duration sola (el acceso a la columna de amortización es de pandas):
  en una curva de 135 bonos con todo en miss eran hasta 20 ms de más para
  números que las filas de Curvas / Mercado no muestran. Si una pantalla
  nueva las necesita, pasa `sens=True`; no lo prendas en `metrics_for_market_price`.
- **Verificado contra el precio exacto** de rentafija en los 564 bonos del
  universo que valúan (liq. 12/11/2026, TIR plausible por tipo): MD vs
  −(1/P)·dP/dy a 3e-7 relativo y convexidad vs (1/P)·d²P/dy² a 5e-6. Error
  máximo de la aproximación: ±100 bps, 57 bps sólo con MD → 2,7 bps con
  convexidad (peor caso, un CER largo; globales 30 → 1,3); ±200 bps, 240 →
  23 bps. GD46 a −200 bps: exacto +12,30 %, sólo MD +11,08 %, con convexidad
  +12,20 %.
- **YAS**: la tarjeta de arriba dice "Duration · Macaulay" y debajo va la
  fila `.metrics-sens`: Mod. Duration (MD) · Convexidad · Average life · Δ
  precio con la TIREA +100 / −100 bps (−MD·Δy + ½·C·Δy², aritmética del
  template). El
  ticket compacto suma la MD y el completo las cuatro. **Comparador**: filas
  Duration (Macaulay) / Mod. Duration / Convexidad / Average life con la
  diferencia B−A (`_DELTA_KEYS`). **Tickets de rentafija** (`genera_ticket`,
  `_tir`, `_tna`, `_tna_margen`; los usa `bymaapi`): después de `Duration`
  van `Modified Duration`, `Convexity` y `Average Life`, con UNA generación
  de flujos como antes (las filas de siempre no cambian de valor; las que
  siguen bajan tres lugares).
- Medido (80 llamadas, ms avg · p50 · p95 · p99): `/yas/recompute` GD46C
  mismo valor 8,9 · 8,5 · 10,5 · 12,0 (antes 10,6 · 10,5 · 14,3 · 18,6) y
  valor nuevo 8,9 · 8,7 · 10,4 · 13,3; AL30D 5,4 · 5,0 · 7,2 · 7,9;
  `/comparador/result` 3,7 · 3,7 · 4,1 · 4,2 y con valor nuevo 6,5 · 6,8 ·
  7,3 · 7,6; Curvas corp_hdmep por tick 6,3 · 6,4 · 7,3 · 7,8 e Inicio 8,6 ·
  8,5 · 10,8 · 12,8 (sin cambio: mismas filas, mismos bytes).
- Regresión: `tests/test_sensibilidades.py` (fórmulas cerradas, derivadas
  numéricas y error de la aproximación sobre una muestra de cada curva, la
  duration de siempre bit a bit, tickets, YAS y Comparador por HTTP).

## Locale and formatting

`es-AR`: comma decimals, period thousands separator, `DD/MM/AAAA` dates.
Use the Jinja filters in `backend/locale_ar.py`
(`ar_pct / ar_num / ar_int / ar_money / ar_date / ar_pct_pp`).

## TNA convention table

Implemented in `backend.services.pricing.tna_convention`. First match
wins:

| Tipo de bono | Convención TNA | Detección |
|---|---|---|
| Dual TAMAR | 32/365 cap | `VARIABLE_CAP` + `index == TAMAR` |
| Tasa variable pura (BADLAR / TAMAR) | 90/365 | `tipo_tasa_interes == VARIABLE` |
| CER / CER PROY | 180/360 | `"CER" in ajuste_sobre_capital` |
| UVA / UVA PROY | 180/360 | `"UVA" in ajuste_sobre_capital` |
| DLK corporativo (A3500) | 90/360 | `"A3500" in ajuste` + `"CORPORATIVO" in clasificacion` |
| DLK soberano (A3500) | 90/365 | `"A3500" in ajuste_sobre_capital` |
| Hard-dollar | 180/360 | `_is_hard_dollar(obj)` |
| LECAP / bullets ARS | días_remanentes / 365 | default |

`freq_override` + `base_override` always win over auto-detection (label
shows `… custom`).

**TAMAR / BADLAR aplicable a mano** (25/09; desde el 16/12 se escribe en la
celda de «Valores para la valuación» de YAS, ya no hay tilde):
`compute_metrics(bench_override=<TNA %>)` / `tr_puntual(bench_override=…)`.
Sobre la COPIA per-request, `rentafija.Bono.aplica_nivel_variable(nivel)`
reemplaza la serie proyectada (plana en el promedio 5 ruedas desde la última
observación, `indices.py`) por el nivel del usuario de ahí en adelante y
recomputa el cupón con la misma réplica de `__init__`
(`_cupon_desde_serie`, compartida con `recalcula_cupon_variable`: cortes por
período con `searchsorted` sobre el índice ordenado + el mismo `.mean()` de
pandas → bit a bit igual a la máscara del legacy, 11 → 3 ms); con el
nivel = ese promedio el precio es idéntico al de siempre (test). Costo del
what-if: +1 a +3 ms por cálculo. El mismo
nivel es el benchmark del margen (`_bench_for`: modo margen, Margen TNA,
card "aplicable (custom)", `bench_custom` en las métricas). No muta `inputs`
ni el singleton (mismo patrón que `_a3500_override`); en un bono que no es
floater no hace nada. El add-in de Excel no lo expone. Regresión:
`tests/test_bench_override.py`.

Hard-dollar detection is **decoupled from the FX leg**: `moneda` now
encodes the quote leg (USD = cable, USB = MEP), so `_is_hard_dollar` is
true when `moneda in ("USD","USB")` **or** the classification/industria
says hard-dollar — a MEP (USB) or pesos-quoted hard-dollar bond keeps
180/360, not the días/365 default.

## DLK — FX aplicable intradía (SIOPEL hasta que el BCRA publique, 19/10)

`pricing.a3500_aplicable()`: A3500 de HOY ya publicado → manda el cierre; si
no, el mayorista intradía de hoy (`dolares.oficial_intradia_hoy`: SIOPEL
fresco → DLR/SPOT de hoy → el ÚLTIMO SIOPEL de hoy aunque el fetch tenga más
de 15 min — MAE caído un rato o rueda cerrada —; nunca uno de ayer); si no, el
último publicado. **"Publicado" se decide con el backup BCRA en memoria**
(`historico.series_points("a3500")`, `pricing._a3500_bcra`), NO con
`rentafija.inputs['a3500']`: `especies.py` le inyecta al importarse una fila
con la fecha de HOY (`indices.refresh_a3500_in_rentafija`: el SIOPEL del
arranque o, sin MAE, el último cierre relabelado — mecanismo del Streamlit
legacy) y con eso la regla creía que el cierre del día ya estaba: los DLK se
valuaban TODO el día contra ese número (desk 19/10). Esa fila se saca al
cargar el universo (`bond_universe._sanear_inyeccion_a3500`: filas con fecha
≥ hoy que el backup no tiene; sin backup no toca nada; especies.py NO se
modifica). `_dlk_fx_auto()` pone el override por-objeto siempre que el FX
aplicable difiera del último de la serie de rentafija (intradía, o el
publicado mientras `inputs.refresh()` todavía no corrió); si coinciden, sin
override (numéricamente igual que siempre). Sábado / domingo / feriado
(`_es_rueda_hoy`, calendario de `dias_habiles`) → el último publicado, sin
intradía (el poller MAE corre 24×7 y dejaba el SIOPEL del viernes como "de
hoy"). Un arranque DESPUÉS de la publicación (la inyección PISA el A3500 del
día con el SIOPEL del arranque) → el saneo repone el valor del backup. Los
caminos que copian el bono a secas (`total_return._bond_tr_base`,
`tr_realizado`, perfil de vencimientos de Posiciones) llevan el mismo
override vía `pricing.aplicar_fx_dlk(obj, code)` — si agregás otro
`_bond_obj_copy` de un DLK, llamalo. El card de YAS muestra la fuente
("mayorista intradía (SIOPEL)" / "cierre"). `DLK_FX_INTRADIA=0` apaga el
intradía. Queda afuera a propósito: si `bcra_data_backup.json` no se pudo
escribir, "publicado" sigue al backup viejo (el refresh vespertino lo
reintenta cada 10 min). Regresión: `tests/test_dlk_fx_intradia.py`.

## Spreads vs UST (hard-dollar)

`backend/services/ust.py` — stdlib puro (lo importa también `bymaapi.py`
fuera del server). Curva par diaria de home.treasury.gov, bajada 1×/día en
un thread de fondo (NUNCA en un request); sin red cae a `ust_backup.json`
commiteado en el root (refrescarlo cada tanto, como `bcra_data_backup.json`;
la fecha de la curva usada viaja en `ust_fecha` y se muestra en la UI).
Bootstrap de ceros semianual; tiempos ACT/365 = el day-count de la TIR de
rentafija. `pricing.compute_metrics` agrega `g_spread_bps` / `z_spread_bps`
/ `ust_fecha` SOLO detrás de `_is_hard_dollar`, con los MISMOS flujos que
usó la TIR (`cashflow_cpn` con `Fechas > settlement`, col `Total`) —
g = TIREA − UST *efectiva* a la duration; z por bisección contra la curva
cero desplazada. rentafija.py NO se toca para esto. Ticket interactivo:
`bymaapi.genera_ticket_global(bono, px)`.

## FX legs and native-dollar basis (corp + sovereign USD)

A hard-dollar bond is **one ficha calculated on its native dollar**, with
up to three BYMA legs feeding it.

- **Native ficha** = the `…C` (cable) or `…D` (MEP) species, `DIRTY`,
  `Moneda` = `USD` (cable) or `USB` (MEP). This is what the BYMA curves
  price off. Globales / cable-corps: `GD30C`, `YM34C`. Bonares / MEP-corps:
  `AL30D`, `YFCND`.
- **Clean reference** (optional, for bonds with a Bloomberg/Euroclear
  quote) = the `…O` / no-suffix species, `CLEAN`, `Moneda` `USD`. **Never
  used to price a BYMA leg** — reference only (YAS manual entry / comparador).

A BYMA price's **leg** comes from its ticker suffix: `…O` / base → ARS
(pesos), `…D` → MEP (USB), `…C` → cable (USD). Every leg resolves to the
same native ficha; the price is converted **leg → ARS → native** with the
implicit rates CCL (`USD/ARS`) and MEP (`USB/ARS`) from
`backend.services.fx`:

| native ↓ \ leg → | ARS (…O) | MEP (…D) | cable (…C) |
|---|---|---|---|
| cable (`…C`, USD) | `/ CCL` | `× MEP / CCL` | — |
| MEP (`…D`, USB) | `/ MEP` | — | `× CCL / MEP` |

The native leg is a no-op, so the **basic curve is FX-free** (native ficha
+ native ticker); the FX only powers the cross-leg O/D/C view and price
fallbacks. Implemented in
`backend.services.fx.normalize_price(price, leg, native, fx)`.

**Un TICKER suelto se resuelve en `patas.leg_de` (26/11)**. La vista por pata
de Mercado / Curvas (nativa + `leg`) siempre convirtió bien; lo que entraba
por ticker no: la pata cruzada no tiene ficha (`GD30D`, `AL30C` → libro de
Órdenes sin TIR, "Bono no encontrado" en el add-in) y la de pesos tiene una
ficha en DÓLARES (`GD30` clean, `AL30`) que el add-in y las alertas valuaban
con el precio en pesos crudo (TIR −100 %) y que el ticket de Órdenes usaba
como moneda de la orden (VN 10.000 de AL30 en pesos "superaba" el tope en
USD; GD30D por USD 17 M pasaba como pesos). `patas.leg_de(ticker)` →
`Leg(ticker, calc, basis, native, propia)`: ficha que lo valúa (la nativa
DIRTY) y moneda en que cotiza ESE ticker; memo por universo, µs. Reglas
únicas: `pricing.es_especie_pesos(code)` (ficha USD / USB cuyo ticker cotiza
en pesos: sin sufijo de pata, o una RAÍZ que termina en C / D con su propia
pata cargada — `CO32D` → `CO32DC`) y `pricing.dirty_a_cotizacion(code, px,
settle)` (el precio de BYMA es DIRTY por VN original; una ficha CLEAN lo
quiere en % del residual sin corridos: `GD30` a 62 daba −35 % en el autofill
de YAS en vez del 3,4 % de `GD30C`). Lo usan `book_context` (libro de Mercado
/ Órdenes / pizarra: título y refresh con el ticker pedido, nota
`.book-valua` con la ficha, la conversión y el CCL / MEP), `_row_for_code`
(fila de un ticker sin ficha), `ordenes._moneda` = `patas.moneda_ticker`
(tope y ticket en la moneda en que se OPERA) y `_theo_ref` (valor técnico
llevado a esa moneda), `routes/excel._calc_batch` (sin precio = mercado del
ticker; con precio, la pata sin ficha lo lleva a la nativa; un código con
ficha conserva el basis de SU ficha, `GD30` = clean como en YAS),
`alertas.current_value` / `add`, `pizarra._codigo_valido`,
`pricing.market_last_native` y el writer del histórico (misma regla, mismos
datos). Si un endpoint nuevo recibe un ticker, pasa por `patas.leg_de`:
nunca `bond_meta(code)["moneda"]` como moneda de cotización.

**TIR de la pata cruzada: reconvertida o al precio que entra (26/11)**.
Selector "TIR pata USD / USB" en Curvas y Mercado. Reconvertida (default): el
precio de la pata se lleva al dólar de la ficha (canje) = la TIR del bono.
Al precio que entra: el precio tal cual contra el flujo (lo que rinde
comprar por esa pata; difiere en ≈ canje / duration; es la "TIR directa" que
el histórico guarda para la pata cruzada). El modo viaja ADENTRO de `leg`
(`USB.dir` / `USD.dir`; `curves._leg_modo`, `_convierte`): todo lo que ya
lleva la pata —keys de los memos, delta por filas, link y refresh del libro,
what-if, `/graficos/data`— lleva el modo, así tabla, delta y libro no pueden
quedar en modos distintos. El selector no tiene `name`: `app.js` cambia el
valor de las opciones `data-leg` del select de pata y dispara su `change`.
La pata en PESOS no tiene lectura directa (siempre ÷ FX) y la pata propia
tampoco cambia. La fila afectada lleva `tir_directa` (celda `.tir-dir`,
subrayado punteado) y el título de la tabla lo dice. No se persiste: cada
carga arranca reconvertida.

**Vistas por pata con memo por fila (26/11)**: `_rows_for` memoiza también
las filas de `leg` ≠ nativa. Key = (código, plazo, fuente, settle, ts MAE,
pata, SÍMBOLO de la pata, libro, huella del índice); el FX con el que se
convirtió (`(fx.ccl, fx.usb)`, None si la fila no convierte) va como VALOR a
validar —no en la key: una entrada por fila, sin acumular una por cada FX— y
en `_rk`, la identidad de los memos del HTML por fila. Antes cada tick
re-armaba y re-renderizaba TODAS las filas (corp_hdmep `leg=ARS`: p50 19,0 ·
p95 20,8 ms → 5,5 · 6,3; `leg=USD` 18,3 · 20,4 → 4,8 · 5,8). Cuando el FX
cambia (a lo sumo cada 5 s, TTL de `fx.get_fx`, y sólo si operó el par de
referencia) las filas convertidas se re-arman: peor caso medido con FX nuevo
en CADA pedido, corp_hdmep `leg=ARS` p50 26 · p95 35 ms, Mercado "todas"
30 · 35. `_CROW_MEMO` / `_MROW_MEMO` al tope podan la mitad más vieja
(`_podar_mitad`) en vez de `clear()`. Medido (80 llamadas, tick por pedido,
ms avg · p50 · p95 · p99): libro por ticker `GD30` 1,9 · 1,8 · 2,2 · 2,4 y
`GD30D` 1,8 · 1,7 · 2,7 · 2,8; `/ordenes/quote?code=GD30D` 2,0 · 1,9 · 2,3 ·
4,3; `/market/snapshot/GD30` 0,9 · 0,8 · 1,0 · 1,1; add-in, 6 tickers sin
precio 1,7 · 1,6 · 2,1 · 2,6; Curvas globales `leg=USB.dir` 1,6 · 1,6 · 1,9
· 2,0. La fila sigue en ~15 µs (el resolver no se nota). Regresión:
`tests/test_patas_tickers.py`. Queda como está y avisado al desk: el
histórico guarda la pata cruzada de los soberanos con la TIR directa
(decisión del 13/10), no la reconvertida.

## Cierre completo (`cierres/`)

Además de la base px/tasas (xlsx + parquet, sólo bonos de las curvas), el
autosave escribe UNA partición por rueda `Delta Bases/cierres/AAAA/AAAA-MM-DD.parquet`
con TODOS los símbolos del store (`historico_writer.build_cierre_rows`):
último/hora, cierre previo, OHLC, puntas, volumen, `opero` (último de HOY) y
TIREA/TNA/TEM/paridad/duration de los bonos con ficha. Append-only: nunca se
reescribe la historia; el archivo del día se pisa (keep-last) con la
recaptura `historico_recaptura_min` después del cierre. Journal local primero.
`services/cierres.py` = matrices numpy (fechas × símbolos) con `at / serie /
ret / vector_ref`; `historico_byma.ref_5d` (5D % de Mercado) lo usa cuando
está cargado. Backfill desde la base: `cierres.importar_base()` (automático en
el warmup del writer si no hay particiones). Nada de esto corre en un request.

**Espejo parquet de una base Excel** (`services/espejo.py`, stdlib puro —
también lo usa `bymaapi.py`): el `.parquet` vale SÓLO si es copia fiel del
xlsx. El writer / `_regen_parquet` / bymaapi dejan un sidecar
`<base>.parquet.src.json` con la firma (mtime ns + tamaño) del Excel del que
salió; `espejo_valido(pq, xlsx)` exige que la firma actual coincida exacto y,
sin sidecar, mtime ESTRICTO (ya no hay 2 s de gracia). Cualquier cambio del
Excel (corrección a mano, OneDrive con mtime viejo) hace ganar al Excel y el
espejo se regenera. Lectores: `historico_byma._pick_source`,
`historico_writer._leer_base`, `fx_hist._path`, `_leer_fx_previo`.

**Cierre perdido y feed caído al cierre** (`historico_writer`, 24/09): el
autosave de las 17:01 guarda lo que tenga el store con `last_ts` de hoy, no
necesita el feed "en vivo" (el gris del dot después del cierre es normal).
Con broker configurado y el WS desconectado o > 10 min sin market data
(`_feed_estado`, NO el `feed_alive` de 90 s: post-cierre el mercado calla)
NO guarda los últimos precios que llegaron como cierre: `skipped` +
`retry` + `feed_muerto`, aviso al superuser (chip "pendiente · feed caído",
banner con "Guardar igual" = force, mail 1×/día vía `mailer`) y reintento
cada 5 min hasta `_VENTANA_MIN` (95); otros errores siguen cada 10 min.
Feriado del calendario → skip explícito. Una rueda que igual se perdió se
REARMA (`reconstruir_cierre(dia)` / `reconstruir_faltantes()`): primero con
el cierre previo (CL con fecha) que el feed manda durante la rueda
siguiente (`cierres_en_store`: bastantes símbolos con CL de ese día, ninguno
posterior, la canasta líquida coincide), si no con el `Close Price` de las
filas de la rueda siguiente ya guardadas; TIREA/TNA/TEM/paridad/duration se
recalculan con liquidación al hábil siguiente (`_settle_24hs`, mismo settle
que Curvas ese día) vía `compute_metrics` directo (sin ensuciar el cache de
curvas), especie en pesos de un hard-dollar → nativa ÷ FX de los CIERRES
(`fx.compute_fx_cierres` / `_fx_desde_filas`). Filas `Price Source = RC`,
`Close Price` = último de la rueda anterior, journal `px_tasas_<dia>`, base
con el dedup de siempre, fila FX del día (CCL/MEP de cierres + A3500 de la
serie) y partición de cierres desde la base (`cierres.importar_base`, sin
volumen/OHLC; `opero` cuenta RC con fecha). Si los cierres previos de D+1 son
exactamente los últimos de D-1, D no tuvo rueda → `sin_rueda`. Sólo se
recupera el último día de un hueco, y una rueda RC NO es fuente para
reconstruir la anterior (`_filas_base_en` la salta: su `Close Price` es el
último de la rueda previa DISPONIBLE, no el cierre real de D-1 — fabricaría
D-1 con precios de D-2 o la marcaría `sin_rueda`); con dos huecos seguidos el
más viejo queda pendiente y visible. Corre solo al arrancar (espera el
snapshot hasta 4 min), a las 17:01 antes de guardar hoy, en
`tools/cierre.py`, y a mano: POST `/historicos/reconstruir-cierre`
(superuser; botón "Reconstruir DD/MM" del banner, también para huecos
anteriores al cierre esperado: `estado_cierre()["huecos"]`).
**Ignorar un hueco** (02/10): botón "Ignorar DD/MM" del mismo banner (también
cuando no hay de dónde reconstruir) → POST `/historicos/ignorar-hueco`
(superuser; `deshacer=1` lo revierte; con éxito manda `HX-Trigger:
cierre-refresh` y el chip del pie se refresca a los 2,5 s) →
`huecos_ignorados.json` EN LA CARPETA DE LA BASE (viaja por OneDrive: todas
las máquinas, la writer incluida, dejan de reclamarlo; `huecos_ignorados()`
cacheado por mtime, `ignorar_hueco()` escritura atómica, archivo ilegible =
vacío). `huecos_base` lo saltea (banner, log del arranque,
`reconstruir_faltantes`, `tools/cierre.py`) y el tooltip del chip los cuenta
(`estado_cierre()["ignorados"]`). NO es `sin_rueda`: para
`_fuente_reconstruccion` / `reconstruir_cierre` de la rueda anterior sigue
siendo una rueda que falta (no se fabrica una RC desde un día ignorado).
**La base nunca pierde ruedas** (05/10): la notebook arrancó con una réplica
de OneDrive atrasada y escribió la base → 5 ruedas perdidas que el chip
acusaba como huecos y Reconstruir rearmaba con RC (y la otra máquina volvía a
pisar). Defensas en `historico_writer`: (1) `_resumen_base` = {rueda: (filas,
reales)} desde la fuente FIEL — el espejo si `espejo_valido` (la firma lleva
ahora también `pq_size`), si no el Excel (segundos, una vez por cambio; cache
`_fechas_cache` por firmas de los dos archivos) — lo usan `huecos_base`,
`_ya_guardado_hoy`, consolidación y reconstrucción; (2) memoria local
`journal_dir()/base_vista.json` (máximo de filas/reales visto por rueda y por
carpeta de base, ventana `_MEMORIA_DIAS` = 120) + manifiesto compartido
`base_manifest.json` (host, hora, ruedas del último guardado) →
`regresion_detalle()`: ruedas que faltan / pasaron a RC / perdieron la mitad
de las filas; `recuperables` = el journal propio las tiene con filas reales,
el resto `bloqueantes`; (3) `_append_and_save_locked` lanza `BaseEnRegresion`
con bloqueantes (salvo `ignorar_regresion`) y repone del journal las
degradadas → `save_today` = skipped+retry con el día en el journal,
`consolidar_journal` frenado (`reponer=True` escribe igual, sin exigir
writer), `reconstruir_cierre` / `reconstruir_faltantes` / arranque frenados;
`reconstruir_cierre` tampoco pisa una rueda con filas reales aunque sea
`force`; (4) `estado_cierre` estado `regresion` (manda sobre falta / hueco) +
banner rojo con "Reponer del journal (n)" (`POST /historicos/reponer-journal`)
y "Aceptar la base como está" (`POST /historicos/aceptar-base`: memoria y
manifiesto pasan a describir el disco), superuser; (5) `_disparo_vencido`: el
temporizador del autosave que salta al despertar con la ventana vencida se
rearma sin evaluar (antes "feed caído al cierre" falso sobre el WS recién
reconectado por el resume); (6) el journal de la rueda que se está
escribiendo no se "consolida" dos veces. Diagnóstico sólo lectura en
cualquier máquina: `python -m backend.tools.base_check` (archivos, espejo
fiel, ruedas base / memoria / manifiesto / journal, regresión, copias de
conflicto). Regresión: `tests/test_base_regresion.py`.
**Writer por rol** (07/10; sólo superuser desde el 15/10):
`HISTORICO_BASE_WRITER` sigue siendo el máster (0 = esa máquina nunca escribe
lo compartido), pero con el flag en 1 y el muro de login puesto una instancia
escribe la base compartida sólo si HOY (fecha BA) la usó un **superuser**
(`auth.writer_presente`: rol, no feature). Pedido del desk: el historial lo
más limpio posible, con la menor cantidad de máquinas escribiendo; premium y
básico sólo journalean. Hasta el 15/10 era la feature `base_writer`, premium
por default: ya no existe (salió de `auth.FEATURES` y de /admin, que ahora lo
aclara con una nota) y una entrada vieja en `role_features` se ignora sola (no
está en `FEATURE_KEYS`). Un día sin superuser la instancia journalea las
filas REALES (local, por máquina) y **nunca se pierden** (15/10, "sin perder
historiales"): `HistoricoAutosave._catch_up_journal` (consolidar_journal +
consolidar_cierres_journal) corre en `_reconstruir_al_arrancar` DESPUÉS de
esperar al superuser (el del principio de `_run` corre sin nadie logueado y
con el muro no hacía nada) y antes de cada `reconstruir_faltantes` de las
17:01; y `reconstruir_cierre` con la rueda en el journal con filas reales la
CONSOLIDA desde ahí (`_consolidar_rueda_del_journal`: filas LA tal cual —
pisan RC del mismo día por símbolo —, fila FX con el CCL/MEP de la columna
`FX` de las patas en pesos + A3500, partición desde `cierre_<dia>` del
journal o desde la base) y nunca la rearma con RC ni pisa ese journal. Antes
la reconstrucción del día siguiente reemplazaba el cierre real por RC (lo
encontró la revisión de #254). El journal es POR MÁQUINA: la rueda entra
cuando un superuser usa ESA instancia; sólo una rueda que ninguna máquina
capturó se rearma con RC. Además (mismo día, limpieza "sin perder
historiales"): `consolidar_journal` y el merge del journal en
`_append_and_save_locked` suben a reales los días que la base tiene SÓLO como
RC si el journal los capturó reales (`_reales_por_dia`); `consolidar_cierres_journal`
reemplaza una partición armada desde la base (`importar_base`: sin volumen /
OHLC / puntas, `_con_datos_vivos`) por la captura en vivo del journal
(`_particion_mejorable`; una partición real nunca se pisa); el catch-up de un
día que la base no tenía escribe también su fila FX (CCL/MEP de la columna
`FX` de las patas en pesos); el banner dice "consolidado desde el journal
local … filas reales (no RC)"; y `_prune_journal` ya no poda por edad a
secas: a los 90 días borra un `px_tasas_` sólo si cada clave (symbol, Código)
del journal que pasa el `dropna(_REQUIRED)` está en la base y cada una REAL
está en la base como real (`_journal_contenido_en_base` +
`_claves_reales_base_cached`; por CLAVES, no por conteos: dos cuentas con
permisos de market data distintos tienen símbolos distintos con iguales
conteos), y un `cierre_` sólo si la partición tiene todos sus símbolos y, si
el journal tiene datos vivos, también ella (`_cierre_contenido`). Regresión:
`tests/test_journal_real_no_se_pisa.py`.
`auth.marcar_visto` corre en el
middleware (cookie y token de Excel, ~100 ns, memoria del proceso),
`auth.writer_presente()` resuelve el rol al momento, y
`historico_writer.writer_estado()` / `es_writer()` reemplazan al flag en
`save_today`, `consolidar_journal`, `reconstruir_cierre`, la recaptura, los
journals de cierres y `cierres.importar_base`; sin presencia la instancia
sólo journalea y el chip (`writer_motivo`), /admin y `base_check` dicen por
qué. `_reconstruir_al_arrancar` espera hasta `_ESPERA_WRITER_S` (5 min) a
que entre un superuser. La captura headless (`tools/cierre.py` →
`_WRITER_HEADLESS`) y `AUTH_ENABLED=0` deciden por el flag, como siempre.
Regresión: `tests/test_writer_por_rol.py`.
**Copias en conflicto y archivos viejos** (07/10, tarjeta de /admin,
`services/copias.py`): OneDrive deja al lado del archivo compartido la versión
perdedora con el nombre de la máquina (`…-NOTEBOOK-RC.xlsx`, `(conflicted
copy …)`), la app aparta `.corrupto-<fecha>`, el backfill deja `.bak-<fecha>`
y una escritura cortada un `.<pid>-<n>.tmp`. `carpetas()` = carpeta de la app
(+ `data/`), Delta Bases, `cierres/<año>`, Carteras y el journal local;
`clasificar(nombre, vecinos)` decide por nombre (principal = el archivo con
la misma extensión cuyo stem es prefijo, separado por `-`/espacio/`(`; un
punto NO: `cer_completo.generated.csv` no es copia) y `escanear()` es listdir +
stat (µs). "Revisar" (`analizar()`, executor) lee cada copia y su principal
(`stats_de`, cache por mtime+tamaño; una copia Excel de un año tarda
segundos) → filas / ruedas / desde-hasta / reales y el veredicto: `aporta`
True = tiene ruedas que la principal no (botón "Incorporar": `incorporar()`
mete SÓLO esas ruedas por el camino de siempre — `append_and_save(…,
ignorar_regresion=True)` para px/tasas, también las ruedas que la base tiene
sólo como RC; `escribir_fx` para FX; `append_acciones(gana_previo=True)` para
acciones), False = se PROBÓ que todo lo suyo está en la principal ("Borrar las
que no aportan"), None = revisar a mano. **Contención estricta** (15/10, "sin
perder historiales"; antes comparaba fechas y totales y daba por borrables una
copia con precios reales de un día que la principal tiene sólo como RC, una
copia FX con una celda de caución de más, un apartado ilegible o un temporal
legible): `_contencion(copia, principal)` (memo por las firmas) compara la
FILA ENTERA en todas las columnas de la copia (px/tasas incluidas las
métricas: una TIR corregida a mano es historia; una columna que la principal
no tiene → None) y el historial FX CELDA POR CELDA (una columna que la
principal no tiene = celdas vacías). `_norm`: números redondeados a 8
decimales, un número guardado como texto ("1790105400000") = el número,
fechas / instantes a ISO completo. Sólo si se lee TODA la copia
(`_una_tabla`: parquet o xlsx de UNA hoja; nunca .xlsm — "Delta -
Especies-PC.xlsx" con la edición en la segunda hoja salía "no aporta"). La
principal se lee UNA vez por firma para todas sus copias (`_memo_principal`)
y, si es un xlsx con espejo fiel, desde el parquet (`_fuente_principal`). Un
temporal de tabla ilegible (escritura cortada) sí es False; uno legible se
compara como una copia; un apartado `.corrupto` ilegible queda None (puede
tener datos recuperables a mano); JSON / jsonl (auth_store, pizarra,
oms_audit…) siempre None. `borrar()` re-valida en el momento (adentro de una
carpeta escaneada y clasificado como copia: nunca un principal) y loguea
quién/qué. GET `/admin/copias` pinta lo ya revisado (`solo_cache`) sin leer
nada; `base_check` usa el mismo escaneo (`resumen_bases`). Regresión:
`tests/test_copias.py`.
`HISTORICO_RECONSTRUIR=0` apaga lo automático. `_fecha_dato`: ISO sin zona =
hora BA y un instante 00:00Z es sello de FECHA (no las 21:00 BA del día
anterior). Regresión: `tests/test_cierre_reconstruccion.py`.
**La reconstrucción se reintenta sola durante el día** (17/12): el desk cerró
la app antes de las 17:01 y a la mañana siguiente el cartel decía «No hay de
dónde reconstruirlo». El intento desde el feed corría UNA vez al arrancar
(hasta 4 min de espera) y recién de nuevo a las 17:01. Abierta antes de que el
broker mande el cierre previo, el store tiene lo que quedó de la sesión
anterior de la app (`restore()`: cierres con fecha de anteayer; un `CL` nulo
no los pisa) y el intento fallaba; quien volvía a cerrar antes de las 17:01
perdía la rueda para siempre (una rueda RC no es fuente de la anterior).
`HistoricoAutosave._dormir_hasta` espera el disparo en tramos de
`_REVISAR_HUECO_S` (5 min) y entre tramos `_revisar_huecos` →
`hueco_reconstruible_ahora()` (un stat + ~1 ms de `cierres_en_store`, en el
executor): si el hueco más nuevo ya tiene fuente, `reconstruir_faltantes`.
Tope `_REINTENTOS_HUECO` (3) por día y por hueco; una máquina que no escribe
la base y ya lo tiene en su journal no insiste. `estado_cierre` suma
`reconstruible_luego` (`_cierres_por_llegar`: hoy hay rueda, ningún cierre con
fecha posterior, ventana del autosave sin vencer), `feed_cierres` (el conteo
de `cierres_en_store` + `minimo`) y `feed_caido`; el cartel dice «Todavía no
se puede reconstruir: el feed trae N cierres de esa rueda y hacen falta M»,
que se rearma solo y que hay que dejar la app abierta. El «No hay de dónde»
queda para cuando de verdad no hay y muestra los números. `_fuente_y_cierres`
devuelve fuente + conteo (`_fuente_reconstruccion` la envuelve). La marca de
latido del autosave vive en `_dormir_hasta` (una por tramo). `posteriores ==
0` sigue estricto a propósito: con el feed a medio pasar de rueda una
reconstrucción parcial quedaría para siempre; conviene esperar a la rueda
siguiente de la base.
**Celdas basura en el Excel** (28/09): cuando el espejo no es fiel y hay que
leer el xlsx, una celda con TEXTO en una métrica deja la columna `object` y
un entero gigante (TIREA 1e+20 que dejó algún calc) queda como `int` de
Python → `to_parquet` moría con "PyLong is too large to fit int64" y con eso
TODO guardado (cierre, consolidación del journal, reconstrucción).
`espejo.normalizar_numericas` (`espejo.COLS_NUMERICAS`; pandas importado
adentro, el módulo sigue stdlib puro) corre antes de CADA escritura de un
espejo: writer (`_leer_base` Excel, `write_journal`, `_append_and_save_locked`
vía `_normalizar_numericas`), lector (`historico_byma._regen_parquet` — antes
"no pude regenerar el parquet" y releía el xlsx entero en cada carga) y
`bymaapi._guardar_excel_directo`: texto → NaN (la fila cae en el dropna de
métricas del writer), entero → float64, warning con código/fecha/valor de las
celdas para limpiar el Excel; una columna ya float64 no se toca (costo cero
por el espejo). Regresión: `test_append_tolera_celdas_basura_en_el_excel`,
`test_regenera_el_espejo_con_celdas_basura_en_el_excel`,
`test_guardar_directo_tolera_celdas_basura`.
**Columnas de texto mezcladas** (09/10): `espejo.normalizar_texto`
(`COLS_TEXTO` = symbol / Código / Price Source / Price Date → dtype `string`)
corre junto a `normalizar_numericas` en `historico_byma._regen_parquet` y en
el writer: el writer escribe `Price Date` como texto ISO pero bymaapi / una
celda tocada a mano la dejan como FECHA de Excel, y con str + datetime en la
misma columna `to_parquet` moría ("Expected bytes, got a 'datetime.datetime'
object") → esa máquina quedaba sin espejo y releía el xlsx en cada arranque
(PC de un compañero). Regresión:
`test_regenera_el_espejo_con_price_date_mixto_en_el_excel`.

**Series diarias FX + caución** (`Delta - historico_fx`, `_guardar_fx`): UNA
fila por día que se mergea así: escalares (CCL, MEP, canje, A3500) POR COLUMNA
(último valor no nulo); cada caución POR GRUPO (`_FX_GRUPOS`: plazo + TNA +
VWAP + monto entran juntos desde el guardado que trae plazo+TNA, o se conserva
entero el anterior — nunca se mezcla el VWAP de un plazo con la TNA de otro).
Un segundo guardado del día (recaptura, botón manual) completa lo que falta y
nunca pisa con vacío lo ya guardado. Fuente previa = espejo válido o el Excel
(más nuevo); si hay archivos y NINGUNO se puede leer, `_guardar_fx` aborta
con RuntimeError (no pisa la historia); un xlsx ilegible con espejo sano se
aparta como `.corrupto-<fecha>`. La caución o/n sale de `cauciones.hist_row`: pick en
vivo del riel o, si a la hora del autosave el store ya no la tiene como "de
hoy", el último pick válido visto hoy (`_ULTIMO_HOY`, lo alimenta `rail_pick`
en cada refresh del riel). El autosave loguea qué caución guardó y, si no hay,
`cauciones.diagnostico()`; la recaptura vuelve a intentar la fila FX.
`fx_hist.status()["series"]` = cobertura por serie (n días con dato, último),
visible en la pestaña Series diarias. `historico_writer.escribir_fx(df, xlsx)`
es el ÚNICO camino de escritura del archivo (xlsx atómico + espejo + firma).
**Backfill hacia atrás**: `python -m backend.tools.backfill_fx --argentinadatos
[--dry-run] [--huecos] [--csv fx.csv]` (fuera de la app, en la máquina con
Delta Bases): sólo inserta fechas ANTERIORES a la primera fila de la app (o
días hábiles faltantes con `--huecos`), nunca pisa una fila existente, respalda
xlsx+parquet a `*.bak-<fecha>` y marca `ccl_base = ext:<fuente>`. Acciones /
CEDEARs: `backend.tools.backfill_acciones --byma` (BYMA Open Data; las filas
de la app ganan). `backfill_historico.bat` (raíz) corre los dos con el venv
de `run_backend (CORRER APP).bat` (`%LOCALAPPDATA%\venvs\bonos`), con menú
plan / escribir / acciones.

## Cauciones BYMA — overnight por calendario y tira de Tasas (09/10)

`services/cauciones.py`. El overnight del riel / Inicio es el plazo del
CALENDARIO: `_overnight_n()` = (próximo hábil después de la rueda) − rueda →
1D normal, 3D un viernes, 4D un viernes con el lunes feriado (09/10/2026) o un
jueves con viernes feriado; sábado / domingo / feriado cuentan la última rueda.
`rail_pick(moneda, calendario=True)` muestra ESE plazo: operado hoy, o su
cierre previo (`es_cierre`), o `sin_dato` si el store no lo tiene; si el plazo
del calendario no está en el store y OTRO 1D–4D operó HOY, gana el que operó
(un feriado que `holidays` no trae); nunca el cierre viejo de otro plazo (el
09/10 el riel mostraba "3D · cierre previo" con el 3D sticky del martes).
`calendario=False` = la heurística por volumen entre 1D–4D de siempre: la usa
`hist_row` (la serie diaria lleva lo que de verdad operó). La pestaña Tasas
arma la tira con `tira_rows`: 1D–7D SIEMPRE (`TIRA_FIJA`; fila `sin_dato` =
"hoy no hay", con el cierre previo si lo hay; sólo puntas = fila normal sin
tasa) y de 14D en adelante sólo los que operaron hoy (tasa viva + volumen > 0;
un volumen sticky de otra rueda no cuenta porque su last ya se degradó a
cierre); `es_overnight` pone el tag `o/n`. Medido (store sembrado, tick por
request): `/tasas/table` p50 2,2 · p95 2,6 ms; `/dolares/rail` p95 2,6 ms.
Regresión: `tests/test_cauciones.py` (fixture `overnight(n)` fija el
calendario: la suite corre cualquier día).

## Consola de arranque

`backend/consola.py`: `instalar()` (lo llama `main.py` al importar) pone UN
formato para la terminal — `HH:MM:SS  ·  módulo  mensaje` (`!` warning, `x`
error, traceback debajo) — en el root y en los handlers de uvicorn (access log
`GET /ruta → 200 · cliente`, con el filtro `_QuietPolls` intacto); sólo toca
handlers de consola (no el de pytest ni el ring de /admin) y cae a ASCII si
stderr no puede con `·`/`→`. `imprimir_banner()` al inicio del lifespan:
recuadro con app, autor, para quién, URL (`APP_HOST`/`PORT`), add-in y
versión (`version()` = git o `.git` a mano, nunca tira); y una línea `listo en
N s · bonos · feed · add-in · autosave` al final del arranque. Los launchers
(`run_backend (CORRER APP).bat`, `correr_app.command`) imprimen un encabezado
ASCII alineado y exportan `PORT`. Los `print` legacy de `indices.py` quedan
como están. **Segunda instancia**: uvicorn bindea el puerto recién DESPUÉS
del arranque (~15 s) y moría al final con WinError 10048; los dos launchers
sondean `/healthz` con curl antes de arrancar (si responde, abren el
navegador y salen) y el lifespan, con `PORT` seteado y sin `OMS_RELOAD=1`
(dev: el supervisor de `--reload` ya tiene el puerto), hace
`consola.app_ya_corriendo()` (GET /healthz, stdlib: sólo cuenta una respuesta
HTTP real) y sale con código 3 y un mensaje claro antes de cargar nada.
`rentafija.py` sube TODO `RuntimeWarning` a error a nivel proceso: cualquier
cast numpy sobre data externa (p. ej. `cierres._build`, float64 → float32)
va bajo `np.errstate` + `warnings.catch_warnings()` y lo que no entra queda
NaN — un valor basura en una celda no puede voltear una matriz entera.
**Ruido que NO va al log** (29/09): `main._QuietPolls` calla el access-log de
los paneles live (`md-update`: `/curves/table`, `/mercado/rows`, `/yas/market`,
libros, `/market/health`, …) SÓLO en 2xx/3xx — un 4xx/5xx sale igual (es la
única señal de que un panel se rompió); una pestaña de Curvas sola escribía
~430 `GET /curves/table → 200` por rueda. `errores._FiltroProactor` también
filtra el "ConnectionClosedError exception in shielded future" de websockets
(keepalive timeout): `primary_ws` loguea `disconnected: …` en la línea
siguiente con el mismo motivo.

**Revisión 29/09 — lo que no vuelve** (`tests/test_revision_2909.py`):
`/graficos` no arma el SVG server-side (la página dibuja con charts.js; el
pricing + fit NSS con scipy corría en el event loop para tirarse) y
`/graficos/svg`, la matriz de forwards (`_matrix_async`, N² por tick con la
pestaña abierta) y el form de Nueva especie (`build_ficha_from_form` +
`adhoc.register`) van al pool. `append_acciones` NO sigue con `prev=None`
si el parquet es ilegible y no se pudo apartar (pisaba la historia con las
filas de hoy); reintenta la lectura una vez antes de darlo por corrupto.
`cierres.particiones(strict=True)` en `importar_base` / `prime`: un error al
listar no se lee como "no hay particiones" (el backfill las pisaba con filas
sólo-base). `escenario_prefs._load_all(strict=True)` / `alertas._load(
strict=True)` en los que escriben: archivo ilegible → OSError, no se
reescribe con sólo la entrada del que guardó. `auth`: el PBKDF2 de
`create_user` / `set_password` / `reset_with_token` corre FUERA de `_lock`
(`_perfil_para_clave` + `_aplicar_clave`; el reset re-chequea el token bajo
el lock: sigue siendo de un uso). `instruments.detail`: cache acotado
(`_MAX_CACHE`, el símbolo lo arma el usuario) y por contexto de broker.
`curves.build_curve_codes` / `curve_key_for` / perfil de vencimientos de
Posiciones: `hoy_ba()`, no `date.today()`.

## Feed Primary — símbolos rechazados (cache local)

matrizoms rechaza el `smd` ENTERO si un símbolo del lote es inválido y
`primary_ws` reintenta el lote de a uno para conservar los válidos. Con
~500 símbolos del universo que el broker no lista (ONs viejas, plazos CI
sin rueda) cada arranque pagaba ~130 lotes rechazados + 500 reintentos
(30-40 s sin feed para los válidos de esos lotes, y solía terminar en un
keepalive timeout). Los rechazados quedan ahora en
`%LOCALAPPDATA%\bonos\primary_rechazados.json` (Mac/Linux
`~/.local/share/bonos/`), **por host** y con la fecha del rechazo: el
cliente los carga en `__init__` y el primer subscribe ya sale sin ellos;
una entrada vence a los `REJECTED_TTL_DAYS` (7) y se vuelve a probar (una
emisión nueva que el broker lista después no queda muda para siempre). UNA
escritura por tormenta (coalescida 3 s, en el executor, atómica) y flush en
`stop()`. `PRIMARY_REJECTED_CACHE` = ruta del archivo; `0` apaga (la suite
corre con 0 vía `conftest`). Regresión:
`test_marketdata.test_rechazados_persisten_por_host_con_ttl`.
**Plazos de caución = validez por día** (09/10): `MERV - XMEV - PESOS|DOLAR -
nD` existe sólo cuando hoy+n es hábil (4D: lunes, jueves y el viernes previo
a feriado del lunes; 1D nunca un viernes; 7D no si cae en feriado). El broker
los rechaza ese día y el cache de 7 días los dejaba mudos justo cuando sí
operaban: el viernes 09/10 la tira mostraba 1D–7D "hoy no hay" con sólo
14D/21D vivos (los únicos plazos que no fueron inválidos ningún día de la
semana) mientras el 4D operaba 912.000 M. `_es_diario(symbol)`: esos
símbolos NO entran a `_rejected` ni al JSON (un cache viejo con ellos se
ignora al cargar), van en `smd` DE A UNO (su rechazo no voltea el lote de los
demás), un rechazo los deja en `_rechazo_diario` con cooldown
`REPROBAR_DIARIO_S` (30 min) y `reprobar_pendientes()` (task
`_reprobar_loop`, cada `REPROBAR_CHECK_S` = 60 s, sólo conectado y dentro de
`_REPROBAR_HORAS` = 7–18 BA) los vuelve a pedir; al cambiar el día (BA) pide
TODOS los plazos de nuevo, y también reprueba con el proceso arriba los
rechazados persistentes cuya entrada venció (antes sólo al reiniciar).
`stats()["rechazados_hoy"]` los lista en `/market/diag`. Regresión:
`test_marketdata.test_plazos_de_caucion_rechazados_se_reprueban_y_no_van_al_cache`.
**Emisiones nuevas = "todavía no listado", no "inválido"** (30/11): el desk
carga en `especies.py` los bonos de una licitación apenas sale el resultado y
BYMA los lista recién el día de la liquidación. Si la app arrancaba entre
medio, el broker rechazaba el símbolo, el rechazo iba al cache de 7 días y el
bono quedaba mudo su primera semana: S16F7 / S16L7 con el tag NUEVO y sin
last / bid / offer, con precio en Matriz. `services/estreno.py`
(`ESTRENO_DIAS` = 10 desde la emisión, una emisión futura también cuenta; lee
`bond_universe._objs` sin disparar la carga, ~110 µs) da los símbolos 24 hs y
CI de esos bonos y `main` lo registra con `primary_ws.set_estreno_provider`
ANTES de crear el cliente (memo de 5 min; 5 s si viene vacía). Esos símbolos
se tratan como un plazo de caución: van en `smd` de a uno, un rechazo los
deja en `_rechazo_diario` con un cooldown de 1 hora (`REPROBAR_ESTRENO_S`,
pedido del desk; la caución sigue cada 30 min) y `reprobar_pendientes` los
vuelve a pedir (y todos al conectar y al cambiar el día, que es cuando BYMA
ya los listó); nunca entran a `_rejected` ni al JSON. Reprobar es un mensaje
chico por el WebSocket por símbolo en el loop de fondo: no toca el arranque
ni ningún request. Una entrada que el cache ya traía se ignora al cargar y
`_purgar_estreno` la saca en cada suscripción y en cada pasada de reprueba
(el cliente puede crearse antes de que cargue el universo), también del
archivo. Pasada la ventana vuelve la regla de siempre.
`stats()["estreno"]` los lista en `/market/diag`. Remedio manual de siempre:
«Reprobar símbolos rechazados» en /conexion. Regresión:
`tests/test_estreno_feed.py`.
**Tormenta de rechazos** (09/10): una cuenta en LBO quedó con 2717 de 2903
símbolos en el cache (media universo o más NO son símbolos inválidos: es la
sesión / los permisos de market data de esa cuenta) → cada reconexión
suscribía 186 y el feed mostraba "precios viejos" toda la semana. Umbral
`_TORMENTA_MIN` (300) y `_TORMENTA_FRAC` (0,5 del universo suscripto):
`_chequear_tormenta` corta la recuperación de a uno, `_guardar_rechazados`
deja el host VACÍO en el JSON, `_connect_and_read` descarta un cache que ya
viene así (`_cache_es_tormenta`), `reprobar_pendientes` al cambiar el día
olvida todo y pide el universo entero, y el botón **«Reprobar símbolos
rechazados»** de /conexion (`POST /conexion/reprobar` →
`olvidar_rechazados()`, cualquier usuario logueado) lo hace al toque; la
página avisa la tormenta con el `last_error_desc` del broker. Regresión:
`test_marketdata.test_tormenta_de_rechazos_no_se_persiste_y_se_reprueba`,
`test_conexion.test_conexion_reprobar_olvida_rechazados`.
**Reconexión = pase nuevo de recuperación por lote** (09/10):
`_retried_individually` / `_retried_no_oi` se limpian al conectar
(`_reset_reintentos` en `_connect_and_read`); antes nunca se limpiaban y en
la reconexión un lote rechazado por un símbolo que dejó de existir volvía con
`pending` vacío → los 20 símbolos del lote mudos hasta reiniciar, sin log.
Regresión: `test_marketdata.test_reconexion_vuelve_a_reintentar_un_lote_rechazado`.
**Serie diaria de caución vacía 05–09/10** (diagnóstico verificado): fue
esto mismo + el cache por 7 días — `hist_row` exige un plazo 1D–4D con tasa
de HOY y estaban todos mudos; el writer no cambió (CCL/MEP se guardaron). No
hay de dónde reconstruir esos días dentro de la app (RC escribe la fila FX
sin caución a propósito, el journal no tiene lo que no estaba suscripto): se
cargan a mano en `Delta - historico_fx.xlsx` (columnas `caucion_plazo_d` /
`caucion_tna` / `caucion_tna_vwap` / `caucion_monto`, números; el Excel
editado gana al espejo y el próximo autosave mergea sólo SU fecha).

## Add-in de Excel — OMS.MACRO en vivo (01/10)

`=OMS.MACRO(serie; [fecha])` streamea como `OMS.FX`: el snapshot de
`/excel/v1/snapshot` lleva la sección `macro` (`routes/excel._macro_section`
= `_calc_macro` de las 8 series `_MACRO_SNAPSHOT_SERIES`, µs sobre el backup
en memoria, failure-silent como las demás secciones) y `functions.js` la lee
con `macroGet` (`makeStreaming("MACRO", …)`, `options.stream` en
functions.json, `MACRO_ALIAS` = la misma tabla de alias que el server). Un
refresh de la serie en la app (cambio de día, 11:00 / 15:30, A3500 del día)
llega solo a la celda en ≤ 30 s (refresco por edad del poller con la seq
quieta); hasta v24 era una async clásica con memo de 5 min y la celda no se
movía hasta tocarla o Ctrl+Alt+F9. El item `tipo: "macro"` del batch
`/excel/v1/calc` queda para los add-ins con el functions.js viejo cacheado.
El modo cruda escribe `MACRO|<SERIE>` (LAST = valor, CLOSE_DATE = fecha).
Regresión: `tests/test_excel_macro.py` + `excel_getters_harness.cjs`.

## Add-in de Excel — dólar BNA (07/10)

`=OMS.FX("bna_billete_compra" | "bna_billete_venta" | "bna_divisa_compra" |
"bna_divisa_venta")` y la fecha del dato `("bna_fecha")` / `("bna_divisa_fecha")`
(serial de Excel). Pedido del desk SÓLO para el add-in: `services/bna_fx.py`
parsea las páginas públicas del BNA (`/Personas` → tabla `id="billetes"`,
`/Empresas` → `id="divisas"`; fila "Dolar U.S.A", compra / venta es-AR y la
fecha `DD/MM/AAAA` del bloque) con expresiones tolerantes, en un THREAD DE FONDO
1×/hora (10 min si falló), NUNCA en un request; el último dato queda en
`bna_fx.json` de la carpeta LOCAL de la máquina (`estado_local`, ver "Estado
por máquina fuera de OneDrive") y el snapshot (`routes/excel` sección
`bna`, `functions.js` `fxGet`) sólo lee memoria. `BNA_FX=0` apaga el poller
(la suite corre así vía `conftest`), `BNA_FX_URLS` / `BNA_FX_PATH` overrides.
El sandbox de desarrollo no llega a bna.com.ar: el parser está probado contra
un fixture con la estructura conocida de la página (`tests/test_bna_fx.py`) —
si el BNA cambia el HTML, `snapshot()["error"]` lo dice y las celdas quedan
en el último dato guardado.

## Comparador — gráfico de cashflows A vs B (03/11)

`services/comparador_cf.py` (stdlib puro) + `partials/comparador_cashflow.html`
(SVG server-side, patrón `_bar_chart` / `futuros_charts`, copiable con el ⧉):
una barra por pago en su fecha hábil sobre un eje de tiempo real desde la
liquidación, A en rojo y B en verde (los colores de "Ambos en la curva").
Compara **la plata que entra por el mismo efectivo**: A con el VN de la
pantalla, B con el VN cash neutral del comparador (`swap["vn_b"]`; sin
precio de ambos, el mismo VN); monedas distintas → B pasa a la moneda de A
con el FX implícito del plazo (`fx.normalize_price`, el mismo del cash
neutral) y sin FX vivo cada uno queda en la suya — el pie lo dice.
`chart_from_rows(rows_a, rows_b, vn_a, vn_b, settle, conv_b)` es pura
(filas de `pricing.cashflow_table`; ticks semestrales `MM/AA` hasta 2 años,
anuales después; paso "lindo" en y); `chart_for` resuelve VN / FX y corre
en el pool desde `routes/comparador` sólo con los dos pricings sanos (los
flujos vienen del memo de `_flujos_de` que esos pricings cebaron: µs). CSS
`.cfc-*`. Regresión: `tests/test_comparador_cashflow.py`.

## Add-in de Excel — OMS.CASHFLOW (03/11)

`=OMS.CASHFLOW(especie; [tabla]; [alcance]; [plazo_o_fecha]; [formato];
[nominales])` (v26): el cuadro de flujos de la ficha en spill, SIN precio.
Server: `pricing.cashflow_table(code, settle, alcance)` copia el bono,
`aplicar_fx_dlk`, `_flujos_de` (memo: µs en hit) y LEE `cashflow_cpn`
(`pendientes`: cupón > liquidación, lo que queda por cobrar) o
`cashflow_cpn_full` (`todos`: cronograma completo) — nunca muta los frames
(compartidos entre copias). Filas = las MISMAS del Cashflows del YAS
(`_cashflows_from_obj`, sin el tope de 40): fecha de cupón, `FechaPago`
(hábil, la de `cashflow_pmt`), intereses y amortización por 100 VN, ajuste
(factor del índice) y total (fracción del VN con ajuste). Item `tipo:
"cashflow"` del batch `/excel/v1/calc` (`routes/excel._calc_cashflow`,
alias de alcance en `_CF_ALCANCES`, cache por código / alcance / settle /
índices / día, errores por item); `functions.js` `cashflowFn` →
`cashflowMatrix` (pura: `cpn` / `pmt` = qué fecha va primero, texto
`DD/MM/AAAA` o serial de Excel, columna Monto = total × VN); en
`OMSCalc.keyOf` entra `alcance` y el tipo no es "live" (se memoiza como
`meta`). Un CER a una liquidación custom lejana puede caer con `KeyError` de
la serie (límite de rentafija, igual que el YAS). Regresión:
`test_excel_api.test_calc_cashflow_pendientes_todos_y_settle`, casos `cf_*`
de `excel_getters_harness.cjs`, `test_excel_getters.test_cashflow_en_metadata_docs_y_panel`.

## Add-in de Excel — cálculos con plazo y reintento (18/11, v27)

Desk: "OMS.TIREA se queda ocupado mucho tiempo, a veces anda, a veces no",
con 1 a 4 celdas. El server no era (≈ 3 ms por celda, lote de 40 repetido
p95 4 ms; `_calc_batch` en el executor, sin locks compartidos con el camino
live): `OMSCalc.sendChunk` hacía un `fetch` SIN plazo ni reintento. Un POST
que se colgaba entre Excel y el puente https (webview suspendido por Office,
conexión que no termina) dejaba la celda en #¡OCUPADO! hasta los 120 s del
puente y, peor, `pending[k]` vivo para siempre: cada F9 de la MISMA fórmula
se colgaba del pedido muerto hasta recargar el complemento. Ahora
`postCalc(items, ms)` = carrera fetch + cuerpo contra un plazo con
`AbortController` (mismo patrón que `fetchBody` / `histFn`),
`CALC_TIMEOUTS_MS = [10000, 20000]`: plazo vencido, red caída, 5xx o cuerpo
cortado → UN reintento a los 400 ms (el cálculo es puro, repetirlo es seguro,
y el server ya cacheó lo que alcanzó a hacer); 401 / 4xx son definitivos. Si
tampoco responde, la celda sale #N/D con "El servidor no respondió el cálculo
(…, 2 intentos)" y `settle` libera `pending`: la fórmula se puede re-pedir.
Dedup en vuelo, batch de 80 ms y memo intactos. **Diagnóstico** (para saber
DÓNDE se va el tiempo la próxima vez, todo al log / ring de /admin): beacons
`calc-lento` (≥ 3 s), `calc-reintento`, `calc-reintento-ok`, `calc-fallo`
(`[addin functions|shared] …`); server `[excel calc] lento: N item(s) · espera
del pool X ms · cálculo Y ms · más lento: <tipo> <code>` desde
`_CALC_LENTO_S` (1 s; `_calc_batch_medido` mide por item, mismo resultado que
`_calc_batch`); puente `[tls] lento | corte | 502 | 503: <MÉTODO /ruta>` sólo
para `/excel/*`, con throttle de 10 s por (motivo, ruta) y la ruta SIN query
(el manifest per-usuario lleva `?token=`). Cómo leerlo: `calc-reintento` sin
`[excel calc] lento` ni `[tls] lento` = el pedido no llegó al server (Excel /
webview / red local); `[tls] lento` sin `[excel calc] lento` = el tiempo se
fue entre el puente y uvicorn (event loop ocupado); `espera del pool` alta =
el executor default estaba tomado por otra cosa. El add-in cacheado de cada
Excel toma el `functions.js` nuevo al reabrir Excel (`OMS.PING()` = v27).
Regresión: `tests/test_excel_calc_reintento.py` + `tests/excel_calc_harness.cjs`.

## Add-in de Excel — ¿llega Excel a la app? (09/12, v28)

Desk: `=OMS.TIREA("AL30D"; …)` "queda pensando" en UNA PC y en otra anda. En
75 minutos de log de esa PC no había ni un `POST /excel/v1/calc`, ni un
`[addin …]`, ni un `[tls] …`: Excel no estaba llegando a esa instancia (o
corría un `functions.js` viejo en caché, sin plazos) y desde el server no
había forma de saber cuál de las dos. Tres piezas para verlo sin adivinar:

- **Saludos TLS** (`services/tls_bridge.py`): asyncio se TRAGA un handshake
  fallido (`ssl.SSLError` es `OSError`: ni log ni callback; el handler recién
  corre con el handshake completo). `ctx.sni_callback = _nota_saludo` anota
  cada ClientHello (con el nombre pedido) y `_handle` cada conexión que llegó
  a hablar HTTP; `saludos(ventana_s=600)` → `intentados / completos /
  fallidos / hosts / ultimo_ok` (un saludo de hace menos de `_EN_CURSO_S` = 5 s
  no cuenta como fallido) y `cert_info()` → vencimiento y nombres del
  certificado (memo por mtime). Fallidos sin ninguno completo = Excel no
  confía en el certificado o pide un nombre que el certificado no cubre.
- **Actividad** (`routes/excel._ACTIVIDAD`, `actividad()`): último sondeo
  (`/excel/v1/seq`), versión que manda ese Excel y último cálculo (ítems,
  ms). `functions.js` v28 manda `X-OMS-Build: OMS_V` en el sondeo / snapshot,
  en HIST y en el cálculo (se guarda saneado con `_beacon_txt`), y
  `=OMS.PING()` devuelve además a qué servidor apunta ESE Excel
  (`window.location`). `OMS_BUILD` sigue siendo un literal que empieza con
  `vNN ` (los tests de cada versión lo parsean); `OMS_V` sale de ahí y
  `salud._addin_version()` lo lee del archivo por regex.
- **`/salud` · «Add-in de Excel»** (`salud._excel`, en `_FUENTES`), en
  palabras: puente apagado · certificado vencido · «Excel intenta conectarse
  y falla (N intentos en 10 min)» con el nombre pedido y los que cubre el
  certificado · «conectado con una versión vieja del complemento» (cerrar
  TODOS los Excel y reabrir) · «conectado · complemento vNN · último cálculo
  hace N s» · «ningún Excel conectado desde que arrancó la app» (el Excel de
  esa PC apunta a otro servidor, o el complemento no cargó).

Cómo leerlo con el desk: `=OMS.PING()` en una celda vacía (versión y, desde
v28, servidor) → /salud. Una celda en #OCUPADO más de ~31 s con v27+ no puede
ser el cálculo (plazo 10 s + reintento 20 s): es un JS anterior en caché o
Excel que no carga el runtime. Regresión: `tests/test_excel_salud.py`
(handshake TLS real contra `TlsBridge` con certificados de `https_local`).

## Add-in de Excel — el snapshot baja por diferencias (10/12, v29)

Cada Excel abierto bajaba `/excel/v1/snapshot` ENTERO en cada sondeo: ~548 KB
(48 KB gzip) con ~2.000 símbolos, de los que entre dos sondeos cambian pocos.
Desde v29 el primero es completo y después viaja sólo lo que cambió.

- **Contrato**: `GET /excel/v1/snapshot?since=<seq>&ts=<ts>` (los dos campos
  del último snapshot que recibió el cliente; el `ts` porque dos armados
  pueden compartir seq y un proceso reiniciado puede volver a pasar por la
  misma). Respuesta `{"seq", "ts", "delta": true, "base", "base_ts", "quotes",
  "extras", <secciones que cambiaron>, "drop": […]}`. Cada fila va ENTERA
  (`_q`) y reemplaza a la anterior. Sin `since` (complementos ≤ v28 en caché)
  y con `?codes=` responde el completo de siempre, byte a byte.
- **Server** (`routes/excel.py`, "Snapshot por diferencias"): UNA generación
  por ventana (`_Gen`: barrido del store + secciones chicas; misma regla
  `_MIN_BUILD_INTERVAL` / `_STALE_TTL`; vive en `_cache[""]`). De ahí salen el
  completo (perezoso: el JSON grande se arma sólo si alguien lo pide) y los
  deltas, cacheados por base y ya gzipeados (`_DELTA_BASES_MAX` 16). `_bases`
  (600) recuerda las generaciones entregadas. Lo ya armado se responde desde
  el event loop (`_delta_entry(…, solo_cache=True)`: sólo lookups); el armado
  va al executor.
- **Cae al completo**, con el motivo en el header `X-OMS-Snap:
  completo:<motivo>` (sólo en pedidos con `since`): `sin_base` (falta o no
  parsea), `desconocida` / `vieja` (no la entregó este proceso o salió de
  `_bases`), `reinicio` (la seq volvió a empezar), `restore` (entraron
  símbolos en seq 0: sube la `epoca`) y `grande` (cambió más de
  `_DELTA_MAX_FRAC` = la mitad del store, con piso `_DELTA_MIN_FILAS`).
- **Invariantes**: la seq se lee ANTES que los símbolos (un tick que entra
  durante el barrido vuelve a viajar: repetido, nunca perdido); el delta
  fusionado sobre su base da EXACTAMENTE el completo de la generación (test de
  propiedad con tandas al azar); las secciones chicas se comparan por bytes
  serializados y viajan sólo si cambiaron (una que deja de existir va en
  `drop`); una sección nueva en `_secciones` viaja sola salvo que su nombre
  choque con `DELTA_META` del cliente. Un Excel que ya tiene la generación
  vigente y vuelve con la seq adelantada recibe una nueva
  (`_DELTA_REFRESCO_MIN` 0,5 s): con la ventana y el sondeo los dos en 1 s, un
  solo Excel recibía un delta vacío de cada dos y las celdas se movían cada
  2 s.
- **Cliente** (`functions.js` v29): `baseDelta` / `snapUrl` / `recibir` en
  `OMSFeed`; `snapFusionar(base, d)` es PURA (devuelve un snapshot nuevo: con
  fusión en el lugar la hoja cruda perdía un delta que llegaba mientras Excel
  escribía); un delta con otra base no se aplica y el pedido siguiente va
  completo; completo periódico cada `FULL_EVERY_MS` (5 min); la salud se lee
  del snapshot fusionado (un delta no repite `health` si no cambió).
- Diagnóstico: `X-OMS-Snap` y `excel.delta_stats()`. Para forzar ventana
  vencida en tests o bench: `excel._cache.pop("", None)`; `_delta_reset()`
  olvida todo.
- Medido (store de bench, 2.000 símbolos; máquina cargada, tres rondas A/B;
  ms p50 · p95 · p99 y bytes crudo / gzip): delta warm 0,6-0,7 · 0,9-1,3 ·
  1,3-2,4 (114 / 99 B); un símbolo por tick 2,4-2,5 · 4,4-4,8 · 5,1-6,3 (448 /
  290 B); 30 símbolos por tick 2,6-3,1 · 4,2-6,4 · 5,6-7,8 (9.865 / 2.333 B,
  contra 547.801 / 47.994 del completo). Ráfaga de 24 Excel con la ventana
  vencida en cada onda: completo 50-56 · 85-108 · 94-140 y 1,16 MB por onda;
  delta 20-28 · 37-67 · 43-84 y 56 KB por onda. Armado por ventana ~20 ms →
  ~0,9 + ~0,6 ms. En el cliente, `JSON.parse` del completo 4,3 ms contra 0,26
  de parse + fusión. `bench_tick` suma `excel_delta*`, `burst24_excel_delta` y
  `burst24_excel_completo`.
- Sin probar en un Excel real (no hay en el sandbox): de punta a punta se
  probó con uvicorn real + `functions.js` en Node con fetch y gzip reales, 12 s
  de ticks y un `restore` en el medio. Pendiente anotado: memoizar la sección
  MAE por `mae_svc.snapshot_ts()` (con MAE prendido es la sección más pesada).
- Regresión: `tests/test_excel_delta.py` + `tests/excel_delta_harness.cjs`.

## Add-in de Excel — patas calculadas en minúscula (15/10)

Las fichas calculadas llevan sufijo en MINÚSCULA (`…v` = pata TAMAR de los
duales: `TMVE8v`, `TXMD8v`, …; `…j` = CER proyectado: `TXMD8j`, …; 49 en el
universo) y `functions.js` — también el que cada Excel tiene cacheado — manda
el código EN MAYÚSCULAS: `OMS.TIREA("TMVE8v"; …)` / `OMS.MARGEN` llegaban como
`TMVE8V` y daban "Bono 'TMVE8V' no encontrado". `bond_universe.resolve(code)`
(exacta primero, después `_upper_map` = {MAYÚSCULAS: código}, O(1); dos códigos
que chocaran en mayúsculas quedan fuera del mapa, nunca se adivina) y
`routes/excel._codigo_calc` lo aplican a TODO item del batch `/excel/v1/calc`
(precio / tir / tna / margen / duration / tr / meta): el resultado lleva el
código de la ficha (`codigo: "TMVE8v"`); un código inexistente sigue en
mayúsculas (mismo error, mismo símbolo de mercado). Sin precio, la pata usa el
last del ticker base (`md_symbol("TXMD8v") = … TXMD8 …`). El arreglo es del
server a propósito: no hace falta reinstalar el add-in. Si un endpoint nuevo
recibe un código tipeado por el usuario, resolvelo con `bond_universe.resolve`
(nunca `.upper()` a secas). Regresión: `tests/test_excel_patas_minuscula.py`.

## Posiciones — Categoría de las tenencias

`routes/posiciones._clasif(h, obj)` → `(categoría, fuente)`. Con ficha en
`especies.py` manda la ficha (`_categoria`: Dual → CER/UVA → USD-Linked →
USD/USB → ARS Fija/TAMAR/BADLAR/Step Up). SIN ficha entra
`services/clasificacion.py` (stdlib puro, ~µs por fila), primer match gana:
(1) **tipo de instrumento por texto** — fila de `Delta - Especies` si el ticker
está (Subclase / Clase de Activo / Industria / Sector Delta), descripción de
la cartera (columna `Inversion` del archivo real; `Especie` si existiera) y
Clase de Activo del Excel: Plazos Fijos ·
Caución · Cheques (No) Garantizados · Pagarés (No) Garantizados ·
Fideicomisos TAMAR/BADLAR | CER/UVA | Tasa Fija | USD-Linked | USD |
Financieros · FCI Money Markets | FCI Cerrados | FCI; (2) **Ajuste × Tasa de
la base** (regla del legacy `OMSposiciones._categoria_bono`) con las MISMAS
etiquetas que las fichas — un ON TAMAR sin ficha suma a `ARS TAMAR`; (3)
Clase de Activo inferida (CEDEARs / Acciones) o cruda (`fuente = sin_regla`;
una fila `Liquidez` con ticker que no es caja se lee como FCI Money Markets).
Tasa y Calificación de los sin ficha también salen de la base
(`tasa_para` / `calificacion_base`; PF, caución, cheques y pagarés son Fija por
naturaleza). **Prefijo del emisor** (`con_emisor`): las categorías de bono
(CER / UVA / USD-Linked / USD / USB / ARS … / Dual …) llevan `Soberano` /
`Sub-soberano` / `ON` adelante — con ficha por su `Clasificación`
(`tipo_emisor_ficha`: "Soberano", "Sub-soberano", "Corporativo …"); sin ficha
por la taxonomía de la base, la descripción (el token `ON` manda: "ON BANCO
PROVINCIA" es una ON) o la Clase de Activo del Excel ("Títulos Públicos" =
soberano, la "Renta Fija" de Delta son las ONs). Sin dato de emisor la
categoría queda sin prefijo. PF / FF / cheques / FCI no llevan prefijo. La
celda Categoría lleva la fuente como tooltip y el título de la tabla cuenta
las filas `sin regla fina`. **Qué pulir en la base**: la tarjeta "Especies
faltantes" de /admin suma `routes.posiciones.reporte_clasificacion()` — las
tenencias Delta cuya categoría NO salió de ficha ni de la base, con ticker
(cargar Ajuste + Tasa, y Subclase para FF / FCI, en `Delta - Especies` o la
ficha en `especies.py`) y sin ticker sin regla (pasar la descripción). Antes
todo lo sin ficha caía a la Clase cruda: en Delta Ahorro, "Renta Fija" 47 %
del PN en una línea. Regresión: `tests/test_posiciones_clasificacion.py`.
Manual para el desk (orden de decisión, tokens, qué cargar en la base):
`backend/docs/posiciones_clasificacion.md` (el `.gitignore` es una allowlist:
`docs/` en la raíz queda afuera) — si cambia una regla, cambia el manual.

**Posiciones · orden, torta y frescura (06/11, glow-up)**: en
`partials/posiciones_fondo.html` va PRIMERO la tabla "N — FONDO · tenencias"
y después `composicion_resumen.html` (pedido del desk). Cada dimensión de la
composición (`.comp-dim`) trae su dona en SVG armada en el server
(`svg_charts.donut`: geometría pura; `_fondo_ctx` → `donas[label]`, mismos
datos que la tabla) oculta: tocar una fila (`tr.comp-row`) la abre con esa
porción resaltada, el segundo toque la cierra; tocar una porción o una línea
de la leyenda de **Categoría** lleva al grupo de la tabla (`irAlGrupo` en
app.js: lo despliega si estaba plegado y lo destella `pos-grp-flash`). Todo
client-side, cero requests; 8 tonos cíclicos `comp-c0..7` compartidos por
swatch, porción y leyenda. La dona NO lleva `role="img"` (150 px: el ⧉ de
`injectSvg` tapaba el centro). El título de la tabla dice `precios HH:MM ·
hace N min` (`render_ts` / `render_hora` BA del ctx; app.js lo mueve cada 30
s y lo marca `stale` a los 15 min): la tabla no se refresca sola a propósito
(el Last es editable). **Galileo ya no se lee** (17/11, pedido del desk): los
fondos Galileo viven en `Delta_Composicion.xlsx` / `Delta_PN.xlsx` como fondos
Delta comunes y el viejo `Galileo_Composicion.xlsx` duplicaba fondos con las
tenencias del último día en que se bajaba. `positions` no abre más
`Galileo_Composicion.xlsx` / `Galileo_PN.xlsx` (afuera el loader, el namespace
`GALILEO_OFFSET`, el mapa ISIN → ticker y el filtro Familia de la Matriz; un
link viejo con `?familia=` responde igual); si el archivo sigue en la carpeta
de carteras, la carga lo avisa una vez (`status()["galileo_viejo"]`, nota en
la tarjeta "Fondos visibles" de /admin: se puede borrar o archivar) y el
pre-flight de OneDrive ya no lo baja como esencial. Una allowlist de fondos
que tuviera códigos Galileo viejos (10000 + n) deja de matchear: tildar el
fondo con su código Delta en /admin. Medido warm (`/posiciones/table`,
cartera sintética de 9 tenencias): p50 4,6 · p95 6,2 ms. Regresión:
`test_posiciones_carteras.test_http_posiciones_tenencias_primero_y_torta`,
`test_galileo_viejo_en_la_carpeta_no_se_carga`,
`test_http_galileo_viejo_matriz_y_link_viejo`, `test_donut_geometria`.

**Renta variable · hoja Base RV y sector (17/11)**: `delta_especies` abre
`Delta - Especies.xlsx` UNA vez y lee también la hoja `Base RV` (misma
cabecera de dos filas, `header=[2, 3]`) en un índice APARTE de `info()`:
`info_rv(code)` / `sector_rv(code)` (clave `BYMA`; alias `Cod_Delta` entero
— `VIST US` no tiene BYMA — y normalizado como una tenencia,
`positions._norm_code`: `GGAL AR` → `GGAL`; nunca pisan un BYMA y NO hay
alias por primer token: `AGRO US` no es `AGRO`; BYMA repetido = manda la
primera fila y la segunda conserva su `Cod_Delta` completo; texto sin
espacios de más, un error de fórmula `#REF!` o un 0 = celda vacía, columnas
repetidas tras `_flatten` = la primera). Best-effort: sin hoja o con la hoja
rota la Base RF carga igual (`status()["error_rv"]`, que /admin muestra
arriba de la lista "sin sector").
`routes/posiciones._clasif`: sin ficha y sin fila en la Base RF, un ticker de
la Base RV toma la categoría de `Instrumento` (Acciones / CEDEARs / ADRs /
ETFs, fuente `base_rv`) — ficha y Base RF siempre mandan. Cada fila de
tenencias lleva `es_rv` / `sector` (`Sector Delta`; si falta, el GICS
`Sector`; sin fila, "(sin sector)") y el emisor de la Base RV. **Fondo de
acciones** = renta variable > 60 % del MAYOR entre el PN y lo invertido
(`_pct_rv`, `_UMBRAL_FONDO_RV`, estricto: un PN viejo o más chico que la
cartera no convierte un fondo de renta fija en fondo de acciones): `_agrupar_tenencias(por_sector=True)` abre la
renta variable por SECTOR (grupo `sector: True`, tag "sector", `data-grp =
"Sector · <nombre>"` para no chocar con una categoría homónima) y
`_composicion_summary(sector=True)` suma la dimensión **Sector** después de
Categoría con su dona (lo que no es RV va junto en "Resto de la cartera", al
final, con color propio `comp-resto`); tocar una porción de Sector lleva al
grupo (`app.js`). En esos fondos el sector va también como TEXTO en la celda
Categoría (`.pos-sector`: el filtro, el orden y el CSV leen celdas, no el
encabezado del grupo). `svg_charts.donut` conserva el índice ORIGINAL del
item (`i`): fila, porción y leyenda comparten `data-i` y color aunque un item
en 0 no se dibuje. El resto de los
fondos no cambia (el sector queda en el tooltip de la Categoría). /admin ·
Especies faltantes lista la renta variable SIN sector (`reporte_clasificacion()
["sin_sector"]`: falta la fila o el `Sector Delta` en la Base RV). Si agregás
columnas de la Base RV, van en `delta_especies._KEEP_RV`. Regresión:
`tests/test_posiciones_renta_variable.py`.

**Código de ESCO → ficha (18/11, delicado)**: ESCO no nombra a los bonos
como el mercado. Un bono en dólares va con su ticker de PESOS y una "D" atrás
cuando la contabilidad del fondo es en dólares (`GD30` / `GD30D`, `TTCDO` /
`TTCDOD`; el "…D" es una especie aparte en ESCO, mismo ISIN, NO la pata MEP),
no distingue USB de USD y a veces ni usa el ticker (`YPF34` = `YM34O`). La
app valúa con UNA ficha nativa (`GD30C`, `TTCDC`) y las letras cambian de
orden (`RCC1OD` → `RC1CC`, `BPOC7D` → `BPC7D`): Delta Renta Dólares Plus no
reconocía `TTCDOD`. `services/esco.py` concilia por DATO, nunca por sufijo a
ciegas: (1) **ISIN** — la composición lo trae por fila (`IsinCode`, con
`Pago` y `CAFCI_BYMA`; respaldo: la fila del código en la Base RF,
`delta_especies.info_cod`, índice por `Cod_Delta` aparte de `info()` que es
por BYMA) → fichas del universo con ese ISIN sin las patas `j` / `v`; por si
`especies.py` arrastra un ISIN repetido entre dos bonos (pasó con GD29 / GD30
y VSCV / VSCX, ver abajo) el grupo se parte por vencimiento + cupón y se
elige el bono que comparte raíz con el código — si no queda UNO, no se
resuelve; dentro del bono va la NATIVA (la DIRTY: `CO32D` es la referencia
CLEAN y valúa `CO32DC`), y con varias decide el pago de la base (USB → …D,
USD → …C), después el ticker de la base y al final el parecido (`BPOA8D` →
`BPA8D`, con nota); (2) **ticker de la base** con ficha, sólo sin ISIN útil o
si es del mismo bono (misma raíz); (3) **sufijo** sobre una especie en pesos
CON ficha en dólares (`GD29D` → `GD29C`), último recurso. **Una contradicción
no se resuelve** (revisión del 18/11): ISIN de un bono y código / ficha de la
raíz de otro, o la cartera dice que paga en pesos y la ficha es hard-dollar
(y al revés) → sin ficha, con el motivo en /admin; alguna de las dos fuentes
está mal y no se elige por ella. Un código con ficha propia no pasa por ahí
(`AL30D`, `GD30`, `BA37D`). `routes/posiciones._calc(h)` es
el código de la ficha para categoría / vencimiento / perfil de flujos, y
`_fila_precio`: fondo en DÓLARES (`positions.fondo_moneda`, columna `Moneda`
de Delta_Fondos.txt; sin ella, el sufijo) → fila de la nativa con su ticker;
fondo en PESOS → la especie en pesos (el ticker de la base si tiene ficha,
si no `leg="ARS"` de la nativa, y la nativa si ahí no hay precio — en ese
último caso el Last queda VACÍO: nunca un precio en dólares contra una
valuación en pesos, el "Ret. día" daba −33 %; TIR y duration se conservan).
**Un solo dólar por fondo** (regla del desk, 18/11): ESCO contabiliza cada
fondo en UN dólar (`Moneda` USD = cable, USB = MEP) → `_con_canje`: fondo
cable con un bono que cotiza en MEP = Last × MEP / CCL (se le saca el canje);
fondo MEP con un bono cable = Last × CCL / MEP (se le suma); misma pata o
fondo de moneda desconocida = nada. Vale también para un código con ficha
propia (`AL30D` en un fondo cable). Usa el CCL / MEP implícito de
`fx.get_fx(plazo)` (cacheado) vía `fx.normalize_price`; cambia SÓLO el Last
de pantalla sobre una COPIA de la fila (la fila memoizada es compartida): la
TIR / duration son las del precio de mercado del bono en su dólar. La columna
de fuente lleva "canje" con el cálculo en el tooltip (`.pos-canje`), o "sin
canje" si falta el FX (Last crudo). El perfil de vencimientos va en la moneda
del fondo (`unidad` USD / ARS; antes dividía flujos en pesos por un PN en
dólares), `position_for` no da total cuando los fondos mezclan pesos y
dólares, y el feed suscribe los tickers de las fichas conciliadas
(`positions.tickers_conciliados()` en `main._initial_symbols`: sin eso la
nativa de un bono que sólo está en cartera no tenía precio). La fila
muestra el código de ESCO con "→ TTCDC" (tooltip con vía, ISIN, pago y
notas) y linkea a YAS con la ficha; `positions.position_for("TTCDC")` suma
las tenencias conciliadas (`_agg_por_ficha`, memo por generación +
`esco.token()`); "Especies faltantes" no las lista. `positions._load` lee la
descripción de `Inversion` (el archivo real NO tiene `Especie`: el Nombre
quedaba vacío y la clasificación por descripción no veía nada) y guarda
`isin` / `pago` / `ticker` por tenencia. /admin · Especies faltantes suma
`reporte_clasificacion()["esco"]` (`esco.diagnostico`): código → ficha por
qué vía, bonos en dólares sin ficha con el motivo, y códigos con ficha
propia cuyo ISIN en la cartera no es el de la ficha. **ISIN corregidos en
`especies.py`** (18/11, con el OK explícito del desk, verificados contra el
maestro de especies de ESCO): GD29 / GD29C llevaban el de GD30 → ahora
`US040114HX11`; VSCXO / VSCXC llevaban el de VSCV → `USP9659RAD00`. Queda
SIN tocar y avisado: RB66O lleva el ISIN de RB65O (`AR0910275855`; ESCO dice
`AR0006343054`) y BPOA8 / BPOB8 / BPA8D / BPB8D comparten `AR0029227748`
(ESCO no tiene esas especies para comparar). Medido warm
`/posiciones/table` (32 tenencias, 89 KB): fondo dólar p50 8,4 · p95 9,7 ms;
fondo pesos p50 9,9 · p95 14,2 ms. Regresión: `tests/test_posiciones_esco.py`.

**Pestañas lazy de Históricos** (`hx-trigger="reveal"`): las rutas de pestaña
llevan `@_pestana_resiliente(...)` — una excepción responde 200 con
`partials/historico_tab_error.html` (qué falló + Reintentar) en vez de un 500
que htmx no swapea (el tab quedaba en "Cargando…" para siempre); los
contenedores llevan `hx-request='{"timeout":90000}'` y `app.js` (`lazyFail`)
muestra el mismo alert ante error de red / timeout.

**COMP (Históricos · Comparar, 29/09)**: `services/comp.py` — hasta 10
activos (bonos por código de calc vía `cierres` con fallback a la base,
acciones / CEDEARs / Merval del parquet; mismas fuentes que el price action:
`price_action.serie_de`) alineados a la unión de ruedas, `y` = base 100 en la
primera rueda con dato del rango / variación % / nivel, ÷ FX opcional
(`fx_por_fecha` + `_alinear`), TIR de bonos en % con Δ en pp; `stats` por
activo (inicio, fin, var, máx, mín, caída desde el máx, vol anualizada).
Rutas `/historicos/comp` (controles + `<datalist>` de especies + cuerpo) y
`/historicos/comp/body` (lo que swapea el form: avisos, gráfico, cuadro);
HTML cacheado por (parámetros normalizados, firmas de los archivos) como
Acciones; el cálculo es numpy en memoria (~ms) y corre en el executor. El
gráfico lo dibuja `charts.js initHistComp` con el JSON embebido en el cuerpo
(cero requests extra; colores del payload = punto de la tabla). **Fechas de
los gráficos históricos**: el server manda medianoche UTC por rueda y uPlot
formatea en UTC (`utcTz` / `utcDia`, opción `tzDate`) — con el reloj local
Buenos Aires (UTC-3) etiquetaba un día antes. Regresión:
`tests/test_historico_comp.py`.

**Curva por fecha + TR · panel Δ bps (06/11)**: debajo del scatter
(`_scatter_chart` → `scatter["delta"]`, `routes/historico._delta_bars`) va un
panel "change" estilo Graph Curves de Bloomberg: UNA barra por bono con el Δ
de la métrica en bps entre la PRIMERA y la ÚLTIMA fecha en que ese bono está
en la foto — el MISMO número del hover (último punto − primero del bono) —,
ordenadas por duration a la última fecha (como la leyenda), rojo = amplió,
verde = comprimió, proy "j" huecas, línea de cero, ticks "lindos"
(`_nice_step`, rango mínimo ±5 bps y paso ≥ 1: una semana quieta no deja
cuatro gridlines "0"), promedio en el título; sin panel con una sola fecha o
sin bono presente en dos. Se calcula sobre la serie YA filtrada (tramo /
excluir). `_bps_txt` redondea medio bps LEJOS de cero como el `toFixed(0)`
del hover (con `round()` al par la barra decía +12 y el hover 13). Con
muchas barras (`val_lbl` / `code_lbl`: slot < 24 px sin valor, código cada
k barras) los rótulos no se pisan; el `<title>` y el hover dan el dato igual.
Checkbox "proy (j)" en el título = el selector Tipo (Todos ↔ Base) y
re-pide la foto. `charts.js initHistFechas`: hover en una barra = el mismo
`showHover` del scatter, el hover de un punto resalta su barra, apagar un
bono en la leyenda la atenúa (`hc-dgrp` + `hc-on` / `hc-off` / `hc-dim`,
CSS `.hc-delta*`) — el hover de los puntos (línea punteada entre fechas +
"amplió/comprimió N bps · px") NO cambió, es lo que el desk quiere
conservar. Con Tipo = Todos cada fecha lleva DOS curvas (base llena + proy
j punteada: 2 fechas = 4 curvas) y la leyenda ahora lo dice; Tipo = Base
deja una por fecha. Medido warm (CER sintética, 28 barras): p50 7,6 · p95
9,8 ms. Regresión: `test_historico_fechas_tr.test_scatter_delta_bps_por_bono_es_el_mismo_del_hover`,
`test_http_curva_fechas_trae_el_panel_delta`.

**Qué pasó (30/09)**: los segmentos son las categorías de Escenario SIN los
duales que entraron ahí para el multi-activo, más los seis `DUAL_CATEGORIES`
juntos al final (sumar las dos listas a secas mostraba Dual TAMAR/CER, Dual
CER/TAMAR y Dual TAMAR/DLK dos veces). **Tilde por bono**: cada fila del
detalle lleva sus valores en `data-*` (dprice / dtir / dtem / cup / tir1 /
tem1 / dur, fracciones) y un checkbox `.sem-chk`; `app.js` (`qpSegStats` /
`qpSegCells`, puras) rehace las celdas `.sem-c-*` del encabezado con la misma
media simple del server (`_avg_seg`) sin los destildados — cero requests; la
selección vive en `localStorage` (`qp_excl`, por `data-seg`) y se re-aplica
tras cada swap. El CSV y el gráfico "antes/ahora" siguen con todos los bonos.
Regresión: `tests/quepaso_harness.cjs` (vía `test_historico_semanal`).
**Ventana efectiva**: el inicio es la RUEDA de la base más cercana a
(fin − días), de un lado o del otro (empate → la anterior; la rueda del fin
no vale como inicio), no la fecha calendario ni "la última anterior": con el
hueco de agosto 2026 (05/08 → 31/08 sin ruedas) "1 mes" arrancaba el 04/08 y
medía 57 días. El título dice cuántas ruedas abarca, hay un aviso ⚠ si la
rueda más cercana queda a más de 4 días (`aviso`, `hueco_dias`,
`dias_efectivos`) y cada fila del detalle lleva `p0 → p1` con
las fechas reales cuando no son las de la ventana (`desfasado`: ilíquido sin
dato en la rueda inicial). Un bono sin observación ≤ inicio NO tiene Δ (no se
inventa una desde su primera rueda). Antes "1 mes" podía medir mes y medio sin
decirlo (CER +4,35 % con el mercado en 2-3 %, 30/09). El CSV lleva las
mismas columnas (Precio ini/fin, Fecha ini/fin) y el aviso.

## Posiciones · Cashflow combinado (experimental, 11/12)

Pedido del desk: tratar al fondo como si fuera UN bono. La tenencia de cada
papel × lo que paga cada cupón y cada amortización, sumado por fecha de pago;
de ese flujo salen una TIR y una duration "puras" (las del flujo, no el
promedio ponderado de las TIR de cada papel, que es lo que muestra el chip de
Tenencias). Con dos lecturas (sin proyectar / proyectado), por moneda y
consolidado, y diciendo qué parte del fondo cubre y qué calcs faltan.

- **Dónde**: sub-pestaña de Posiciones (`.sub-tabs`: Tenencias · Cashflow
  combinado; `?tab=cf` abre ahí). `GET /posiciones/cashflow?fondo&plazo&ccl&
  mep&ver&modo` → `partials/posiciones_cashflow.html`; la cuenta en
  `services/cashflow_fondo.py`, qué entra y qué no en
  `routes/posiciones._cashflow_ctx`. NO es un panel live: se pide al abrir la
  sub-pestaña (`reveal`, cada vez), con ↻ y, mientras está a la vista, al
  cambiar de fondo o de plazo (`window.posCfActiva` filtra el trigger: oculta
  no pide nada).
- **Qué entra**: la MISMA ficha y la misma TIR de mercado que la fila de
  Tenencias (`_fila_precio` → `row["calc"]`, la nativa del bono: `AL30` en un
  fondo en pesos arma el flujo con `AL30D`). Flujos =
  `pricing.cashflow_table(ficha, liquidación, "pendientes")` × VN, con los
  tiempos de rentafija (ACT/365 hasta la fecha HÁBIL de pago). Un bono solo
  reproduce su TIREA a 1e-12 y su duration / MD / convexidad / average life a
  1e-6 (test sobre una muestra de cada curva).
- **Valor de cada tenencia** (el "precio" del bono-fondo) = VN × Σ
  flujo·(1 + TIR)^(−t): el precio sucio por VN original que da la TIR de
  mercado. A propósito NO se usa `precio_mercado_pct`: es la cotización de la
  ficha (clean, % del residual) y en 61 fichas no es el sucio por VN original.
  Sin TIR de mercado vale lo que dice la cartera de ESCO (columna «Valuado a
  = cartera»); sin ninguna de las dos la tenencia queda afuera. El detalle
  trae «vs cartera»: un desvío de más de 25 % suele ser la unidad del VN
  (residual u original) o un precio viejo.
- **Sin proyectar** = a índices de hoy: CER / UVA al índice de la liquidación,
  dollar linked al A3500 aplicable, tasa variable a la tasa aplicable.
  **Proyectado** = UNA regla para todos: flujo de hoy × índice proyectado a la
  fecha de ajuste del cupón ÷ índice que usó el flujo de hoy (`_SERIES`:
  `cer_proyectado` / `uva_proyectado` / `a3500_proyectado`, las de la pestaña
  Proyecciones; `_ratio_proyectado`). Un cupón cuyo índice ya está publicado
  no cambia. No se usa la ficha hermana «j»: está cargada aparte y difiere de
  la base en algo más que el índice (fecha de emisión, base de días): 0,08 %
  de mediana y hasta 0,9 % por cupón. **Después del final de una serie
  proyectada el índice queda en su último valor** (rentafija, en CER / UVA,
  vuelve al de la liquidación: un escalón hacia abajo) y una nota dice qué
  porcentaje del flujo proyectado cae ahí. TAMAR / BADLAR van igual en las
  dos lecturas.
- **Por moneda** (pedido del mismo día): cada bono paga en ARS, USB (MEP) o
  USD (cable) — `cashflow_fondo.mon`; dollar linked paga pesos — y hay un
  flujo por moneda, cada uno con su TIR y su duration, más el **consolidado**
  en la moneda del fondo. Consolidar usa el CCL / MEP implícito del plazo o
  el que tipee el usuario (`ccl` / `mep`, es-AR; `tabla_fx` / `tasa`: con uno
  solo se usa para los dos dólares, sin ninguno pesos y dólares no se cruzan y
  esas tenencias quedan sólo en el flujo de su moneda). En la lectura
  proyectada el dólar sigue al A3500 proyectado con la brecha de hoy constante
  (`crecimiento_fx`). Una sola moneda igual a la del fondo = una sola fila
  («Todo el flujo»), sin duplicar.
- **La TIR en cada dólar** (23/12, cuadro `#cf-dol` debajo del resumen).
  Pedido del desk: un fondo mitad MEP y mitad cable a un año, con el MEP al
  1 % y el cable al 6 %, "queda todo al 6 % en cable o todo al 1 % en MEP"; el
  consolidado mostraba 3,56 %. Las dos cuentas son correctas y responden a
  supuestos distintos sobre el canje, por eso el cuadro muestra las TRES
  lecturas por fila y dice cuál es cuál:
  - **Cada uno en su dólar** (`propia`): cada bono contra su precio en el
    dólar en que paga. Al sumar monedas equivale a pasar el flujo del otro
    dólar con el canje de hoy en TODAS las fechas (canje constante): es el
    consolidado de siempre y da lo mismo en MEP que en cable.
  - **Todo en MEP / todo en cable** (`USB` / `USD`): el canje se aplica sólo
    al VALOR de hoy de lo que paga en el otro dólar (valor × MEP ÷ CCL o al
    revés) y su flujo queda igual, un dólar cobrado es un dólar. Es la TIR de
    comprar hoy por la otra pata («al precio que entra» de Curvas), con el
    canje implícito del plazo (o el CCL / MEP tipeados) igual para todos los
    bonos, no con el precio de la otra pata de cada uno.
  - **No es sumarle el canje a la TIR**: la diferencia es ≈ canje ÷ duration
    modificada, así que con 3 % de canje un bono a 4 meses pasa de 5,5 % a
    16,5 % y uno a 4 años suma 0,8 pp. Siempre se recalcula la raíz sobre el
    flujo (`cashflow_fondo._en_cada_dolar`, `combinar(dolares=True)`); la
    columna «Cable − MEP» la deja a la vista.
  - Filas: cada dólar que tenga el fondo, los dos juntos y, sólo en un fondo
    en DÓLARES con flujos en pesos, todo el flujo (los pesos van a cada dólar
    como en su consolidado; ahí «cada uno en su dólar» ES la TIR del
    consolidado, en las dos lecturas). En un fondo en pesos el cuadro es sólo
    de su parte en dólares: "todo el fondo en dólares" sería otra cuenta (la
    TIR en pesos con un camino del dólar), no la del canje. Sin CCL y MEP a
    la vez no hay canje: no hay cuadro y una nota dice cómo verlo
    (`tabla_fx()["canje"]` es None si falta alguno).
  - Por tenencia: columnas «TIR MEP» y «TIR cable» del detalle (`tir_usb` /
    `tir_usd`; una valuada a la cartera usa ese valor).
  - Verificado: el ejemplo del desk exacto; contra una cuenta independiente
    con scipy (tres monedas, dos lecturas, canje negativo); y con 242 bonos
    hard dollar reales contra `compute_metrics(modo "dirty")` de la MISMA
    ficha al precio sucio × canje (peor diferencia de TIR 2e-8).
  - Eficiencia: opt-in (Diseño de Portafolio llama a `combinar` en cada tecla
    y no lo pide). La TIR «en el otro dólar» usa `_tir_desde` (Newton a secas
    desde una semilla cercana, `_semilla`: exacta en un bono de un pago; con
    flujos ≥ 0 el valor presente es convexo y decreciente, así que no se
    pasa; lo que no cierra lo decide `tir`) y las filas se arman en Python
    (`_cf_dolares_html`). De paso `_crec_de` guarda el camino del dólar
    proyectado en el dict de flujos de cada ficha (era 1 ms por pedido en un
    fondo con pesos y dólares). Medido antes → después, dos rondas alternadas
    (ms avg · p50 · p95 · p99): 15 tenencias en tres monedas 12,4-12,7 ·
    12,0-12,2 · 15,7-16,1 · 16,6-16,9 → 12,8-13,4 · 12,5-12,7 · 15,3-17,4 ·
    17,2-17,9; 60 tenencias en dólares 21,4-22,1 · 20,0 · 22,0-28,7 ·
    24,1-31,0 → 23,3-25,5 · 21,6-23,1 · 24,1-32,4 · 33,7-38,5; 84 en tres
    monedas 28,8-38,1 · 27,2-37,7 · 30,3-46,7 · 38,9-48,7 → 29,9-31,1 ·
    28,2-28,4 · 32,5-41,7 · 40,6-42,8.
  - Queda afuera: usar el precio de la otra pata de cada bono cuando opera,
    un canje esperado al cobro distinto de los dos extremos, y el mismo
    cuadro en Diseño de Portafolio (`combinar(dolares=True)` ya lo da).
- **Quién paga cada día** (13/12, pedido del desk): la última columna del
  flujo por fecha («Pagan») lista los códigos de la cartera que pagan ese día,
  del que más paga al que menos (antes era la cuenta: 2, 1…). El tooltip trae
  cuánto paga cada uno y el proyectado si es distinto. `_Vista.por_fecha`
  guarda por fecha `{código: [sin proyectar, proyectado]}` y la fila lleva
  `pagan` / `codes`; sin tope de códigos (la celda parte en renglones).
- **Cobertura**: % del PN (o de lo invertido, sin PN) que está en el
  cashflow y lo que falta por grupo (`_CF_GRUPOS`): renta fija sin ficha =
  **calcs faltantes** (plazos fijos, cauciones y cheques caen acá: no tienen
  ficha), con ficha pero flujo incalculable (vencido, índice faltante),
  sin valor / sin tipo de cambio, y lo que no tiene flujos contractuales
  (acciones, FCI, liquidez). La caja no entra como flujo de hoy.
- **Eficiencia**: `flujos_ficha` memoiza por (ficha, liquidación, `huella()` =
  día + índices + proyecciones; 0,38 ms frío, 11 µs en hit; la huella se
  calcula UNA vez por pedido); las filas se arman en Python
  (`_cf_filas_html` / `_cf_detalle_html`, códigos de la cartera ESCAPADOS:
  por macros de Jinja eran 43 ms con 600 filas); el flujo por fecha se arma de
  UNA vista (`ver`: cambiarla es un pedido que conserva lectura y tipo de
  cambio; las medidas y las barras van siempre de todas); la TIR es Newton
  acotado por un intervalo que contiene la raíz. Medido (ms avg · p50 · p95 ·
  p99): fondo de 17 tenencias en tres monedas 9,1 · 8,5 · 12,2 · 12,8 (57
  KB); fondo sintético de 123 tenencias en tres monedas, 293 fechas, 28,3 ·
  27,4 · 34,3 · 36,0 (179 KB; la tabla de Tenencias del mismo fondo, 26,9 ·
  23,8 · 28,5).
- Seguridad: cuelga del subárbol gateado de `/posiciones`, pasa por
  `auth.visible_fondos_for` (un fondo oculto responde el estado vacío, aun
  con `?fondo=` a mano).
- Queda afuera, y la pantalla lo dice: flujos de plazos fijos / cauciones /
  cheques, dividendos, y la proyección de TAMAR. Es experimental: el desk lo
  contrasta contra su planilla antes de usar los números.
- **Average life del flujo vs la de rentafija** (16/12): el flujo del fondo
  pondera la PLATA que amortiza (con el ajuste) y rentafija la amortización de
  la ficha (sin ajuste). Coinciden mientras todos los pagos pendientes llevan
  el mismo ajuste; en las ~10 ruedas antes de un pago de un CER / UVA / dólar
  linked ese cupón ya tiene su índice publicado y difieren (DICP a dos semanas
  del pago del 31/12: 3,5389 contra 3,5414). El test compara 1e-6 con ajuste
  parejo y, si no, contra la cuenta en plata (dejó de pasar el 16/12, cuando
  DICP entró a la muestra: era del test, no del cálculo).
- Regresión: `tests/test_cashflow_fondo.py` (fórmulas contra scipy, un bono
  solo contra rentafija, la regla del proyectado contra una cuenta con pandas,
  el final de la proyección, por moneda y consolidado contra una cuenta
  independiente, cobertura, fondos visibles y HTTP; la TIR en cada dólar: el
  ejemplo del desk, la cuenta independiente, rentafija al precio con canje,
  la raíz rápida contra `tir` y el cuadro en la pantalla).

## Diseño de Portafolio — cartera teórica (sólo superuser, 13/12)

Pedido del desk: una especie de PORT. Una tabla donde se cargan bonos (por
código o por nombre), acciones y colocaciones a devengamiento (plazo fijo,
caución, cheque, pagaré); la app levanta el precio y cada línea se dimensiona
por peso, por VN o por monto. Devuelve valuación, TIR y duration del flujo
combinado, riesgo, cashflow y composición, y la cartera se puede guardar.

- **Dónde**: pestaña `portafolio` («Diseño Portafolio», después de Matriz) en
  `auth.TABS` + `_SUPERUSER_ONLY_TABS`, y `/portafolio` entero en
  `main._SUPERUSER_ONLY` (se puede partir de las tenencias reales de un
  fondo). `routes/portafolio.py` (resolver cada línea contra el mercado y armar
  el análisis), `services/portafolio.py` (lo que no depende del mercado:
  sanear, tamaños, colocaciones, shocks, saltos, concentración, composición),
  `services/portafolios.py` (carteras guardadas), `templates/portafolio.html`
  (editor Alpine `pfDiseno()`) y `partials/portafolio_analisis.html`.
- **Contrato**: `POST /portafolio/calc?ver=<flujo>&sec=<sección>` con la
  cartera en JSON → `{ok, filas, tot, html}`. `filas` va POR POSICIÓN (una por
  línea, las vacías incluidas) con los textos es-AR que muestra el editor;
  `html` es el análisis. Los números llegan como los tipea el usuario (es-AR)
  y los parsea `locale_ar.parse_ar_num`; `portafolio.normalizar` no confía en
  tipos ni tamaños (tope `MAX_LINEAS` 300, cuerpo 400 KB). El editor manda un
  pedido a la vez (el anterior se aborta, las respuestas viejas se descartan
  por generación) y espera 450 ms mientras se tipea un número.
- **Sólo la sección a la vista** (`sec` ∈ resumen / riesgo / comp / cf / det):
  el server dibuja ESA y sólo para `cf` arma el flujo por fecha
  (`cashflow_fondo.combinar(con_filas=…)`). Cambiar de sección o de flujo es un
  pedido. Con las cinco juntas una cartera de 11 líneas eran 101 KB por tecla;
  ahora 14 KB. `analizar(spec, ver, sec=None)` arma todo (tests).
- **Una línea de mercado** (`_resolver`): el ticker se resuelve con
  `patas.leg_de` (ficha que lo valúa + moneda en que cotiza ESE ticker:
  `AL30` pesos, `AL30D` MEP, `AL30C` cable), si no como renta variable
  (`equities` / Base RV) y si no por nombre: vale sólo si señala UN bono
  (`_catalogo`: el `<datalist>` y el índice de nombres, sin las patas «j» /
  «v»). Precio = último o cierre de `_row_for_code`, o el que tipee el usuario.
  Monto = VN × precio ÷ 100 en la moneda del ticker, llevado a la moneda base
  con `cashflow_fondo.tasa`.
- **La TIR de cada línea sale del FLUJO de la ficha contra el precio sucio en
  el dólar de la ficha** (`patas.precio_nativo` + `cashflow_fondo.tir`, que
  arranca en la TIR de la fila de Curvas). Es la TIREA de la calculadora, pero
  exacta para ese precio: `metrics_for_market_price` redondea el precio a 2
  decimales para su cache y con eso VN × precio y VN × valor presente diferían
  en 1e-5. Así el valor por precio y el del flujo coinciden a 1e-9 (test) y la
  cuenta no depende de cómo cotiza la ficha (clean / residual). El MISMO tipo
  de cambio (implícito o tipeado) lleva el precio a la ficha y consolida.
- **Tamaño** (`dimensionar`): cada línea trae UNA medida (`u` = pct / vn /
  monto, la última que tocó el usuario; el editor la resalta y muestra las
  otras dos calculadas). Total = el patrimonio si está; si no, la suma de los
  montos; con pesos y montos mezclados, fijos ÷ (1 − Σ pesos); con todo por
  peso, base 100 (sin VN). Lo que sobra es «liquidez sin asignar» (negativa =
  la cartera pide más que el patrimonio, y se avisa).
- **Colocaciones** (`sintetico`, por 1 de VN, ACT/365, interés simple desde la
  liquidación): cheque / pagaré = 1 al vencimiento, precio 1 ÷ (1 + TNA × días
  ÷ 365); plazo fijo / caución = capital que cobra 1 + TNA × plazo ÷ 365,
  precio 1 + lo devengado. Cobro el hábil siguiente si el vencimiento no lo
  es; TIR efectiva hasta ese cobro. Entran al flujo combinado como un bono de
  un pago. «Otro» = monto suelto sin flujos (FCI, caja).
- **Análisis**: el flujo combinado es `cashflow_fondo.combinar` (por moneda de
  PAGO y consolidado, sin proyectar y proyectado, mismas notas). **Riesgo**:
  `shocks` = movimiento paralelo de la TIR de cada línea con REVALUACIÓN
  EXACTA de cada flujo (no la aproximación por duration), por tramo (pesos
  fija, pesos variable, CER / UVA, dólar linked, dólar; `_bucket`) con MD y
  DV01; `saltos` = efecto de primer orden de +10 % en dólar financiero, dólar
  oficial o CER (con base en dólares el financiero resta en lo que vale
  pesos); `concentracion` = las 5 más grandes, Herfindahl y emisores.
  **Composición**: el cuadro de Posiciones (`composicion_resumen.html` con
  `comp_pct_label` / `comp_sin_tabla`) por tipo de activo, categoría (la
  clasificación de Posiciones, `rpos._clasif`), moneda / ajuste, tasa,
  calificación, vencimiento y emisor (los 9 más grandes y el resto). El
  detalle trae «× vol. hoy» (VN ÷ VN operado hoy).
- **Guardar**: `data/portafolios.json` por usuario (compartido por OneDrive
  como la pizarra; `PORTAFOLIOS_PATH`, la suite lo apunta a un tmp), tope 60,
  sin nombres repetidos, escritura atómica y `strict` al escribir. Lo que no
  se guardó queda como borrador en `localStorage` (`pf_borrador`). **Partir de
  un fondo** (`desde_fondo`): cada tenencia con precio por su VN (el código de
  ESCO pasa por `esco.resolver_h`) y el resto como monto suelto con la
  categoría de Posiciones; respeta `auth.visible_fondos_for`.
- Las macros del cashflow (`mill`, `plata`, `barras`…) pasaron a
  `partials/_cf_macros.html`, que comparten Posiciones y esta pestaña.
  `_cf_plata` arma el monto en una pasada (mismo texto que `fmt_int` /
  `fmt_num`, verificado sobre 200.000 valores).
- Seguridad: lo que tipea el usuario (nombres, códigos) va escapado en el HTML
  y por `x-text` en el editor; el análisis se inserta con `innerHTML` y no
  lleva htmx. Un básico o premium recibe 403 en la página y en cada ruta.
- Medido (80 llamadas, ms avg · p50 · p95 · p99): cartera de 11 líneas en
  tres monedas, resumen 5,9 · 5,8 · 7,2 · 7,7 (14 KB), riesgo 5,5 · 5,3 · 7,3
  · 7,8, composición 7,3 · 6,7 · 10,8 · 11,4, cashflow 7,9 · 6,5 · 15,5 ·
  17,9, detalle 5,7 · 5,4 · 7,9 · 8,7; página 1,8 · 1,8 · 1,9 · 2,0. Caso
  extremo, 120 bonos con precio a mano: resumen 33,1 · 31,4 · 43,6 · 45,8,
  detalle 35,4 · 34,6 · 39,9 · 44,5 y cashflow (403 fechas, 239 KB) 41,8 ·
  39,4 · 59,1 · 89,8: ese solo queda arriba de 50 ms.
- Queda afuera: volatilidad histórica y backtest de la cartera, comparar
  contra un fondo con la lista de compras y ventas para llegar, pagarés dólar
  linked o CER, y compartir una cartera entre usuarios.
- Regresión: `tests/test_portafolio.py`.

## Proyecciones editables — inflación mensual y A3500 (13/11)

Pedido del desk: dejar de editar `indices.py` a mano y que un cambio de
proyección lo tome TODO al instante sin trabar nada (en las calculadoras
viejas cada widget re-corría el equivalente de `indices.main()` entero en el
hilo de la interfaz). Pestaña **Proyecciones** (`auth.TABS` después de
Escenario; `routes/proyecciones.py`, `services/proyecciones.py`,
`templates/proyecciones.html` + `partials/proyecciones_preview.html`).

- **Un archivo compartido, no código**: `data/proyecciones.json`
  (`{"inflacion": {"AAAA-MM": % m/m}, "a3500": {"AAAA-MM-DD": nivel}, "meta"}`;
  viaja por OneDrive como la pizarra; `PROYECCIONES_PATH` lo mueve, la suite lo
  apunta a un tmp) + `proyecciones_log.jsonl` al lado (quién / cuándo / nota /
  escenario anterior y nuevo). Los dicts de `indices.py` quedan como semilla y
  fallback (`proyecciones.defaults()`). **`indices.main()` lee el archivo**
  (`indices.proyecciones_vigentes()`, stdlib: archivo válido → manda; roto o
  ausente → los dicts), así un reinicio conserva el escenario; y el bloque de
  proyecciones de `main()` pasó a `indices.armar_proyecciones(cer, inflamom,
  a3500, uva, tabla_infl, tabla_deva)` + `tabla_inflacion_mensual` (claves
  `Nov-26` legacy o `2026-11`), bit a bit igual al inline de antes (verificado
  contra el `main()` anterior en las 10 series). Es el único toque a
  `indices.py`.
- **Recalcular SÓLO la parte proyectada**: `proyecciones.calcular(esc)` toma
  las observadas de `rentafija.inputs` (`observadas()`: CER, `inflamom_observado`,
  A3500 cortado en el último PUBLICADO por el BCRA —la fila de hoy inyectada
  por especies.py no entra, igual que en `main()`—, UVA; memo por ids) y pasa
  por `armar_proyecciones` → 10 ms, idéntico a arrancar con esas tablas
  (`test_calcular_con_las_tablas_del_codigo_es_bit_a_bit_…`). `aplicar()` =
  `normalizar` (rangos: inflación −5…50 % m/m, A3500 > 0, meses AAAA-MM
  válidos, tope 360 filas; TODOS los problemas en un ValueError es-AR) +
  archivo atómico + log + `_instalar` (= `inputs.update` de las cuatro claves
  `COLS`: `cer_proyectado / uva_proyectado / a3500_proyectado / inflamom`).
  Los bonos leen esas claves en cada cálculo y `pricing._proyeccion_token`
  (id + largo + último valor) está en la key de métricas, memo de flujos y
  filas de Curvas/Mercado/Inicio → las TIR de los CER PROYECTADO (patas `j`),
  UVA PROYECTADO, el drift de Total Return y Escenario se recomputan solas
  en el próximo tick (≤ 2 s por el TTL de `_index_val_cache`). Los **CER base
  no cambian** (valúan con `inputs['CER']` observado: TIR real) y los
  floaters tampoco (TAMAR/BADLAR siguen planas al promedio 5 ruedas: etapa
  siguiente, no se toca `refresh_floater_coupons`). `deshacer` repone el
  `antes` de la última línea del log (intercambio, no pila); `restablecer`
  escribe los dicts del código al archivo (todas las PCs convergen).
  `escenario_prefs.infl_default` lee `proyecciones.vigente()` (antes el dict
  de indices): Escenario arranca con la inflación vigente.
- **Las otras PCs lo toman solas**: `start_vigilante()` (lifespan, thread
  daemon, un `stat` por segundo; `PROYECCIONES_WATCH=0` apaga) compara la
  firma mtime+tamaño del JSON con la instalada y reinstala
  (`instalar_desde_archivo`). `calcular_vigente()` memo por (firma,
  observadas); `token()` = ids de los cuatro frames (cambia con instalar Y con
  `inputs.refresh()` del warmup) keyea los memos derivados.
- **Pestaña**: tablas editables (meses INDEC publicados en gris con el dato
  real; un mes proyectado ≤ último publicado y un punto A3500 ≤ último
  publicado se marcan `pisado`: la app usa el real), `+ mes` / `+ fila`,
  pegado de una columna de Excel, **⤵ traer de los futuros**
  (`GET /proyecciones/futuros`: precio de cada DLR mayorista en su fin de
  mes — lo que se copiaba a mano de ROFEX), Nota. **Previsualizar**
  (`POST /proyecciones/preview`, cualquier rol con la pestaña) recalcula el
  borrador SIN aplicar: resumen (inflación anualizada implícita por año, CER y
  A3500 a 12/24/36 m —sin inventar más allá de donde termina la tabla—) y
  tres gráficos uPlot (`charts.js initProyecciones`, JSON embebido en
  `[data-proy-chart]`, cero requests: observado lleno, proyectado punteado,
  la vigente en gris); "Bajar el borrador" = `POST /proyecciones/csv`
  (cer / uva / a3500 / inflamom, CSV es-AR con columna Tramo). **Aplicar /
  Deshacer / Volver al código** = feature `proyecciones` (`auth.FEATURES`,
  gate en `main._FEATURE_PATHS`; sin ella la pestaña es sólo lectura y el
  botón no se muestra); responden `HX-Redirect: /proyecciones?ok=1`. Una
  pestaña nueva NO entra sola al `role_tabs` guardado de premium/básico:
  tildarla en /admin. Medido warm: `/proyecciones` p50 10,6 · p95 11,7 ms;
  preview p50 22 · p95 30 ms.
- **Históricos · Macro con las series proyectadas** (`historico.PROYECTADAS`:
  `cer_proy / uva_proy / a3500_proy / tamar_proy / badlar_proy /
  inflamom_proy`, desde `rentafija.inputs`, memo por id del frame):
  optgroup propio en el selector, `series_points` trae `corte` (última
  observación) y con un preset de Rango muestra ese lapso hacia atrás Y
  hacia adelante del corte; `/historicos/data` manda `corte` y `charts.js
  initHistMacro` dibuja el tramo proyectado punteado (+ columna Tramo en
  "Ver datos"); memo keyeado por `proyecciones.token()`. Descargas: **⤓ CSV**
  (`/historicos/macro.csv?serie&rango&desde&hasta`, es-AR + Tramo, el link
  sigue a los controles) y **⤓ Todas (xlsx)** (`/historicos/macro.xlsx`: una
  hoja por serie observada y proyectada, ~1,3 MB, memo por versión de las dos
  fuentes; desde el 10/12 lo arma `services/xlsx_min.libro`, un escritor
  mínimo propio — zip + XML, stdlib, salida determinista, fechas como fechas,
  números con `repr` — que cede el GIL entre tramos: la primera descarga
  costaba 4,5-7 s de CPU de pandas + openpyxl en el proceso de los paneles en
  vivo y ahora 0,33 s, con `/market/seq` al lado p99 15 → 8 ms y máximo 192 →
  13 ms; `_MACRO_XLSX_LOCK` = un solo armado si llegan dos descargas juntas;
  fechas anteriores al 01/03/1900 van como texto ISO; regresión
  `tests/test_macro_xlsx.py`); las dos en `_SIN_GZIP`. Medido: `/historicos/data?serie=cer_proy`
  p95 2,3 ms · macro.csv p95 4,9 ms.
- Regresión: `tests/test_proyecciones.py` (bit a bit vs `indices.main()`,
  claves legacy/ISO, JSON válido/roto, validación, aplicar → TIR de un CER
  PROYECTADO sube y deshacer la devuelve exacta, vigilante, Escenario sigue
  la vigente, Históricos corte/rango/CSV/xlsx, pestaña por HTTP, gate de la
  feature).

## Fondos — performance vs benchmark y atribución (sólo superuser, 26/11)

Pestaña **Fondos** (`auth.TABS` al final + `_SUPERUSER_ONLY_TABS`; `/fondos`
entero en `main._SUPERUSER_ONLY`: 403 para los demás, ni el link en la nav, y
el ítem de `/salud` lleva `solo="superuser"`). Son patrimonios y flujos de los
fondos de la casa: **el repo es público — nada de nombres de portfolio
managers ni AUM en el código, los tests o este archivo**; los fondos que se
siguen de entrada son códigos CAFCI (`fondos.SEGUIDOS_DEFAULT`) y cada usuario
los cambia con la ★ (`data/fondos_prefs.json`, compartido a propósito como la
pizarra; `FONDOS_PREFS_PATH`).

- **Fuente** = lo que el proceso de la mañana (~10:05 UTC) regenera en la
  biblioteca compartida, bajo `deltapaths.historico_dir()` ("Delta Bases";
  `FONDOS_BASES_DIR` lo pisa): `Text/Esco/Delta_VCP.txt` (cuotaparte y
  patrimonio por fondo CAFCI / clase / rueda; 24 MB), `Text/Esco/Delta_Fondos.txt`
  (CodFondo de ESCO ↔ CodCAFCI, tipo PF/RF/MI/RV/RFI, moneda),
  `Text/Fondos/Delta_Benchmarks.txt` (índice del benchmark por fondo, `;`,
  días CORRIDOS, con relleno a futuro en var 0 que no se toma),
  `Text/Fondos/Delta_Indices.txt` (A3500, CER, Badlar, TAMAR, Merval, CCL… en
  matriz ancha `year;month;day`; las tasas vienen en % TNA),
  `Text/Fondos/Delta_SyR_Fondos.txt` (suscripciones / rescates; suele estar
  atrasado) y tres Excel de `Fondos/`: `Tabla_Benchmarks.xlsx` (pesos del
  benchmark), `Carteras_Diarias_Params.xlsx` hoja `Clasif` (grupo y CLASE
  EMBLEMA) y `Tabla_Fondos_Grupo Latin.xlsx` hoja `Clases_Grupo Latin`
  (honorario de administración por clase). Los `Csv/Delta_*.csv` son el
  formato viejo (terminan en 2023): sólo respaldo. Hay TRES códigos de fondo:
  `CodCAFCI` (VCP, benchmarks), `CodFondo` de ESCO (carteras, PN, SyR) y
  `NumFondo` (sólo el cash flow); el maestro los cruza.
- **Carga** (`services/fondos.py`): NUNCA en un request. `asegurar()` dispara
  un thread single-flight que lee con pyarrow (≈ 0,7 s los 55 MB) y arma
  matrices numpy ruedas × clases (`Datos`: `vcp`, `pn`, `bench` e `indices`
  alineados a las ruedas); el request sólo lee memoria. En uso, cada 120 s se
  comparan firmas mtime + tamaño y se recarga sola cuando la mañana regenera
  algo (`Datos.version` keyea los memos de HTML). Sólo la cuotaparte es
  obligatoria: un extra ilegible queda en `avisos` y se reintenta (bajar un
  marcador de OneDrive no cambia la firma). Los archivos NO están en los
  esenciales del pre-flight de OneDrive a propósito (son 55 MB por día que
  sólo usa el superuser): se bajan al leerlos y, si OneDrive no los entrega,
  la pestaña muestra `nube.remedio` y reintenta cada 20 s. `/inicio` llama a
  `fondos.precargar()` cuando entra un superuser (thread; `FONDOS_PRECARGA=0`
  lo apaga, la suite corre así): la pestaña abre con los datos en memoria.
- **Cuentas** (`services/fondos_calc.py`, numpy puro): períodos Día · 7d · MTD
  · 30d · 90d · 180d · YTD · 1 año · 2 años con base en la última rueda ≤ el
  corte (`corte_periodo`; sin historia no hay base, no se inventa), TNA para
  money market y TEA para el resto, riesgo (volatilidad, tracking error,
  information ratio, beta, correlación, ruedas arriba, máxima caída), meses,
  flujos estimados (ΔPN − rendimiento) cuando el archivo de ESCO no cubre la
  ventana, y el benchmark compuesto (`benchmark_var_calendario`: las tasas
  devengan peso × (TNA + spread) / 365 por día corrido, los niveles su
  variación; verificado contra el archivo de la casa a < 0,5 bps en 5 meses).
  La clase que se muestra es la EMBLEMA de la casa si cotiza; si no, la de
  más patrimonio. "Bruto de honorarios" = (1 + neto) × (1 + fee / 365)^días − 1.
  Referencia elegible: benchmark del fondo, un índice o `f:<cafci>[:<clase>]`.
- **Rutas** (`routes/fondos.py`): `/fondos` (página; controles Alpine fuera
  de los swaps, estado en `localStorage`, filtro de filas por CSS),
  `/fondos/tablero?vs&ver`, `/fondos/detalle?f&clase&vs&rango&desde&hasta`,
  `/fondos/atribucion`, `POST /fondos/seguir` (204 + `HX-Trigger:
  fondos-refresh`), `POST /fondos/releer`, `/fondos/serie.csv`. HTML memoizado
  por (versión de los datos, parámetros, seguidos). Los gráficos son uPlot
  (`charts.js initFondos`) con el JSON en un `<script type="application/json">`
  hijo de `[data-fondos-chart]` (armado con `routes.fondos._json`: sin `<`) y
  la serie se muestrea a `MAX_PUNTOS` (800; los flujos suman por tramo): la
  ventana «Máx» pasó de 330 KB / 61 ms p95 a 100 KB / 5 ms.
- **Atribución** (`services/fondos_attr.py`): contribución_i(t) = peso al
  ABRIR el día × retorno del activo, con las carteras diarias
  `Carteras/AAAAMMDD/AAAAMMDD_Delta_Composicion.xlsx` + `_Delta_PN.xlsx`
  (precio implícito = Valor ÷ Cantidad; los históricos en `Text/` no traen
  cantidad y tienen huecos: no sirven). Se encadena con la cuotaparte hasta
  t−1, así suma en puntos del retorno de la ventana; la diferencia con la
  cuotaparte queda EXPLÍCITA (honorarios estimados + "otros sin explicar").
  Lo que el precio no ve: **cobros** de cupón / amortización desde el
  cronograma de la ficha (`pricing.cashflow_table`; se suman el día en que el
  precio muestra el corte, buscado a ±3 días de la fecha de pago; sin corte
  visible o sin ficha no se inventa nada; bono en dólares en fondo en pesos →
  CCL de `Delta_Indices`), **vencimientos** (tasa del plazo fijo, descuento a
  la par, pago final de un bono con ficha; una venta no tiene precio de
  salida) y **saltos** de más de 35 % en un día (cambio de unidad / split:
  no se atribuyen y se listan). Contra la referencia: aporte = peso ×
  (retorno del activo − retorno de la referencia). Dimensiones: tipo de activo
  (`Clasifica`), ajuste, instrumento, sector, moneda de pago; más lo que más
  sumó / restó y dos gráficos (acumulado por grupo, cuotaparte vs cartera).
- **Caché de carteras** (`backend/tools/fondos_carteras.py`, stdlib + pandas):
  leer un año de esos Excel con openpyxl son ~10 min de CPU, así que la
  conversión corre en un **PROCESO APARTE** que lanza `fondos_attr`
  (`subprocess`, prioridad baja; nunca en el proceso de los paneles live) y
  deja un parquet compacto por día en `estado_local` (`fondos_carteras/`,
  `FONDOS_ATTR_CACHE`): incremental por firma del Excel, lo más nuevo
  primero, ventana `FONDOS_ATTR_DIAS` (400), poda de lo viejo, un día ilegible
  no corta la corrida. Lector rápido de xlsx (zip + una regex armada con las
  letras de las 13 columnas que se usan: 0,24 s contra 2,4 s) con caída a
  pandas si el formato no es el esperado. La página dispara el armado al
  abrirse; la atribución de cada fondo se lee del caché a pedido (≈ 0,75 s la
  primera vez, en el executor; `_MAX_FONDOS` en memoria) y mientras el caché
  se arma el bloque se vuelve a pedir solo con el avance. `reset()` sube una
  generación: un armado viejo no publica nada. `FONDOS_ATTR_SUBPROCESO=0` lo
  corre en el mismo proceso (la suite; un test ejercita el proceso de verdad).
- Queda afuera a propósito: ranking contra la industria (los archivos de
  rendimientos de todos los fondos pesan 560–810 MB), dividendos de acciones
  y Brinson clásico (los benchmarks son índices compuestos, no carteras).
- Medido warm (60 llamadas, ms avg · p50 · p95 · p99): tablero 2,9 · 2,5 ·
  4,0 · 5,1 (sin memo 4,4 · 4,3 · 5,7 · 13,5); panel YTD 1,8 · 1,7 · 2,3 ·
  2,6; panel Máx 4,6 · 4,6 · 5,0 · 5,2; atribución 38,9 · 1,5 · 1,9 · 2.239
  (el p99 es la PRIMERA lectura del fondo; sin memo de HTML 3,2 · 3,2 · 3,6 ·
  4,0); página 2,6 · 2,5 · 2,9 · 2,9. A escala real (270 días × 6.500 filas):
  primera lectura de un fondo 0,75 s, un fondo de cheques 2,1 s.
- Regresión: `tests/test_fondos_calc.py`, `tests/test_fondos.py`,
  `tests/test_fondos_attr.py` (carpeta "Delta Bases" sintética con el formato
  real; la atribución se compara contra una cuenta independiente).

## Inicio y orden de pestañas (07/10)

`auth.TABS` manda el orden de las pestañas (en la barra, en /admin y en
Ctrl+K): **Inicio** (`home`, `/inicio`),
Mercado, Curvas, YAS, Futuros, Dólares, Históricos, Gráficos, Posiciones,
**Matriz Tenencias** (`matriz`, antes "Matriz") y recién ahí el resto.
`auth.ALWAYS_TABS = ("home",)`: la ve TODO rol aunque no esté en su
`role_tabs` (`allowed_tabs` / `can_access_path`), y /admin no la ofrece como
checkbox. `/`, el `next` default del login y la marca de la topbar van a
`/inicio`. Regresión: `tests/test_inicio.py` (orden, aterrizaje, básico sin
Inicio en su lista entra igual).

**Inicio** (`routes/inicio.py`, `services/inicio.py`, `templates/inicio.html`
+ `partials/inicio_body.html`): el mercado en una pantalla — Tipos de cambio
(oficial · MEP · CCL · brecha · canje, de `dolares.summary`), Tasas (TAMAR /
BADLAR del macro + caución ARS/USD BYMA del riel + caución ARS/USD MAE),
Mercado (Merval ARS y en CCL, riesgo país, SPY y EWZ cada uno en pesos y,
debajo, en CCL — `inicio._en_ccl`: CEDEAR ÷ CCL, variación contra el cierre
de ayer en CCL, el mismo criterio del Merval; desk 07/10), una tarjeta por
segmento soberano (Globales · Bonares · CER · Tasa fija · Dólar linked ·
TAMAR · Duales) con último · var · var % · TIR · Δ TIR (`delta_yield_bps`)
· TEM · margen (sólo si el segmento lo tiene), Panel líder y futuros de
dólar (contratos en columnas). UNA request live por tick para toda la página
(`/inicio/body`, `seq_cached`): las filas de bonos salen del MISMO cache por
curva y seq que Mercado / Curvas (`curves._rows_en_seq`, en serie para no
ocupar los 8 workers del pool); el resto son lookups en memoria
(`inicio.resumen`, en el executor). Cada tarjeta de bonos muestra hasta
`MAX_FILAS` (10): los más operados hoy (VN; sin VN, efectivo) completados con
los de vencimiento más corto, ordenados por vencimiento, con "+N más → ver la
curva" (el pie habla de la sección principal y linkea a su curva real:
Duales → `mix:dualfija,dualcer,dualdlk`). Duales = patas base (`dualfija` +
`dualcer` + `dualdlk`, un dual por fila); el margen de la pata TAMAR
(`dualtamar`, código base + `v`) se cruza a la pata fija y DLK, NUNCA a la
CER (no le corresponde — desk 07/10; tooltip propio de la columna). La pata
TAMAR (v) de los duales CER va como SUBDIVISIÓN de la tarjeta TAMAR
(`SUB_DUALES_V`, curva `dualtamar_cer`; `secciones` de la tarjeta, cada una
con su tope de filas, su "+N más" y su curva — /curves sólo reconoce las
`CurveDef` y las combinadas `mix:a,b`, así que `duales` y `dualtamar_cer`
linkean como `mix:`) con su TIR / TEM / margen. Las
tablas son `.cashflows` para que el
diff de flashes las vea (id propio por tarjeta: el ratchet de anchos de
app.js keyea por id + cabecera). Medido con el
store sembrado (bench_tick, 2000 símbolos): hit 0,9 ms; tick con rebuild
p50 ≈ 14 · p95 ≈ 20 ms.

**Caución MAE en Inicio** (13/10): `inicio._es_usd` decide por el código
CRUDO de MAE con la misma tabla que Tasas (`mae._moneda_lbl`: 'D' / 'X' =
dólar, '$' / 'T' = pesos). Antes buscaba 'USD'/'DOLAR' en el texto: la 'D' no
matcheaba, la caución en dólares pasaba por pesos y la tarjeta "Caución ARS ·
MAE" mostraba 1 % (la de dólar) con la de USD en "—". `mae.status()["cauciones"]`
lista crudas las que manda la API (plazo · moneda · tasa; /admin · Salud):
si ahí no hay una de pesos, MAE no la publicó — la UI no filtra por moneda.
Regresión: `test_inicio.test_mae_pick_distingue_pesos_de_dolar_por_codigo_crudo`.

**Riesgo país** (`services/riesgo_pais.py`): ArgentinaDatos
(`/v1/finanzas/indices/riesgo-pais[/ultimo]`, la misma API de
`backfill_fx`), thread daemon cada 30 min (10 min si falló), NUNCA en un
request; historia reciente en `riesgo_pais.json` de la carpeta LOCAL de la
máquina (`estado_local`) para la
variación contra la observación anterior y para mostrar el último dato sin
red. Primer arranque sin dos puntos locales → serie completa una vez; después
`/ultimo`. `RIESGO_PAIS=0` apaga el poller (la suite corre así vía
`conftest`), `RIESGO_PAIS_URL` / `RIESGO_PAIS_PATH` overrides.

**Pizarra por usuario** (`services/pizarra.py`, rutas `/inicio/pizarra*`,
`partials/inicio_pizarra.html` + `inicio_cotizacion.html` +
`_pizarra_tools.html`): debajo del resumen, cada usuario arma sus cuadros —
**libro** (el mismo `partials/mercado_book.html` de Mercado / Órdenes, el
libro COMPLETO embebido con `piz` = sin auto-refresh propio ni chips de
métrica, botones mover / quitar en el título y "Mi posición" plegada por
default — en Mercado / Órdenes sigue abierta; la métrica `y` es por usuario y
vale para todos sus libros; ocupa dos columnas de la grilla, `.piz-libro`) o
**cotización** (cuadro estilo BYMA: último · puntas con VN · var · TIR
last/bid/offer · TEM · dur · máx/mín · apertura/cierre · volumen, de
`curves._row_for_code(book=True)`). Grilla `.piz-grid` minmax 320 px. Hubo
una versión "compacta" (escalera de 4 columnas, 280 px, 4-5 por fila) que el
desk rechazó el 07/10: NO volver a achicar los cuadros sin pedido explícito.
Default: sin cuadros. Persisten en `data/pizarra.json` por username
(`_local` sin muro), tope 24, sin duplicados, código validado contra el
universo; `PIZARRA_PATH` override (la suite lo apunta a un tmp). El formulario
de alta (input + `<datalist>` del universo) y los chips viven FUERA del
contenedor live (un input adentro perdería el foco en cada refresh); cada
acción (agregar / mover / quitar / métrica) devuelve la pizarra entera. Render
= UN request por tick para todos los cuadros: `routes.curves.book_context`
(extraído de `mercado_book`, también lo usa `/ordenes/quote`) por libro, las
cotizaciones en una sola tarea del pool, y memo por usuario keyeado por (seq
del store, firma mtime+tamaño del JSON) — un cuadro recién agregado se ve en
el próximo refresh con la seq quieta, y la firma también detecta otra
instancia escribiendo el mismo archivo. Medido con 6 libros + 4
cotizaciones (store sembrado): hit 1,6 ms; tick con puntas de un cuadro
cambiando p50 ≈ 10 · p95 ≈ 14 ms; tick de otro símbolo p95 ≈ 7 ms. Regresión:
`tests/test_inicio_pizarra.py` (servicio, HTTP por usuario, memo, el libro de
Mercado sigue igual).

## Visual style (FastAPI rewrite)

Bloomberg palette + Notion/Apple/Linear typography. System sans
everywhere; numbers use `tabular-nums` instead of monospace. Dark
default with `[data-theme="light"]` available. No frameworks (no
Tailwind / Bootstrap / Google Fonts / JS libs beyond htmx + Alpine).

**Sistema de componentes (glow-up B, 06/11)**: marca ÚNICA «ΔYieldVertex»
(`<title>{{ title }} · ΔYieldVertex</title>` en `base.html` / `auth_base.html`;
el login lleva la tagline "Calculadora de bonos"; el pie ya no habla de
"FastAPI rewrite"). **Iconos SVG** en vez de emojis: sprite
`partials/_icons.html` (`{{ sprite() }}` una vez en `base.html`, macro
`icon(nombre, size=16, cls="")` → `<svg class="ico"><use href="#i-…"/></svg>`;
nombres: home bell search user plug logout dollar chart-bar chart-line ruler
save scale database more copy download refresh warning info check x clock
table pie settings keyboard news lock inbox). Un emoji DECORATIVO (título de
card, botón, encabezado) va a `icon(...)`; un glyph FUNCIONAL (↻ ⤓ ⧉ ▾ ●
flechas de variación) y un emoji dentro de una oración se quedan. **Estados**
compartidos en `partials/_estados.html`: `empty(titulo, causa, acciones,
icono, tipo)` (`tipo` = neutro | warn | error; `causa` / `acciones` son HTML
armado por el template — NUNCA texto del usuario, que va en `titulo`) y
`skeleton(filas, texto)`; reemplazan al cartel amarillo genérico: un vacío
dice la CAUSA y ofrece la ACCIÓN. **`causa` se ESCAPA** (revisión 08/11: con
`| safe` el error de una pestaña de Históricos repetía la fecha tipeada en el
request sin escapar → XSS reflejado); un template que quiera HTML en la causa
marca `| safe` SÓLO el literal y escapa la variable (`("<code>" | safe) ~
(detalle | e) ~ ("</code>" | safe)`, como `historico_tab_error.html`);
`acciones` sigue siendo HTML literal del template. **Páginas de error** con la
plantilla de la app (`error.html` vía `main._pagina_error`: 403 / 404 / 405 /
500; un request de htmx recibe un `alert-error` corto, `/excel/*`, `/api/*` y
`Accept: application/json` reciben JSON, `/static/*` sigue con el 404 corto);
título y detalle van escapados y la respuesta lleva `_SEC_HEADERS` a mano
(el handler de `Exception` corre en ServerErrorMiddleware, FUERA de
`_SecurityMiddleware`). El detalle del 500 (mensaje de la excepción: rutas
con el usuario de Windows, URLs del broker) sólo lo ve el superuser; el
resto recibe "Error interno…". `/salud` también oculta rutas absolutas a un
no-superuser (`routes/salud._sin_rutas`). Regresión: `tests/test_revision_0811.py`.
**Pestañas secundarias** = `.sub-tabs` / `.sub-tab` (Históricos). **Barra de
progreso** global `#hx-progress` (app.js): sólo requests disparados por el
usuario (`deUsuario`), nunca los polls live. **CSS de componentes** al final de
`style.css` ("Sistema de componentes"): `.btn` base + variantes, utilidades
`.u-left .u-right .u-center .u-sm .u-xs .u-note .u-m0 .u-mt0 .u-mt8 .u-mt12
.u-mb6 .u-mb8 .u-mb12 .u-nowrap .u-ellipsis .u-hide .u-inline .u-pointer
.u-mono .u-grow .u-gap .field-end`; los templates usan ESO en vez de
`style="…"` (quedan inline sólo los dinámicos `{{ }}`, los layouts con varias
propiedades y lo que ninguna clase cubre). Dentro de `.cashflows` un `td` con
`.muted` sí se ve gris (`.cashflows td.muted`). Regresión:
`tests/test_glowup_estados.py`.

**Pulido visual (glow-up F, 08/11)**: escala tipográfica en tokens
(`--fs-xs 10,5 · --fs-sm 11 · --fs-md 12 · --fs-base 13 · --fs-lg 15 ·
--fs-xl 20`; 11,5 → sm y 13,5 → base; 9,5 / 10 / 12,5 / 14 siguen literales
donde estaban) — un tamaño nuevo usa un token, no un px suelto. **Controles
de formulario** uniformes: base a especificidad cero (`:where(select,
textarea, input…)`) que cualquier clase pisa, `<select>` con `appearance:
none` y flecha propia (`--sel-arrow`, también sobre `.field select` y en
foco porque su `background:` corto la borraba), checkbox / radio con
`accent-color`, foco visible también en inputs, `disabled` uniforme.
**Tablas**: hover de fila en toda `.cashflows` (salvo la matriz, que tiene lo
suyo) y cabecera sticky dentro de `.table-scroll`. **Cargas**: los "Cargando…"
de texto son `skeleton(3, "Cargando X…")` (`_estados.html`); `charts.js`
`clear()` / `clearBox()` quitan también `.skel` al dibujar (si no quedaba
pegado arriba del gráfico, como pasaba con el `<p>`). **Swap suave**:
`.htmx-settling` con un fade de 140 ms SÓLO fuera del motor live (se excluyen
`data-flash-scope`, `data-delta-scope`, `md-update`, tape y marquesina) y
nada con `prefers-reduced-motion`.

**Auditoría de eficiencia / responsividad (08/11)** — lo aplicado: Jinja de
`/inicio/body` y `/inicio/pizarra` al executor (como `curve_table_partial`;
36-39 KB de render que iban en el event loop por tick); los sondeos chicos
(`/market/seq`, `/market/health`, `/cierre/chip`) en `_SIN_GZIP` (auth_guard
es BaseHTTPMiddleware → la respuesta sale en streaming y GZip ignoraba
`minimum_size`: 4 bytes gzipeados a 30 + chunked); `#inicio-pizarra` sólo
pollea si hay `.piz-grid` (una pizarra vacía pedía 64 req/min por pestaña);
`/dolares/rail` salta al pool sólo cuando `historico.macro_refresh_pendiente()`
(2×/día, no por tick); mobile ≤ 980: `.layout { align-items: stretch }` (la
tabla de Mercado scrolleaba el documento entero), riel de dólar DEBAJO del
contenido y en grilla (antes el h1 arrancaba 1,4 pantallas abajo), targets de
la topbar ≥ 36 px, a ≤ 560 la topbar envuelve y el chip de usuario se va
(queda en el title del logout). **Diferido con evidencia** (ver el informe de
la auditoría en el scratchpad de la sesión): swap POR TARJETA de
`#inicio-body` (HECHO el 10/12: "Inicio por tarjeta", más abajo), SSE por
`asyncio.Event` en vez de `sleep(0,25)`
(latencia media 125 ms, N×4 despertares/s), `estado_cierre` 5-9 ms con base
real (`journal_dir()` por archivo y `contenido_perdido` sin memo; el chip lo
pide 1×/min por pestaña), las 11 curvas de Inicio en UNA tarea del pool, y
pre-gzip + ETag del memo de la pizarra.

**Autonomía visible (glow-up C, 06/11)**: el dot + texto del feed de la topbar
es un LINK (`#live-link`): a `/salud` normalmente y, con «Feed caído» /
«Precios viejos», a `/conexion` para reconectar ahí mismo (`app.js liveLink`).
**`/salud`** (`routes/salud.py`, `services/salud.py`, `salud.html` +
`partials/salud_body.html`, cada 30 s): salud en lenguaje llano para TODOS los
roles — feed del broker, cierre histórico (`estado_cierre`), archivos de
OneDrive (`datos_nube.status`, sólo en Windows), carteras, índices BCRA, MAE,
CAFCI, noticias y avisos de la última hora (`errores.ultimos`, campo `t`
epoch) — cada ítem con `estado` ok | warn | err | off, texto, detalle y una
ACCIÓN filtrada por rol (`auth.can_access_path`; `/admin` sólo superuser).
Un lector que tira no voltea la página (ítem `err` con el motivo); `/admin ·
Salud` sigue siendo el detalle técnico del superuser. **`/novedades`**
(`services/novedades.py`): «qué hay de nuevo» desde el `git log` del clon
(los títulos de los PRs mergeados ya son el changelog), leído UNA vez en un
thread al arrancar (`consola._git_disponible` evita el stub de Apple), link
en el pie con la versión (`app_version()`); sin git la página lo dice y
linkea a GitHub. **Causa de OneDrive en Posiciones / Matriz**:
`positions._load` convierte un marcador sin bajar (`nube.ilegible_por_nube`)
en `nube.remedio(path)` — el vacío dice "sólo en la nube" y qué hacer, no el
`[Errno 22]`. Medido warm: `/salud/body` p95 3,0 ms · `/salud` 3,6 ·
`/novedades` 2,9. Regresión: `tests/test_glowup_salud.py`.

**Productividad (glow-up D, 06/11)**: **Ctrl+K** (`app.js`) suma ACCIONES
(salud, novedades, reconectar, tema oscuro/claro/Delta, riel, atajos, releer
carteras si el rol ve Posiciones), `+BONO` = agregar el bono a mi pizarra
(POST `/inicio/pizarra/agregar` desde el overlay, cotización 24 hs, y va a
Inicio) y RECIENTES arriba de todo con el campo vacío (`localStorage
ck_recent`, tope 8, con secciones `.ck-hdr`); iconos del sprite (`ck-ico`), no
emojis. **Atajos**: `?` abre la leyenda (`#kb-overlay`, `window.yvShortcuts`),
`g` + letra navega (i m c y f d h g p t s n o) SÓLO a pestañas que el nav
muestra (respeta el rol; `/salud`, `/novedades`, `/conexion`, `/inicio`
siempre); nunca con el foco en un campo ni con Ctrl+K abierto. **Prefs por
usuario en el server** (`services/prefs.py`, `routes/prefs.py`: GET/POST
`/prefs` JSON, bucket = username o `_local`, `data/prefs.json` compartido a
propósito como la pizarra, `PREFS_PATH` override — la suite lo apunta a un
tmp): allowlist `prefs.CLAVES` (las claves de localStorage: tema, riel,
`book-y`, `pos_fondo`, Gráficos, `curvas_combos`, `ck_recent`, `qp_excl`),
valores string ≤ 4000, `null` borra. `app.js` sincroniza: al cargar, las del
server completan las que ESTE navegador no tiene (PC nueva = misma app) y
aplica el tema; después manda sólo las que cambiaron (cada 30 s, al ocultar
la pestaña y en `pagehide` con `sendBeacon`). **Impresión** (`@media print`):
sin topbar / riel / tape / noticias / botones, fondo blanco, tablas enteras.
**Topbar compacta**: los anchos de hoy están en "Barra superior" (10/12).
Medido warm: `/prefs` GET p95
1,6 ms · POST 3,6 · `/inicio` (con la línea «hoy») p50 7,5 · p95 12,1 ·
`/inicio/hoy` p95 3,7. Regresión: `tests/test_glowup_productividad.py`.

**Inicio · línea «hoy» (glow-up E, 06/11)**: `services/hoy.linea_hoy(ahora,
cierre)` (pura; calendario de `dias_habiles` con los feriados a mano, horario
de rueda de `watchdog._rueda`, `estado_cierre`) → `partials/inicio_hoy.html`
(`#inicio-hoy`, `/inicio/hoy` cada 5 min con `data-skip-same`): día, rueda
(abre a las / abierta hasta / cerrada / sin rueda), feriado de hoy, a qué
fecha liquida CI y 24 hs, próximo feriado entre semana (`proximo_feriado`,
180 días) y el estado del cierre histórico con link a `/salud`. La próxima
LICITACIÓN del Tesoro no tiene fuente dentro de la app y no se inventa.

**Encabezado en una línea y tablas densas (10/12)**. Cada pantalla abría con
un párrafo de 2 a 4 renglones que mezclaba qué se ve con cómo está hecho
("respaldo cada 30 s", "store", "htmx") y las tablas de Curvas mostraban 9 a
11 bonos a 1500 × 950.
- **`partials/_page_head.html`** → macro `page_head(titulo, bajada, nota="",
  icono="", densidad=false, id="ph-ayuda")` con `{% call %}` para la ayuda:
  `<h1>` + UNA línea (≤ 90 caracteres, en el idioma de quien opera) + botón
  «? Cómo se usa» (`<details class="ph-help">` cerrado; Enter / Espacio abren,
  Esc cierra). `nota` = dato corto del momento a la vista (Posiciones: última
  cartera; Novedades: versión). Las 28 páginas la usan. **Una página nueva usa
  la macro**: `test_todas_las_plantillas_de_pagina_usan_la_macro` exige
  sumarla a `PAGINAS`, bajada ≤ 90 y ayuda sin las palabras de `VETADAS`
  (store, WS, htmx, uPlot, seq, cache, "respaldo cada"). La ayuda dice qué
  puede HACER el usuario, nunca cómo está hecha la pantalla.
- **Densidad**: `<html data-densidad="comoda">`; Compacta es sin atributo y es
  el default. La pone un script inline de la macro (`densidad=true`: Inicio,
  Curvas, Mercado) ANTES de la tabla, sin parpadeo. Clave `tbl_densidad` en
  `prefs.CLAVES` y en `KEYS` de app.js (viaja con el usuario). Al cambiar se
  vacía `__anchosCol._memo` y se re-miden las columnas.
- **`tbl-dens`** (Curvas, Mercado renta fija y acciones; NO las otras ~40
  tablas que comparten `.curve-table`): variables `--tpy` / `--tpx` (4 / 8 px
  compacta, 8 / 14 cómoda), fila de 28 o 36 px (`line-height: 1.52` en `td` y
  17 px en `th` para que mida píxeles enteros: con 28,375 px el Código fijo
  redondeaba distinto su borde), Código `sticky` al desplazar, flecha de orden
  fuera del ancho de la columna. Inicio cambia por CSS propio (`.ini-*`).
- **Columnas que se ocultan solas**: la plantilla pone `oc-N` en la `<table>`
  y `data-oc="col[,col…]:nombre;…"`; el pie `.tbl-nota[data-oc-nota]` lo
  avisa. Curvas: Margen (16) si ningún bono de la curva es de tasa variable
  con índice — por FICHA, no por valor, así no aparece y desaparece con los
  ticks. Mercado: 5D % (10) y el bloque MAE (21 a 24) si ninguna fila trae el
  dato. Si llega dato, la columna vuelve (`revisar`, en `tables:delta` y
  `cv-whatif`): `ver-N` va en el PADRE (`.table-scroll`, sin id), nunca en la
  `<table id>` (htmx le repone los atributos al asentar el swap). **Los
  números de columna van a mano**: agregar una columna antes obliga a
  correrlos (los tests los verifican contra los `<th>`). La convención de la
  TNA va al título cuando es una sola en toda la curva (`data-conv`: "TNA
  180/360"; `mixta` si no).
- **Una columna que vuelve tiene que medirse** (10/12, desk: "en Curvas no
  aparece el margen de los TAMAR ni de los duales en su pata TAMAR"). El
  server la mandaba bien; en el navegador quedaba con ancho CERO si antes se
  había visto una curva con la columna oculta (LECAP → TAMAR). Los anchos
  congelados se guardan por id de tabla + cabecera, que son iguales en todas
  las curvas: la columna volvía sin ancho guardado y con layout fijo se
  quedaba con el sobrante, que puede ser cero. Dos causas: una celda de ancho
  cero no "desborda" (`scrollWidth` = `clientWidth` = 0), así que el ratchet
  no la medía; y htmx deja en la `<table id>` nueva las clases de la VIEJA
  hasta el settle, así que en `afterSwap` la columna todavía figuraba oculta.
  Ahora `faltaAncho(cab, ws)` (columna a la vista sin ancho guardado) dispara
  una medida fresca (`fresco`: las ocultas conservan la guardada) en
  `congelar` y en la fase de lectura de `congelarVarias`, y `asentadas` vuelve
  a mirar en `htmx:afterSettle` SÓLO la tabla cuyas clases cambiaron en el
  settle (`tbl.__clsAlCongelar`, una comparación de strings: el tick normal no
  lee nada del layout). Vale para toda columna que se muestre después de
  medir: `oc-N`, `ver-N` cuando llega el dato, OCLH / MAE. **Nunca asumir que
  una columna sin ancho "desborda y el ratchet la arregla".** Medido en
  navegador (20 curvas ida y vuelta + Mercado con sus tildes, a 1280 / 1500 /
  1920 px, 237 estados): columnas a la vista con ancho cero 17 → 0; por tick,
  anchos constantes y 0 corrimientos, igual que antes. Regresión:
  `tests/test_columna_oculta_vuelve.py` + `tests/anchos_columna_harness.cjs`
  (el bloque real de app.js con un layout de mentira; falla con el código
  anterior).
- El ⧉ y el CSV copian sólo las columnas VISIBLES (`window.yvColsOcultas`);
  antes los tildes OCLH / MAE apagados se copiaban igual. `button.tbl-copy {
  z-index: 5 }`: el ⧉ quedaba tapado por la cabecera pegajosa de las tablas en
  `.table-scroll` (se llevaba el click). JS expuesto: `window.yvTablas`.
- Las plantillas de tabla pegan las filas con `{{ rows_html | join | safe }}`
  y los `{% from %}` van adentro de las ramas que los usan.
- Medido a 1500 × 950: bonos a la vista en Curvas CER 11 → 14 de 14 (fila
  47,5 → 28 px), corp_hdmep 9 → 20, Mercado corp_hdmep 14 → 18; encabezado de
  55-116 → 28 px. Por tick, 0 cambios de alto y 0 layout-shifts. A/B por
  pedido en el mismo proceso (240 por lado; ms avg · p50 · p95 · p99):
  `/curves/table` cer 4,3 · 3,5 · 10,3 · 12,5 → 3,8 · 3,2 · 8,3 · 11,3 y
  corp_hdmep 8,7 · 6,8 · 19,6 · 23,5 → 8,5 · 6,8 · 18,3 · 22,6;
  `/mercado/table` corp_hdmep 6,2 · 5,1 · 12,3 · 15,5 → 6,5 · 5,0 · 13,8 ·
  18,4 (máquina cargada: dentro del ruido).
- Regresión: `tests/test_ui_pages_1012.py` + `tests/ui_pages_harness.cjs`.

**Inicio por tarjeta (10/12)**. `#inicio-body` se reemplazaba ENTERO en cada
tick (44 KB, ~1.000 nodos, 42-55 ms de main thread por actualización). Ahora
el navegador manda la huella de cada tarjeta y el server contesta sólo las
que cambiaron.
- **Contrato de tarjeta**: `data-card` (identidad) y `data-h` (huella =
  blake2b de 12 hex del HTML de la tarjeta, `inicio.huella`). Adentro de
  `#inicio-body` sólo van grillas con tarjetas. **Una tarjeta nueva va en `{%
  call tarjeta(id, datos, cls) %}` con TODO lo que su HTML usa en `datos`**:
  el server no vuelve a pasar por Jinja la tarjeta cuyos datos no cambiaron
  (`inicio.Tarjetas`, memo `_HECHAS`) y con un dato afuera quedaría vieja. La
  tarjeta no lleva `id` a propósito (el settle de htmx le reescribiría los
  atributos).
- **Server** (`routes/inicio.py`): `_armado(request)` = UN armado por seq (TTL
  `_TTL_S` 2 s, single-flight) del que salen el cuerpo y las tarjetas.
  `/inicio/body` sigue igual (cuerpo entero, `seq_cached`). `GET
  /inicio/body/tarjetas?h=id:huella,…`: 200 con las distintas, 204 si
  ninguna, 200 vacío con `X-Full: 1` si el conjunto o el orden no coincide. La
  elección se memoiza por armado con su gzip. La ruta cuelga de
  `/inicio/body` para que `_QuietPolls` la calle por substring.
- **Cliente** (`app.js`, sección "paneles live por TARJETAS"):
  `[data-cards-scope]` + `data-cards=<ruta>`; `md-update` sigue en el trigger
  y se intercepta en `htmx:beforeRequest` (`cardsAntesDePedir`: un `app.js`
  viejo en caché sigue andando con el cuerpo entero). Un pedido a la vez por
  contenedor; el tick que llega en vuelo se pide al terminar. El cuerpo entero
  (respaldo de 30 s, `refresh`) también se aplica por tarjeta
  (`cardsAntesDelSwap`, registrado ANTES del snapshot de flashes). Después de
  un cambio parcial `scope.__lastHtml = null`. Evento `cards:aplicadas`
  (`detail.ids`); `window.__tarjetas`. `flashDiff(t, old)` es el diff de
  flashes compartido por el swap completo y el reemplazo de tarjeta.
- **`congelarVarias`** (anchos de columna, vale para TODAS las pantallas):
  aplica los anchos por FASES — primero todo lo que escribe, después todo lo
  que lee — así es UNA pasada de layout por swap en vez de una por tabla. Una
  tabla con anchos memorizados ya no necesita estar visible para reaplicarlos.
- Medido en navegador (ticks cada 1 s, 40 s, mediana entre rondas; máquina
  cargada: vale la relación). Un bono por tick: nodos reemplazados 1.027 →
  109; main thread por actualización 47,0 · 42,4 · 85,9 ms (avg · p50 · p95) →
  5,0 · 4,3 · 10,5; tareas largas 16,5 → 0; bytes por pedido 43,8 KB → 6,2 KB.
  Tick cargado (12 bonos + acciones + índice + futuro): 1.027 → 342 nodos;
  67,4 · 54,5 · 122,1 → 20,7 · 18,0 · 48,9 ms. Flashes y layout-shift iguales.
  Server (80 llamadas; avg · p50 · p95 · p99 ms): `/inicio/body` tick de
  precio 13,0 · 12,7 · 18,8 · 24,9 → 8,9 · 8,3 · 12,6 · 15,0;
  `/inicio/body/tarjetas` tick de precio 8,8 · 8,6 · 11,6 · 12,2 y 12 precios
  24,8 · 24,9 · 31,8 · 36,4.
- Queda afuera: reemplazo por FILA adentro de la tarjeta (el costo quedó
  proporcional a los nodos reemplazados; con Panel líder cambiando en cada
  tick sería el paso siguiente).
- Regresión: `tests/test_inicio_por_tarjeta.py` +
  `tests/inicio_tarjetas_harness.cjs`.

**Pestaña oculta: los sondeos `every` no salen (10/12)**. La regla es del
30/09 pero NUNCA funcionó: el guard miraba `triggeringEvent.type ===
'hx:poll:trigger'` y htmx 2.0.4 dispara el `every Ns` SIN evento (ese evento
sólo se usa para evaluar el filtro del trigger; el `load` inicial tampoco trae
evento). El harness lo probaba con un evento de mentira. Medido con una
pestaña oculta 65 s: /inicio/body ×2, /dolares/rail ×2, /tape, /cierre/chip.
- `esSondeo(elt, ev)` decide por el ELEMENTO: con `every` en su `hx-trigger`,
  un pedido sin evento es el sondeo, salvo el PRIMERO de un elemento que
  además tiene `load` (`yaCargo`, WeakSet: una pestaña abierta en segundo
  plano tiene que cargar). Un `load` a secas, `revealed` y `htmx.ajax` no se
  tocan.
- Al volver, los paneles a los que se les canceló un sondeo se piden UNA vez
  (`reponerSondeos`: `htmx.ajax('GET', hx-get, {source: el})`, mismo target /
  swap / include). Sin eso un panel que sólo tiene `every` (blotter, tasas,
  chip de cierre) quedaba viejo hasta su próximo intervalo. Se llama desde el
  `visibilitychange` del motor (un solo handler por evento: el harness guarda
  uno).
- Regresión: `tests/live_engine_harness.cjs` caso 10 (`sondeos`), vía
  `test_auditoria_eficiencia`.

**Barra superior: pestañas en fila, buscador y menú de usuario (10/12)**.
- **Las pestañas van en FILA, a un click, en el orden de `auth.TABS`.** El
  10/12 se probó una barra por GRUPOS con desplegables (Mercado / Análisis /
  Historia / Cartera / Operar) y duró horas: al desk no le gustó ("les gustaban
  las pestañas como antes"). **No volver a agrupar las pestañas en
  desplegables sin pedido explícito.** `auth.NAV_GROUPS` / `nav_groups_for` ya
  no existen (`test_no_hay_grupos_en_el_server`).
- **Las que no entran pasan a «Más»** (`app.js`, "Pestañas que no entran";
  `#nav-more`, FUERA del `<nav>` porque `.tabs` recorta con `overflow:
  hidden`): se mide cuántas caben con el botón ya puesto, el resto va a su
  menú como CLONES en el mismo orden (los originales siguen en el nav con
  `.tab-overflow`: Ctrl+K y los atajos `g` + letra leen el nav) y la ACTIVA
  queda siempre a la vista (entra en lugar de las últimas que cabían, las que
  haga falta). Se vuelve a medir con el ancho de la ventana y con el del
  propio nav (`ResizeObserver`); un resize que no cambia el corte no toca el
  DOM. A 1920 px entran 14 de 24, a 1500 10, a 1280 7, a 390 5.
- **Render**: `base.html` pega `nav_html(tabs, activa)` (global de Jinja en
  `main.py`): renderiza `partials/_nav.html` UNA vez por (pestañas del rol,
  pestaña activa), memo por identidad de la lista de `nav_for` con tope 256.
  En ese partial no puede entrar nada del usuario ni del request (el string
  se comparte entre usuarios del mismo rol). `aria-current` va ANTES de
  `class` y `href` queda último: hay tests que leen `class="tab active"
  href="…">Label<`.
- **Desplegables** (`app.js`, "Menús desplegables de la barra",
  `window.yvMenus`): los usan el menú de usuario y «Más». `[data-dd]` >
  `[data-dd-btn]` + `.dd-menu` con items `[role^="menuitem"]`; `data-dd-close`
  cierra al activarse. Uno abierto a la vez; click afuera / Esc cierran (Esc
  devuelve el foco); Enter / Espacio / ↓ abren con el foco en el primer item,
  ↑ ↓ con vuelta, Inicio / Fin; al abrir se corre lo necesario para no salirse
  de la pantalla. Delegación en `document`: nada por menú ni por tick. Un
  resize de sólo ALTO no cierra (la barra de direcciones del celular).
- **Barra**: buscador a la vista (`.tb-search`, dice «Buscar» + `Ctrl K` y
  abre Ctrl+K), estado del feed EN PALABRAS (`meta()`: "En vivo · HH:MM",
  "Mercado quieto", "Conectando…", "Feed caído", "Precios viejos", "Sin
  conexión"; los ticks por minuto van al `title`; la lógica del dot,
  `renderEstado`, no cambió; `feedAlive` + `armedAt` evitan anunciar "Mercado
  quieto" un segundo en cada navegación en rueda) y UN menú de usuario
  (`#user-menu-btn` / `#user-menu`): Administración (superuser), Conexión al
  broker, Salud, Novedades, Tema, Panel del dólar (`#um-rail`), Atajos y
  Salir. Tema y panel siguen en Alpine con las claves `yas_theme` /
  `fx_rail`: `themeSwitcher()` sigue al atributo `data-theme` con un
  MutationObserver (Ctrl+K y la sincronización de prefs sólo escriben el
  atributo) y el panel se cambia con el evento `yv-rail` en `window`
  (`yvRail().toggleRail()`). Nunca hacer click en un botón por su `title`.
- **Anchos**: ≤ 980 px el buscador es sólo la lupa y los targets miden 36 px;
  ≤ 900 el menú de usuario muestra sólo las iniciales; ≤ 820 el texto del feed
  se oculta SALVO las dos alarmas; ≤ 720 las pestañas bajan a su propio
  renglón con «Más» al final del mismo (`.tabs { flex: 1 1 calc(100% - 76px)
  }`: sin esa base el botón caía a un tercer renglón). En Delta `--panel-3`
  es igual a `--accent-soft`: el menú usa `--panel` salvo en oscuro.
- Regresión: `tests/test_ui_shell_1012.py` + `tests/ui_shell_harness.cjs`
  (caso `pestanas`: qué pasa a «Más»), `test_ux_batch.test_topbar_overflow_y_boton_buscar`.

## Live engine (paneles de mercado)

`static/js/app.js` sondea `/market/seq` (entero plano, ~0,5 ms) cada 1 s y
dispara `md-update` en `<body>` sólo cuando la secuencia del store avanzó
(pausa con la pestaña oculta). Un panel con data de mercado se declara:

    <div id="…" data-flash-scope
         hx-get="/…" hx-trigger="md-update from:body, every 30s" …>

- `md-update from:body` → re-render ~1 s después de un tick real; el
  `every 20-30s` queda como fallback (datos que no pasan por el store,
  p. ej. pollers MAE). **No usar `every 3-5s` fijo**: con el seq el panel
  refresca más rápido y carga menos.
- `data-flash-scope` activa el diff de celdas post-swap (key = tabla +
  1ª celda de la fila + columna; en el riel, `.rail-l`→`.rail-v`) que pone
  `.tick-up` / `.tick-down` (flash CSS verde/rojo estilo terminal).
- El dot `#live-dot` de la topbar muestra el estado del feed
  (live/idle/off). Todo vanilla JS — sin librerías nuevas.
- **"Conectando" ≠ "Feed caído"** (09/10): `PrimaryWS.connecting` = sesión
  abierta + lector vivo + sin socket hace menos de `CONNECT_GRACE_S` (10 s;
  `_disconnected_since`); `feed_health.snapshot()["connecting"]` y
  `feed_down` sólo cuando NO está conectando. `/conexion/login` espera
  acotado (`_esperar_conexion`, 3 s) el handshake antes de renderizar, la
  tarjeta dice "⏳ Conectando…" y `#conn-status` sondea `GET /conexion/status`
  cada 10 s — antes el partial, renderizado un instante después de
  `start()`, mostraba "⚠ Feed caído" pegado al "✅ Conectado" y el desk volvía a
  apretar Reconectar (`old.stop()` tira un WS sano): ese era el "se me cae
  todo el tiempo" de la PC de un compañero. El SSE (`/market/events`) deja
  UNA línea `[sse] <cliente> cerró el stream tras N s · M eventos` al cortarse
  (el access log sólo ve la apertura y `_QuietPolls` la calla). Los launchers
  corren uvicorn con `--timeout-keep-alive 75` (default 5 s: Chrome reutiliza
  sockets ociosos minutos y pegaba `ERR_CONNECTION_RESET` esporádicos).
  Regresión: `test_feed_health.test_conectando_no_es_feed_caido`,
  `test_conexion.test_conexion_status_se_refresca_y_espera_el_handshake`,
  `test_marketdata.test_connecting_es_gracia_de_handshake_no_feed_caido`,
  `test_live_engine.test_sse_emits_baseline_and_tick`.
- **Motor live endurecido** (09/10, `app.js`): `renderEstado(advanced, rtt)`
  (dot + meta; prioridad down > stale > live > conectando > idle) lo llaman
  `handleSeq`, `checkHealth` y un timer de 5 s — antes un cambio de salud con
  el mercado quieto (SSE sin seqs) no se veía y `live → idle` nunca pasaba;
  `checkHealth` va con `fetchTexto` (plazo 6 s) y generación (una respuesta
  vieja no pisa), `connecting` del server = dot 'idle' "Conectando al
  broker…"; `linkDown` (polling con 3 fallos / SSE reconectando) deja el dot
  en 'off' y el primer seq que vuelve dispara un health ya. **SSE**: watchdog
  de CONNECTING — sin `onopen` ni mensaje en 8 s (pool de 6 conexiones
  HTTP/1.1 lleno por pestañas duplicadas, proxy que no streamea) se cierra y
  cae a polling con "Sin stream del feed — sondeando"; `arm()` no abre nada
  con la pestaña oculta y `dispatchUpdate` / `htmx:beforeRequest` cancelan el
  `md-update` oculto. **`htmx.config.timeout = 30 s`** (antes 0 = nunca: un
  XHR colgado dejaba el panel con datos viejos en silencio) + toast en
  `htmx:timeout` como el de `sendError`; las acciones largas llevan
  `hx-request='{"timeout":600000}'` (guardar base, reconstruir / reponer /
  aceptar, Copias en conflicto) y Históricos conserva sus 90 s. Regresión:
  `tests/live_engine_harness.cjs` casos 6-11 (health sin seq, health colgado,
  SSE colgado, SSE sano, pestaña oculta, plazo htmx) vía
  `test_auditoria_eficiencia`.
- **Pestaña vieja tras un deploy** (09/10): `/market/health` lleva `asset_v`
  (la misma versión de estáticos que `?v=` de los templates, `app.state.asset_v`)
  y la página la pone en `<body data-asset-v>`; `app.js checkVersion` (en el
  sondeo de health, ~15 s) muestra un toast fijo "Hay una versión nueva ·
  click para recargar" una vez por versión y NUNCA recarga sola (puede haber
  un ticket a medio cargar). Era el "se me cae todo el tiempo" de una PC del
  desk que en incógnito andaba bien: JS de ayer contra el server de hoy.
  Regresión: `test_feed_health.test_market_health_lleva_la_version_de_los_estaticos`.
- **Libro** (`partials/mercado_book.html`, `/mercado/book/{code}`, también
  embebido en Órdenes vía `/ordenes/quote`): se swapea entero en cada
  `md-update`. Por eso el dim de carga
  (`[data-flash-scope]:not([hx-trigger*="md-update"]).htmx-request`) EXCLUYE
  los paneles live — a 1 request/s parpadeaba. El botón ⧉ de copiar tabla
  que inyecta `app.js` va dentro de un `.tbl-wrap` cuando el padre es
  grid/flex (`.book-grid`): un hermano suelto ocupaba una celda de la grilla y
  apilaba bid y offer. Celdas `data-noflash` (Acum) no entran al diff de
  flashes. **Métrica por nivel** `?y=tirea|tem|tna|margen`: sale del mismo
  dict de `pricing.metrics_for_market_price` que ya daba la TIREA (costo
  cero); chips `data-book-y` en el título, elección en `localStorage`
  (`book-y`) que `app.js` agrega en `htmx:configRequest` a todo pedido del
  libro sin `y=`; Margen sólo si el bono tiene benchmark (si no, cae a
  TIREA). Regresión: `tests/test_mercado_book_switch.py`.
- **Copiar gráfico (⧉)** (`app.js`, `copySvg`): un SVG del server que pinta
  por CLASES (`.fut-chart .pa-*`, `.fc-*`, `.hc-*`) o con `var(--x)` no puede
  serializarse a secas — la imagen suelta no ve el CSS de la página y cae al
  default de SVG (relleno negro, sin stroke, serif). Se clona con el estilo
  CALCULADO inline (pintura + tipografía, `display:none` respetado) y recién
  ahí se rasteriza; sólo al click, ~1 ms por 100 nodos. Regresión:
  `tests/chart_copy_harness.cjs` (JS real en Node).
- **Gráficos · tabla de bonos** (`#graf-tabla`, 25/09): cajón colapsado
  abajo de todo con los puntos del chart en cuadro (bono · vto · calif. ·
  industria · mon. · precio · fuente · TIR · TNA · TEM · dur [· margen]).
  `charts.js` la arma desde el MISMO payload de `/graficos/data` (cero
  requests: `grafTablaRows` / `grafTablaHTML`, funciones puras expuestas en
  `window` para `tests/graficos_tabla_harness.cjs`), en el orden del eje x y
  con cada comparación como bloque propio (columna Curva; la principal con
  el label del selector). `meta[code]` del payload lleva la ficha estática
  `vto/cal/ind` (`curves._graf_ficha`, de `pricing.bond_meta`, también con
  fuente CAFCI). Colapsada sólo actualiza el conteo; abierta se rearma en
  cada refresh (~ms). Estado en `localStorage` (`graf_tabla_open`); el ⧉ de
  app.js la copia como celdas. Regresión: `tests/test_graficos_tabla.py`.
- **Celda Var %** (`.var-cell`, 29/09) en Curvas / Mercado / Acciones: número
  en color fuerte (`--up-strong` / `--down-strong` por tema, peso 650) +
  barrita de magnitud bajo el número (`::after`, gradiente `currentColor`
  hasta `--vw`, anclada a la derecha). `--vw` = |var| / tope (2 % bonos, 5 %
  acciones) y la clase salen de los filtros `var_w(cap)` / `var_cls` de
  `locale_ar` (0,00 % → sin clase ni barra). Cero nodos extra: el diff de
  flashes (`textContent`) y el ⧉ no la ven; vive en el padding inferior de
  `.cashflows`, la fila no crece. Reemplazó el fondo translúcido `var_bg`
  que armaba `curves._row`. Regresión: `tests/test_table_ux.py`.
- **Paneles por FILAS (delta)**: un contenedor `data-delta-scope` (Mercado)
  NO swapea completo en cada `md-update`: si adentro hay una
  `table[data-delta]`, app.js pide `data-delta&since=<data-seq>&order=<data-order>`
  (`/mercado/rows`) y el server devuelve sólo los `<tr data-code>` cuyo
  símbolo cambió desde esa seq (`MarketSnapshot.seq` = seq global del store en
  su último update; header `X-Seq` = la nueva). Cada fila se reemplaza en el
  lugar y el flash sale del diff de ESA fila. `X-Full: 1` (cambió el
  conjunto/orden — hash `data-order` —, panel de acciones, fuente MAE) o
  cualquier error → `htmx.trigger(scope, 'refresh')` = swap completo; el
  `every 30s` sigue de red de seguridad. La fila es UNA macro
  (`partials/mercado_row.html`) compartida por la tabla y el delta: tienen
  que salir idénticas. Server: `_rows_en_seq` (1 build por params+seq,
  single-flight) + `_ROW_MEMO` (fila por seq del símbolo: un tick re-arma
  sólo su fila). Si agregás columnas a Mercado, van en la macro.
- **Acciones / CEDEARs** (`partials/equities_table.html`, `services/equities.py`):
  las columnas Open / Close / Low / High / Rango llevan `col-oclh` (el toggle
  OCLH de la página es CSS puro: sin la clase no hacía nada, 30/09). El panel
  Líderes (y Líder + General, badge `I`) arranca con la fila del índice
  Merval (`equities.merval_row`: nivel por IV, OCLH del feed, var vs cierre;
  sin puntas / VWAP / volumen, no abre libro, no cuenta como especie). Va
  DESPUÉS de `_finish_rows` y con `data-pin`: el sort por columna de `app.js`
  deja las filas `tr[data-pin]` fijadas arriba (sirve para cualquier tabla
  `data-sortable`). Regresión:
  `test_tape_equities.test_panel_lideres_encabeza_con_el_merval_y_oclh_ocultable`.
- **Recuadro quieto al actualizar (02/10)**: el flash de un tick es SÓLO
  color (`.tick-up` / `.tick-down`: nada de `transform` / `font-weight` /
  `padding` — hubo un `tick-pop` de escala que agrandaba la celda en cada
  tick); el botón ⧉ (`.tbl-copy`, que app.js inyecta ADENTRO del swap) tiene
  alto neto cero (`height: 14px` + `margin-bottom: -14px`; con -18 px la
  tabla saltaba 4 px por un frame en cada swap completo — acciones = cada
  tick) y se inyecta en `htmx:afterSwap` (antes del paint); **el ⧉ de los
  SVG del server** (`.chart-copy-inline`, 22/10) es un `float: right` con
  caja de margen de alto CERO (`height: 18px` + `margin-bottom: -18px`,
  fuera del flujo) y también se inyecta en `afterSwap`: era un bloque con
  `-22px` que, entre el `margin-bottom` de `.metrics-grid` (12) y el
  `margin-top` del svg (10), rompía el COLAPSO de esos márgenes (+6 px) y
  como faltaba un frame por tick (sólo `afterSettle`) el Histórico del
  forward bajaba y subía 6 px en cada md-update (video del desk; el "cero
  corrimiento" de un hermano con margen negativo depende de los márgenes de
  los vecinos — un float de alto cero, no, mientras el contenedor sea un
  block de ancho definido como todos los `.card-body` / `#fwd-hist` /
  `#be-chart` de hoy: en un `td` auto o un `fit-content` el ANCHO del botón
  sí entra al cálculo). `injectSvg` toma los svg con `role="img"` o con
  `width` ≥ 200 px: `graficos_svg.html` y `historico_semanal.html` llevan
  `width="100%"` sin role y NO reciben ⧉ (a propósito se deja así: el de
  Qué pasó vive en un `td` de tabla auto). Medición: `DEV_TICKS_HIST=1
  python backend/tools/dev_ticks.py 8765` + `python
  backend/tools/fwd_hist_probe.py http://127.0.0.1:8765/forwards` (por frame:
  posición de tarjetas / ⧉ / svg / pie, frames sin ⧉, swaps, layout-shifts);
  regresión: `tests/test_mercado_sin_saltos.test_boton_copiar_grafico_svg_no_corre_el_grafico`
  (docstring con antes/después). Y el ⧉ de "copiar tabla" sólo va antes de un
  `.table-scroll` que TIENE una tabla adentro: Series diarias / Curva por
  fechas envuelven el svg solo en `.card-body.table-scroll` y recibían un
  segundo ⧉ que no copiaba nada, encimado al del gráfico (revisión 22/10);
  un svg decorativo (`aria-hidden="true"`: los sparklines de YAS, 64 px) no
  recibe ⧉ (tapaba el último punto del trazo y el tooltip mín/máx). Queda
  como está, cosmético y de antes: en los svg con `max-width` (Series
  diarias / Curva por fechas) el ⧉ se apoya en el borde derecho del card, no
  del svg; el dim
  `.htmx-request` excluye `[data-delta-scope]` (Mercado no lleva md-update
  en su trigger); el `scrollLeft` de cada `.table-scroll` del target se
  conserva a través del swap (app.js, "Scroll horizontal…"); `.live-meta`
  con `min-width` (la métrica del feed corría la nav). **Anchos de columna
  congelados** (app.js "Anchos de columna estables", tablas `.mercado-table`
  / `.curve-table`): con layout auto la columna mide su celda más ancha y
  cuando el valor más largo cambia de dígitos corre todo lo de la derecha
  (medido: VWAP 85 → 73 px). Se miden los th una vez, se fijan como `width`
  y el PADRE de la tabla lleva `data-cols-fijas` (CSS → `table-layout:
  fixed`); los anchos sólo crecen (ratchet: una celda que desborda,
  `scrollWidth > clientWidth`, re-mide y toma el máximo), se reaplican en
  `htmx:afterSwap` y tras el delta por filas, y se olvidan en `resize`.
  Gotcha htmx 2: al asentar el swap (settle, 20 ms) re-escribe los atributos
  de los nodos nuevos CON id tal como vinieron del server — un `style`
  inline puesto en afterSwap sobre `<table id=…>` desaparece; por eso el
  atributo va en el padre (sin id) y los th (sin id) conservan su width.
  Medición:
  `python backend/tools/dev_ticks.py 8765` (server sembrado con ticks) +
  `python backend/tools/flicker_probe.py http://127.0.0.1:8765/mercado 45
  1920 1080 [lideres]` (Playwright): alto del card, anchos de columna,
  frames sin ⧉, opacidad, scrollLeft y layout-shifts por frame; otro panel
  live con `PROBE_SCOPE=#forwards-matrix … /forwards` (la matriz de
  forwards usa las mismas clases y el mismo ⧉: mismo salto de 4 px antes,
  0 después). Regresión: `tests/test_mercado_sin_saltos.py` (antes/después
  en el docstring).
- **Libro (Mercado / Órdenes) quieto y con órdenes propias (02/10)**: el
  card del libro se reemplaza A SÍ MISMO (`hx-target="this"`,
  `hx-swap="outerHTML"`) en cada md-update. **Gotcha htmx 2**: en
  `htmx:afterSwap` el `detail.target` es el nodo VIEJO ya fuera del DOM y el
  evento se dispara sobre el NUEVO (`evt.target`) — el flash diffeaba contra
  el viejo (el libro NUNCA flasheaba) y el congelado de columnas no lo veía.
  Los tres handlers (flash, anchos, scrollLeft) usan el nodo vivo
  (`isConnected ? detail.target : evt.target`). El freeze cubre toda tabla
  `.cashflows` de un `[data-flash-scope]` (puntas y tenencia del libro) y
  saltea cabeceras con colspan/rowspan; CSS `[data-cols-fijas] > table`.
  **Profundidad fija**: las dos puntas se rellenan con `tr.depth-pad` hasta
  5 filas (o más si el broker manda más) → el card no cambia de alto cuando
  entra o sale un nivel. **Órdenes propias**: `oms.own_levels(symbol)` →
  `{buy: {px: VN}, sell: {…}}` desde `_OWN` (lo que esta app envió y el
  broker aceptó: `recordar_propia` en `place`, baja por estado final del
  seguimiento / `cancel` OK / lista del broker que ya no la trae) y
  `_ACTIVES` (última `rest/order/actives` por comitente: la carga el panel
  de Órdenes y `maybe_refresh_activas()` en background desde el libro,
  throttle 15 s, NUNCA en el request; vencida a los 10 min). `marcar_niveles`
  deja `l.own` y el template pone `own-order own-buy|own-sell` (negrita,
  verde / rojo, ● y tooltip con el VN propio). El libro se cachea por seq
  (`seq_cached`): una orden nueva se ve en el tick siguiente (≤ 2 s).
  Tests: `tests/test_book_ordenes_propias.py`. Para mirar un libro con ticks
  constantes: `DEV_TICKS_FOCUS=S13N6 python backend/tools/dev_ticks.py 8765`
  (alterna un tick de sólo tamaños —flashea— con uno de precios).

## Curvas con what-if y gráfico · Gráficos con todas las curvas (19/11)

Tres pedidos del desk, con la velocidad como condición.

- **Dos bonos con la misma duration se pisaban en Gráficos** (M30A7 no
  aparecía en "Todos ARS"): `/graficos/data` alinea las series por x
  (`ars_at[d]`, `code_at[d]`) y M30A7 (TAMAR bullet) vence el mismo día que la
  LECAP T30A7 → misma duration, una pisaba a la otra (punto, tabla y hover).
  `routes/curves._x_unicos(pts)` corre la x del repetido al float siguiente
  (`math.nextafter`: mismo píxel) en la curva principal y en cada comparación;
  el hover del gráfico grande y del widget `[data-locate]` mira también los
  índices vecinos a ≤ 2 px (si no, sólo uno de los dos tenía tooltip). La
  partición de curvas nunca estuvo mal. Si otro consumidor arma un payload
  keyeado por duration, pasarlo por `_x_unicos`.
- **Curvas · what-if del Last**: click en el Last de una fila → input; Enter
  / salir = probar ese precio, Esc cancela, vacío o el precio de mercado lo
  quita. `GET /curves/whatif?curve&plazo&leg&price_<CODE>=…` (sólo códigos de
  la curva o de la `mix:`, tope `_WHATIF_MAX`; `_whatif_uno` = MISMA ficha
  `calc`, conversión de pata y liquidación que `_row_for_code`, métricas del
  cache de `metrics_for_market_price`) devuelve las celdas YA formateadas
  es-AR + `t` / `d` numéricos. **El server no toca la tabla en vivo**: el memo
  de HTML por fila queda igual (la fila sólo suma `data-code` y clases cortas
  `c-last c-dy c-dur c-tir c-tna c-tem c-par c-mar`: si agregás una columna
  que el what-if deba pisar, va con su clase y en `CELLS` de app.js) y
  `app.js` ("Curvas: what-if del Last") PINTA encima después de cada swap:
  fila `wi-row`, celdas `wi-cell` + `data-noflash`, verde / rojo por el
  PRECIO contra el mercado (más caro = verde), Δyield = TIR what-if − TIR de
  mercado en bps, y guarda el HTML de mercado por fila (`tr.__orig`) para
  restaurar. Mientras se tipea, la tabla NO se pide ni se swapea
  (`htmx:beforeRequest` cancelado, `beforeSwap` con `shouldSwap = false` y
  `__lastHtml = null` para que el skip de swaps idénticos no lo dé por
  aplicado) y al salir se dispara el trigger `refresh` de `#curve-table`. El
  `snapshot()` del motor de flashes no registra celdas `data-noflash` (sin
  eso el what-if flasheaba en cada tick). El estado vive en memoria de la
  pestaña (chip "N what-if · limpiar").
- **Curvas · gráfico debajo de la tabla** (`#curve-chart`, FUERA del swap):
  bid / último / offer de cada bono y los what-if en ROJO (punto grande con
  aro, código en negrita y punteada desde el último del mismo bono; la offer
  va en violeta para no confundirse). Datos: `/graficos/data?…&nss=0` — el
  flag saltea el ajuste NSS y la grilla fina (sin scipy, payload de sólo los
  bonos). `app.js` manda los puntos por el evento `cv-whatif` (y
  `window.cvWhatif`): redibuja SIN pedido. Un bullet no cambia de duration
  con el precio → el what-if comparte la x de su bono (`cvChartCfg`).
- **Gráficos · todas las curvas** (sólo superuser; `{% if
  request.state.is_superuser %}` en la página y 403 en el endpoint — el
  chequeo va ANTES del `seq_cached`, que no keyea por usuario): cuadro de 2 /
  3 columnas (botones, `localStorage graf_multi_cols`; ≤ 1100 px 2, ≤ 700 px
  1), un gráfico por curva, plegable (`graf_multi_open`). `GET
  /graficos/multi` = UN pedido para todas: filas del memo por símbolo
  (`_rows_for`, book=False, en serie), sin meta por punto, números
  redondeados (26 KB / 19 curvas / 477 bonos). **La línea es una tendencia
  barata, no la NSS** (`_multi_tendencia`: cuadrática en ln(1 + duration) por
  `lstsq`, sin los bonos fuera de escala y con una pasada MAD; ~0,1 ms):
  re-ajustar la NSS de 19 curvas por tick costaba 283 ms p50 / 655 ms p95 con
  datos difíciles y tomaba el GIL del proceso que sirve los paneles live. La
  NSS exacta está en el gráfico grande (click en el título de un gráfico chico
  = elegir esa curva arriba). Usa plazo / métrica / Dur mín-máx / excluir de
  la página. El cliente (`initGrafMulti`) pide recién cuando la sección entra
  en pantalla (IntersectionObserver), refresca a lo sumo cada 5 s con ticks,
  crea los charts de a 4 por frame y fija un rango de y robusto (cuartiles ±
  2,5 IQR; el título dice "N fuera de escala").
- **`charts.js` "Curvas en vivo"**: `mk(el)` = scatter genérico sobre uPlot
  (setData sin recrear, zoom del usuario respetado — corregido el 09/12, ver
  "la regresión NSS en el gráfico" —, etiquetas con
  anti-superposición que se dan vuelta sobre el borde derecho, hover con
  vecinos a ≤ 8 px); `cvChartCfg(j, wi)` y `gmCfg(cv, ylabel)` son PURAS y
  están en `window` para `tests/curvas_chart_harness.cjs`. Nada corre con la
  pestaña oculta ni con el gráfico fuera de pantalla.
- Medido (store sembrado, tick por request, 60 llamadas; avg · p50 · p95 ·
  p99 ms): `/curves/table` todos ARS 5,5 · 5,5 · 6,4 · 8,2 (hit p95 2,3) y
  corp_hdmep 9,6 · 9,4 · 12,4 · 15,9; `/graficos/data nss=0` todos ARS 3,8 ·
  3,5 · 4,9 · 6,0 y corp_hdmep 9,8 · 10,3 · 12,0 · 16,4; `/graficos/multi`
  23,7 · 23,6 · 27,9 · 29,8 (hit p95 2,6); `/curves/whatif` precio nuevo 4,1
  · 4,0 · 4,9 · 5,1 y repetido p95 2,1.
- Regresión: `tests/test_curvas_whatif_graficos.py` +
  `tests/curvas_chart_harness.cjs`. Verificación en navegador (no corre en
  CI): `CL_FIJO=1 python backend/tools/dev_ticks.py 8765` y un Playwright que
  edite un Last con ticks cada 1 s (el input conserva el foco, el what-if
  sobrevive a los swaps, "limpiar" vuelve al mercado).

## Curvas · la regresión NSS en el gráfico (09/12)

Pedido del desk: ver en el gráfico de la pestaña Curvas la curva de la
regresión, que sólo estaba en Gráficos.

- **Qué es**: la MISMA NSS de Gráficos (`nss.fit` sobre Duration → TIREA del
  último de cada bono, con el plazo / pata / "sólo con cotización" de la
  página; verificado contra el `nss` de `/graficos/data` a 1e-9). Línea
  violeta, tilde "regresión NSS" en el título del gráfico (`localStorage
  cv_reg`; apagado no se pide nada) y, en el tooltip de cada punto (último /
  bid / offer / what-if), "vs curva X % → ±N bps" = su distancia a la
  regresión en SU duration (positivo = rinde más que la curva).
- **El ajuste no va en ningún pedido**. Es scipy `curve_fit`: 2 a 6 ms en una
  curva de 40-160 bonos y 130 a 250 ms en una de 6 (globales, TAMAR: el NSS
  de 6 parámetros sobre 6 puntos no converge, agota las 10.000 evaluaciones y
  cae al NS; medido). `GET /curves/regresion?curve&plazo&leg&only_quoting`
  responde SIEMPRE al instante: la última regresión, o `{"pendiente": true}`
  la primera vez de una curva (el cliente reintenta a los 700 ms, hasta 8
  veces: la línea aparece ~1 s después de abrir). Si la que hay venció,
  `_regresion_de_fondo` lanza el re-ajuste (una tarea por curva, a lo sumo
  `_REG_SIMULT` = 2 a la vez; si no hay lugar, el próximo pedido lo
  reintenta) y el pedido siguiente la encuentra lista. Ventana `_REG_TTL_S`
  = 10 s por (curva, plazo, pata, sólo con cotización), compartida por todas
  las pestañas, y nunca más de 1/`_REG_CARGA` (100) del tiempo ajustando: un
  ajuste de 250 ms se repite, como mucho, cada 25 s (desde el 10/12 esos ms
  son de CPU del hilo, `time.thread_time`, no de reloj: el ajuste pausado
  triplica el reloj y una curva cara se re-ajustaba cada ~75 s). Memo `_REG_MEMO` acotado
  (`_REG_MAX`, poda por mitades). El cliente pide cada 5 s y sólo con el
  gráfico en pantalla (IntersectionObserver) y la pestaña visible; una
  respuesta igual a la anterior no repinta. El pedido por tick del gráfico
  (`/graficos/data` con `nss=0`) y la tabla NO cambian.
- **Ajuste "pausado"** (`nss.fit(pausado=True)`, `_modelo_pausado`):
  `curve_fit` llama al modelo miles de veces desde C y sólo suelta el GIL
  cuando otro hilo lo reclama (cada 5 ms): con un ajuste de 6 bonos corriendo,
  la tabla por tick que coincidía pasaba de p95 5 a 34-108 ms (cada salto de
  hilo esperaba su turno). El modelo pausado duerme 2 ms cada 1 ms de
  cálculo: mismo resultado **bit a bit** (mismos valores del modelo, comparte
  el cache con el ajuste sin pausas), sólo tarda más en reloj — y nadie lo
  espera. Es para los ajustes de FONDO. Gráficos re-ajustaba por tick dentro
  del pedido (130-250 ms de GIL por tick con una curva de 6 bonos abierta):
  desde el 10/12 usa esta misma maquinaria ("Gráficos · la regresión NSS de
  fondo", más abajo).
- **Payload = 6 parámetros + rango ajustado** (~200 bytes), no una grilla: el
  cliente evalúa la fórmula (`nssY` en `charts.js`, la misma de `nss.model`;
  el harness las compara) cada ~3 px y en la duration de cada bono. La línea
  NO entra a los datos de uPlot (sin puntos de grilla el hover de los bonos
  queda igual y la escala de la y no depende de la línea): se dibuja en
  `cfg.before` (hook `drawAxes`: debajo de los puntos), recortada al área del
  gráfico y al rango ajustado (no extrapola). Si agregás otro modelo de
  curva, viaja en `modelo` y se evalúa en el cliente.
- **Dos bugs del gráfico de Curvas que aparecieron al probar** (estaban desde
  el 19/11): (1) **no seguía los ticks**. `mk.set` hacía `setData(data,
  !st.zoom)` y `st.zoom` quedaba prendido desde la creación (el hook
  `setScale` del primer autoscale llega en un microtask, después de apagar el
  flag); en uPlot `setData(data, false)` NO repinta → el gráfico quedaba en
  la primera foto hasta que cambiaba el set de series (aparecía un what-if) o
  se recargaba la página. Ahora "hay zoom" = la escala x no cubre los datos
  dibujados: sin zoom re-escala; con zoom conserva la ventana del usuario con
  `setData(data, false)` + `setScale("x", ventana)` (repinta y re-ajusta la
  y); doble click vuelve al rango completo. Vale también para el cuadro de
  todas las curvas de Gráficos (mismo `mk`). (2) **el eje de duration no
  mostraba valores**: un `size: undefined` explícito le pisaba el default a
  uPlot y el eje quedaba sin alto. El gráfico pasó de 320 a 370 px para que
  el área no se achique. Además, con zoom, el código de un bono fuera de la
  ventana ya no se dibuja sobre los ejes.
- Medido (store sembrado con curvas con forma, tick por pedido, 80 llamadas;
  avg · p50 · p95 · p99 ms): `/curves/regresion` dentro de la ventana 0,6 ·
  0,5 · 0,9 · 2,6 (peor curva); vencida, con el re-ajuste de fondo lanzado
  4,2 · 4,2 · 7,0 · 8,1; primera vez (`pendiente`) 3,7 · 3,4 · 6,4 · 7,5.
  Camino por tick sin cambio: `/curves/table` globales 1,9 · 1,8 · 3,5 · 4,6
  y corp_hdmep 8,1 · 7,6 · 12,0 · 14,3; `/graficos/data nss=0` corp_hdmep
  12,0 · 12,0 · 15,9 · 17,7. La tabla por tick CON un re-ajuste corriendo de
  fondo en cada pedido (peor caso; en la vida real, uno cada 10 s o más):
  globales 3,1 · 3,2 · 4,3 · 5,7 y corp_hdmep 11,1 · 10,6 · 18,2 · 23,4.
- Regresión: `tests/test_curvas_regresion.py` (misma NSS que Gráficos, ningún
  pedido espera el ajuste, un ajuste por ventana, tope de simultáneos, ajuste
  pausado bit a bit, fórmula JS = Python) + casos nuevos de
  `tests/curvas_chart_harness.cjs` (la línea no entra a los datos, trazo,
  tooltips, `mk` con y sin zoom, eje x). Verificación en navegador (no corre
  en CI): un server con ticks cada 1 s y un Playwright que mire que el
  gráfico se repinta, que el zoom se conserva y que el tilde saca la línea.

## Gráficos · la regresión NSS de fondo (10/12)

`/graficos/data` ajustaba la NSS con scipy ADENTRO del pedido, por tick. El
costo no depende de cuántos bonos sean sino de si converge: 4-15 ms cuando
sí, 50-400 ms de CPU cuando no (con dos siembras distintas, corp. MEP de 158
bonos costó 7 y 280 ms; globales de 6, 9 y 210). Con una curva "cara" abierta
en Gráficos, cada tick frenaba a todas las demás pantallas.

- **Ningún pedido de Gráficos llama a `nss.fit`.** `/graficos/data`, la
  tarjeta «Curva NSS ajustada» (`/graficos/nss`), «Estimar @ Duration»
  (`/graficos/estimate`) y `/graficos/svg` leen el último ajuste del memo que
  ya usaba la pestaña Curvas (`_REG_MEMO` = `(vence, cuerpo, ajuste, bonos)`)
  y evalúan la fórmula con `nss.*_de` (`eval_de`, `estimate_de`,
  `eval_clamped_de`, `params_de`, `sample_de`, `level_slope_convex_de`: las
  de siempre delegan en ellas). **Un consumidor nuevo usa `_regresiones` +
  `nss.*_de`, nunca `nss.fit` en un pedido.**
- **Clave** (`_reg_clave`): todo lo que cambia los puntos (curva, plazo, pata,
  sólo con cotización, métrica, filtros de duration, excluidos, fuente). Con
  la selección de siempre (TIREA, sin filtros, BYMA) es la misma 4-tupla de
  `/curves/regresion`: Curvas y Gráficos comparten UN ajuste.
- **`_regresiones(pedidos)`** (síncrona) es el único punto de entrada:
  devuelve el ajuste que hay, lanza el re-ajuste de fondo si venció (pausado,
  mismo tope `_REG_SIMULT` y misma carga `_REG_CARGA` que Curvas) y `None` si
  no hay o venció hace más de `_REG_VIEJA_S` (60 s: no se dibuja una curva de
  hace rato sobre los puntos de ahora). Gráficos le pasa los puntos que el
  pedido ya armó (`xy`).
- **Primera vez de una selección: SIEMPRE sin curva**, nunca se ajusta en el
  pedido (no hay cómo saber de antemano si va a ser barato; esperar hasta 40
  ms al ajuste de fondo traía la curva 47 % de las veces y dejaba esa
  respuesta en 40-68 ms: descartado). La respuesta lleva `nss_pend: true` y
  `resp.sin_cache_seq = True` (`cache_seq` no guarda una respuesta
  provisoria). El cliente muestra «Ajustando la curva…» y re-pide a los 300 ms
  y después cada 700, tope 8 por selección (`NSS_PEND_MS`, `NSS_PEND_MAX`;
  se cancela al cambiar la selección y no corre con la pestaña oculta). Las
  tarjetas se re-piden solas (`_graf_reintentos`, parámetro `intento`). El
  widget de ubicación de YAS / Comparador no cachea una respuesta pendiente.
- `_reg_en_vuelo()` descarta tareas de un event loop que ya no existe (la
  suite arma uno por test). `regresiones_en_curso()` espera los ajustes en
  vuelo: es para tests y mediciones. **Un test que necesite la curva pide,
  hace `await cr.regresiones_en_curso()` y vuelve a pedir.** Y un test que
  reemplace `cr._rows_for` importa `backend.main` ANTES: los módulos que
  hacen `from backend.routes.curves import _rows_for` se quedarían con la de
  mentira si se importan por primera vez con el parche puesto.
- Medido (store sembrado con forma, un tick antes de cada pedido, 80
  llamadas, intercalado en el mismo proceso; ms avg · p50 · p95 · p99):
  `/graficos/data` globales 135,6 · 120,6 · 304,9 · 330,4 → 11,1 · 9,4 · 24,0
  · 28,2; TAMAR 67,2 · 28,5 · 220,5 · 420,0 → 5,9 · 4,3 · 13,2 · 22,6; LECAP
  76,8 · 62,6 · 227,7 · 360,9 → 7,9 · 7,0 · 17,6 · 21,5; corp_hdmep 36,8 ·
  32,1 · 60,0 · 100,6 → 26,6 · 23,6 · 31,7 · 85,3. `/curves/table` LECAP con
  Gráficos abierto en globales: 35,1 · 34,9 · 72,8 · 80,3 → 3,0 · 2,3 · 6,7 ·
  10,3 (con un re-ajuste corriendo en cada pedido, peor caso: 6,9 · 6,4 ·
  12,8 · 15,4). `/graficos/nss` globales 89,6 · 90,8 · 153,6 · 219,0 → 1,1 ·
  1,0 · 1,8 · 2,1. En navegador, con la página caliente la curva llega a ~0,4
  s del cambio de selección; al abrir en frío, globales tardó 3,2 s.
- Sin tocar: Total Return y Históricos · Curva por fechas siguen ajustando
  directo. `_graf_meta` cuesta ~5 ms por pedido en corp_hdmep (se podría
  memoizar por fila). Una pestaña con el `charts.js` viejo en caché no
  reintenta: recibe la curva en el tick siguiente.
- Regresión: `tests/test_graficos_nss_fondo.py` (el pedido no espera con el
  ajuste trabado, un ajuste por ventana, misma curva bit a bit que el ajuste
  directo, tarjetas y SVG desde el memo, 21 casos `gn_*` de cliente).

## Revisión 09/12 — órdenes, sesión, feed y frontend

Pedido del desk: revisar bugs, robustez y eficiencia. Método: barrido de las
130 rutas GET (limpio), fuzz de parámetros (95 mil pedidos: tres 500 menores),
recorrida en navegador de 33 pantallas en oscuro / claro / 390 px,
`bench_tick` (todo dentro del SLO) y tres revisiones de código independientes
(órdenes y seguridad, camino en vivo, JavaScript), cada hallazgo reproducido
antes de tocar nada. Lo que quedó como invariante:

**Órdenes (`services/oms.py`)**
- **El registro de un DESENLACE nunca tira** (`audit_post`). Con la orden ya
  aceptada por el broker, un `PermissionError` / `OSError` al escribir
  `oms_audit.jsonl` (vive en OneDrive) salía como 500: sin fila en el blotter,
  sin seguimiento, y una multiorden cortada por la mitad con las primeras ya
  en el mercado. Ahora el registro queda en memoria (`_audit_pend`: el blotter
  lo muestra vía `audit_tail`), se escribe con el próximo audit que ande o con
  el reintento de fondo (`_FLUSH_DELAYS`), y `recordar_propia` + seguimiento
  corren ANTES del write. El audit previo (`live_enviando`) sí tira: sin
  registro la orden no sale. `place()` = tarea propia + `asyncio.shield` (el
  request cancelado no corta un envío en vuelo) y `_place_seguro` convierte
  una excepción inesperada en resultado: ERROR si el pedido no había salido,
  DESCONOCIDA + reconciliación si ya había salido (`enviada_ts`).
- **Blotter**: un `live_enviando` sin ningún evento posterior de ese
  `client_order_id` es `ENVIANDO` (≤ `_SIN_CONFIRMAR_S` = 45 s) o `SIN
  CONFIRMAR` (la app se cerró en el medio: pudo entrar). Antes no aparecía.
- **Reconciliación** (`_reconciliar_desconocida`): `_VENTANA_DUDA_S` pasó de
  5 s a 5 min (la hora de alta es del reloj del broker y `enviada_ts` del de
  la PC: con la PC adelantada más de 5 s la orden de ESE intento era
  "claramente anterior" y, con la lista completa respondida, el blotter decía
  NO ENTRÓ con la orden en el mercado); las órdenes que el registro ya
  atribuye a otro intento de la app se descartan por su id
  (`_ordenes_de_otros_intentos`: dos tramos iguales no se bloquean entre sí);
  y si la conexión al broker cambió desde el envío (`enviada_ctx` ≠
  `context_version()`) queda `live_desconocida_no_verificable`, nunca NO
  ENTRÓ.
- **Moneda del ticket** (`patas._resolver_leg` rama 2b,
  `routes/ordenes._moneda_orden`): la pata dólar de una ON con la ficha sólo
  en la especie "…O" (PLC4D / YMCJD ← PLC4O / YMCJO; 9 bonos) no resolvía y
  `moneda_ticker` la daba por PESOS: USD 51 M pasaban contra el tope en pesos.
  Ahora resuelve (USB / USD, ficha `…O`) y `curves._leg_symbol` arma el
  símbolo con la raíz (`YMCJD`, no `YMCJOD`). Un ticker SIN ficha (acción,
  CEDEAR, ON sin cargar) toma la moneda que informa el broker
  (`instruments.detail().currency`; "EXT" = cable); sin respuesta, pesos como
  siempre. No se adivina por sufijo: `YPFD` y `CARC` son acciones en pesos.

**Sesión y usuarios**
- **La ruta del muro es la del router** (`main._ruta` = `scope["path"]`, también
  en la key de `cache_seq`): en Starlette ≤ 1.0.0 `request.url` se arma con el
  Host crudo y `Host: x/static/` hacía que `auth_guard` viera una ruta pública
  mientras el router servía la privada. Con el Starlette actual no reproduce,
  pero una instalación vieja no lo actualiza sola. Nunca `request.url.path`
  para decidir acceso.
- **Link de reset** (`routes/auth._base_url`): sin `APP_BASE_URL` el Host del
  pedido vale sólo si es ESTA máquina (loopback o su IP de LAN); si no, se arma
  con la IP de LAN y `PORT`. Antes un POST a /forgot con `Host: sitio-ajeno`
  mandaba a la víctima un link válido a ese sitio.
- **`auth_store.json` compartido** (`services/auth.py`): cada instancia lo leía
  una vez y la primera mutación local reescribía el archivo con su copia vieja
  (se perdía un alta, volvía una clave anterior, las sesiones cerradas volvían
  a valer). Firma (mtime + tamaño) del archivo tal como lo leyó / escribió
  este proceso: `_mutar` relee SIEMPRE antes de escribir
  (`_recargar_si_cambio(estricto=True)`; cambiado e ilegible → `AuthError`, no
  se pisa) y los lectores hacen un `stat` cada `_CHECK_S` (3 s) con la
  relectura en un thread (`AUTH_STORE_WATCH=0` apaga sólo eso).

**Feed y camino en vivo**
- **Re-login sobre un cliente candidato** (`PrimaryWS.login`): `_http` /
  `_cookies` se publican recién con login OK. Antes el cliente REST se
  reemplazaba ANTES del POST: un re-login que fallaba por un corte corto
  dejaba el WS verde (cookies viejas) y el REST sin sesión → cada orden salía
  DESCONOCIDA contra el HTML de login hasta que alguien apretaba Reconectar.
  El cliente reemplazado se cierra con 15 s de gracia (un pedido en vuelo
  termina). Un login que el broker RECHAZA conserva la sesión anterior, NO se
  reintenta solo (bloquearía la cuenta) y queda en `stats()["login_rechazado"]`:
  /salud lo avisa ("El broker rechazó el último ingreso automático").
- **`instruments.detail`** (lo espera el libro en cada render): un fallo de
  transporte / sesión no se reintenta por símbolo durante 45 s, un pedido en
  vuelo por (contexto, símbolo) y el render espera a lo sumo 0,5 s. Con el
  REST del broker a 300 ms el libro pasaba de 4 a 305 ms por tick.
- **`_ROW_MEMO`** se valida además por `historico_byma.ref_5d_version()`, que
  ahora es la identidad ACTUAL de la referencia (µs) y no la del último mapa
  armado: el 5D % de Mercado aparece cuando carga la base sin esperar un tick
  de cada bono. Una fila con precio y sin TIR (el cálculo falló) vence a los
  ~2 min en vez de quedar así hasta que el bono opere.
- **Rechazados vencidos** (7 días): quedan en `_vencidos_pendiente` hasta la
  primera pasada conectada dentro de 7–18 h (se sacaban a medianoche, fuera de
  ventana, y no se volvían a pedir con el proceso arriba).
- **`restore()` pone `seq = 0`** por símbolo: con la seq del proceso anterior,
  `/mercado/rows` reenviaba en cada tick todas las filas restauradas que el
  broker no volvía a mandar.
- **Ver un mensaje crudo del broker**: `GET /market/diag?md=<código o
  símbolo>` espía ESE símbolo y devuelve sus últimos 5 `marketData` tal como
  llegaron (`PrimaryWS.espiar`; una comparación de strings por mensaje;
  `?md=-` lo apaga). Es lo que hace falta para decidir lo de la punta vacía.
- Medido A/B (mismos archivos salvo estos, dos corridas alternadas, ms p50 ·
  p95): Curvas por tick 5,2-5,4 · 6,8-8,7 → 4,4-5,5 · 4,9-7,6; Mercado todas
  5,9-6,4 · 8,0-8,6 → 5,6-7,0 · 8,8-9,4; libro 1,6-1,7 · 2,4-2,8 → 1,4-1,7 ·
  2,0-2,6; delta de 30 filas 6,4-7,9 · 9,9-10,3 → 7,2-8,9 · 10,0-10,7. Dentro
  del ruido entre corridas iguales.

**Frontend (`charts.js`, `app.js`)**
- **Gráficos · el gráfico grande tampoco seguía los ticks**: el mismo bug que
  `mk` (flag de zoom prendido desde la creación + `setData(data, false)` que
  no repinta). Mismo criterio: hay zoom si la escala x no cubre los datos; sin
  zoom re-escala, con zoom conserva la ventana y repinta. Un cambio de curva /
  métrica pisado por el refresh en vivo ya no pierde el "recrear"
  (`recrearPend`: el eje decía TIREA con datos de TEM).
- **Mercado · el filtro de la tabla se deshacía con el delta**: `deltaApply`
  reemplaza la fila y el filtro sólo se re-aplicaba en `htmx:afterSwap`. La
  fila nueva hereda `display:none` y se dispara `tables:delta`, que el bloque
  de filtros escucha. El ORDEN no se re-aplica por tick a propósito (movería
  filas bajo el cursor a 1 Hz).
- **`parseAr` (orden por columna) y `num` (flashes)** entienden los sufijos de
  `ar_hum` (k / M / MM / B) y las fechas `DD/MM/AAAA`: antes "1,2M" valía 1,2
  (debajo de "950,0k"), una fecha ordenaba por día del mes y un volumen que
  pasaba de 950,0k a 1,0M flasheaba en rojo.
- **uPlot se destruye** cuando htmx reemplaza su contenedor (`yvCharts.track`
  / `barrer`, después del swap): en YAS quedaba una instancia viva por
  recompute (una por tecla). Si agregás un chart adentro de contenido que se
  swapea, registralo con `yvCharts.track(new uPlot(…), caja)`.
- **Ejes es-AR** (`yvEje.nums` / `yvEje.pcts`, Intl es-AR fijo): coma decimal en
  todos los ejes de tasa y de duration y "Fecha" / "Dur" en las leyendas (decía
  "7.25%" y "Time:"). Un eje nuevo usa `values: yvEje…`.
- Chico: el placeholder "cargando" de Fondos apunta a `#fondos-detalle` /
  `#fondos-tablero` con `innerHTML` (con `outerHTML` el panel llegaba sin
  gráficos); los `.catch` vacíos de Históricos muestran "No se pudo cargar ·
  Reintentar"; Ctrl+K reintenta `/market/codes` si falló; el tooltip de las ★
  escapa código y nota; el cartel "Sin curvas con cotización" del cuadro no
  queda pegado; una pref que el navegador ya tenía y el server no, se sube una
  vez.

**Chico del barrido**: `/escenario` con una caución absurda ya no da 500
(`OverflowError`), el nombre de `macro.csv` se sanea, `series_points` tolera un
rango imposible, el VWAP de la tarjeta de mercado de YAS va × 100 (decía
0,5677 al lado de un último de 56,77) y `/futuros` / `/tasas` no desbordan a
390 px (`.dolar-tbl`).

**Decisiones del desk (10/12)** sobre lo que la revisión dejó abierto:
- **Tenencias sólo para roles con Posiciones o Matriz** (`auth.ve_tenencias`,
  `_TABS_TENENCIAS`): `visible_fondos_for` devuelve `frozenset()` para un rol
  sin ninguna de las dos pestañas, así "Mi posición" del libro / YAS /
  Comparador y los desplegables de Curvas quedan vacíos sin tocar cada
  pantalla. Antes las veía todo usuario con sesión. El libro se cachea por
  usuario y seq: un cambio de pestañas del rol se ve en el tick siguiente.
- **VWAP del add-in en la escala del precio** (`routes/excel._vwap_precio`):
  `snap.vwap()` es efectivo ÷ nominal, que en un bono sale ÷ 100 (0,5677 al
  lado de 56,77). Se decide por el dato (último o cierre ~100 veces arriba del
  cociente → × 100), sin clasificar la especie: una acción queda igual. SÓLO
  en el add-in: la partición de cierres sigue con el cociente crudo (no se
  parte la serie guardada).
- **Reingreso rechazado → se prueba la sesión antes de enviar**
  (`oms._sesion_responde`, `PrimaryWS.login_rechazado`): si la sesión anterior
  contesta `rest/accounts`, la orden sale normal; si no (HTML de login, 4xx,
  sin respuesta en `_SESION_PRUEBA_S` = 4 s), `rechazada_sesion`: no se envía
  y el ticket pide reconectar. Sin reingreso rechazado no se agrega ningún
  pedido al broker. La prueba va ANTES del re-chequeo final de kill / modo /
  contexto (entre ese re-chequeo y el envío no hay ningún await).
- Sigue abierto: el libro conserva la última punta de un lado cuando el broker
  manda ese lado vacío (`_depth_levels` devuelve None a propósito). Falta ver
  un `Md` crudo con un lado vacío (`/market/diag?md=<código>`) antes de
  cambiarlo.

Regresión: `tests/test_auditoria_0912_ordenes.py`,
`tests/test_auditoria_0912_live.py`, `tests/test_auditoria_0912_front.py` +
`tests/auditoria_0912_front_harness.cjs`, `tests/test_excel_salud.py`.

## Forwards · Histórico del forward — punto what-if (22/10)

El punto lleno (naranja) del gráfico es el forward de HOY del par con el
mismo precio que la matriz (último si operó, si no cierre previo de BYMA:
`_rows_for`). Pedido del desk: si en el what-if de la misma pestaña se edita
el precio de alguno de los dos bonos del par, un SEGUNDO punto con el
forward what-if. `#fwd-hist` incluye `#wi-prices` en cada pedido (los
`price_<CODE>` del panel, cuando ya se reveló) y se dispara también con
`change from:#forwards-whatif`; lleva `data-skip-same` (revisión 22/10: el
HTML del histórico es idéntico en la mayoría de los ticks y se re-swapeaba
entero — svg incluido — ~1 vez/s; ahora app.js cancela el swap idéntico, el
panel sigue en tiempo real cuando el par cambia); `forwards_hist_partial` lee los overrides con
el mismo `_price_overrides` del what-if y SÓLO si `corto` o `largo` está
editado re-valúa ese bono (`_fwd_whatif`: misma ficha `calc` y settle que su
fila, como `_whatif_from_rows`; el otro reusa su TIR/Duration; en el
`_row_pool`) → `fh.stats(fwd_whatif=…)` deja `fwd_wi` / `percentil_wi` /
`z_wi`, `fh.chart` lo suma a la escala y devuelve `whatif` (misma x que hoy)
→ anillo celeste `.fc-dot-wi` (relleno del panel, encima del punto de hoy:
si coinciden se ve el anillo alrededor), línea "◯ what-if … · Δ bps"
(`.metric-wi`, en la MISMA línea que el valor: la tarjeta no cambia de alto)
en la tarjeta Fwd hoy y leyenda en el pie. Sin precio editado del par (input
vacío, otro bono, what-if sin revelar) no cambia nada; la key del
`seq_cached` es el query string entero, así que los precios entran solos.
**"Editado" = distinto del precio que MOSTRABA el input** (`_precio_editado`:
`fmt_num(ov, 2) != fmt_num(mostrado, 2)`; `mostrado` = hidden `mkt_<CODE>`
que el what-if deja por fila con el mercado de ESE render, leído con
`_price_overrides(request, "mkt_")`; sin hidden, el `px_calc` vivo de la
fila): el what-if pre-carga cada input con el mercado a 2 decimales y a
partir del primer `change` TODOS viajan con valor — antes una sola edición
dejaba las 22 filas `wi-edited` y re-valuadas al precio redondeado (y así
quedaban al borrarla) —, y comparar contra el mercado VIVO tampoco sirve: el
panel no se redibuja por tick y un input sin tocar "difería" apenas operaba
el bono (anillo con Δ de pocos bps sin haber editado). `_whatif_from_rows` y
`_fwd_whatif` usan la misma regla. Regresión:
`test_forwards_hist.test_chart_y_stats_con_what_if`,
`test_forwards_hist_punto_what_if_solo_con_precio_editado`,
`test_precio_editado_es_distinto_del_que_mostraba_el_input`.

## Noticias — marquesina (09/10)

`services/news.py` (stdlib, thread daemon cada 120 s, NUNCA en un request).
El desk veía sólo Ámbito y Bloomberg Línea: los CDN de Infobae / Cronista
devolvían 403 al User-Agent "raro" y las rutas de RSS cambian. Ahora: UA de
navegador real; por fuente una lista de URLs alternativas (la primera que
responde queda fija) y backoff exponencial (2 → 16 ciclos) para la que no
responde; **GET condicional** (`If-None-Match` / `If-Modified-Since` → 304 =
cero bytes y se conserva el último lote de esa fuente) + `Accept-Encoding:
gzip` + tope `_MAX_BYTES`; fuentes AR (Ámbito, Cronista, Infobae, Bloomberg
Línea, La Nación, Clarín, iProfesional, Perfil, Página/12), **Google News**
(una búsqueda del mercado local, `when:1d`, UN pedido que agrega Reuters /
Bloomberg / etc.; la fuente real sale de `<source>` y el título pierde el
" - Fuente") y CNBC / MarketWatch al final (Yahoo Finance salió el 15/12: sus
RSS generales dan 404 desde octubre). La lista se arma
por **round-robin** entre fuentes (variedad en la marquesina) con dedup por
título; `items()` da 30. `status()` = por fuente: status / URL / ítems /
bytes / fallos (tarjeta "Noticias (RSS)" en /admin · Salud) y el log deja
una línea cuando cambia el estado de alguna fuente. Marquesina: la duración
de la animación es `max(90, 6 × titulares)` s (antes 90 s fijos: con más
fuentes corría más rápido; el desk la quería más lenta). Las URLs no se
pueden verificar desde el sandbox (el proxy corta todo salvo GitHub/PyPI):
las que no respondan en la máquina del desk se ven en /admin y se corrigen
en `_FEEDS`. Regresión: `tests/test_news.py`.

## Matriz de tenencias — vistas (09/10)

`routes/posiciones._matriz_ctx(view)`: `vn` (nominales), `pct` (% sobre PN,
1 decimal) y `vnpct` = **VN y %** en la misma celda, texto plano
"772.000.000 5,0%" (sin PN del fondo queda sólo el VN; sin tenencia, vacía) —
pedido del desk para leer tamaño y peso de un vistazo. El ancho de columna
sale del texto más largo, así que esa vista ensancha las columnas; el HTML
va al mismo `_MATRIZ_CACHE` por (generación, vista, visibles). Un
test que pisa `positions._cache` a mano tiene que vaciar ese cache (es
orden-dependiente si no). Regresión: `test_posiciones_carteras.test_http_matriz_markup_compacto`.

## Score de crédito — de dónde sale y cómo se actualiza (21/12)

El desk preguntó cómo se actualizaba (nadie se acordaba). El puntaje NO se
calcula en la app: la pestaña Créditos lee `credit_scores.json` (carpeta de la
app, fuera de git) con el legacy `OMScredit`, una sola vez por proceso
(`services/credito._ensure`; no hay recarga: cerrar y volver a abrir).

- **Cadena**: descarga de balances (Economatica, en pesos) → libro con
  fórmulas de research, que los pasa a dólares → se pega EN VALORES en
  `Corporativos Argentina - USD - Valores.xlsm` (una hoja por empresa; `T7` =
  fecha del último balance) → su hoja `Resumen` lee direcciones fijas de cada
  hoja → `Output (2)` arma el puntaje → `python export_credit_scores.py` →
  `credit_scores.json`. La ruta del libro está en `_find_excel`.
- **La metodología (cortes y pesos) vive en el libro y es propietaria: no se
  copia al repo**, que es público. Tampoco números de emisores en los tests.
- **`export_credit_scores.py` dice qué entró** (`leer` → `informe` →
  `texto_informe`): emisores por balance y cuántos trimestres le faltan a cada
  uno (`trimestres_atraso`: un balance cuenta como disponible a los
  `GRACIA_DIAS` = 75 del cierre; sirve también para ejercicios que no cierran
  en diciembre), filas salteadas con el motivo (la compañía no está en
  `Resumen`, sin ticker), emisores sin puntaje, tickers repetidos y los
  cambios contra el JSON anterior (balance más nuevo o MÁS viejo, puntaje que
  cambió, altas y bajas; si no cambió nada sugiere mirar si el Excel se
  guardó). `--revisar` no escribe, `--detalle` no recorta las listas,
  `--salida` y la ruta del libro como argumento.
- **Nunca pisa el JSON con una lista vacía** (libro guardado sin valores
  calculados: código 1 y el JSON anterior queda) y un libro sin la hoja
  `Output (2)` se dice en palabras (el de tenencias por emisor, «Análisis
  Corporativos», no es la fuente). Escritura atómica (temporal + `replace`).
- El formato del JSON no cambió: contra una copia de la hoja real, byte a
  byte igual al del exportador anterior.
- Regresión: `tests/test_export_credit_scores.py` (libros sintéticos).

## Seguridad — invariantes (no regresar sin querer)

La app cursa órdenes reales y se comparte en el equipo, así que estos
controles son load-bearing. Tests en `tests/test_seguridad.py` +
`tests/test_auth.py`.

- **Gating por subárbol de superficies sensibles**: `auth._TAB_PREFIX_GATED`
  gatea TODO el subárbol (no sólo la página exacta) de `/ordenes`,
  `/posiciones` y `/matriz` — los partials de datos (`…/table`, `…/targets`)
  filtran tenencias reales del desk. El modelo general sigue siendo
  página-exacta (partials compartidos como `/dolares/rail` no se atan a su
  prefijo); si agregás una pestaña con data confidencial y sub-endpoints
  propios, sumala acá.
- **Fondos visibles por usuario** (`auth.visible_fondos` / campo `fondos` del
  store; editor en /admin): filtro fino ADENTRO de las pestañas con
  tenencias. None = todos (default); lista = allowlist de `cod_fondo` (un
  fondo nuevo NO se muestra a un restringido hasta tildarlo). Los fondos
  Galileo son fondos Delta comunes desde el 17/11 (ya no hay namespace
  `GALILEO_OFFSET`: un código 10000 + n viejo en una allowlist no matchea
  nada). Se aplica
  SERVER-SIDE en `services.positions` (param `visibles`) y entra por
  `auth.visible_fondos_for(request)` en Posiciones/Matriz (páginas y
  partials, robusto a `?fondo=` a mano) y en los desplegables de tenencia
  (`position_for`) de YAS / Comparador / Curvas, recalculando totales sobre
  lo visible. Si agregás una vista nueva que muestre tenencias por fondo,
  pasale `visibles` — nunca filtres en el template.
- **Middleware `_SecurityMiddleware`** (el más externo, ASGI puro en
  `main.create_app`): agrega `X-Frame-Options: DENY`, CSP con
  `frame-ancestors 'none'`/`object-src 'none'`/`base-uri 'self'`, `nosniff`,
  `Referrer-Policy`, y **rechaza POST/PUT/PATCH/DELETE cross-site** por
  Origin/Referer (defensa CSRF además de `SameSite=Lax`). `/excel/*` está
  EXENTO (corre en el iframe/webview de Office; auth por token, no cookie).
  La CSP deja `script-src`/`style-src` con `unsafe-inline`+`unsafe-eval`
  porque Alpine evalúa con `Function()` y hay inline en los templates — no lo
  quites o rompés Alpine.
- **Guard de arranque**: `create_app` se niega a levantar si
  `AUTH_ENABLED=0` (sin muro, todo request = superuser) con `APP_HOST` no
  loopback (host expuesto). Dev local (auth off + 127.0.0.1) y Tailscale con
  muro puesto arrancan normal.
- **Parser ad-hoc** (`adhoc._eval_node`): whitelist AST (rechaza Name/Call/
  Attribute/…). `Mult` está acotado (`_MAX_SEQ_LEN`) para que `[0]*9e8` no
  reviente memoria, y `parse_ficha` corre en el threadpool (texto arbitrario
  del usuario, no bloquear el event loop).
- **Manifest de Excel** (`excel._safe_manifest_base`): `?base=` se valida
  contra una allowlist de hosts (loopback / IP LAN / `app_base_url` / host de
  descarga) y se RECONSTRUYE desde componentes parseados — no se interpola
  texto crudo en el XML (evita apuntar el add-in de un colega a un host
  atacante que capture el token).
- **`/conexion`**: la allowlist de hosts para no-superuser es la barrera
  anti-harvesting (el login MANDA la clave al host elegido). Mantené el
  match exacto de URL normalizada; la URL libre es superuser-only.
  **Reconexión**: se loguea un cliente CANDIDATO y recién con login OK se
  para el actual y se publica (`primary_ws.set_ws_client`, bajo
  `conexion._swap_lock`); un login fallido no toca la conexión de la mesa.
  Cada swap sube `primary_ws.context_version()`: los tickets la guardan
  (`ctx_version`, también en CADA hija de una multiorden) y `oms.place` la
  re-chequea al entrar Y justo antes de transmitir (después del audit / del
  resolve del instrumento) — un swap en el medio da `rechazada_contexto`; los
  caches de comitentes e instrumentos la llevan en la key.
- **Estados de orden** (`oms.place`): sólo `status == "OK"` + `order.clientId`
  es ENVIADA; un JSON de rechazo es `live_rechazo_broker` (RECHAZADA (broker));
  un timeout/corte DESPUÉS de mandar, un HTTP 5xx o un cuerpo vacío/no-JSON
  (`primary_ws.BrokerHTTPError` ≥ 500 / `BrokerRespuestaInvalida`) es
  `live_desconocida` (DESCONOCIDA: la orden PUDO entrar — no reenviar a
  ciegas). ConnectError / 4xx = nunca se procesó = ERROR. La reconciliación
  (`_reconciliar_desconocida`) sólo afirma lo que la evidencia permite:
  consulta `rest/order/all` (lista completa del día) y `actives`; una orden con
  los mismos términos cuenta como ESTE intento sólo si su `transactTime` es
  posterior a `enviada_ts` (margen 5 s) → `live_estado`; igual pero sin hora →
  `live_desconocida_posible` (sigue DESCONOCIDA, con el id); no está en la lista
  COMPLETA → `live_desconocida_sin_rastro` ("NO ENTRÓ"); si `all` no respondió
  → `live_desconocida_no_verificable` (DESCONOCIDA). `oms.cancel`: OK =
  "CANCEL ACEPTADA" (el estado final lo confirma el seguimiento), JSON de
  rechazo = "CANCEL RECHAZADA" (la orden sigue viva), excepción = "CANCEL
  ERROR" — nunca CANCELADA sin confirmación del broker.
- **Versión de sesión** (`auth.session_version`, campo `sv` del usuario): la
  cookie la lleva y el middleware la compara en cada request (~1 µs). Sube con
  cambio/reset de clave y con "cerrar sesiones" en /admin → las cookies
  anteriores dejan de autenticar. El token de Excel es independiente.
  `auth.reset_with_token` valida y cambia bajo el mismo lock (token de un uso
  aun con dos POST simultáneos). **uid de cuenta** (`auth.session_uid`, campo
  `uid`; `ensure_bootstrapped` lo completa en registros viejos): también viaja
  en la cookie y se compara — borrar y recrear un usuario con el mismo nombre
  es otra cuenta y las cookies del anterior no entran; cookies sin `uid` se
  rechazan. El login captura `sv`/`uid` ANTES de verificar la clave y rechaza si
  cambiaron durante la verificación (un reset simultáneo no regala la versión
  nueva a una verificación contra la clave vieja).
- **Single-flight async** (`cache.AsyncSingleFlight`): N requests con la
  MISMA key fría comparten UN Future en el event loop (un solo worker calcula,
  los demás hacen `await` sin ocupar el pool; `shield` contra la cancelación
  de un request). Lo usan YAS (`routes/yas._INFLIGHT`), Escenario y Total
  Return (`_vuelo`) ANTES de mandar al `_row_pool` — antes 8 pedidos
  idénticos dormían sobre el compute-lock adentro del pool y dejaban sin
  worker al libro/Mercado. Sólo se comparte el cálculo; tenencias y permisos
  siguen por request. `LockedTTLCache` cuenta productor + esperadores por
  lock (`_compute_locks[key] = [lock, usuarios]`): la poda nunca descarta un
  lock en uso. `curves._rows_en_seq` valida su cache por seq del feed Y
  `pricing.indices_token()` (huella de A3500/CER/UVA/TAMAR/BADLAR +
  proyecciones), y la huella entra en el `order` hash del delta: un refresh de
  índices sin tick re-arma las filas y fuerza `X-Full` en el cliente.
- **Eficiencia (auditoría 17/09)**: `rentafija.calcula_intereses_corridos(
  …, _flujos_generados=True)` reutiliza los cashflows que `calcula_tirea` /
  `calcula_precio` acaban de generar (una valuación = 1 `generate_cashflows`,
  antes 2; default False = comportamiento legacy). `excel._snapshot_bytes`
  tiene un lock por key (un build por ventana) y `?codes=` hace lookup
  directo. `oms.kill_switch_async` / `set_live_async`: flag inmediato + audit
  en el executor (los handlers async NO llaman al `audit` síncrono).
  `/historicos/data` convierte cada fecha una vez, arma en el pool y memoiza
  el JSON por versión de la carga. Frontend: `app.js` sondea con UN request en
  vuelo, plazo total (`fetchTexto`) y backoff; el delta libera `deltaBusy`
  siempre (plazo 8 s → swap completo); `charts.js` descarta respuestas de una
  selección anterior (contador de generación). Regresiones en
  `tests/test_auditoria_eficiencia.py` + `tests/live_engine_harness.cjs`.
- **Readiness**: `/readyz` = 200/503 (universo cargado) y `/healthz` lleva
  `ready`; `deploy/deploy.ps1` espera `ready` y chequea `$LASTEXITCODE` de
  git/pip/nssm (un paso fallido aborta sin reiniciar el servicio).
- **Puente TLS del add-in** (`services/tls_bridge.py`): listener https
  (default `127.0.0.1:8443`) que proxya al uvicorn http local — Office exige
  https para el runtime de funciones custom. PISA `X-Forwarded-*` del cliente
  (nadie inyecta scheme/IP) y fuerza `Connection: close` (1 request por
  conexión → no parsea framing de respuestas). Certs estilo mkcert en
  `certs/` (gitignored) vía `backend/tools/https_local.py`; la clave de la CA
  no sale de la máquina (`/excel/ca.crt` sirve SOLO el certificado público).
  `/excel/v1/beacon` es público a propósito (diagnóstico del runtime headless:
  reporta cuando el token falta) — no devuelve datos, sólo loguea sanitizado
  con throttle. `/excel/crl` también es público: es el punto de distribución
  de CRL que llevan los certs del puente (schannel lo baja sin cookies; sin
  él, máquinas con política estricta cortan el handshake con
  `CRYPT_E_NO_REVOCATION_CHECK`) — sirve una CRL vacía firmada por la CA
  local, no expone datos.

## YAS — layout y estados (rediseño 30/10)

**El formulario cambió el 16/12** (sin selector de modo: celdas editables; ver
la sección siguiente). De acá siguen valiendo el orden de la pantalla, la
ficha, los estados y el énfasis de las tarjetas; `value_raw` y los 4 decimales
aplican a la celda de precio.

Pedido del desk (capturas del 30/10): pantalla compacta tipo "Instrumentos"
del broker, ficha visible sin precio, resaltar el RESULTADO, precio de call.
Mockup aprobado antes de tocar código. Todo reutiliza lo que ya había: el
recompute es el mismo `compute_metrics` + `ticket_rows` con single-flight;
la ficha sale de `bond_meta` (memoizado); sin endpoints de cálculo nuevos ni
dependencias. Medido warm (uvicorn, loopback): `/yas/recompute` p50 7,7 ·
p95 9,7 ms; vacío 2,5; `/yas/ficha` 2,0; `/yas/market` 1,9; `/yas` 5,0.

- **Orden**: form (una fila; los custom a la derecha, su segunda fila sólo
  con un toggle prendido) → **Ficha del instrumento** (`partials/yas_ficha.html`,
  `GET /yas/ficha?code&plazo`, `#yas-ficha` con `data-skip-same`; se pide
  SÓLO al cambiar bono o plazo — el strip viejo `yas_header.html` iba por
  OOB en CADA tecleo y ya no existe) → panel de mercado → resultados
  (`#yas-result`) → TR puntual → histórico. La ficha: código, nombre, chips
  (clasificación / industria / moneda y pata / tipo de tasa + cupón / quote /
  calificación / `Callable`), `kv-grid` de 12 datos (vencimiento, emisión,
  moneda, cupón `cupon_label`, frecuencia, base + devengamiento, amortización
  con `amort_cuotas` / `amort_desde`, quote, ajuste, legislación, liquidación
  del plazo, rescate). Campos nuevos de `bond_meta`: `convencion_devengamiento`,
  `cupon_label`, `amort_cuotas`, `amort_desde`, `tipo_call`, `fecha_call`,
  `call_rows`.
- **Rescate anticipado** (`call-box`, sólo si `callable` / `call_rows` /
  `tipo_call` / `fecha_call`): el cronograma de `Precio Call` TAL COMO está
  cargado (`pricing._call_rows`: dict ventana → fracción × 100 = % VN, texto
  tal cual —"rescate con prima compensatoria"—; un número solo → una fila).
  NO se derivan fechas desde la emisión (las claves `mX` de TSC4C no cuadran
  con el texto del prospecto: m84 daría 2032 y el prospecto dice 2030) ni se
  asume 100; sin precio → "No disponible en la ficha". `tipo_call` con
  "put" → "del tenedor (put)". Los `Comentarios` del prospecto no llegan al
  `Bono` (rentafija no los guarda) y por decisión del desk no se tocó
  rentafija para traerlos.
- **Estados** (`estado` en `yas_result.html`): `vacio` (valor en blanco) y
  `invalido` (no parsea) → `.empty-state` neutro, sin `alert-error`, sin
  tarjetas ni ticket, nunca números del valor anterior; el aviso va PEGADO
  al campo por OOB (`#yas-value-hint`, clases `is-empty` / `is-invalid`; el
  `:has()` del CSS pinta el input). `ok` → métricas + ticket + cashflows +
  ubicación en la curva (igual que antes: `[data-locate]` + charts.js). TR
  sin valor → `tr.vacio` (texto gris, no rojo). Sin cotización se calcula
  igual con un valor manual.
- **Énfasis**: lo INGRESADO sólo cambia la letra (`.metric.is-input`, celeste,
  tag `ingresado`); el RESULTADO lleva fondo ámbar (`.metric.is-result`, tag
  `resultado`): modo precio → TIREA y TNA; modo tir / tna / margen → el
  precio. Mismo criterio en el ticket (`td.in` / `tr.res` / `tr.in-row`). Las
  clases se deciden por `mode` en el template: cero lógica en el server. El
  Last del panel de mercado lleva `en uso` cuando la ficha valúa a ese precio
  (`/yas/market` recibe `mode` / `value` / `value_raw`).
- **Formato y precisión**: el input muestra hasta 4 decimales
  (`yas._fmt_input`, Alpine `fmtInput`); el crudo del autofill viaja en el
  hidden `value_raw` y `_valor_efectivo` lo usa mientras coincida con el
  input a 4 decimales (Alpine lo vacía con `@input`: lo tipeado manda).
  `/market/snapshot/{code}` devuelve `last_native` (`market_last_native`:
  AL30 / GD30 en pesos ÷ FX) y el autofill lo usa — antes precargaba el last
  crudo en pesos sobre la ficha en dólares al cambiar de bono. Las tarjetas
  secundarias van en % VN (val. técnico 101,5694; int. corridos 1,5694), el
  ticket completo de siempre queda en un `<details>` (nada se pierde).
- **Ubicación en la curva con referencia** (13/11): el widget `[data-locate]`
  (YAS y Comparador, `charts.js`) etiqueta cada punto de la curva con su
  código en gris tenue (anti-superposición 26×11 px como Gráficos; el bono
  resaltado primero y en su color) y al pasar el mouse muestra un tooltip
  código · TIR · duration (`.locate-tip`, mismo anti-clip que Gráficos). Los
  códigos salen del `codes` que `/graficos/data` ya mandaba alineado a `xs`
  (se splicean junto con ars/usd al intercalar los resaltados): cero
  requests ni cálculo nuevos. Regresión: `tests/test_locate.py` +
  `tests/locate_harness.cjs` (uPlot falso: etiquetas y tooltip).
- Regresión: `tests/test_yas_layout.py`.

## YAS — calculadora de celdas editables (16/12)

Pedido del desk con la calculadora de 1816 de referencia: sacar el selector
de modo y poder escribir en cualquier celda (precio o tasa) con las demás
recalculándose; cambiar el CER / UVA / dólar con que se valúa; que el ticket
o el monto a gastar den al centavo; y la paridad como dato de entrada.

- **Pantalla** (`yas.html`, bloque `.calc` adentro del form, tres recuadros de
  alto fijo): **Valores para la valuación** (UNA celda `data-val`: CER / UVA
  de la liquidación, dólar A3500 o TAMAR / BADLAR según la ficha; apagada si
  el bono no ajusta), **Datos de operación** (seis celdas `data-cell`:
  `dirty` · `clean` · `paridad` · `tir` · `tna` · `margen`; `ryas.CELDAS`) y
  **Simulación de operación** (nominales ↔ importe, principal e interés
  corrido). La ÚLTIMA celda que tocó el usuario manda (`drv`, tag
  «ingresado»): viaja como `mode` + `value` (+ `value_raw`, el crudo del
  autofill, sólo en celdas de precio). Ya no hay tildes «TC custom» /
  «TAMAR/BADLAR custom»: escribir encima del valor de valuación ES el
  override (`ov(param)` llena `fx_override` / `idx_override` /
  `bench_override` sólo si el usuario lo tocó; «↺ volver al de la app»).
- **Pedido**: el form se dispara con el evento propio `yas-calc`
  (`hx-trigger="yas-calc, load"`), que manda Alpine con `calc(ms)` después
  del `$nextTick` (los campos ocultos ya tienen el estado nuevo): 90 ms al
  tipear en una celda, 150 en simulación / valuación, 0 con Enter, selects y
  tildes. htmx encola el último (un pedido a la vez). El panel de mercado y
  el Total return siguen a `yas-calc` con respiro (400 / 600 ms).
- **Respuesta**: `yas_result.html` trae `<script type="application/json"
  id="yas-cells">` (`routes/yas._cells`): `c` (texto es-AR de cada celda, 4
  decimales), `val` (bloque de valuación: `kind` / `param` / `titulo` / `txt`
  / `sub` / `custom` / `editable`), `sim` (nominales, importe, principal,
  interés, nota), `eco`, `tna_label`, `has_margen`, `index`, `quote`,
  `moneda`, `estado`. `aplicar(j)` NUNCA pisa lo que el usuario escribe: la
  celda que manda, el lado de la simulación que manda y el valor de valuación
  a mano quedan como los tipeó. **Eco** (`_eco` / `_canon` → `prolijar()`): lo
  tipeado vuelve con separador de miles y todos sus decimales (82500 →
  82.500; vuelve a parsear al mismo número) y la celda se reescribe sólo si
  sigue diciendo lo que el server recibió y NO tiene el foco. Una tasa fuera
  de escala (más de ±1.000.000 %: un precio por 1 VN en una ficha por 100)
  deja la celda vacía (`_pct_txt`).
- **Contrato**: con `u=pct` las tasas y la paridad viajan en % (43,45) y se
  dividen por 100 en `Decimal` (`_entrada`: 0,4345 exacto); sin `u` el
  contrato de siempre no cambió (modos `precio` / `tir` / `tna` / `margen`,
  tasas en decimal: Nueva especie, que conserva su selector, y cualquier
  pedido viejo). `/yas/tr` igual (con `u=pct` la tasa de salida va en %).
  `/market/snapshot/{code}` suma `quote` (CLEAN / DIRTY) y el autofill pone
  el último en la celda de la convención de la ficha.
- **Motor** (`pricing.compute_metrics`): modos nuevos `dirty` (precio sucio
  por 100 VN original, cotice como cotice la ficha), `clean` (% del residual,
  sin corridos) y `paridad` (fracción; precio = paridad × valor técnico). El
  `precio` de siempre es la cotización de la ficha. Intereses corridos,
  residual y valor técnico salen de los flujos ya generados (memo): cuestan lo
  mismo que el modo precio. Ida y vuelta contra la TIR en los 528 bonos que
  valúan: peor diferencia relativa de precio 9,9e-15.
- **Valores de valuación** (`pricing._aplicar_overrides`, ÚNICO punto: lo
  usan `compute_metrics`, `tr_puntual` y `contexto_valuacion`): dólar
  (`fx_override` → `_a3500_override`), TAMAR / BADLAR (`bench_override`) y,
  nuevo, **CER / UVA de la liquidación** (`idx_override` → `_indice_override`
  sobre la copia; `rentafija.generate_cashflows` lo lee: en CER reemplaza el
  índice de los cupones cuya fecha todavía no está publicada, en UVA el de la
  liquidación; sin el atributo, idéntico a siempre). +1 % de índice = +1 % de
  precio y de valor técnico a la misma TIR (salvo en las ~10 ruedas antes de
  un pago: ver «Revisión del 17/12»). Sólo fichas CER / UVA a secas: las
  PROYECTADO (patas `j`) no son editables acá (se cambian en Proyecciones) y
  el A3500 sólo en fichas `A3500`. Con cualquier override no hay memo de
  flujos (la copia queda mutada). `index_applied` suma `editable` / `param` /
  `custom` / `auto` (lo que usaría la app) / `auto_estimado`.
  `contexto_valuacion(code, settle, …)` = lo que la ficha sabe SIN precio
  (índice, corridos, valor técnico, convención): pinta el bloque en el estado
  vacío (~60 µs con memo).
- **CER sin dato para la liquidación** (la serie del BCRA quedó atrás):
  rentafija tira `KeyError: datetime.date(…)`. La pantalla lo dice en palabras
  (`_error_legible`: «Falta el CER del DD/MM/AAAA…») y deja el bloque de
  valuación editable aunque la ficha no valúe (`_val_de_meta`): con el CER a
  mano el bono valúa igual. La referencia que muestra es el proyectado.
- **Ticket al centavo** (`pricing.ticket_rows(metrics, nominales,
  importe=None)`): cuentas en `Decimal` sobre `repr(round(x, 12))`, redondeo
  comercial (medio centavo para arriba: 50 VN a 70,63 son 35,32, el float
  daba 35,31). Monto = VN × precio sucio por 1 VN; interés = VN × corridos;
  **principal = monto − interés**, así las tres líneas suman exacto. Con
  `importe` (form `sim=importe`): VN = el mayor ENTERO de nominales que entra,
  más `importe_objetivo` y `resto`. El add-in de Excel usa la misma función:
  sus montos también quedan al centavo.
- **Contra 1816** (captura del desk: SNEAO, liq. 17/12/2026, A3 spot 1.622,
  precio 82.500): importe 825.000.000,00 · principal 777.859.791,78 · interés
  corrido 47.140.208,22 · clean 91.512,92 · paridad 57,86 % · duración 1,84,
  todo igual. La TEA da 43,43 % contra 43,45 % (TNA 37,74 / 37,76) por la
  FICHA: 1816 devenga los dos últimos cupones hasta el día hábil de pago
  (15/01/2029 y 16/07/2029) y `especies.py` los tiene en la fecha nominal
  (14/01 y 14/07); con los flujos de 1816 nuestra TIR da 43,446 %. Avisado al
  desk, sin tocar la ficha. La «Duración mod.» de 1816 (1,54) es D / (1 +
  TNA/2); la nuestra es D / (1 + TIREA), por la decisión del 04/12.
- Queda afuera: operar un hard-dollar en pesos desde la simulación (el
  «Moneda» / «Tipo de cambio implícito» de 1816: convertir por CCL / MEP) y
  exponer los modos nuevos en el add-in.
- **Revisión del 17/12** (independiente, cada caso reproducido antes de
  tocar): (1) un nominal o importe absurdo (1e30) tiraba
  `decimal.InvalidOperation` → 500 en YAS y en el add-in: `_centavos` devuelve
  None y la simulación dice «Cantidad fuera de escala.»; `_eco` no reescribe
  números de más de 1e15. (2) **Valores de valuación que no valen**
  (`ryas._override`: dólar y CER / UVA tienen que ser > 0, la tasa ≥ 0, y
  tiene que ser un número): NO se aplican y se avisa — `val.rechazado` + «No
  vale (…). Se usa X.»; el cliente conserva el texto para corregirlo, saca la
  marca «a mano» y lo pinta en rojo. Antes el dólar en 0 daba precio cero, el
  índice en 0 se ignoraba en silencio y la pantalla seguía diciendo «a mano».
  `_aplicar_overrides` tampoco aplica un dólar no positivo; `/yas/tr` usa la
  misma regla. (3) Un error de cálculo (precio 0 o negativo) ya no vacía el
  bloque de valuación: el camino de error también pide `contexto_valuacion`.
  (4) **Sin cantidad válida no se inventa un millón**: en el contrato de
  celdas, nominales vacíos / 0 / negativos / texto, o un importe que no vale,
  dejan la simulación vacía (`nominales` es `Form("")`; el contrato de siempre
  conserva su 1.000.000). (5) **Índice a mano cerca de un pago**: en las ~10
  ruedas antes de un pago el próximo cupón de un CER / UVA ya tiene su índice
  publicado y rentafija ajusta con ÉSE los corridos y el valor técnico: el
  valor a mano no los toca y el precio se mueve menos que el índice.
  `index_applied` lo marca (`prox_publicado`, sólo con valor a mano) y el
  bloque lo dice. (6) Al cambiar de bono las celdas se vacían en el acto y lo
  que se tipee mientras llega el precio no se pisa (`_ed`: el autofill no
  escribe si hubo una edición en el medio).
- Medido (uvicorn con ticks, 100 llamadas, ms avg · p50 · p95 · p99):
  `/yas/recompute` SNEAO precio dirty con valor nuevo 4,6 · 4,5 · 5,6 · 7,9;
  TIREA 3,4 · 3,3 · 4,1 · 4,7; paridad 5,0 · 4,8 · 7,3 · 8,7; clean 6,1 · 5,8
  · 9,9 · 11,9; con dólar a mano (sin memo) 8,6 · 8,6 · 10,9 · 13,8; importe
  a gastar 6,6 · 6,3 · 9,3 · 10,0; vacío 2,7 · 2,9 · 4,2 · 4,4; el contrato
  viejo en el mismo server 5,7 · 5,8 · 7,9 · 8,5. GD46C dirty 7,9 · 6,5 · 10,4
  · 12,9 (contrato viejo 6,9 · 6,6 · 8,4 · 13,2). `/yas` 2,0 · 2,0 · 2,2 ·
  2,5; `/yas/tr` 6,8 · 6,6 · 8,1 · 8,8.
- Regresión: `tests/test_yas_celdas.py` (modos, índice a mano, ticket al
  centavo, el caso de 1816 con la serie del A3500 cortada al día de la
  captura, contrato HTTP) + `tests/yas_celdas_harness.cjs` (la lógica del
  formulario en Node con las respuestas reales del server). Un test que
  reemplace una serie de `rentafija.inputs` vacía `pricing._index_val_cache` y
  `pricing._flujos_cache` (si no, el cálculo siguiente sale del memo).

## YAS — índice aplicado e índice inicial (CER / UVA, 19/11)

NZC3O contra 1816: mismos intereses y amortización, ajuste distinto. 1816 usa
el UVA SIN lag (emisión 11/05/2026 = 1.931,64, cada pago el de su fecha,
valuación el de la liquidación) y la ficha tiene lag -5 / -5 ("default casa",
el propio comentario dice "no confirmado"): la valuación tomaba el UVA de 5
ruedas antes de la liquidación → precio 0,47 % abajo (= cociente de los dos
UVA). El card "UVA aplicable" mostraba el ÚLTIMO publicado, no el que usaba
el cashflow. Ahora `pricing.index_applied` (CER y UVA, también las patas
PROYECTADO) devuelve el índice de la liquidación con el lag de la ficha
(`_indice_de_liquidacion`: misma búsqueda que `generate_cashflows`; `value`
/ `fecha` / `lag`, el último publicado queda en `ultimo` / `ultimo_fecha`
para el tooltip) y el INICIAL (`base` / `base_fecha` / `base_label` /
`base_lag`, de `ajuste_base` + `fecha_uva_base` / `fecha_cer_base` que deja
rentafija); `yas_metrics.html` pinta la tarjeta "UVA inicial" al lado. Costo
cero (lookups). **Lag 0 y liquidación 24 hs** (el desk pasó NZC3O / NZC3Oj
a lag 0 / 0): el BCRA publica hasta HOY y `indices.main()` corta la serie
observada ahí, así que el UVA de la liquidación todavía no está y la rama
"UVA" de `rentafija.generate_cashflows` tiraba KeyError. Ahora, si esa fecha
no está en `inputs['UVA']`, usa `rentafija.uva_sin_publicar(fecha)` = último
UVA publicado × CER(fecha) / CER(esa fecha) con `cer_proyectado`, a 2
decimales: NZC3O liq. 20/11 con el 18/11 publicado (2.201,98) → 2.205,18,
1816 2.205,17. NO el último publicado a secas (0,07 % menos por día sin
publicar: fue la primera idea del desk y la descartó el dato de 1816) ni
`uva_proyectado` (CER × 2,5217: 0,07 % abajo y un salto en el empalme).
Deja `fecha_ajuste_liquidacion` / `ajuste_liquidacion` en la copia y el card
muestra ESE valor con "estimado" (`index_applied["estimado"]`, CSS
`.metric-sub .warn-txt`); con la fecha publicada es el valor de siempre.
Ojo: la serie de UVA del BCRA repite el valor algunos domingos / lunes y
después de feriados (11/05 = 09/05; 06–11/11 planos) y 1816 usa esos mismos
valores; la estimación no imita eso, así que una liquidación de lunes puede
quedar 1-2 días de CER arriba. Si la API devolviera fechas FUTURAS (el BCRA
conoce CER / UVA hasta el 6 del mes siguiente), lo exacto es pedirlas en
`indices.py` (hoy pide y corta en `hoy`): sin verificar, el sandbox no llega
a api.bcra.gob.ar. Medido `/yas/recompute` NZC3O (avg · p50 · p95 · p99 ms): warm 4,8
· 4,6 · 5,8 · 6,6; valor nuevo por llamada 4,7 · 4,6 · 5,7 · 6,9. Regresión: `tests/test_indice_inicial_y_lag.py`.

## Revisión 18/12 — precisión y eficiencia

Pedido del desk: una revisión de eficiencia y de precisión. Método: dos
revisiones independientes (precisión del cálculo y camino en vivo), cada
hallazgo reproducido con números antes de tocar el código, más la suite y el
`bench_tick` antes / después. Lo que quedó como invariante:

**Liquidación: una rueda sin liquidación** (`dias_habiles.liquidacion`).
El 24/12/2026 BYMA opera pero no liquida (y el 31/12 no hay rueda): lo del
miércoles 23/12 a 24 hs liquida el lunes 28/12, no el 24. `_sin_liquidacion`
= {fecha ISO: motivo}; `liquidacion(fecha, n)` = n ruedas hábiles y, si cae en
una de esas fechas, la siguiente; `sin_liquidacion(fecha)` da el motivo. El
24/12 SIGUE siendo día hábil (hay rueda, se guarda el cierre, cuenta para los
lags de índices y para las fechas de pago). **Toda fecha de liquidación sale
de `dias_habiles.liquidacion`** (`pricing.settlement_date_str`, el default de
`rentafija` sin fecha, `total_return.settle_str`, `historico_writer._settle_24hs`,
`salud._cer_margen`, `hoy.linea_hoy`, el overnight de `cauciones`): nunca
`n_dias_laborales(hoy, 1)` a secas para liquidar. Con la liquidación un día
hábil antes, el 23/12 las curvas cortas se corrían: LECAP mediana −115 bps
(T15E7 32,00 % contra 25,50 %), TAMAR −63, corporativos tasa fija −153, CER
−17, bonares −4, globales −2. La línea «hoy» de Inicio avisa «El DD/MM no se
liquida». Un año nuevo se carga en `_sin_liquidacion` cuando BYMA publica el
calendario (el dato de 2026 salió de dos búsquedas web: el sitio de BYMA no se
alcanza desde el sandbox; si el desk lo desmiente, es borrar UNA línea).
Regresión: `tests/test_liquidacion_sin_rueda.py`.

**El precio de mercado entra exacto** (`pricing._market_key`, 4 decimales).
Curvas / Mercado / Inicio / el histórico valuaban con el precio redondeado a 2
decimales (la key del cache hacía de valor). Peor caso medido sobre 436 bonos
(medio centavo de precio): TIREA mediana ±0,3 bps, p90 1,8, p99 10,6 y máximo
64,6 (un bono a una semana del vencimiento); LECAP corta ±6 bps; 92 bonos con
más de 1 bp. Ahora la key redondea a 4 decimales. Un precio
CONVERTIDO por tipo de cambio (pata en pesos ÷ CCL) tiene decimales sin fin y
cambiaría la key en cada tick del FX: `curves._px_convertido` lo redondea a 2
SÓLO al entrar a la métrica (`cm()`); `px_calc` de la fila queda exacto. **No
volver a redondear el precio antes de valuar**; si hace falta acotar el cache,
se acota la key con más decimales que los que trae el dato.
Regresión: `tests/test_precio_exacto_curvas.py`.

**Precios en pantalla con sus decimales** (`locale_ar.fmt_px`, filtro
`ar_px`: mínimo 2, hasta 4). Las celdas de precio (último, puntas, cierre,
OCLH, libro, confirmación y blotter de Órdenes) mostraban 2 decimales fijos y
en Órdenes el click en un nivel del libro carga el TEXTO de la celda en el
ticket: un nivel a 70,125 entraba como 70,13. VWAP, variaciones y montos
siguen con `ar_num(2)`. **Una celda de precio operable usa `ar_px`.**

**Intereses corridos con factor de capitalización** (`rentafija.py`,
arreglado en el lugar). `numero_ajuste_sobre_capital` ya trae el factor; los
corridos lo multiplicaban otra vez y el valor técnico lo compensaba dividiendo.
Precio sucio, TIR, paridad y valor técnico NO cambian; cambian los corridos, el
precio clean y el interés / principal del ticket. A liq. 21/12/2026, por 100
VN: DICP (factor 1,27, TIR 7,5 %) corridos 2.049,37 → 1.613,75 y clean
72.967,52 → 73.548,34; CUAP (1,39, TIR 8 %) 1.854,83 → 1.335,76 y clean
51.580,51 → 52.099,58; TMVE8v (factor 1.497) 25.904.101 → 17.304,01 (el clean
daba negativo). Las LECAP / BONCAP no cambian (su interés es cero: todo va en
el factor). Invariante del test: corridos = interés del cupón en curso ×
fracción devengada, nunca más que el cupón.

**TIR de un precio muy sobre la par** (`rentafija.calcula_tirea`). Newton
corta por tamaño de PASO (< 1e-4) y cerca de −100 % el paso es ≈ (1 + r) / t:
con las semillas de paridad ≥ 1,8 (−99,9 % o menos) el primer paso ya es
chico y "convergía" en la semilla. TXMJ0v a paridad 1,90 mostraba −99,99 % con
la raíz en +6,88 %; TY30P a 1,95, +0,92 %. Red de seguridad: si el valor
presente a la tasa final no reproduce el precio (residuo > 1e-4 del precio) se
busca la raíz por bisección sobre log(1 + r) (`_raiz_por_biseccion`). En una
convergencia normal no corre: mismo resultado bit a bit y mismo costo (un
valor presente más, µs).

**Chico, cada uno con su test** (`tests/test_revision_1812.py`):
- **Autofill de YAS**: con `last_native` vacío (especie en pesos de un bono
  en dólares sin tipo de cambio vivo) la celda queda vacía. Antes caía al
  último crudo: un precio en pesos sobre la ficha en dólares.
- **`parse_ar_num` rechaza lo mal formado** en vez de adivinar: "1,234.5"
  (formato de EE.UU.) daba 1,2345; "1.234.56" daba 123456; "+-5" daba 5. Y un
  entero que arranca en 0 no lleva puntos de miles: "0.085" es 0,085 (daba
  85). Sigue igual, a propósito: "8.125" son ocho mil ciento veinticinco (el
  punto con tres dígitos es de miles, también en una celda de tasa).
- **Total return de YAS a vencimiento**: el período termina cuando entra el
  último pago (su fecha hábil), no en la fecha de salida elegida. Una letra a
  57 días con la salida default a 90 mostraba TEA 20,9 % con TIR 35 %; ahora
  la TEA de comprar y esperar es la TIR. `tr_puntual` devuelve `dias` (el
  período real), `dias_salida` y `ultimo_pago`; el add-in recibe los mismos.
- **Total return de YAS en CER / UVA / dólar linked**: el precio de salida y
  los cobros van al índice de hoy, así que el resultado es real (o en dólar
  oficial). La tarjeta dice «TR real» y la nota lo explica (`sin_ajuste`); las
  patas PROYECTADO no llevan la aclaración.
- **Ticket por importe**: nominales = el mayor entero cuyo monto AL CENTAVO
  entra en el importe (VN × precio < importe + medio centavo). Con el piso de
  importe ÷ precio, tipear el monto que la pantalla mostraba para N nominales
  devolvía N − 1 en la mitad de los casos.
- **Modo TNA fuera de rango**: una TNA ≤ −(períodos por año) × 100 % es un
  error en palabras. 180/360 con −500 % daba TIREA +125 % (el cuadrado de un
  factor negativo) y un precio.
- **Liquidación explícita** en lo que valúa «al mercado» sin pasar por
  Curvas: `alertas.current_value`, `/credito` y la referencia teórica de
  Órdenes pasan `settlement_date_str("24hs")`. Sin fecha, rentafija usa el
  plazo habitual de la FICHA y una cargada en t + 2 daba otra TIR (y otra
  entrada de cache). **Un llamador nuevo de `metrics_for_market_price` /
  `compute_metrics` pasa la liquidación.**

**Avisado al desk, sin tocar** (son de fichas o de convención):
- BDC28 tiene `Plazo habitual de liquidación: 2` (todas las demás 1).
- TY30P (tasa fija en pesos con cupones) muestra la TNA con la convención
  default «días al próximo pago / 365»; 1816 usa otra para esa curva.
- PBJ27 tiene un cupón con fecha 24/12/2026 (las fechas de PAGO no cambiaron
  con lo del 24/12).
- `ust_backup.json` (respaldo sin red de la curva UST) es del 02/01/2026.

**Eficiencia** — lo que encontró la revisión del camino en vivo. Con un solo
cliente ningún panel pasaba los 50 ms p95; lo que los pasaba eran una pausa
periódica, Escenario / Total Return y las primeras vistas.

- **La colección del GC de cada 5 minutos frenaba TODO el proceso**
  (`services/gc_fondo.py`). El lifespan congela al arrancar y el saver del
  store hacía un `gc.collect()` completo cada 5 minutos: una sola llamada C
  con el GIL tomado que recorre todo lo alocado después del arranque (store,
  métricas y sobre todo el memo de flujos: ~540 objetos por bono). Medido: 46
  ms con los caches recién calentados, 116-142 ms con uso; `/market/seq`
  pasaba de 4 a 135 ms en esa ventana. `bench_tick` no lo veía (congela
  DESPUÉS de sembrar y calentar). Ahora `gc_fondo.recolectar()` recolecta y
  **vuelve a congelar**: la vuelta siguiente recorre sólo lo nuevo (4-7 ms).
  Lo congelado que muere por conteo de referencias se libera igual; la basura
  cíclica entre congelados la junta una colección completa (descongelar →
  recolectar → congelar) una vez por día fuera de 8-20 h (`toca_completa`).
  Con 8 "horas" simuladas de precios nuevos y caches que vencen: 0 objetos
  atrapados y la misma memoria (302 → 314 MB contra 302 → 317). La última
  vuelta queda en `/market/diag` (`gc`) y una de más de 60 ms deja una línea.
  **No volver a un `gc.collect()` a secas en un loop de fondo.**
- **Escenario y Total Return leen los flujos del memo**
  (`total_return._tr_desde_memo`, `_dur_a_fecha`). `_bond_tr_base` llamaba dos
  veces a `Bono.calcula_total_return` (cada una genera los cashflows) y a un
  `compute_metrics` entero para la duration a la fecha objetivo. Ahora los
  tres valores presentes y la duration salen de los flujos que el memo de
  pricing ya tiene: **mismos números bit a bit** (2.616 comparaciones sobre
  436 bonos, tres plazos, con y sin duration: 0 diferencias). Con sendero de
  TAMAR sigue el camino de siempre (recomputa el cupón sobre la copia). Los
  frames del memo son compartidos: sólo se leen. Medido (ms avg · p50 · p95 ·
  p99): `/escenario/table` con un precio cambiado por pedido 19,0 · 7,8 · 57,8
  · 74,6 → 9,0 · 6,1 · 19,6 · 21,4; con el cache de 20 s vencido 396 · 385 ·
  490 · 517 → 60 · 59 · 64 · 79. `/total-return/table` en frío (8 llamadas: avg
  · p50 · máx): corp. MEP 1.022 · 963 · 1.644 → 207 · 185 · 378; CER 136 · 146 ·
  188 → 34 · 32 · 44; LECAP 69 · 66 · 88 → 26 · 28 · 29. Lo que queda en corp.
  MEP es ~1,1 ms por bono de copias y máscaras de pandas.
- **El warmup calienta también la TIR al cierre** (`warmup._warm_code`): cada
  fila la pide para el Δ yield y no estaba en el barrido, así que la primera
  vista de una curva calculaba una TIR por bono adentro del pedido (y con el
  TTL de 1 h volvían a vencer todas juntas). Primera vista después del warmup:
  Curvas corp. MEP 219 → 33-37 ms, Inicio 119 → 43-49. El plazo CI sigue sin
  calentarse (el daemon barre 24 hs).
- **La versión del snapshot de MAE sube sólo si cambió la renta fija**
  (`mae.refresh`). Subía en cada refresh que respondía (cada 20 s, día y
  noche, con el mismo contenido) y por cauciones / repo; como keyea las filas
  de Mercado e Inicio, todas se re-armaban y re-renderizaban. Mercado «todas»
  en el tick que sigue a un refresh: 27,2 · 25,3 · 36,1 · 42,0 → 6,6 · 6,2 ·
  8,6 · 12,4 (igual que un tick común).
- **Guardado del store** (`MarketDataStore.to_persist`, `store_persist.save`):
  el lock global se toma sólo para listar las referencias (los snapshots son
  copy-on-write; ~0,1 ms contra ~3 de una copia por símbolo) y el JSON se
  escribe por tramos de 100 símbolos (un `json.dumps` de 1,3 MB era una
  llamada C de 12 ms). Mismo contenido. De paso `update_from_md` pone la seq
  ANTES de publicar el snapshot (se lee sin lock).
- **`/graficos/multi` arma en el pool**: puntos, tendencias y JSON de las ~19
  curvas eran 8-12 ms seguidos de event loop por pedido (el comentario decía
  "~1 ms"). La respuesta tarda lo mismo; el loop queda libre.
- **Los arreglos de precisión no cuestan**: seis corridas alternadas de
  `bench_tick --solo tick --n 200` (antes / después), p50 en ms: Curvas 4,6 ·
  4,3 · 4,3 contra 4,4 · 4,4 · 4,2; Mercado todas 4,9 · 5,2 · 4,8 contra 5,2 ·
  5,2 · 5,1; libro 1,05 · 1,26 · 1,10 contra 1,23 · 1,21 · 1,21. Dos corridas
  iguales difieren hasta 15-35 % en esta máquina: un A/B de `bench_tick` se
  lee con varias rondas alternadas, nunca con una.

Anotado sin hacer (con la medición del revisor): los spreads UST se calculan
para cada fila y sólo YAS los muestra (−0,16 ms por valuación si fueran
opt-in como `sens`); `update_from_md` sube la secuencia aunque el mensaje no
cambie nada (falta ver si el broker reenvía datos iguales: `/market/diag?md=`);
`/graficos/data` arma `_graf_pts_for` en el event loop (4-7 ms en corp. MEP);
`/excel/v1/calc` con 40 valores nuevos queda en p95 51-60 ms (1,2 ms por
celda). `backend/tools/profile_tick.py`, que citan notas anteriores, no existe
en el repo: el método vigente es `bench_tick` + scripts sueltos.

Regresión: `tests/test_liquidacion_sin_rueda.py`, `tests/test_precio_exacto_curvas.py`,
`tests/test_revision_1812.py`, `tests/test_revision_1812_eficiencia.py`, casos
nuevos en `tests/test_yas_celdas.py` + harness y en `tests/test_fuente_externa.py`.

## Revisión de eficiencia 22-23/10 — memo de flujos y warmup que cede el GIL

Análisis sobre `4799ad6` (bench in-process, barrido HTTP contra `dev_ticks`,
py-spy y cProfile; scripts del análisis en el scratchpad de la sesión, el
método es el de `bench_tick` + `profile_tick`). Hallazgo central: la
matemática de una TIR (Newton) era el 3 % del costo; `generate_cashflows` +
`calcula_intereses_corridos` el 61 % (andamiaje de pandas) y se repetían por
cada precio distinto del mismo bono (last / bid / offer / cierre, cada tick).
Y el daemon de warmup tomaba el GIL 2-4 s seguidos cada 8 s en rueda (67 %
de la CPU del proceso sin clientes).

- **Memo de flujos** (`pricing._flujos_de`, `_flujos_cache`, TTL 1 h, 3072
  entradas): por (código, liquidación, día BA, huella del índice, FX override
  del DLK, id del cupón del floater) se guarda el DIFF de atributos que
  `generate_cashflows` + `calcula_intereses_corridos` dejan sobre la copia
  per-request y se repone con `obj.__dict__.update` en la copia siguiente;
  `rentafija.calcula_tirea / calcula_precio` aceptan `_flujos_generados=True`
  (mismo patrón que `calcula_intereses_corridos`, 17/09) y se saltan la
  generación. Los frames memoizados se COMPARTEN entre copias: todo consumidor
  (TIR, precio, duration, spreads UST, ticket, TR, index_applied) sólo los lee —
  si agregás uno que los mute, mutá una copia. Sin memo (camino de siempre):
  `obj_override` (ad-hoc), `fx_override` (TC custom) y `bench_override`
  aplicado (TAMAR/BADLAR custom) — todos mutan la copia. Un bono vencido a esa
  liquidación tira adentro y no queda en el memo. Bit a bit igual al camino
  viejo en todos los modos (`tests/test_flujos_memo.py`). Medido (miss por
  tick, CL fijo, 50 llamadas, ms p50 / p95): Curvas corp_hdmep 52 / 73 →
  26 / 40 · Inicio body 59 / 115 → 30 / 52 · delta Mercado 12 / 34 → 8,5 / 20
  · Curvas cer 5,4 / 17 → 3,6 / 7,9.
- **Warmup** (`warmup._warm_code`): `pricing.warm_market_price` toca el TTL
  si la métrica ya está (µs) o la computa, y después de CADA TIR calculada
  duerme `_GIL_YIELD_S` (2 ms) para que entre el request que esperaba el GIL;
  un touch no paga pausa. Antes el sweep sólo leía (`get_or_compute` no
  refresca el TTL): cada hora vencía TODO el universo y se recalculaba en un
  mismo barrido. Medido con ticks 1 s + warmup (server sin clientes,
  `/market/seq` a 20 Hz): p95 35 → 5,2 ms, p99 52 → 10,7, llamadas > 10 ms
  23,5 % → 1,1 %. Una pestaña por tick (p50 / p95): corp_hdmep 82 / 284 →
  51 / 86 · Inicio 92 / 326 → 50 / 86 · `/yas/market` 2,8 / 38 → 2,6 / 5 ·
  libro 4,3 / 71 → 4,1 / 21. Los sweeps siguen tardando 2-3 s pero ya no
  bloquean.
- **Chico**: la key del memo de filas de Curvas / Inicio (`_rows_for`,
  book=False) ya no lleva el snapshot MAE (sólo entra a la fila con
  book=True; invalidaba TODAS las filas cada ~20 s); `_ROW_MEMO` al tope poda
  la mitad más vieja (`_podar_row_memo`) en vez de vaciarse;
  `MarketDataStore.to_persist` usa `vars()` plano (mismo JSON, sin el
  `asdict` recursivo de 32-37 ms cada 5 min); `#be-chart` lleva
  `data-skip-same`; `indices.calcular_CER_diario_proyectado` vectorizado
  (cumprod de factores con floats de Python: bit a bit igual al loop,
  `tests/test_cer_proyectado_vectorizado.py`; 1,8 s → ms por refresh de
  índices: boot, rollover, cada 15 min en la ventana 16-19 h sin A3500).
  Regresión: `tests/test_revision_2210.py`.
- Queda afuera a propósito: seq por curva en vez de global (cambio grande
  en app.js + rutas), Jinja al executor en los partials chicos (3,5 % del
  tiempo medido) y el snapshot de Excel bajo ráfaga de 24 add-ins (p95 59 ms;
  falta saber cuántos Excel abre el desk a la vez). `dev_ticks` mueve el `CL`
  con cada tick y eso duplica el costo medido de Curvas (la TIR al cierre es
  miss por tick ahí y hit en la rueda real): medir con `CL_FIJO=1` /
  `profile_tick`.

## Auditoría 30/09 — trabajo por tick compartido e integridad del cierre

Auditoría externa sobre `fcc335f` (100 llamadas por endpoint, "tick" = un
update del store antes de cada request, ráfagas de 100 ondas × 24 clientes,
heartbeat del loop). Regresiones en `tests/test_auditoria_gpt.py`.

- **Delta de Mercado** (`/mercado/rows`, `routes/curves.py`): `_DELTA_MEMO` +
  `_DELTA_INFLIGHT` — UN render + UN gzip (nivel 5, en el executor) por (query,
  since, order, seq, ym); N pestañas sobre la misma tabla comparten la respuesta
  ya comprimida (antes 24 clientes × 30 filas: p95 261 ms; compartida, 48 ms).
  `GZipMiddleware` deja pasar lo que ya trae `Content-Encoding`.
- **Curvas por fila**: `_curve_rows_html` memoiza el HTML de cada `<tr>`
  (`_CROW_MEMO`, key = `_rk` que deja `_rows_for` = (key del `_ROW_MEMO`, seq
  del símbolo) + plazo + fracción de volumen). La macro
  `partials/curve_row.html` es la ÚNICA fuente de la fila (tabla completa y
  memo salen idénticas, `compact` por fila): un tick re-renderiza sólo su
  fila. Si agregás columnas a Curvas, van en la macro. **Mercado igual**
  (07/10, `_mercado_rows_html` / `_MROW_MEMO`, key = `_rk` + plazo/leg/fuente/ym
  + fracción de nominal): la tabla completa (`/mercado/table`, la que piden
  el `every 30s` y los `X-Full`) rehacía las 163 filas por tick — 46 → 14 ms
  p50 — y el delta (`/mercado/rows`) sale del MISMO memo, así la fila es
  idéntica por los dos caminos y queda cebada para el próximo swap completo.
  Regresión: `test_auditoria_gpt.test_mercado_rerenderiza_solo_las_filas_que_cambiaron`.
  **Matriz de forwards** (07/10): los N² pares salen de numpy (`_forwards_matrix`,
  11 → < 1 ms), el texto/fondo de cada celda se memoiza por valor
  (`_fwd_cell`) y cada fila llega al template como UN string (`cells_html`;
  `_fwd_matrix.html` deja el loop por celda sólo de fallback) — 30 → 17 ms
  p50 por tick en corp_hdmep y sin los picos de 150-190 ms que dejaban
  2.500 celdas de Jinja por request. `cells` (dicts) sigue para los tests.
  Regresión: `test_auditoria_gpt.test_forwards_matrix_cells_html_igual_al_template`.
- **Excel**: `_snapshot_entry` guarda `(seq, at, body, gz)` — un gzip por
  build, servido con `Content-Encoding` si el cliente acepta
  (`_json_gz_response`); `/excel/v1/hist` memo `_HIST_MEMO` por (serie, días,
  versión de la carga macro); `functions.js` `histFn` con promesa por args
  (`histInflight`) y timeout de 20 s.
- **auth copy-on-write**: `_mutar(fn)` copia el store bajo `_lock` (µs),
  aplica la mutación sobre la copia, escribe bajo `_disk_lock` FUERA de
  `_lock` y publica recién con el archivo durable (OSError → memoria
  intacta); `_store()` lee sin lock. `reset_with_token` re-chequea el token
  adentro de la mutación. Nunca sostener `_lock` durante PBKDF2 ni fsync.
- **cierres**: carga degradada — una partición ilegible NO publica una matriz
  parcial como completa: se conserva la íntegra anterior y se reintenta a los
  60 s (`completa` / `retry_at` / `degradada_sig`). La firma incluye los mtimes
  de las carpetas por año (corregir una partición vieja invalida) y se memoiza
  por esos mtimes (`_sig_memo`: las rutas de Históricos la piden en cada
  request; el listado completo sólo cuando cambió una carpeta). Recarga
  single-flight (`_load_lock`) y sin `df.copy()` del concat (`_build(copy=False)`).
- **Cierre parcial**: `save_today` devuelve `pendientes` (fx / acciones /
  cierre) cuando un componente falla DESPUÉS de la base; el autosave los
  reintenta cada 5 min (`completar_cierre`, idempotente) hasta la recaptura y
  el chip dice "parcial". Un no-writer con el journal fallido NO es éxito
  (`error` + `retry`). `_tmp_de(path)` / `_escribir_parquet_atomico`: temporal
  ÚNICO por escritor en journal, cierre completo y particiones (dos escritores
  no se pisan; sin `.tmp` huérfanos). `consolidar_cierres_journal()` al
  arrancar (writer): un `cierre_AAAAMMDD.parquet` del journal sin partición
  compartida se repone (respeta `sin_rueda`); `_prune_journal` también poda
  esos journals a los 90 días.
- **Store**: `update_from_md` hace copy-on-write del `MarketSnapshot`
  (`copy.copy(prev)`): la referencia que tomó un worker queda consistente
  aunque entre otro tick en el medio.
- **Breakeven**: `_ctx` memo + Future compartido por (plazo, tildes, seq,
  huella de índices) — tabla y chart = un armado por tick. `/historicos/curva/data`
  alinea y serializa en el pool.
- **Frontend**: los `every` de htmx se cancelan con la pestaña oculta
  (`htmx:beforeRequest`; desde el 10/12 se decide por el ELEMENTO, `esSondeo`:
  mirar `hx:poll:trigger` nunca funcionó, ver "Pestaña oculta") y `stopAll`
  limpia `pendingDispatch`; `charts.js load()` con AbortController (una petición en
  vuelo, 20 s). Posiciones: el picker es Alpine (`x-model` fondo / plazo), el
  link ↻ Cartera se arma en el cliente y el último fondo elegido se recuerda
  en `localStorage` (`pos_fondo`) — antes el href server-side reseteaba el
  fondo con cada actualización.
- **Benchmark por tick**: `python -m backend.tools.bench_tick [--json x.json]
  [--compare antes.json despues.json] [--slo 50]` — warm / tick / delta /
  ráfagas de 24 con lag del loop, misma metodología que la auditoría
  (in-process, store sembrado a 2000 símbolos, sin red ni lifespan, estado en
  una carpeta temporal). Correrlo antes y después de tocar el camino live.
- Quedó afuera a propósito (ver el informe del 30/09): arranque solapado
  (universo + posiciones + metadata en paralelo), presupuesto en bytes para
  los caches de respuesta (hoy acotados por entradas) y lectura incremental de
  las particiones de cierres.

## Tests

`pytest -q` at the repo root. New backend features need a smoke test
that (a) exercises the calc, (b) hits the HTTP endpoint via
`httpx.AsyncClient` with `ASGITransport`.

CI (`.github/workflows/tests.yml`) corre la suite en **Ubuntu, Windows y
macOS (arm64)** (Python 3.12) con `pytest-timeout --timeout=300`, en cada
push a CUALQUIER rama y en cada PR (repo público: runners gratis; a mano,
`workflow_dispatch` con la versión de Python como input, p. ej. 3.14 = `brew
install python`). La app se despliega como servicio Windows y el add-in de
Excel vive ahí, así que nada Unix-only (`os.fchmod`, `fcntl`, señales) puede
entrar sin guard; el desk también la levanta en Macs (sección **macOS**). Los
tests de rutas Mac (`test_deltapaths.py`) parchean `deltapaths._WINDOWS` para
correr en todos los runners. Las credenciales de bootstrap de la suite son
sintéticas (`tests/conftest.py`): nunca una cuenta real. Las regresiones de
la auditoría externa (sept. 2026) viven en `tests/test_auditoria_tanda1.py`.
La suite corre también sábados, domingos y feriados: un test que ejercite
`save_today` / `recapturar_cierre` / el 5D de Mercado fija "hoy" en el último
día hábil (`_ahora_habil()` en `test_cierres` / `test_historico_writer`,
`hoy_ba` parcheado en `test_ret5d`) — el calendario tiene sus tests aparte.
Nunca `datetime.now()` a secas como "hoy operable".

**Dependencia que rompió una instalación nueva (04/12)**: FastAPI trae
telemetría y pide `opentelemetry-api>=1.44` sin techo; la 1.46.0 pasó
`_logs.get_logger` a argumentos sólo por nombre y FastAPI 0.165.1 lo llama por
posición → CADA request moría con `TypeError: get_logger() takes 1 positional
argument…` (el CI en rojo con 321 tests, y lo mismo una PC que instale la app
ese día; las ya instaladas no se enteran porque el launcher sólo corre pip
cuando cambia `backend/requirements.txt`). Techo `opentelemetry-api<1.46` en
ese archivo (verificado en un venv limpio: fastapi 0.165.1 + 1.45.3 responde
200); sacarlo cuando FastAPI publique el arreglo. Si el CI cae de golpe en
cientos de tests con un traceback adentro de `site-packages`, mirar primero
qué versiones instaló (`Successfully installed …` del log). Y un test que
compare contra "hoy" fija la fecha: `test_fondos` medía el atraso de la
cuotaparte con el reloj real y dejó de pasar a los 6 días (`fondos._hoy`).

**La suite no sale a la red (10/12)**. Sin acceso a `api.bcra.gob.ar` fallaban
23 tests (y otros 4 se salteaban solos) por UNA causa: `bcra_data_backup.json`
envejece y un bono CER necesita el CER observado de (liquidación − 10 ruedas)
→ `KeyError: datetime.date(…)` en `rentafija.generate_cashflows`. En el CI
pasaban porque el runner llegaba al BCRA. Ahora, en `tests/conftest.py` y sin
tocar `indices.py` ni `rentafija.py`:
- `completar_series_observadas(data, hoy)` deja CER y UVA observados hasta hoy
  sobre lo que devuelve `indices.main()` (CER = las filas de `cer_proyectado`,
  error relativo ≤ 1,2e-13 contra el dato real; UVA = último publicado llevado
  con el CER a 2 decimales, la fórmula de `rentafija.uva_sin_publicar`). Con
  las series al día no hace nada. A3500 / TAMAR / BADLAR / inflación y las
  proyectadas quedan como el backup (el A3500 "publicado" tiene que seguir
  saliendo de ahí). `indices.main._original` es el `main()` sin completar.
- Sin pedidos salientes: `indices.fetch_variable_data_api_v4` y
  `ust._fetch_treasury` responden "sin red" y httpx sólo conecta a hosts
  locales (`_parche_httpx`, `_HOSTS_LOCALES`): `test_conexion` le mandaba un
  login inventado al broker REAL en cada corrida con red. `TESTS_CON_RED=1`
  deja pasar los pedidos. El CI corre igual que una PC sin red.
- Los parches se aplican cuando el módulo se IMPORTA (`_PARCHES_AL_IMPORTAR`,
  finder `_ParcheAlImportar` en `sys.meta_path`): conftest no importa
  `indices` ni pandas (un test lo vigila; eran ~1,7 s por corrida). Un parche
  nuevo a un módulo pesado va en ese dict. Un test que necesite hablar por
  httpx usa `MockTransport` o un servidor en 127.0.0.1.
- Suite local: 23 fallan · 1353 pasan · 5 salteados → 0 · 1386 · 1.
  Regresión: `tests/test_suite_sin_red.py`.
- **Avisado, sin arreglar (es de la APP, no de los tests)**: si el BCRA no
  responde más de 10 ruedas (o una PC arranca después de dos semanas apagada
  con el BCRA caído), los CER base no valúan (`KeyError`), el guardado diario
  los deja afuera (`dropna(_REQUIRED)`). Las patas `j` y los UVA sí valúan. El
  arreglo es de `rentafija.py` (caer a `cer_proyectado` cuando la fecha no
  está en el observado, como el UVA desde el 19/11) y pide el OK del desk:
  cambia con qué se valúa. `test_suite_sin_red` fija el comportamiento de hoy
  con un `pytest.raises`. Lo que SÍ se hizo: **`/salud` · Índices BCRA avisa
  el atraso** (`salud._cer_margen`: ruedas que los CER siguen valuando a 24 hs
  sin un dato nuevo; lo normal son 10 = el lag). Con 5 o menos, warn "CER
  atrasado · al DD/MM … en N rueda(s) (el DD/MM) los bonos CER dejan de
  valuar"; con 0, err "Los bonos CER no valúan"; al día, "N series en memoria
  · CER al DD/MM". Lee `rentafija.inputs` sin disparar la carga
  (`dict.get`). Regresión: `tests/test_salud_cer_atraso.py`.
- Quedan dos tests que dependen del ORDEN de los archivos
  (`test_yas_market_card_empty_store`, `test_tape_merval_usd_aparece`: estado
  del store que dejan otros tests); en el orden normal pasan.

## Latido del servidor (10/12)

No había dónde ver si el proceso se trabó unos segundos ni si una tarea de
fondo murió en silencio. `backend/services/latido.py` (stdlib, sin locks):

- **Demora del event loop**: `iniciar()` / `parar()` (lifespan de `main.py`,
  al FINAL del arranque: el arranque bloquea el loop y no es demora para nadie)
  manejan una tarea que duerme `INTERVALO_S` (0,1 s) y anota cuánto de más
  tardó en despertar. Guarda `VENTANA_S` (10 min) en arrays circulares: última,
  peor, p99, esperas de más de `UMBRAL_S` (250 ms) y de más de `UMBRAL_LOG_S`
  (1 s). Una demora ≥ 1 s deja UNA línea por minuto, `[latido] el servidor
  estuvo N ms sin atender (de HH:MM:SS a HH:MM:SS)`. Un hueco ≥ `PAUSA_S`
  (2 min) sin CPU consumida es la PC suspendida: no cuenta. La demora es un
  piso (un bloqueo se mide hasta 100 ms de menos). `LATIDO=0` apaga el medidor
  y el ítem de /salud; las marcas siguen.
- **Tareas de fondo**: `latido.marcar("nombre", periodo_s)` adentro del `while`
  de cada loop (una asignación a un dict: ~150 ns, sin lock ni I/O, nunca
  tira); `apagar(nombre, motivo)` cuando el loop termina solo o está apagado
  por configuración (si no, queda como atrasado). Atrasada = `periodo + gracia`
  sin marcar (gracia = 2 períodos, piso 120 s, techo 1 h; el autosave lleva la
  suya porque después de las 17:01 trabaja ~2 h sin marcar). Nombres: `feed`
  (lo marca `_reprobar_loop` mientras el lector vive: nada en el camino por
  mensaje), `warmup`, `news`, `mae`, `siopel`, `cafci`, `riesgo_pais`, `bna`,
  `autosave`, `store`, `proyecciones`, `datos_nube`, `watchdog`, `alertas`,
  `paneles`, `ust`, `version`. **Un loop de fondo nuevo lleva su marca y su título en
  `latido.TITULOS`** (`test_cada_loop_de_fondo_tiene_su_marca` lo exige para
  los que hay).
- **/salud · «Servidor»** (`salud._servidor`): "Responde normal" con la peor
  demora de 10 min; warn con 3 o más esperas de más de 250 ms o una de más de
  1 s ("Hubo N momentos de espera; el peor de N ms a las HH:MM") y con tareas
  sin actividad ("Noticias: sin actividad hace 12 min (lo normal: cada 2
  min)"). Detalle completo: clave `latido` de `/market/diag` y dos secciones en
  /admin · Salud. `estado()` devuelve un dict memoizado 1 s: sólo lectura.
- **Cómo leerlo con el add-in**: `[tls] lento` junto a un `[latido] … sin
  atender` a la misma hora = event loop ocupado; `[tls] lento` sin `[latido]`
  apunta al pool o a la red.
- Medido: server con ticks cada 1 s y warmup, 60 s sin clientes: peor demora
  66 ms, p99 5,7 ms, 0 esperas; con tres pestañas 120 ms · 10,6 ms · 0. El
  medidor usa 0,13 % de un núcleo. A/B (ms p50 · p95): `/market/seq` 4,9 · 7,8
  → 4,1 · 7,6; `/salud/body` 5,9 · 10,5 → 5,8 · 9,3 (dentro del ruido).
  Anotado sin arreglar: el primer pedido después de arrancar traba el loop
  entre 120 y 350 ms.
- Regresión: `tests/test_latido.py`.

## Fuentes externas que no responden — MAE (15/12)

Log de arranque del desk: `api.mae.com.ar` rechazaba la conexión con `[SSL:
TLSV1_UNRECOGNIZED_NAME]` (alerta que manda EL SERVIDOR: no atiende el nombre
que se le pide). La app seguía andando, pero:

- cada pedido fallido dejaba un warning: 4 cada 20 s, 720 por hora. La
  terminal quedaba ilegible y el ring de /admin (120 entradas) se llenaba en 10
  minutos con el mismo renglón;
- `/salud` decía «MAE ok · 0 renta fija · snapshot fresco»: `refresh()` pisaba
  `ts` también cuando MAE no contestaba (y, sano, `fresh` parpadeaba porque
  comparaba contra el mismo plazo del sondeo);
- un pedido fallido vaciaba al instante cauciones / renta fija MAE, y un HTTP
  que no era 2xx (clave vencida) cortaba en silencio.

Qué quedó:

- **`services/fuente_externa.py`** (stdlib): `Fuente(logger, tag, nombre)` con
  `ok(detalle)` / `fallo(motivo)` / `estado()`. UNA línea al caer (con el
  motivo en palabras), otra si el motivo cambia (a lo sumo cada `REPETIR_S` =
  5 min) y UNA al volver, con cuánto estuvo caída; el resto a DEBUG.
  `motivo_de(exc)` / `motivo_http(status)` traducen el error de `requests`
  («el servidor rechaza la conexión segura: no reconoce el nombre del sitio»,
  «no contestó a tiempo», «HTTP 401: el servidor rechazó la clave»…).
  `proxima_espera(actual, base, respondio, tope)` = 20 → 40 → 60 s mientras
  no responde NADA; apenas contesta, vuelve a su ritmo. **Un poller nuevo que
  sondee algo externo cada pocos segundos usa `Fuente`: nunca un warning por
  pedido fallido.**
- **`mae.py`**: `_traer(path)` → `(filas, error)` (`_get_all` sigue devolviendo
  sólo filas). `refresh()` por endpoint: el que responde se actualiza; el que
  falla conserva su último lote `_GRACIA_S` (90 s) y después se vacía (queda
  lo que haya llegado en ese intento). `_snap["ts"]` (la versión que usan los
  memos del match) sube sólo cuando cambia la renta fija (18/12; hasta
  entonces subía en cada refresh que respondía). `status()` suma
  `error` / `sin_responder` / `fallos` / `ultimo_ok` y `fresh` = sin error y
  con el último refresh completo hace menos de `_FRESCO_S` (75 s). El renglón
  `snapshot: N rentafija…` de cada 20 s pasó a DEBUG.
- **SIOPEL** (`dolares.refresh_mae`): el warning sale de
  `indices.fetch_mae_forex_snapshot` (legacy, no se toca). Un `logging.Filter`
  en el logger `indices_fx` (`_CapturaForex`) le saca el motivo a ese renglón
  y lo calla; lo cuenta `dolares._siopel`. `dolares.siopel_estado()`.
- **`/salud` · MAE (OTC)**: «MAE no responde desde que arrancó la app / hace
  N min» con el motivo, qué falta (cauciones, repo, renta fija MAE y, si
  SIOPEL también cayó, el dólar mayorista intradía de los dólar linked) y que
  se reintenta solo; «MAE responde a medias · sin repo» si falla sólo algún
  endpoint (`status()["caidos"]`); «Sin dólar mayorista (SIOPEL)» si sólo falla eso.
- **`python -m backend.tools.probar_tls [host[:puerto]]`** (stdlib, sólo
  lectura; default `api.mae.com.ar`): versión de OpenSSL, a qué IP resuelve y
  el saludo TLS de cuatro maneras (como la app · sólo TLS 1.2 · saludo corto
  con una curva clásica · sin mandar el nombre) con la lectura en palabras:
  compatibilidad de este Python, host dado de baja del otro lado, o red.
- **Recuadro de arranque** (`consola.url_app` / `aviso_host`): manda el
  `--host` / `--port` REAL de uvicorn (`sys.argv`), no `APP_HOST`. El .bat de
  Windows abre SIEMPRE en 127.0.0.1 (no lee `APP_HOST`; el de Mac sí) y con
  `APP_HOST=0.0.0.0` en secrets.txt el recuadro decía «también en la red».
  Ahora dice la verdad y deja una línea avisando la diferencia. Que el .bat
  respete `APP_HOST` abriría la app a la red de la oficina: el desk decidió
  (15/12) mantenerla sólo local. No cambiarlo sin pedido.
- **Pre-flight de OneDrive** (`tools/onedrive.py`): «bajando ahora los 0 que…»
  → «ninguno hace falta para arrancar»; con uno, «el único»; el tamaño de lo
  que queda en la nube ya no incluye lo recién bajado. `esenciales()` elige
  los `CAFCI_ULTIMOS` vectores más nuevos entre TODOS los de la carpeta (un
  `listdir`), no entre los pendientes: con los tres últimos en el disco y la
  historia en la nube, cada arranque bajaba tres vectores viejos más.
- El .bat ya no imprime `"run_backend ^(CORRER APP^).bat" dev` (adentro de
  comillas cmd no consume el `^`).
- **Noticias**: Cronista y Página/12 daban 404 (rutas viejas). Se sumaron como
  primeras alternativas las que usa código público de terceros
  (`files/rss/finanzas-mercados.xml` y `files/rss/news.xml`; Página/12 pasó a
  `arc/outboundfeeds/rss/secciones/economia/notas/`). SIN verificar desde el
  sandbox: si en la PC del desk siguen caídas, se ve en /admin · Salud.
- Medido con el test sobre 60 ciclos de MAE caído: warnings 240 → 2.
- Regresión: `tests/test_fuente_externa.py` (incluye un servidor TLS local que
  contesta la alerta `unrecognized_name` de verdad) y
  `test_onedrive.test_datos_dice_bien_cuando_no_hay_o_hay_un_solo_esencial`.

## Versiones fijas de las dependencias (10/12)

`backend/requirements.txt` tiene pisos y casi ningún techo: el 04/12 una
dependencia INDIRECTA rompió toda instalación nueva y cada PC quedaba con las
versiones del día en que instaló. Ahora `backend/constraints.txt` fija
`paquete==versión` para TODO el cierre (62 pines; no se edita a mano) y los
tres caminos instalan con `pip install -r backend/requirements.txt -c
backend/constraints.txt`: el `.bat`, `correr_app.command`, `deploy/deploy.ps1`
y el CI.

- **Si pip no puede con las versiones fijas** (un Python para el que alguna no
  publica wheel: Mac Intel, Python 3.11), los lanzadores y el deploy avisan en
  una línea y reintentan SIN el archivo: la app arranca igual. El CI no
  reintenta: falla fuerte. Los techos de `requirements.txt` se quedan porque
  protegen ese reintento.
- **Marcas en el venv** (`%LOCALAPPDATA%\venvs\bonos`, `~/.venvs/bonos`):
  `requirements.instalado`, `constraints.instalado` (la reinstalación se
  dispara cuando cambia cualquiera de los dos archivos) y `versiones.sin_fijar`
  (el encabezado del lanzador dice "dependencias SIN versiones fijas" en cada
  arranque y no reintenta cada vez). El primer arranque después de este cambio
  reinstala una vez (1 a 3 min).
- **Subir versiones a propósito**: venv limpio con `pip install -r
  backend/requirements.txt` sin `-c` (o el workflow manual con `versiones:
  ultimas`), correr la suite, `python -m backend.tools.fijar_versiones`
  (`--comparar` sólo muestra, `--check` revisa coherencia con requirements,
  `--fijar paquete==versión` para lo que sólo existe en otra plataforma:
  colorama / tzdata en Windows, uvloop fuera de Windows) y commit. Tocar
  `requirements.txt` (piso, techo, dependencia nueva) exige regenerar: el test
  falla si no.
- Invariantes: `constraints.txt` en ASCII puro (pip en Windows lo lee con
  cp1252 estricto); en el `.bat` el pip del reintento es el ÚLTIMO comando de su
  bloque (su errorlevel es el que mira el `if` de error de siempre); la
  herramienta no reescribe el archivo si sólo cambiarían comentarios (no hace
  reinstalar a todas las PCs por una nota).
- Las versiones fijadas salen del entorno de Linux que pasa la suite y tienen
  wheel para Python 3.12 a 3.15 en Windows amd64, macOS arm64 y Linux x86_64;
  la prueba en Windows y macOS es el CI.
- Regresión: `tests/test_versiones_fijas.py` (coherencia del archivo, texto de
  lanzadores / deploy / CI y el bloque real de `correr_app.command` corrido con
  un pip de mentira).

## macOS (Macs del desk con `correr_app.command`)

Invariantes que mantienen la app andando en Mac — CI la corre en
`macos-latest` en cada push, y `tests/test_tls_local.py` /
`tests/test_consola.py` cubren las ramas darwin parcheando constantes:

- **Rutas**: `secrets.txt` viene en estilo Windows (`~\...`,
  `%USERPROFILE%\...`). TODO lector pasa por `deltapaths.expand` /
  `deltapaths.historico_dir()`, que remapea la cola de carpetas a
  `~/Library/CloudStorage/OneDrive-…`. Nunca `os.getenv("DELTA_…")` a secas.
- **TLS saliente**: el Python de python.org no trae CAs → cada `urlopen` /
  SMTP / wss usa `ssl.create_default_context(cafile=certifi.where())` (`ust`,
  `news`, `mailer`, `primary_ws`); `requests` trae el suyo. El launcher
  exporta `SSL_CERT_FILE` sólo si certifi contesta (vacío = OpenSSL sin CAs).
- **Certificado del add-in** (`tools/https_local.py`): hoja ≤ 825 días (Apple
  rechaza más largas); el CN de la CA lleva el hostname acotado a 64 bytes
  (`_ca_common_name`: cryptography valida RFC 5280 y con un nombre de equipo
  largo `generate()` reventaba — lo vio el runner de macOS); el hostname
  entra a `wanted_hosts` sólo si puede ir al SAN (`_san_ok`: un
  "…-Corvalán.local" con acento regeneraba la hoja en CADA arranque); la
  confianza en el keychain de login (`security add-trusted-cert`, pide la
  clave) se instala SÓLO con CA nueva o no confiada — `ca_trusted_macos`
  (`security verify-cert -L`, sin diálogo) lo decide cuando la hoja se
  regenera por cambio de red/IP. Ramas por plataforma con `_PLATFORM`
  (parcheable), no `sys.platform` inline.
- **git**: sin Command Line Tools, `/usr/bin/git` es un stub de Apple que abre
  un diálogo; `consola._git_disponible()` (`xcode-select -p`, una vez por
  proceso) decide antes de invocarlo y el banner lee `.git` a mano. Cualquier
  subprocess nuevo a `git` va por ahí.
- **Launcher**: venv en `~/.venvs/bonos` (fuera de OneDrive), `ulimit -S -n
  4096` (una terminal de macOS arranca con tope 256 FDs), `TLS_TARGET_PORT =
  PORT`, shebang zsh y sin CRLF (test).
- **Clon fuera de OneDrive**: un `.git` adentro de la biblioteca compartida se
  sincroniza entre máquinas (locks ajenos, refs que cambian abajo del fetch,
  objetos a 1 KB/s). En la Mac el código va en `~/Code/...` clonado con git;
  las bases se leen igual del OneDrive vía `secrets.txt` (deltapaths). La
  carpeta compartida es para el equipo, con `git pull` desde UNA máquina.
- **Safari / WebKit** (también el WKWebView de Excel para Mac): escribir en el
  portapapeles sólo dentro del gesto → `app.js deliver` arma el
  `ClipboardItem` con la PROMESA del PNG y reintenta con el Blob; todo
  `localStorage` bajo try/catch (puede tirar con cookies bloqueadas); nada de
  `.at()`, lookbehind, `structuredClone` sin fallback; `color-mix` /
  `scrollbar-width` en el CSS son sólo cosméticos si faltan.
- Windows-only sin guard no entra: `os.fchmod`, `msvcrt`, `winreg`,
  `LOCALAPPDATA` (`historico_writer.journal_dir` cae a `~/.local/share`).

## Windows — carpeta del código sincronizada por OneDrive (13/10)

En las PCs del desk el clon vive en la biblioteca de SharePoint que sincroniza
OneDrive (`git pull` desde UNA máquina, OneDrive reparte los archivos). Con
Archivos a petición, un archivo NUEVO del repo llega a las otras PCs como
marcador "sólo en la nube" (`FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS`) y se baja
recién al leerlo; si OneDrive no lo entrega en ese momento (cerrado, pausado,
sin sesión, sin red) `ReadFile` falla con un ERROR_CLOUD_FILE_* que el CRT
traduce a EINVAL y Python muere al importar con `OSError: [Errno 22] Invalid
argument` en `importlib … get_data` (Pablo, 13/10, `bna_fx.py` nuevo de #242).
`backend/tools/onedrive.py` (stdlib) corre en el .bat ANTES de `https_local`
(que ya importa medio backend): `escanear` (scandir con `follow_symlinks=False`,
atributos del listado, sin `.git` / `__pycache__`; `certs/` y `data/` SÍ, viven
adentro del clon sincronizado y se leen al arrancar) junta los
marcadores sin contenido, `hidratar` los lee enteros (eso dispara la bajada;
`attrib +P` solo es un pedido asincrónico al motor, no garantiza nada), y si
la carpeta es de nube y la raíz no está fijada, `fijar` = `attrib -U +P` sobre
la raíz + `attrib -U +P <raíz>\* /S /D` ("Mantener siempre en este
dispositivo": lo nuevo hereda el pin y Storage Sense —Win11 22H2 vacía lo no
abierto en 30 días— no lo toca; el `-U` porque un archivo ya "sólo en la
nube" lleva UNPINNED y ese estado propio le gana al de la carpeta). "De nube"
= tag 0x9000x01A en alguna entrada (el proceso pide verlos con
`RtlSetProcessPlaceholderCompatibilityMode(2)`: por default Windows se los
disfraza a una app común), o atributos que sólo pone el motor (RECALL /
PINNED / UNPINNED), o la raíz bajo `raices_onedrive()` (variables `OneDrive*`
+ registro `HKCU\Software\Microsoft\OneDrive\Accounts`: las bibliotecas de
SharePoint NO cuelgan de %OneDrive%). Un EINVAL en el read es consistente
con un marcador pero no prueba: la prueba es el bit RECALL_ON_DATA_ACCESS que
muestra `--listar`. Fuera de OneDrive y en Mac / Linux no hace nada
(silencio, exit 0). Si algo
no se pudo bajar, o no se pudo listar una carpeta de la nube (lo de adentro no
se chequeó), sale con código 4 (`EXIT_SIN_BAJAR`; 3 es "app ya corriendo") y
el .bat explica qué hacer; cualquier otro código (traceback del tool mismo
como marcador con OneDrive cerrado) va a un mensaje genérico que señala el
`Errno 22`. El paso corre DESPUÉS de crear el venv y ANTES de pip (lee
requirements.txt) y de https_local; `attrib` se lee con el codec `oem` y
`errors="replace"` (cp850 vs cp1252 estricto tiraba UnicodeDecodeError).
`--listar` sólo informa, `--sin-pin` baja sin fijar, `--quiet` sólo problemas
(`backfill_historico.bat` lo corre así). Regresión:
`tests/test_onedrive.py` (parchea `_atributos` / `_leer` / `_PLATFORM`).

## Windows — carpetas de DATOS "sólo en la nube" (04/11)

La PC nueva de un superuser arrancó con la biblioteca de SharePoint
"Inversiones - Documentos" (Delta Bases, Carteras, Precios Cafci) entera como
marcadores de OneDrive: cientos de `cafci no pude leer … [Errno 22]`,
`cierres partición ilegible … Error reading bytes from file`,
`historico_byma load falló` y Posiciones / Matriz vacías SIN una línea que
dijera por qué (`positions` / `delta_especies` guardan el EINVAL en `error` y
nadie lo logueaba). Un marcador pasa `isfile` / `listdir` / `is_zipfile`
(tiene nombre, tamaño y mtime reales): el fallo recién aparece en el
`ReadFile`. El pre-flight del código (`tools/onedrive.py`) no miraba esas
carpetas. Tres piezas:
- **`backend.tools.onedrive --datos`** (en los dos .bat, DESPUÉS del paso
  del código y ANTES de pip; sólo AVISA con errorlevel 4, nunca `exit`: la
  app sabe correr sin bases): `carpetas_datos()` resuelve las carpetas desde
  secrets.txt (`OMSsecrets.load` + `deltapaths`, stdlib, import tardío),
  deduplicadas (Carteras va adentro de Delta Bases: `carpetas_datos_detalle`
  la deja como subcarpeta), fija "Mantener siempre en este dispositivo"
  **sólo sobre lo que la app lee** (11/11, `plan_pin` + `fijar_parcial`: los
  archivos de la raíz de Delta Bases, `cierres/` entera — una partición por
  rueda, Históricos las lee todas — y los archivos de cada subcarpeta de
  datos, Carteras; la carpeta CAFCI NO se fija: años de vectores) y baja
  YA sólo `esenciales(esc)` = `ESENCIALES_DATOS` (composición / PN /
  Fondos / Especies / px_tasas xlsx + parquet + firma / FX / acciones /
  manifiesto / huecos) + los `CAFCI_ULTIMOS` (3) vectores `AAAAMMDD.xlsx` más
  nuevos. Hasta el 11/11 fijaba la CARPETA ENTERA (`fijar`: la PC del desk
  bajaba 27 GB de Delta Bases y 7 GB de CAFCI — exportaciones viejas e
  historia que la app no abre) y una raíz que quedó fijada así se destraba
  (`desfijar` = `attrib -P` recursivo + raíz, sin `+U`: lo bajado queda, a
  mano "Liberar espacio"); `fijado_parcial` (stat de las carpetas y del
  primer archivo de cada patrón) evita repetir el attrib en cada arranque,
  porque la raíz ya no lleva la marca. `ONEDRIVE_PIN_DATOS` en secrets.txt:
  `0` = sin pin (sólo lo esencial, el resto a petición), `todo` (o `--todo`)
  = la biblioteca entera como antes. `escanear(..., clasificar_basura=False)`:
  en una carpeta de datos NADA se clasifica como caché ni se borra. Las
  particiones de cierres las baja OneDrive por el pin; `cierres` reintenta
  solo cada 60 s; la historia CAFCI se baja cuando la pestaña la lee.
  **Carpeta del código, mismo criterio** (11/11; 470 MB de 562 archivos
  "sólo en la nube" eran `proyecto_cauciones_ml` 312 MB y exportaciones
  sueltas en la raíz, con el repo pesando 9,5 MB): `seleccion_codigo` baja
  sólo lo que git versiona (`archivos_versionados` = `git ls-files`; sin git,
  sufijo en `_SUFIJOS_CODIGO` + ≤ 20 MB + fuera de `_SIN_GIT_EXCLUIR`) más
  `certs/` `data/` y `ARCHIVOS_LOCALES` (secrets, auth_store, audit), y fija
  `CARPETAS_CODIGO` (.git, .github, backend, tests, deploy, scripts, certs,
  data) + los archivos de la raíz que git versiona (por nombre; sin git por
  sufijo, `_PATRONES_RAIZ_SIN_GIT`) — la raíz NUNCA; una raíz fijada por el
  pre-flight viejo se destraba. Lo omitido se informa ("N archivos de la
  carpeta no son del código … quedan en la nube").
- **`services/nube.py`** (stdlib): `es_marcador(path)` (bit
  RECALL_ON_DATA_ACCESS / OFFLINE / RECALL_ON_OPEN, un stat), `en_nube(path)`
  (además PINNED / UNPINNED: atributos que sólo pone el motor),
  `es_error_de_nube(exc)` (EINVAL o "Error reading bytes from file"),
  `ilegible_por_nube(path, exc)` = marcador, o firma del error Y archivo en
  carpeta de nube — un EINVAL a secas sobre un archivo común NO es nube (el
  CRT mapea a EINVAL otros errores de Win32; el writer tiene que poder
  apartarlo como siempre), `remedio(path)`. Fuera de Windows todo es False.
  `fijar` (`tools/onedrive.py`) corre el `attrib /S` recursivo ANTES que el
  de la raíz: el pin de la raíz es lo que decide no volver a fijar en el
  próximo arranque, así un timeout / Ctrl+C a mitad del recursivo se
  reintenta. **El writer nunca aparta un marcador como `.corrupto-`**:
  `_apartar_si_corrupto` (`zipfile.is_zipfile` TRAGA el EINVAL y devolvía
  False → `os.replace` de la base COMPARTIDA, que viajaba a SharePoint y a
  todas las PCs) lo salta y sigue del espejo fiel; `_leer_base` (Excel
  marcador + espejo no fiel), `_apartar_fx_ilegible` y `append_acciones`
  tiran RuntimeError sin tocar nada (el autosave reintenta); `cafci._load`
  loguea UN warning por lote ilegible (antes uno por archivo, saturaba el
  ring de /admin) y, si todos son marcadores, el error de la pestaña lo dice
  con el remedio.
- **`services/datos_nube.py`** (Windows; `DATOS_NUBE=0` apaga): en el
  lifespan ANTES de leer posiciones / especies, `chequear_arranque()` escanea
  las mismas carpetas (scandir con atributos, decenas de ms, sin abrir
  archivos) y deja UNA línea con cuántos faltan por carpeta, cuántos son
  esenciales y el remedio (`listo en …` lleva `⚠ N archivos de datos sin
  bajar`); si faltan esenciales o el escaneo quedó `incompleto` (una carpeta
  no se pudo listar: lo de adentro NO se chequeó, no cuenta como "todo
  bajado"), un thread re-escanea cada `_CADA_S` (60 s, hasta 8 h) y cuando
  ya no hay esenciales pendientes y el escaneo es completo corre
  `_recargas()`: primero `memos` (`espejo.reset_memo`, `_fechas_cache` y
  `_manifest_cache` del writer, `base_export.invalidar()` — TODO lo cacheado
  por firma mtime+tamaño: la hidratación NO cambia ni uno ni otro y esos
  memos no se enteran solos; `espejo_valido` tampoco memoiza un veredicto
  tomado sobre un marcador o sin firma), después `positions.refresh`,
  `delta_especies.refresh` (por fin con un caller), `cafci.refresh`,
  `historico_byma.refresh`, `fx_hist.refresh`, `acciones_hist.refresh`. Un
  loader que devuelve `loaded: False` (atrapan su excepción y la dejan en
  `error`) NO es una recarga lograda: se loguea y el vigilante reintenta en
  la vuelta siguiente. Tarjeta "Archivos de datos (OneDrive)" en /admin ·
  Salud (`status()`, pill roja `error` mientras falte algo esencial, una
  carpeta no se pudo listar o el escaneo falló). `main.py`
  loguea además el `error` de positions / delta_especies cuando no cargan.
  Regresión: `tests/test_nube_marcadores.py` y los casos `--datos` de
  `tests/test_onedrive.py`.

## Clon sano al arrancar (`backend/tools/repo_sano.py`, 12/11)

Dos PCs del desk arrancaron con un `especies.py` que OneDrive dejó a medias
(`NameError: S13N6` en la línea 29772; en el repo la ficha está en la 467 y el
`Bono` en la 30037) y `especies-DAM-NB-RC.py` al lado (copia en conflicto de
OneDrive: dos PCs guardaron el archivo a la vez): sin universo de bonos, 500 en
todo. El .bat corre `repo_sano` (stdlib) DESPUÉS del pre-flight de OneDrive
del código y ANTES del de datos / pip: (1) `git status --porcelain -z` y
`git checkout HEAD --` de los VERSIONADOS que difieren del repo, menos
`PROTEGIDOS` (`especies.py`: lo edita el desk a mano, se respeta y se avisa),
`ESCRIBE_LA_APP` (`bcra_data_backup.json`, `bymaprices.xlsx`) y los
LANZADORES (`es_lanzador`: `.bat` / `.cmd` / `.command` de la raíz — cmd.exe
relee el .bat que está corriendo por offset de bytes, reescribirlo a mitad
de camino lo deja ejecutando basura; se avisa "al cerrar, git checkout");
lo no versionado (secrets, certs/, data/) no se toca, y lo que está en el
índice pero no en HEAD (`A`/`R`/`C`: `git add` sin commit) se ignora porque
abortaría el lote entero del checkout; (2) copias en conflicto de un
versionado (`x-PC.py`, `x (conflicted copy …).py`, `x (1).py`:
`copias_en_conflicto` + `igual_al_repo` por `git hash-object`) idénticas al
repo se borran, distintas se avisan y se dejan (pueden traer fichas de otra
PC), y si no se pudieron comparar (None) también se dejan con su aviso; (3)
`chequear_especies` (AST sobre BYTES — mismo BOM / coding cookie que el
import, un archivo cortado a mitad de un carácter es "sintaxis" —, sin
ejecutar: `Bono(X)` sin ficha X, nombres de la lista final; los nombres se
juntan como el import: a nivel módulo y adentro de if / for / while / try /
with, por tupla y walrus, más los públicos de un `from utils import *`
hermano — si ese módulo no se lee, no se acusa a nadie) → roto o FALTANTE
(`est.borrados`) = `EXIT_ESPECIES_ROTO` (4) y el .bat pregunta con `choice`
(default N a los 60 s; sólo la S restaura: Ctrl+C = errorlevel 0 y 255 de
error también cancelan) antes de `--restaurar-especies`, que guarda el roto
en `%LOCALAPPDATA%\bonos\conflictos\especies-roto-<fecha>.py`
(`dir_conflictos`, `BONOS_LOCAL_DIR`), repone el del repo y lo VUELVE a
chequear (el del repo también roto → 4 otra vez, "corregirlo en git"; no
pude → 1; en ese modo una excepción propia o un `git status` fallido
también devuelven 1, nunca 0) — NUNCA solo: puede tener trabajo del desk.
`REPO_SANO=0` apaga; `REPO_AUTOPULL=1` suma `git fetch` + `merge --ff-only`
de la rama actual (sólo sin `especies.py` tocado; antes repone del repo lo de
`ESCRIBE_LA_APP` que el pull también trae — si no, "would be overwritten";
divergente = aviso con el `reset --keep`, nunca forzado) — apagado por
default porque el `.git` también viaja por OneDrive. Sin git / sin `.git` /
`git status` que falla / excepción propia: exit 0 y la app sigue.
`backfill_historico.bat` lo corre `--quiet`. Revisión adversarial del 12/11
(10 hallazgos, todos con test). Regresión: `tests/test_repo_sano.py` (repo
git real en tmp).

## Versiones mezcladas entre PCs (10/12) — nunca bajar de versión, un proceso = una versión

El desk mandó dos capturas de la barra: la plantilla de una versión con el
JavaScript de otra, y al rato al revés; "cuando otro abre la app en su PC se
me ve mal". Dos causas, las dos de tener el clon (con su `.git`) en OneDrive:

**1. Una PC le bajaba la versión a todas** (`backend/tools/repo_sano.py`). El
`.git` viaja por OneDrive igual que los archivos, pero no al mismo tiempo: una
PC puede tener ya los archivos de la versión nueva (los trajo OneDrive desde
la PC que hizo `git pull`) y todavía el repositorio de la anterior. Para ESA
PC los archivos nuevos "difieren del repo", y el paso 1 de `repo_sano` los
devolvía a la versión VIEJA — que OneDrive repartía a todas, la que había
actualizado incluida, y cada arranque de cada PC volvía a tirar para su lado.
- **Sólo se restaura desde un repositorio que tiene la última versión**:
  `referencia(root)` = `git ls-remote origin refs/heads/main` (un pedido de
  ~1 s, tope `_RED_TIMEOUT_S` 8 s, SÓLO si hay algo que restaurar) y `al_dia`
  si el HEAD local CONTIENE ese commit (es ése o uno posterior: la PC que
  desarrolla). `atrasado` (HEAD viejo, u otra rama que no lo contiene) o
  `sin_verificar` (sin red, GitHub bloqueado) → no se toca NADA y se explica
  ("otra PC actualizó y OneDrive todavía está trayendo los archivos: cuando
  termine, cerrá y volvé a abrir"). `--forzar` restaura igual. Un clon sin
  remoto `origin` (copia suelta, tests) se comporta como siempre.
  `REPO_RAMA_PRINCIPAL` cambia la rama de referencia (default `main`).
- Los `git` del paso corren con `GIT_OPTIONAL_LOCKS=0` (`git status` ya no
  reescribe `.git/index`: cada PC lo reescribía en cada arranque con los
  mtimes de SU disco y OneDrive dejaba copias en conflicto adentro de `.git`)
  y `GIT_TERMINAL_PROMPT=0`.
- especies.py, lo que la app reescribe y los lanzadores siguen como estaban.
- **La PC del desk se queda en `main`.** La rama de trabajo de Claude se
  reescribe después de cada merge (squash + reinicio): un clon parado ahí
  queda con commits que ya no existen y el próximo `git pull` choca (pasó el
  10/12, conflicto en CLAUDE.md). Arreglo: `git merge --abort`, `git fetch
  origin`, `git checkout -B main origin/main`.
- Regresión: `tests/test_repo_sano.py` (un "GitHub" bare y dos clones: el
  caso del 10/12, al día, adelantado, otra rama, sin red, `--forzar`, índice
  intacto).

**2. Una app abierta mezclaba versiones** (`backend/services/version_proceso.py`).
El Python de un proceso está en memoria, pero las plantillas se releían del
disco (Jinja `auto_reload`) y el CSS / JS se servían del disco: cuando los
archivos cambiaban debajo, la app quedaba con el Python de una versión y el
HTML / CSS / JS de otra (y una plantilla nueva que usa algo que el Python
viejo no tiene es un 500 en todas las pantallas).
- **Estáticos en memoria**: `foto_estaticos(STATIC_DIR)` al crear la app (860
  KB, 20 archivos) y `_StaticInmutable.get_response` sirve de ahí (ETag, 304,
  HEAD, mismo `Cache-Control` de siempre); lo que no está en la foto cae al
  disco. `app.state.estaticos_foto`. Los archivos del add-in de Excel
  (`/static/excel/*`) también: el `functions.js` que baja Excel es el de la
  versión del server que lo atiende, y `/salud` compara el complemento de cada
  Excel contra ESE (`version_proceso.estatico("excel/functions.js")` en
  `salud._addin_version`), no contra el que haya en disco. **Quien necesite
  leer un estático tal como se sirve usa `version_proceso.estatico(rel)`.**
- **Plantillas fijas**: `templates.env.auto_reload = False` y el lifespan las
  precarga TODAS en un thread (`precargar_plantillas`: 128; el cache de Jinja
  es de 400). Sin la precarga, una plantilla usada por primera vez a las dos
  horas se compilaría del disco de ese momento. De paso hay un test que
  compila todas las plantillas.
- **Vigilante** (`iniciar()` al EMPEZAR el lifespan, thread, cada `CADA_S` 45
  s, marca `latido` `version`): foto del código al arrancar (los `.py` de la
  raíz y `backend/` menos tests / tools / docs y sin los `.md`: tamaño, mtime
  y huella blake2b; 288 archivos, 40 ms la foto y 2,5 ms cada comparación) y
  `comparar` por CONTENIDO (OneDrive retoca fechas sin cambiar nada; un
  archivo nuevo —copia en conflicto, temporal— no cuenta; uno del mismo
  tamaño que no se puede leer en ese momento tampoco). Un cambio se avisa
  cuando dura más de `_GRACIA_S` (20 s: una escritura a medias no cuenta) y
  el aviso se retira si el disco vuelve a ser el del arranque. `estado()` →
  `/market/health` lleva `reiniciar: true` (cartel fijo de `app.js
  checkReinicio`: "La app se actualizó en esta PC · para tomar la versión
  nueva hay que cerrarla y volver a abrirla", click = Salud) y `/salud` suma
  «Versión de la app» (`salud._version`). Una edición a mano de `especies.py`
  también lo dispara: a propósito, la ficha nueva recién entra al reiniciar.
- **Desarrollo**: `OMS_RELOAD=1` (uvicorn `--reload`) o `APP_VERSION_FIJA=0`
  vuelven a leer plantillas y estáticos del disco en cada pedido. **Si
  trabajás una plantilla o un CSS con un server de prueba (`dev_ticks`,
  Playwright), arrancalo con `APP_VERSION_FIJA=0` o reinicialo después de
  cada cambio**: sin eso vas a ver la versión del arranque.
- Queda afuera: un módulo de Python que el proceso importa por primera vez
  DESPUÉS de que el disco cambió se carga con el código nuevo (los imports
  perezosos); para ese momento el cartel de reinicio ya está en pantalla. Y
  una app que ARRANCA con OneDrive a medio traer la versión corre lo que haya:
  `repo_sano` lo avisa en la ventana, pero no hay con qué saber qué falta.
- Si el desk quiere que cada PC se actualice sola al abrir (sin esperar a
  OneDrive ni a que alguien haga `git pull`): es `REPO_AUTOPULL=1`, hoy
  apagado porque todas las PCs escribirían el `.git` compartido. La salida de
  fondo es un clon LOCAL por PC (fuera de OneDrive, como en las Mac) con los
  archivos compartidos (secrets, auth_store, data/, certs/) en la carpeta de
  OneDrive: cambia cómo trabaja el desk con `especies.py`, se decide con ellos.
- Regresión: `tests/test_version_proceso.py` + caso `reiniciar` de
  `tests/ui_shell_harness.cjs`.

## Estado por máquina fuera de OneDrive (15/10)

El desk vio `data/` con ~6 GB y el chequeo de arranque bajando 6.522 de 8.449
archivos: miles de `data/market_snapshot-DAM-NB-CIO-<n>.json` (~1,7 MB c/u).
Cada instancia reescribía el snapshot del store (`store_persist`, cada 5 min)
adentro del clon sincronizado; con dos o más PCs corriendo, OneDrive veía el
mismo archivo cambiado en varias máquinas y dejaba la versión perdedora como
copia en conflicto con el nombre de la PC. Lo mismo, en chico, con
`riesgo_pais.json` (30 min), `bna_fx.json` (1 h) y el dump
`cer_completo.generated.csv` de `indices.main()` (cada arranque, en la raíz).
**Regla**: lo que una instancia escribe sola y es de ESA máquina (lo que vio su
feed, lo que bajó su poller) va a `services/estado_local.dir_local()` =
`BONOS_LOCAL_DIR` o `%LOCALAPPDATA%\bonos` (Mac/Linux `~/.local/share/bonos`;
la misma carpeta del journal y de `primary_rechazados.json`), NUNCA a `data/`
ni a la raíz del clon. En `data/` queda sólo lo compartido a propósito:
pizarra y preferencias de escenario (escritas por acción del usuario) y
alertas (además cada instancia las marca disparadas al cruzar: escritura rara;
sus copias en conflicto pueden traer un cambio del usuario y NO se limpian).
`bcra_data_backup.json` sigue reescribiéndose en la raíz con cada
`indices.main()` a propósito (decisión del desk, 15/10): es la semilla
versionada que lee Históricos.
`estado_local.ruta(nombre, env)` = dónde se escribe (respeta
`MARKET_SNAPSHOT_PATH` / `RIESGO_PAIS_PATH` / `BNA_FX_PATH`);
`ruta_lectura` = la local o, si todavía no existe y no hay override, el viejo
de `data/` una vez (el primer arranque abre poblado). `indices.py` calcula la
misma carpeta a mano (es legacy, no importa el backend). La suite apunta
`BONOS_LOCAL_DIR` y `MARKET_SNAPSHOT_PATH` a un tmp (`conftest`).
**Limpieza** (`tools/onedrive.py`, en el .bat antes de bajar nada):
`CACHES_POR_MAQUINA` + `basura_de(carpeta, nombre, edad)` → copias en
conflicto (`<stem>` + `-`/espacio/`(` + … + `<ext>`), temporales `<original>…tmp`
con más de 10 min y el original cuando nadie lo escribió en 7 días (una PC con
la versión anterior todavía corriendo lo sigue tocando hasta reiniciar);
`bcra_data_backup.json` está versionado: sólo sus copias. Sólo en la raíz y
en `data/`, sólo en una carpeta de nube. `escanear` las separa en `basura`
(ni `pendientes` ni `total`) y `borrar_basura` las borra SIN bajarlas (borrar
un marcador "sólo en la nube" no lo descarga; el borrado viaja a SharePoint
—queda en su papelera— y a las otras PCs). Si alguna no se pudo borrar, la
carpeta NO se fija (con el pin OneDrive las bajaría en segundo plano) y se
reintenta en el próximo arranque. Con más de `DETALLE_MAX` (40) pendientes el
progreso sale resumido por carpeta y cada ~10 %, no una línea por archivo.
`--listar` muestra la basura sin borrarla. **`.pyc` fuera del clon** (15/10):
los launchers (los dos .bat y `correr_app.command`) ponen
`PYTHONPYCACHEPREFIX` (`%LOCALAPPDATA%\bonos\pycache`, Mac
`~/.cache/bonos/pycache`) antes del primer python: cada PC escribía sus `.pyc`
en `__pycache__` adentro de la carpeta sincronizada y OneDrive los repartía
(un set por versión de Python, huérfanos, copias `-<PC>.pyc`, una bajada por
`.pyc` al importar). `escanear` junta en `caches_py` los `__pycache__` /
`.pytest_cache` / `.ruff_cache` (siguen en `EXCLUIR`: nunca se bajan) y `main`
los borra con `borrar_caches_py` SÓLO si este proceso corre con el prefijo
(`prefijo_pycache()`; sin él volverían en el próximo import). Un Ctrl+C a mitad de la bajada o
del borrado sale sin traceback y con 0 (cmd pregunta igual si terminar el
.bat; si se sigue, la app arranca y OneDrive baja lo que falte al leerlo) y
no fija la carpeta. Sigue compartido a propósito (no es
esto): `certs/` (SAN convergente entre máquinas, `https_local`),
`auth_store.json`, `oms_audit.jsonl`. Regresión: `tests/test_estado_local.py`
+ `tests/test_onedrive.py` (casos de basura).

## Históricos · Base — ver y bajar los archivos de Delta Bases (13/10)

Pedido del desk ("dónde puedo ver y descargar la base"): pestaña lazy **Base
(ver / bajar)** en Históricos (`hist-base` → `GET /historicos/base`,
`partials/historico_base.html`, `services/base_export.py`, todo sólo
lectura). Tarjeta de archivos: base px/tasas (xlsx + espejo parquet, ¿espejo
fiel?, ruedas / filas / reales / desde-hasta del `_resumen_base_cached` del
writer), serie FX (xlsx + parquet, `fx_hist.status()`), cierre completo
(particiones: cuántas, desde-hasta, bytes; listado memoizado por
`cierres.signature()`) y acciones; un `os.stat` por archivo. Vista: las
últimas N filas de la base px/tasas (todas las columnas, pre-formateadas
es-AR) filtradas por Código / rango; `base_export.frame()` lee la base UNA
vez por `hw._firmas_base` (parquet si el espejo vale, si no el Excel; sin
apartar ni regenerar nada) y la deja en memoria compacta (`category`, ~10 MB
por 250 ruedas) — `historico_byma` sólo guarda seis métricas por código, no
sirve para symbol / cierre previo / fuente / hora. Descargas: `GET
/historicos/base/archivo?que=px_xlsx|px_parquet|fx_xlsx|fx_parquet|acciones`
(FileResponse por chunks, clave CERRADA → ruta; nunca texto del usuario),
`GET /historicos/base/cierre?fecha=AAAA-MM-DD&fmt=parquet|csv` (la fecha se
busca en `cierres.particiones()`), `GET /historicos/base.csv?codigo&desde&hasta`
(CSV es-AR `;` + coma decimal + BOM en BYTES, por tramos de `CSV_CHUNK` filas
para soltar el GIL entre llamadas C, `float_format %.15g` — con `%.10g` un
volumen salía `9,12e+11` —, tope `CSV_MAX_FILAS`). Las tres rutas mandan
`Content-Encoding: identity` y `main._SSESinGzip` les saca el
`Accept-Encoding` (`_SIN_GZIP`): un xlsx / parquet ya viene comprimido y el
CSV grande no vale el CPU del server. Antes del 200 de una descarga se lee
UN byte en el executor (`probar_lectura`): FileResponse abre el archivo
después de mandar los headers y un marcador de OneDrive sin bajar / un
archivo en uso dejaba un 200 cortado → ahora 503 con motivo. `?codigo=` pasa
por `_codigo_qs` (sin caracteres de control: un `%0d%0a` llegaba al
`Content-Disposition`; el espacio se conserva, "AEROAR 31" es un código).
Jinja renderiza en el executor; HTML cacheado por (parámetros, firmas: base +
FX + cierres + error del frame) en bytes con presupuesto `_BASE_CACHE_BYTES`;
warm = lookup (medido: avg 3,1 · p50 2,9 · p95 4,2 ms; filtro nuevo p95 43
ms). La pestaña nunca muestra rutas absolutas (el HTML se cachea sin rol):
sólo el nombre de la carpeta; "configurada pero ausente en esta máquina"
(OneDrive sin sincronizar) y "carpeta sin base todavía" tienen su aviso.
Sub-rutas de Históricos: sólo login (la base no tiene tenencias). Regresión:
`tests/test_historico_base.py`.

## Patas de los soberanos hard-dollar en el histórico (13/10)

Pedido del desk: guardar también la historia de las OTRAS patas de globales y
bonares (no corporativos) con su TIR. `services/patas.py` es el único
resolver: `soberanas()` = por cada nativa de `globales` / `bonares` (base =
nativa sin el sufijo, por SUFIJO y no por ISIN: AO29 / AO29D traen ISIN
placeholder) dos entradas — la pata en PESOS (`AO27`, `GD30`: TIR = precio ÷
FX de referencia del día, MEP para un bonar / CCL para un global, la misma
rama que ya usaban las especies pesos de las ON) y la CRUZADA (`AO27C` de un
bonar, `GD30D` de un global: TIR **directa** = precio crudo contra el flujo
de la ficha nativa; es la TIR por ticker del mercado y difiere de la vista
por pata de Curvas, que convierte con CCL/MEP, en ≈ canje / duration —
depende de la duration del día: con 3 % de canje ≈ 50 bps en GD46, ≈ 150 en
AL30, 300-450 en AO27). `build_rows` las emite DESPUÉS del loop de curvas
desde esa lista propia (NO entran a `build_curve_codes`: Curvas / Inicio /
Escenario / Qué pasó no las heredan), `Código` = ticker de la pata (el
lector dedupea por Código + fecha: con el código de la ficha se pisarían),
`symbol` = su ticker, precio crudo de pantalla, columnas nuevas `Pata` ∈
ARS / MEP / CABLE (`espejo.COLS_TEXTO`) y `FX` = tipo de cambio por el que
se dividió un precio en pesos (`espejo.COLS_NUMERICAS`; también en las
especies pesos de ON — reproducibilidad: la recaptura de las 17:31 pisa el
CCL/MEP del archivo FX). `_fila_rc` / `_filas_desde_feed` usan el mismo
resolver (antes `bond_meta('AO27C')` = {} caía en `sin_calc` en silencio) y
con AL30 + AL30C + AL30D en la base `_fx_desde_filas` por fin resuelve el
FX de cierre para la reconstrucción desde la base (cada pata por separado
en la primera base que la tenga: sin AL30C en D+1 el CCL sale de GD30 /
GD30C). `_metricas_por_simbolo`
→ la partición de cierres lleva `tirea` en el símbolo de la pata. Lectores:
`price_action.serie_de` acepta una pata sin ficha (cierres → base) y
`_grupos_especies` suma "Bonos · patas pesos / C / D (soberanos)". Costo
medido: +30 TIR (≈ +100 ms, medido 98 ms; `soberanas()` < 0,1 ms) una vez por
día en el thread del autosave; cero en requests. Regresión: `tests/test_patas_soberanas.py`.

## Índice Merval clavado (14/10)

El desk veía el I.MERVAL quieto mientras las acciones se movían. El índice
puede estar en el store bajo VARIAS variantes de string (`equities.
MERVAL_SYMBOLS`: `… I.MERVAL - 24hs` / `- CI` / sin plazo / `I.MERVAL`, más lo
que `main` suma del universo del broker) y `merval_snapshot()` memoizaba la
PRIMERA con dato y la usaba para siempre: una `… - 24hs` con un cierre viejo
(snapshot persistido o una CL suelta) tapaba a la variante que recibía el IV
en vivo (reproducido en test). Ahora `merval_candidatos()` (variantes
conocidas + cualquier símbolo con 'MERVAL', re-escaneo sólo cuando cambia el
tamaño del store o cada `_MERVAL_RESCAN_S`) y `merval_snapshot()` elige la de
`updated_at` más reciente, prefiriendo las que traen `last` (IV) sobre las
sólo-cierre; un snapshot restaurado del disco conserva su `updated_at`
original y pierde contra uno vivo. Lo usan el panel Líderes (fila `data-pin`),
el tape e Inicio. `GET /market/diag` → `indices` = variantes en el store
(last / close / last_ts / updated_at / seq) y `elegido`: ahí se ve bajo qué
string manda el broker el IV en cada máquina. Regresión:
`test_tape_equities.test_merval_snapshot_elige_la_variante_que_el_feed_actualiza`.
**MSCI Merval = `MMSCI` (22/10)**: el índice pasó a llamarse MSCI Merval y el
broker lo publica con el ticker `MMSCI` (desk). `equities.MERVAL_SYMBOLS`
lleva primero las variantes `MMSCI` / `I.MMSCI` (con y sin plazo) y conserva
las de `I.MERVAL` por si el broker las sigue mandando; `equities.
es_simbolo_indice(s)` (tokens `INDICE_TOKENS` = MMSCI, MERVAL) reemplaza al
`"MERVAL" in s.upper()` del escaneo de candidatos y del seed con el universo
del broker en `main`; `merval_snapshot` sigue eligiendo la variante que el
feed actualiza, así el cambio de nombre no deja el índice clavado en el
cierre viejo de I.MERVAL. La etiqueta VISIBLE es "MSCI Merval" (tape:
"MSCI Merval" / "MSCI Merval US$", Inicio, fila `indice` de Líderes
—`merval_row()["code"]`—, "vs MSCI Merval" en Históricos · Acciones; desk
22/10) pero el ticker interno del histórico sigue siendo `MERVAL`
(`historico_writer.MERVAL_TICKER`, `price_action.MERVAL`, el código que se
tipea en Comparar: la serie de acciones no se parte); `backfill_acciones._MERVAL_SYMS` prueba MMSCI / I.MMSCI antes que los
nombres viejos en BYMA Open Data; `dev_ticks` siembra `MERV - XMEV - MMSCI -
24hs`. Regresión: `test_tape_equities.test_indice_msci_merval_mmsci_es_el_ticker_nuevo`.
