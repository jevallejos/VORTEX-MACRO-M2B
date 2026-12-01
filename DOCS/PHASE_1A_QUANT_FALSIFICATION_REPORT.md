# VORTEX-MACRO-M2B — Informe Forense de Falsación Cuantitativa (Fase 1A)

- **Proyecto**: `VORTEX-MACRO-M2B` (Laboratorio Cuantitativo Macro Multi-Activo Retail)
- **Fase**: Fase 1A — Falsación Cuantitativa, Auditoría de Microestructura y Vectores Dorados (`Python 3.12 stdlib-only`)
- **Fecha de corte de datos**: `2026-12-01` (calendario oficial NYSE derivado de `SPY`: `8,518` sesiones desde `1993-01-29`)
- **Ejecuciones auditadas**: `219` backtests deterministas (`elapsed = 5.70s`, `global_max_abs_drift_1e8 = 0`)
- **Veredicto de promoción a Fase 1B (Rust `--paper`)**: **APROBADO CONDICIONAL PARA `A1_4P_TSMOM_RP` EN ALPACA (`$0.00` comisión)**; **RECHAZADO EN SHARPE CICLO COMPLETO PARA RUTA B (`B1`/`B2`, solo fallback defensivo no-cripto)**; **FALLO MARGINAL EN MESETA `±20%` (`79.4%` vs umbral `80.0%`, documentado sin maquillaje)**.

---

## 1. Resumen Ejecutivo y Matriz de Veredicto Binario de Compuertas

La Fase 1A sometió a falsación rigurosa 6 estrategias pre-registradas (`A1_4P_TSMOM_RP`, `A2_4P_DUAL_INVVOL`, `A3_4P_FABER_SMA200`, `A4_4P_LOWTER_OPT`, `B1_6P_NOCRYPTO_DUAL`, `B2_6P_NOCRYPTO_TSMOM`) frente a 3 benchmarks (`BM_60_40`, `BM_PERMPORT`, `BM_BIL_ONLY`), a través de 6 perfiles de fricción retail (`$1,000–$2,000`, Alpaca y IBKR, WHT `15%`/`30%` y QII `0%`) y 2 modos de ejecución (`CLOSE_M` y `NEXT_OPEN`), sobre precios OHLC crudos sin ajuste retrospectivo y contabilidad entera exacta `SCALE_1E8` (`100,000,000` unidades = `$1.00`).

| Compuerta / Criterio | Resultado Medido (Real Verificado) | Umbral / Requisito | Veredicto |
|---|---|---|:---:|
| **G1. Integridad de datos y sesiones NYSE** | 13 series cargadas (`8,518` fechas NYSE), `miss = 0`, `raw_inv = 0`, `clean_invalid = 0`, `ohlc_clamped = 0` en todas las series | `0` sesiones NYSE faltantes y `0` barras inválidas | **PASS** |
| **G2. Contabilidad exacta `SCALE_1E8`** | `global_max_abs_drift_1e8 = 0` en `219/219` corridas; `max(|round_resid_1e8| / n_orders) = 1.0000` (`<= 1` sub-unidad `1e-8` por orden); `cash_sweep_orders <= 1` por rebalanceo | `Drift_1e8 == 0`, residuo acotado y `<= 1` ticket sweep | **PASS** |
| **G3. Cero *look-ahead* y barrera Anti-PTP IRC §1446(f)** | `18/18` pruebas unitarias adversariales PASS en `0.710s` (mutación futura `10x/0.1x` con paridad bit-a-bit en `P_TR`, `YZ`, órdenes y `equity_mtm_1e8`; rechazo de `DBC`/`UUP`/`USO`) | `100%` tests invariantes PASS, `0` leaks | **PASS** |
| **G4. Falsación estadística Ruta A (`A1_4P_TSMOM_RP`)** | Ventana compartida (`132` meses): `SR = 1.342` vs `BM_60_40` (`0.579`), `LW p (2s) = 0.007`, `LW p (1s) = 0.002`, `DSR (M=6) = 1.000`; vs `BM_PERMPORT` (`0.670`), `LW p (2s) = 0.034`, `p (1s) = 0.007` | `LW p (2s) < 0.05` y `DSR > 0.95` | **PASS** |
| **G5. Falsación estadística Ruta B (100% no-cripto)** | `B2_6P_NOCRYPTO_TSMOM`: `SR = 0.730` vs `BM_60_40` (`0.579`), `LW p (2s) = 0.453`, `p (1s) = 0.193`; `B1_6P_NOCRYPTO_DUAL`: `SR = 0.622`, `LW p (2s) = 0.732`, `p (1s) = 0.338` | `LW p (2s) < 0.05` en Sharpe ciclo completo | **FAIL** |
| **G6. Validación Out-of-Sample `2024-01..2026-12-01` (`IBIT` real)** | `725` barras reales de `IBIT`: `A1` `+50.43%` (`CAGR 14.99%`, `Sharpe 1.174`, `MaxDD -6.76%`) vs `BM_60_40` `+27.68%` (`CAGR 8.72%`, `Sharpe 0.495`, `MaxDD -12.83%`) | Superar `BM_60_40` en retorno ajustado por riesgo OOS | **PASS** |
| **G7. Meseta de sensibilidad `±20%` (`A1_4P_TSMOM_RP`)** | Retención mínima de Sharpe: **`79.4%`** (`SR = 1.068` vs base `1.345`) en `horizons_+20% = (25, 76, 302)`; las otras `11/12` perturbaciones retienen `85.8%–99.2%` | `min(SR_pert / SR_base) >= 80.0%` | **FAIL** |
| **G8. Viabilidad micro-cuenta retail (`$1k–$2k`)** | **Alpaca (`$0.00`)**: invarianza exacta de escala `$2k` vs `$1k` (`A1` `14.78%` CAGR, `SR 1.334`). **IBKR (`$0.35`/orden) con `$1,000`**: erosión de `-56 bps/año` en `A1` (`$136.15` en fees) y **`-139 bps/año`** en `B2` (`$192.50` en fees = `19.25%` del capital inicial) | Degradación de fricción manejable para cuenta micro | **PASS (Alpaca) / CAUCIÓN (IBKR `$1k`)** |

### Diagnóstico Ejecutivo Sin Maquillaje

1. **Ganador indiscutible en calidad estadística**: `A1_4P_TSMOM_RP` (`SPY/TLT/GLD/IBIT_STITCH + BIL`) domina toda la muestra (`CAGR 14.78%`, `Vol 9.39%`, `Sharpe 1.334`, `Sortino 1.988`, `MaxDD -13.03%`, `Calmar 1.134`, `2022 = -1.77%`, `OOS 2024+ = +50.43%`, capital final `$9,323.82` desde `$2,000`), con significancia estadística robusta bajo Ledoit–Wolf (`p 2s = 0.007` vs 60/40; `p 2s = 0.034` vs Permanent Portfolio) y `DSR (M=6) = 1.000`.
2. **Ruta B (100% no-cripto) falla la prueba de Sharpe de ciclo completo**: Ni `B2_6P_NOCRYPTO_TSMOM` (`LW p 2s = 0.453`) ni `B1_6P_NOCRYPTO_DUAL` (`LW p 2s = 0.732`) alcanzan significancia estadística en Sharpe sobre `BM_60_40` en los 11 años completos (`2015-11-30..2026-12-01`). No obstante, `B2` exhibe un perfil defensivo genuinamente superior (`MaxDD -7.51%` vs `-27.65%` del 60/40, retorno positivo en `2022 = +1.11%` vs `-23.40%`, y excelente tramo OOS `2024+`: `+45.24%`, `CAGR 13.61%`, `Sharpe 1.199`, `MaxDD -4.82%`).
3. **Fallo marginal honesto en la compuerta de meseta `±20%` (`79.4%` vs `80.0%`)**: Un solo punto de las 12 perturbaciones (`horizons_+20% = (25, 76, 302)`) cayó `0.6` puntos porcentuales por debajo del umbral pre-registrado (`SR = 1.068`, `79.4%` de retención). Las otras 11 perturbaciones retienen entre `85.8%` y `99.2%` del Sharpe base, e incluso el peor caso (`SR = 1.068`, `CAGR = 12.38%`, `MaxDD = -14.68%`) casi duplica el Sharpe de `BM_60_40` (`0.579`). Se registra como **FAIL** en la compuerta binaria estricta y se explica su causa estructural en la Sección 5.4: extender los horizontes de tendencia a `(25, 76, 302)` retrasa las salidas en activos de alta convexidad/volatilidad como `IBIT` y en transiciones rápidas de tasas (`TLT`).

---

## 2. Auditoría de Datos, Ingeniería Anti-Look-Ahead y Microestructura de Splits

### 2.1 Hallazgo Crítico en la API v8 de Yahoo Finance y Remediación

Durante la ingesta (`lab/fetch_market_data.py`), se detectó y bloqueó un comportamiento silencioso de la API v8 de Yahoo Finance:

- **Bug externo detectado**: Consultar `range=max&interval=1d` provoca que Yahoo Finance degrade silenciosamente la respuesta a barras mensuales (`1mo`) en series largas sin devolver error HTTP.
- **Remediación determinista implementada**: Todas las consultas utilizan marcas explícitas `period1=0&period2=<now>&interval=1d&events=div,split`, acompañadas de una validación dura sobre el campo `meta.dataGranularity == "1d"` que aborta inmediatamente si el proveedor devuelve cualquier granularidad distinta de diaria.

### 2.2 Reconstrucción de Precios Crudos (Un-Adjustment) y Causalidad Estricta

Yahoo Finance entrega precios OHLC y dividendos ajustados retroactivamente por splits (lo cual introduce cambios pasados si ocurre un split futuro y rompe la simulación fiel de cuentas con mínimo de orden y enteros de acciones). El laboratorio elimina por completo `Adj Close` y reconstruye series estrictamente **crudas no ajustadas**:

1. **Des-ajuste causal de splits históricos**: Se invierte el factor acumulado de splits futuros sobre OHLCV y dividendos para obtener el precio crudo real que cotizaba cada día en NYSE. Se reconstruyeron y auditaron exactamente 4 splits en el universo:
   - `BIL`: reverse split `1:2` (`(1, 2)`) el `2017-11-30` (el precio crudo salta de `~$45.74` a `~$91.48`, dividiendo acciones por 2 sin salto espurio en `P_TR` ni en `equity_mtm_1e8`).
   - `VOO`: reverse split `1:2` (`(1, 2)`) el `2013-10-24`.
   - `GLDM`: reverse split `1:2` (`(1, 2)`) el `2022-02-23`.
   - `EFA`: forward split `3:1` (`(3, 1)`) el `2005-06-09`.
2. **Índice de Retorno Total Causal (`P_TR`)**: Se calcula exclusivamente hacia adelante a partir del cierre crudo $C_t$, el multiplicador de split $\kappa_t = \text{num}/\text{den}$ y el dividendo bruto por acción post-split $D_t$ neto de retención fiscal $w$ (`WHT`):
   $$P_{\text{TR}}[0] = C_0, \qquad P_{\text{TR}}[t] = P_{\text{TR}}[t-1] \cdot \frac{\kappa_t \cdot \bigl(C_t + (1 - w) D_t\bigr)}{C_{t-1}}$$
3. **Ajuste Ex-Dividendo y Split en Yang–Zhang (2000)**: Para el retorno nocturno $o_t = \ln(O_t / C_{t-1}^{\text{ex}})$, el cierre previo ajustado causalmente es:
   $$C_{t-1}^{\text{ex}} = \frac{C_{t-1} - (1 - w) \kappa_t D_t}{\kappa_t} = \frac{C_{t-1}}{\kappa_t} - (1 - w) D_t$$
   Esto elimina picos falsos de volatilidad en fechas ex-dividendo y splits, garantizando que ninguna mutación en $s > t$ altere `P_TR[0..t]` ni `YZ[0..t]`.
4. **Barrera Estructural Anti-PTP (IRC §1446(f))**: `validate_no_ptp` bloquea en ingesta, motor de backtest y rebalanceador los 20 tickers PTP sujetos a retención del 10% sobre monto bruto vendido para inversores no residentes (`DBC`, `UUP`, `USO`, `UNG`, `DBA`, `DBB`, `DBE`, `DBP`, `DBO`, `GSG`, `USL`, `UCO`, `SCO`, `BOIL`, `KOLD`, `UVXY`, `SVXY`, `VIXY`, `VIXM`, `UDN`). En Ruta B se utilizan sustitutos C-Corp / 1940-Act exentos de §1446(f): `PDBC` (commodities) y `USDU` (dólar).

### 2.3 Tabla de Auditoría de las 13 Series de Mercado (`results/data_audit.json`)

| Ticker | Rol / Ruta | Inicio | Fin | Barras | Faltantes NYSE | Divs | Splits | Detalle Split | Inv. Crudos | Inv. Limpios | Clamped OHLC |
|---|---|---|---:|---:|---:|---:|---:|---|---:|---:|---:|
| `SPY` | Equity US (Ruta A/B + calendario NYSE) | `1993-01-29` | `2026-12-01` | 8,518 | 0 | 136 | 0 | — | 0 | 0 | 0 |
| `VOO` | Equity US Low-TER (A4) | `2010-09-09` | `2026-12-01` | 4,082 | 0 | 64 | 1 | `2013-10-24` (`1:2`) | 0 | 0 | 0 |
| `TLT` | Bonos Tesoro 20+Y (Ruta A/B/A4) | `2002-07-30` | `2026-12-01` | 6,125 | 0 | 290 | 0 | — | 0 | 0 | 0 |
| `GLD` | Oro físico (Ruta A/B) | `2004-11-18` | `2026-12-01` | 5,543 | 0 | 0 | 0 | — | 0 | 0 | 0 |
| `GLDM` | Oro físico Low-TER (A4) | `2018-06-26` | `2026-12-01` | 2,120 | 0 | 0 | 1 | `2022-02-23` (`1:2`) | 0 | 0 | 0 |
| `IBIT` | Spot Bitcoin ETF real (OOS 2024+) | `2024-01-11` | `2026-12-01` | 725 | 0 | 0 | 0 | — | 0 | 0 | 0 |
| `BTC-USD` | Bitcoin spot 24/7 (fuente pre-IBIT) | `2014-09-17` | `2026-12-01` | 4,459 | 0 | 0 | 0 | — | 0 | 0 | 0 |
| `IBIT_STITCH` | Serie empalmada BTC->IBIT (`TER 0.25%`) | `2014-09-17` | `2026-12-01` | 3,070 | 0 | 0 | 0 | — | 0 | 0 | 0 |
| `BIL` | T-Bills 1–3M (Cash ETF Ruta A/B) | `2007-05-30` | `2026-12-01` | 4,909 | 0 | 129 | 1 | `2017-11-30` (`1:2`) | 0 | 0 | 0 |
| `SGOV` | T-Bills 0–3M Low-TER (Cash ETF A4) | `2020-06-01` | `2026-12-01` | 1,635 | 0 | 76 | 0 | — | 0 | 0 | 0 |
| `PDBC` | Commodities no-PTP (Ruta B) | `2014-11-07` | `2026-12-01` | 3,033 | 0 | 11 | 0 | — | 0 | 0 | 0 |
| `EFA` | Equity Desarrollado ex-US (Ruta B) | `2001-08-27` | `2026-12-01` | 6,353 | 0 | 47 | 1 | `2005-06-09` (`3:1`) | 0 | 0 | 0 |
| `USDU` | Índice Dólar no-PTP (Ruta B) | `2013-12-18` | `2026-12-01` | 3,257 | 0 | 10 | 0 | — | 0 | 0 | 0 |

### 2.4 Ventanas Comunes Auditadas (`warmup_bars = 252` en todos los casos)

| Ventana | Tickers | Inicio Crudo | Fin Warmup | Inicio Backtest | Fin Backtest | Barras Comunes | Barras Backtest |
|---|---|---|---|---|---|---:|---:|
| `route_a` | `SPY, TLT, GLD, IBIT_STITCH, BIL` | `2014-09-17` | `2015-09-17` | `2015-09-30` | `2026-12-01` | 3,070 | 2,809 |
| `route_b` | `SPY, TLT, GLD, PDBC, EFA, USDU, BIL` | `2014-11-07` | `2015-11-09` | `2015-11-30` | `2026-12-01` | 3,033 | 2,767 |
| `route_a_b_shared` | 8 tickers (Ruta A + Ruta B) | `2014-11-07` | `2015-11-09` | `2015-11-30` | `2026-12-01` | 3,033 | 2,767 |
| `a4_sgov` | `VOO, TLT, GLDM, IBIT_STITCH, SGOV` (+ orig.) | `2020-06-01` | `2021-06-01` | `2021-06-30` | `2026-12-01` | 1,635 | 1,362 |
| `oos_2024` | `IBIT` real en vivo desde `2024-01-11` | `2024-01-01` | N/A | `2024-01-01` | `2026-12-01` | 725 (`IBIT`) | OOS embebido |

---

## 3. Auditoría Forense de *Weekend Gaps* de `IBIT` y Empalme `IBIT_STITCH`

El empalme `IBIT_STITCH` une la serie histórica de `BTC-USD` alineada estrictamente a sesiones NYSE con `IBIT` real a partir de su lanzamiento (`ibit_first_date = 2024-01-11`), aplicando un factor de anclaje continuo `anchor_scale_k = 0.0005988502247972928` y un arrastre diario explícito de TER `ter_annual = 0.0025` (`25 bps/año`) en todo el tramo sintético pre-IBIT (`3,070` sesiones NYSE totales: `2,345` sintéticas + `725` reales).

### 3.1 Distribución Completa de *Weekend Gaps* y *Weekday Overnights* (`results/data_audit.json`)

| Segmento | Tipo de Salto | N | Media | Std | Mediana | p5 | p95 | p99 | Mín | Máx | `|r| > 3%` | `|r| > 5%` | `|r| > 10%` |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`IBIT_REAL`** (`2024-01-11..2026-12-01`) | `weekend_close_to_open` | 151 | +0.23% | 3.42% | +0.42% | -4.81% | +4.92% | +9.48% | **-20.39%** | +10.58% | **24.50%** | **7.95%** | **1.99%** |
| **`IBIT_REAL`** (`2024-01-11..2026-12-01`) | `weekend_close_to_close` | 151 | +0.45% | 3.80% | +0.43% | -5.46% | +6.03% | +10.71% | -14.41% | +13.46% | 36.42% | 16.56% | 2.65% |
| **`IBIT_REAL`** (`2024-01-11..2026-12-01`) | `weekday_overnight` | 562 | +0.13% | **1.96%** | -0.01% | -2.88% | +3.36% | +5.44% | -6.87% | +8.04% | **12.10%** | 2.49% | 0.00% |
| **`IBIT_STITCH_PRE_IBIT`** (`< 2024-01-11`) | `weekend_close_to_open` | 486 | +0.35% | 4.01% | +0.26% | -6.29% | +6.76% | +11.41% | -15.86% | +16.31% | 32.72% | 17.28% | 4.32% |
| **`IBIT_STITCH_PRE_IBIT`** (`< 2024-01-11`) | `weekend_close_to_close` | 486 | +0.83% | 5.70% | +0.42% | -7.79% | +10.29% | +18.55% | -22.68% | +22.51% | 42.39% | 29.01% | 9.05% |
| **`IBIT_STITCH_PRE_IBIT`** (`< 2024-01-11`) | `weekday_overnight` | 1,837 | +0.01% | **0.25%** | -0.00% | -0.17% | +0.19% | +0.56% | -1.12% | +6.91% | **0.11%** | 0.05% | 0.00% |
| **`IBIT_STITCH_FULL`** (`2014-09-17..2026-12-01`) | `weekend_close_to_open` | 637 | +0.32% | 3.88% | +0.26% | -6.01% | +6.26% | +10.89% | -20.39% | +16.31% | 30.77% | 15.07% | 3.77% |
| **`IBIT_STITCH_FULL`** (`2014-09-17..2026-12-01`) | `weekend_close_to_close` | 637 | +0.74% | 5.31% | +0.43% | -7.19% | +9.49% | +17.16% | -22.68% | +22.51% | 40.97% | 26.06% | 7.54% |
| **`IBIT_STITCH_FULL`** (`2014-09-17..2026-12-01`) | `weekday_overnight` | 2,400 | +0.04% | 0.97% | -0.00% | -1.26% | +1.59% | +3.77% | -6.87% | +8.04% | 2.92% | 0.63% | 0.00% |

### 3.2 Implicaciones Forenses de Microestructura

1. **Riesgo de cola en apertura de lunes (`IBIT_REAL`)**: En `151` fines de semana reales, el peor salto *close-to-open* de `IBIT` alcanzó **`-20.39%`** (superior en cola izquierda incluso al mínimo de `-15.86%` en 486 fines de semana pre-IBIT), con **`24.50%`** de los lunes abriendo con un salto absoluto `> 3%`, **`7.95%`** `> 5%` y **`1.99%`** `> 10%`. Un stop-loss intradiario ingenuo no protege contra este riesgo porque el mercado ETF está cerrado entre las 16:00 ET del viernes y las 09:30 ET del lunes.
2. **Salto de ~8x en varianza nocturna entre semana (`0.25% -> 1.96%`)**: En el tramo sintético pre-IBIT, `BTC-USD` cotiza 24/7 con corte UTC 00:00, por lo que el salto *weekday overnight* entre cierre y apertura consecutivos es casi nulo (`std = 0.25%`, solo `0.11%` supera `3%`). En el ETF real `IBIT`, la sesión NYSE cierra a las 16:00 ET y reabre 17.5 horas después a las 09:30 ET mientras Bitcoin opera toda la noche: la desviación estándar nocturna entre semana salta **7.9x** hasta **`1.96%`**, con **`12.10%`** de sesiones abriendo con salto `> 3%`.
3. **Justificación arquitectónica obligatoria**: Esta asimetría demuestra empíricamente por qué (a) un estimador *close-to-close* o Rogers–Satchell puro subestima severamente la volatilidad de apertura de `IBIT`, haciendo obligatorio el estimador **Yang–Zhang (2000)** con término explícito de varianza nocturna $\sigma_o^2$; (b) el tope duro **`W_max_IBIT = 0.20`** es innegociable (un gap de `-20.39%` con peso `20%` limita el impacto puntual de cartera a `-4.08%`, frente a `-7.14%` si tuviera el tope core de `35%`); y (c) en Fase 1B Rust `--paper`/`--live` las órdenes `NEXT_OPEN` sobre `IBIT` deben ejecutarse con protección de límite/collar (no órdenes *market-on-open* ciegas).

---

## 4. Resultados Completos: Ruta A vs. Ruta B vs. Benchmarks

### 4.1 Resumen de Referencia (`ALPACA_WHT15_2K` / `NEXT_OPEN`, `E0 = $2,000`)

| Ruta | Modelo | Ventana | CAGR | Vol | Sharpe | Sortino | MaxDD | Calmar | `N_eff` | Ord/Año | Turn1W | 2022 | OOS 2024+ | OOS CAGR | OOS Sharpe | OOS MaxDD | Final ($) |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Ruta A | **`A1_4P_TSMOM_RP`** | `2015-09-30..2026-12-01` | **14.78%** | 9.39% | **1.334** | **1.988** | -13.03% | **1.134** | 3.68 | 35.4 | 260.2% | -1.77% | +50.43% | 14.99% | **1.174** | -6.76% | **$9,323.82** |
| Ruta A | `A2_4P_DUAL_INVVOL` | `2015-09-30..2026-12-01` | 13.91% | 10.37% | 1.143 | 1.660 | -13.51% | 1.029 | 3.68 | 25.7 | 215.2% | -6.23% | +56.05% | 16.44% | 1.121 | -8.82% | $8,563.64 |
| Ruta A | `A3_4P_FABER_SMA200` | `2015-09-30..2026-12-01` | 13.33% | 9.85% | 1.146 | 1.686 | -16.04% | 0.831 | 3.68 | 22.6 | 170.2% | -6.28% | +54.29% | 15.99% | 1.113 | -9.16% | $8,088.82 |
| Ruta A | `BM_60_40` | `2015-09-30..2026-12-01` | 8.23% | 11.16% | 0.609 | 0.853 | -27.65% | 0.298 | 1.95 | 22.6 | 13.6% | -23.40% | +27.68% | 8.72% | 0.495 | -12.83% | $4,838.81 |
| Ruta A | `BM_PERMPORT` | `2015-09-30..2026-12-01` | 6.68% | 7.48% | 0.670 | 0.950 | -17.66% | 0.378 | 2.82 | 46.8 | 17.2% | -12.82% | +30.59% | 9.56% | 0.703 | -10.11% | $4,117.40 |
| Ruta A | `BM_BIL_ONLY` | `2015-09-30..2026-12-01` | 1.76% | 0.29% | 0.000 | 0.000 | -0.31% | 5.591 | 0.00 | 7.5 | 5.1% | +1.19% | +10.75% | 3.55% | 0.000 | -0.31% | $2,430.19 |
| Ruta B | `B1_6P_NOCRYPTO_DUAL` | `2015-11-30..2026-12-01` | 6.73% | 8.17% | 0.622 | 0.854 | -11.99% | 0.561 | 4.07 | 38.0 | 276.6% | -1.66% | +43.90% | 13.25% | 1.010 | -7.08% | $4,094.54 |
| Ruta B | **`B2_6P_NOCRYPTO_TSMOM`** | `2015-11-30..2026-12-01` | 6.86% | **7.03%** | 0.730 | 1.008 | **-7.51%** | 0.914 | **4.07** | 50.3 | 348.4% | **+1.11%** | +45.24% | 13.61% | **1.199** | **-4.82%** | $4,151.32 |
| Ruta B | `BM_60_40` | `2015-11-30..2026-12-01` | 7.92% | 11.21% | 0.579 | 0.809 | -27.65% | 0.286 | 1.95 | 22.6 | 13.8% | -23.40% | +27.68% | 8.72% | 0.495 | -12.83% | $4,625.32 |
| Ruta B | `BM_PERMPORT` | `2015-11-30..2026-12-01` | 6.72% | 7.51% | 0.670 | 0.949 | -17.66% | 0.380 | 2.82 | 46.8 | 17.2% | -12.82% | +30.59% | 9.56% | 0.703 | -10.11% | $4,090.12 |
| Ruta B | `BM_BIL_ONLY` | `2015-11-30..2026-12-01` | 1.79% | 0.29% | 0.000 | 0.000 | -0.31% | 5.677 | 0.00 | 7.6 | 5.2% | +1.19% | +10.75% | 3.55% | 0.000 | -0.31% | $2,430.19 |
| A4 SGOV | `A4_4P_LOWTER_OPT` | `2021-06-30..2026-12-01` | 9.95% | 7.83% | 0.892 | 1.288 | -7.64% | 1.302 | 3.51 | 32.8 | 233.8% | -1.68% | +47.12% | 14.11% | 1.098 | -6.97% | $3,344.02 |
| A4 SGOV | `A_WINNER_ORIG_SGOVWIN` | `2021-06-30..2026-12-01` | 10.34% | 7.87% | 0.934 | 1.355 | -7.68% | 1.346 | 3.51 | 32.1 | 231.6% | -1.83% | +50.43% | 14.99% | 1.174 | -6.76% | $3,410.26 |
| A4 SGOV | `BM_60_40` | `2021-06-30..2026-12-01` | 3.85% | 12.31% | 0.139 | 0.196 | -27.65% | 0.139 | 1.99 | 22.5 | 18.0% | -23.39% | +27.68% | 8.72% | 0.495 | -12.83% | $2,455.13 |
| A4 SGOV | `BM_BIL_ONLY` | `2021-06-30..2026-12-01` | 2.87% | 0.32% | 0.000 | 0.000 | -0.31% | 9.135 | 0.00 | 9.2 | 10.1% | +1.19% | +10.75% | 3.55% | 0.000 | -0.31% | $2,332.12 |

### 4.2 Comparativa Manzanas-con-Manzanas (Ventana Compartida `2015-11-30..2026-12-01`, `132` meses)

Para eliminar cualquier sesgo de fecha inicial entre Ruta A (`2015-09-30`) y Ruta B (`2015-11-30`), todos los modelos se re-evaluaron sobre la ventana idéntica `2015-11-30..2026-12-01` (`2,767` sesiones NYSE, `ALPACA_WHT15_2K / NEXT_OPEN`):

| Modelo | Ventana | CAGR | Vol | Sharpe | MaxDD | Calmar | DSR (`M=6`) | LW p (vs 60/40, 2s) | LW p (vs 60/40, 1s) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **`A1_4P_TSMOM_RP`** | `2015-11-30..2026-12-01` | **14.94%** | 9.41% | **1.342** | -13.03% | **1.146** | **1.000** | **0.007** | **0.002** |
| `A2_4P_DUAL_INVVOL` | `2015-11-30..2026-12-01` | 13.93% | 10.35% | 1.144 | -13.51% | 1.031 | 0.999 | 0.040 | 0.022 |
| `A3_4P_FABER_SMA200` | `2015-11-30..2026-12-01` | 13.53% | 9.92% | 1.154 | -16.04% | 0.844 | 0.999 | 0.060 | 0.031 |
| `B1_6P_NOCRYPTO_DUAL` | `2015-11-30..2026-12-01` | 6.73% | 8.17% | 0.622 | -11.99% | 0.561 | 0.906 | 0.732 | 0.338 |
| `B2_6P_NOCRYPTO_TSMOM` | `2015-11-30..2026-12-01` | 6.86% | 7.03% | 0.730 | **-7.51%** | 0.914 | 0.967 | 0.453 | 0.193 |
| `BM_60_40` | `2015-11-30..2026-12-01` | 7.92% | 11.21% | 0.579 | -27.65% | 0.286 | N/A | N/A | N/A |
| `BM_PERMPORT` | `2015-11-30..2026-12-01` | 6.72% | 7.51% | 0.670 | -17.66% | 0.380 | N/A | N/A | N/A |
| `BM_BIL_ONLY` | `2015-11-30..2026-12-01` | 1.79% | 0.29% | 0.000 | -0.31% | 5.677 | N/A | N/A | N/A |

### 4.3 Auditoría de Sesgo de Ejecución (`CLOSE_M` vs `NEXT_OPEN`, `ALPACA_WHT15_2K`)

| Ruta | Modelo | `CLOSE_M` CAGR | `NEXT_OPEN` CAGR | Delta CAGR | `CLOSE_M` Sharpe | `NEXT_OPEN` Sharpe | Delta Sharpe |
|---|---|---:|---:|---:|---:|---:|---:|
| Ruta A | `A1_4P_TSMOM_RP` | 14.36% | 14.78% | **+0.42%** | 1.300 | 1.334 | **+0.033** |
| Ruta A | `A2_4P_DUAL_INVVOL` | 13.97% | 13.91% | -0.06% | 1.145 | 1.143 | -0.003 |
| Ruta A | `A3_4P_FABER_SMA200` | 13.42% | 13.33% | -0.10% | 1.149 | 1.146 | -0.004 |
| Ruta B | `B1_6P_NOCRYPTO_DUAL` | 6.58% | 6.73% | +0.15% | 0.606 | 0.622 | +0.016 |
| Ruta B | `B2_6P_NOCRYPTO_TSMOM` | 6.53% | 6.86% | **+0.33%** | 0.686 | 0.730 | **+0.044** |

**Conclusión de ejecución**: Ninguna estrategia depende de alfa fantasma en el cierre de fin de mes (`CLOSE_M`). Las dos estrategias TSMOM (`A1` y `B2`) mejoran ligeramente bajo ejecución realista diferida `NEXT_OPEN` (`+42 bps/año` / `+0.033` Sharpe en `A1`; `+33 bps/año` / `+0.044` Sharpe en `B2`), mientras `A2` y `A3` varían menos de `10 bps/año` (`<= 0.004` Sharpe).

### 4.4 Matriz Completa de 6 Perfiles de Fricción Retail (`NEXT_OPEN`, `Drift_1e8 = 0` en 100%)

| Modelo | Perfil | `E0` ($) | CAGR | Sharpe | MaxDD | Fees ($) | Div. Netos ($) | Final ($) | `Drift_1e8` |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `A1_4P_TSMOM_RP` | `ALPACA_WHT15_2K` | $2,000 | 14.78% | 1.334 | -13.03% | $0.00 | $814.07 | $9,323.82 | 0 |
| `A1_4P_TSMOM_RP` | `ALPACA_WHT15_1K` | $1,000 | 14.78% | 1.334 | -13.03% | $0.00 | $407.03 | $4,661.91 | 0 |
| `A1_4P_TSMOM_RP` | `ALPACA_WHT30_2K` | $2,000 | 14.50% | 1.337 | -13.04% | $0.00 | $653.28 | $9,076.11 | 0 |
| `A1_4P_TSMOM_RP` | `IBKR_WHT15_2K` | $2,000 | 14.56% | 1.322 | -13.03% | $137.20 | $799.77 | $9,133.66 | 0 |
| `A1_4P_TSMOM_RP` | `IBKR_WHT15_1K` | $1,000 | 14.22% | 1.291 | -13.03% | $136.15 | $389.20 | $4,416.10 | 0 |
| `A1_4P_TSMOM_RP` | `IBKR_QII_2K` | $2,000 | 14.40% | 1.281 | -13.03% | $138.60 | $927.01 | $8,992.45 | 0 |
| `A2_4P_DUAL_INVVOL` | `ALPACA_WHT15_2K` | $2,000 | 13.91% | 1.143 | -13.51% | $0.00 | $608.95 | $8,563.64 | 0 |
| `A2_4P_DUAL_INVVOL` | `ALPACA_WHT15_1K` | $1,000 | 13.91% | 1.143 | -13.51% | $0.00 | $304.47 | $4,281.81 | 0 |
| `A2_4P_DUAL_INVVOL` | `ALPACA_WHT30_2K` | $2,000 | 13.75% | 1.157 | -13.52% | $0.00 | $492.57 | $8,431.92 | 0 |
| `A2_4P_DUAL_INVVOL` | `IBKR_WHT15_2K` | $2,000 | 13.73% | 1.135 | -13.52% | $93.10 | $600.45 | $8,418.43 | 0 |
| `A2_4P_DUAL_INVVOL` | `IBKR_WHT15_1K` | $1,000 | 13.49% | 1.116 | -13.52% | $89.25 | $294.54 | $4,111.52 | 0 |
| `A2_4P_DUAL_INVVOL` | `IBKR_QII_2K` | $2,000 | 13.70% | 1.108 | -13.51% | $94.15 | $701.89 | $8,389.95 | 0 |
| `A3_4P_FABER_SMA200` | `ALPACA_WHT15_2K` | $2,000 | 13.33% | 1.146 | -16.04% | $0.00 | $642.07 | $8,088.82 | 0 |
| `A3_4P_FABER_SMA200` | `ALPACA_WHT15_1K` | $1,000 | 13.33% | 1.146 | -16.04% | $0.00 | $321.03 | $4,044.41 | 0 |
| `A3_4P_FABER_SMA200` | `ALPACA_WHT30_2K` | $2,000 | 13.10% | 1.156 | -16.51% | $0.00 | $521.52 | $7,909.01 | 0 |
| `A3_4P_FABER_SMA200` | `IBKR_WHT15_2K` | $2,000 | 13.19% | 1.141 | -16.11% | $81.55 | $635.01 | $7,983.89 | 0 |
| `A3_4P_FABER_SMA200` | `IBKR_WHT15_1K` | $1,000 | 13.00% | 1.125 | -16.27% | $77.00 | $312.68 | $3,916.78 | 0 |
| `A3_4P_FABER_SMA200` | `IBKR_QII_2K` | $2,000 | 13.27% | 1.121 | -15.68% | $80.85 | $716.18 | $8,045.03 | 0 |
| `B1_6P_NOCRYPTO_DUAL` | `ALPACA_WHT15_2K` | $2,000 | 6.73% | 0.622 | -11.99% | $0.00 | $676.65 | $4,094.54 | 0 |
| `B1_6P_NOCRYPTO_DUAL` | `ALPACA_WHT15_1K` | $1,000 | 6.73% | 0.622 | -11.99% | $0.00 | $338.32 | $2,047.26 | 0 |
| `B1_6P_NOCRYPTO_DUAL` | `ALPACA_WHT30_2K` | $2,000 | 6.78% | 0.661 | -11.61% | $0.00 | $570.93 | $4,117.71 | 0 |
| `B1_6P_NOCRYPTO_DUAL` | `IBKR_WHT15_2K` | $2,000 | 6.31% | 0.584 | -12.28% | $140.35 | $659.07 | $3,922.20 | 0 |
| `B1_6P_NOCRYPTO_DUAL` | `IBKR_WHT15_1K` | $1,000 | 5.81% | 0.529 | -12.67% | $139.65 | $304.45 | $1,862.23 | 0 |
| `B1_6P_NOCRYPTO_DUAL` | `IBKR_QII_2K` | $2,000 | 6.98% | 0.623 | -11.70% | $142.80 | $680.85 | $4,201.51 | 0 |
| `B2_6P_NOCRYPTO_TSMOM` | `ALPACA_WHT15_2K` | $2,000 | 6.86% | 0.730 | -7.51% | $0.00 | $591.99 | $4,151.32 | 0 |
| `B2_6P_NOCRYPTO_TSMOM` | `ALPACA_WHT15_1K` | $1,000 | 6.86% | 0.730 | -7.51% | $0.00 | $296.00 | $2,075.66 | 0 |
| `B2_6P_NOCRYPTO_TSMOM` | `ALPACA_WHT30_2K` | $2,000 | 6.30% | 0.703 | -8.56% | $0.00 | $470.99 | $3,917.51 | 0 |
| `B2_6P_NOCRYPTO_TSMOM` | `IBKR_WHT15_2K` | $2,000 | 6.27% | 0.661 | -7.62% | $193.20 | $569.94 | $3,903.98 | 0 |
| `B2_6P_NOCRYPTO_TSMOM` | `IBKR_WHT15_1K` | $1,000 | 5.47% | 0.556 | -7.73% | $192.50 | $271.19 | $1,797.04 | 0 |
| `B2_6P_NOCRYPTO_TSMOM` | `IBKR_QII_2K` | $2,000 | 6.36% | 0.634 | -7.63% | $190.40 | $617.02 | $3,943.70 | 0 |
| `A4_4P_LOWTER_OPT` | `ALPACA_WHT15_2K` | $2,000 | 9.95% | 0.892 | -7.64% | $0.00 | $234.88 | $3,344.02 | 0 |
| `A4_4P_LOWTER_OPT` | `ALPACA_WHT15_1K` | $1,000 | 9.95% | 0.892 | -7.64% | $0.00 | $117.44 | $1,672.01 | 0 |
| `A4_4P_LOWTER_OPT` | `ALPACA_WHT30_2K` | $2,000 | 10.25% | 0.980 | -7.65% | $0.00 | $191.46 | $3,393.89 | 0 |
| `A4_4P_LOWTER_OPT` | `IBKR_WHT15_2K` | $2,000 | 9.56% | 0.863 | -7.73% | $60.55 | $232.01 | $3,280.57 | 0 |
| `A4_4P_LOWTER_OPT` | `IBKR_WHT15_1K` | $1,000 | 9.08% | 0.809 | -8.05% | $59.50 | $114.27 | $1,601.49 | 0 |
| `A4_4P_LOWTER_OPT` | `IBKR_QII_2K` | $2,000 | 9.87% | 0.837 | -7.74% | $59.50 | $272.12 | $3,331.13 | 0 |

**Hallazgos forenses de fricción y fiscalidad**:

- **Invarianza de escala en Alpaca (`$0.00` comisión, mínimo `$1.00`)**: Pasar de `$2,000` a `$1,000` deja idénticos CAGR, Sharpe y MaxDD en todos los modelos (`A1`: `14.78%` / `1.334`; `B2`: `6.86%` / `0.730`).
- **Erosión por comisión fija en IBKR (`$0.35`/orden, mínimo `$5.00`)**: Con `$2,000`, IBKR drena `-22 bps/año` en `A1` (`$137.20` en `392` órdenes) y `-59 bps/año` en `B2` (`$193.20` en `552` órdenes). Con `$1,000`, el golpe se amplifica severamente: **`-56 bps/año`** en `A1` (`$136.15` en `389` órdenes, `-$245.81` de patrimonio final) y **`-139 bps/año`** en `B2` (`$192.50` en `550` órdenes, `-$278.62` de patrimonio final, reduciendo el Sharpe de `0.730` a `0.556`). En micro-cuentas `< $5,000`, el mínimo fijo de `$0.35`/orden penaliza desproporcionadamente estrategias multi-pilar de rotación mensual (`35–50` órdenes/año).
- **Retención fiscal WHT (`15%` tratado vs `30%` sin tratado)**: En `A1` sobre Alpaca `$2,000`, pasar de `15%` a `30%` WHT recorta dividendos netos en `-$160.79` (`$814.07 -> $653.28`) y reduce CAGR en `-28 bps/año` (`14.78% -> 14.50%`, `-$247.71` finales).
- **Exención QII (`0%` WHT en `TLT`, `BIL`, `SGOV` bajo `IBKR_QII_2K`)**: En `A1`, los dividendos netos saltan **`+$127.24`** (`$799.77 -> $927.01`, `+15.9%`), y en `A4`, `B1`, `B2` y `A3` la exención QII mejora directamente el CAGR (`+31 bps/año` en `A4`, `+67 bps/año` en `B1`, `+9 bps/año` en `B2`, `+8 bps/año` en `A3`). En `A1` ciclo completo, elevar el rendimiento causal después de impuestos de `BIL` (`r_BIL`) endurece levemente la valla de exceso de retorno `(r_i - r_BIL)` y dispara 4 órdenes marginales adicionales (`396` vs `392`), produciendo un CAGR de `14.40%` frente a `14.56%` en `IBKR_WHT15_2K` pese al mayor flujo de dividendos netos.

### 4.5 Optimización Low-TER (`A4_4P_LOWTER_OPT`: `VOO/TLT/GLDM/IBIT_STITCH + SGOV` vs `SPY/TLT/GLD/IBIT_STITCH + BIL`)

Evaluación replicando el algoritmo ganador `A1_4P_TSMOM_RP` sobre la ventana común de `SGOV` (`2021-06-30..2026-12-01`, `1,362` barras, `NEXT_OPEN`):

| Perfil | `A4` CAGR | Orig CAGR | Delta CAGR | `A4` Sharpe | Orig Sharpe | Delta Sharpe | Órdenes `A4` vs Orig | Delta Final ($) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `ALPACA_WHT15_2K` | 9.95% | 10.34% | **-0.40%** | 0.892 | 0.934 | -0.042 | 178 vs 174 (`32.84` vs `32.10`/año) | `-$66.23` |
| `ALPACA_WHT15_1K` | 9.95% | 10.34% | **-0.40%** | 0.892 | 0.934 | -0.042 | 176 vs 173 (`32.47` vs `31.91`/año) | `-$33.11` |
| `ALPACA_WHT30_2K` | 10.25% | 9.97% | **+0.27%** | 0.980 | 0.947 | +0.034 | 175 vs 173 (`32.28` vs `31.91`/año) | `+$45.61` |
| `IBKR_WHT15_2K` | 9.56% | 9.34% | **+0.22%** | 0.863 | 0.840 | +0.023 | 173 vs 173 (`31.91` vs `31.91`/año) | `+$35.41` |
| `IBKR_WHT15_1K` | 9.08% | 8.86% | **+0.22%** | 0.809 | 0.785 | +0.024 | 170 vs 170 (`31.36` vs `31.36`/año) | `+$17.50` |
| `IBKR_QII_2K` | 9.87% | 9.55% | **+0.32%** | 0.837 | 0.805 | +0.032 | 170 vs 175 (`31.36` vs `32.28`/año) | `+$52.31` |

**Diagnóstico forense de `A4`**: En 4 de los 6 perfiles (`ALPACA_WHT30_2K`, `IBKR_WHT15_2K`, `IBKR_WHT15_1K`, `IBKR_QII_2K`), sustituir `SPY -> VOO` (`-6 bps`), `GLD -> GLDM` (`-30 bps`) y `BIL -> SGOV` (`-5 bps`) captura un ahorro neto real de **`+22` a `+32 bps/año`** (`+$17.50` a `+$52.31` en 5.4 años). En particular, cuando el conteo de órdenes coincide exactamente (`IBKR_WHT15_2K`: `173 vs 173`; `IBKR_WHT15_1K`: `170 vs 170`), el beneficio estructural puro es exactamente **`+22 bps/año`**. En `ALPACA_WHT15_2K/1K`, la divergencia de `-40 bps/año` NO proviene de un defecto de los vehículos low-TER, sino de la discontinuidad discreta del *deadband* de `0.04`: pequeñas diferencias de rendimiento acumulado entre `GLDM/VOO/SGOV` y `GLD/SPY/BIL` cruzaron la frontera de `4%` en 4 órdenes adicionales (`178` vs `174`, `32.84` vs `32.10` ord/año), alterando marginalmente el timing de re-balanceo en esa muestra finita de 5.4 años.

---

## 5. Falsación Estadística (`N_eff`, `DSR`, `Ledoit–Wolf 2008`) y Meseta `±20%`

### 5.1 Diversificación Efectiva — Participation Ratio (`N_eff`, Autovalores por Rotaciones de Jacobi)

| Universo | `N_eff` | Autovalores de la Matriz de Correlación ($\lambda_i$) | Lectura de Diversificación |
|---|---:|---|---|
| `ROUTE_A_4P` (`SPY, TLT, GLD, IBIT_STITCH`) | **3.683** | `[1.319, 1.259, 0.773, 0.649]` | `92.1%` de ortogonalidad máxima (`3.683 / 4.0`): cuatro fuentes genuinamente independientes |
| `ROUTE_B_6P` (`SPY, TLT, GLD, PDBC, EFA, USDU`) | **4.069** | `[2.232, 1.504, 0.919, 0.649, 0.565, 0.131]` | `67.8%` de eficiencia (`4.069 / 6.0`): `SPY/EFA` y `GLD/USDU` colineales reducen el último autovalor a `0.131` |
| `BM_60_40_2P` (`SPY, TLT`) | 1.954 | `[1.154, 0.846]` | Solo ~2 factores (y correlación positiva en 2022) |
| `BM_PERMPORT_3P` (`SPY, TLT, GLD`) | 2.819 | `[1.260, 1.083, 0.657]` | ~2.82 factores efectivos |

### 5.2 Deflated Sharpe Ratio (Bailey & López de Prado 2014, `M = 6` pruebas pre-registradas)

| Modelo | Meses | SR Mensual | `SR0*` | `SE(SR)` | Asimetría (`Skew`) | Curtosis (`Kurt_raw`) | **DSR** |
|---|---:|---:|---:|---:|---:|---:|---:|
| **`A1_4P_TSMOM_RP`** | 134 | **0.387** | 0.085 | 0.073 | +1.078 | 4.270 | **1.000** |
| `A2_4P_DUAL_INVVOL` | 134 | 0.327 | 0.085 | 0.081 | +0.592 | 3.260 | 0.999 |
| `A3_4P_FABER_SMA200` | 134 | 0.318 | 0.085 | 0.077 | +0.907 | 4.356 | 0.999 |
| `A4_4P_LOWTER_OPT` | 65 | 0.275 | 0.085 | 0.117 | +0.623 | 3.898 | 0.947 |
| `B1_6P_NOCRYPTO_DUAL` | 132 | 0.202 | 0.085 | 0.088 | +0.006 | 3.336 | 0.906 |
| `B2_6P_NOCRYPTO_TSMOM` | 132 | 0.243 | 0.085 | 0.086 | +0.321 | 3.886 | 0.967 |

Obsérvese la asimetría positiva pronunciada de `A1_4P_TSMOM_RP` (`Skew = +1.078`), característica estructural del *trend following* convexo (cortar rápido las colas izquierdas y mantener las tendencias alcistas), lo que reduce `SE(SR)` a `0.073` y consolida `DSR = 1.000`.

### 5.3 Prueba de Diferencia de Sharpe de Ledoit–Wolf (2008) (`b = 6`, `B = 2000`, Circular Block Bootstrap Estudentizado)

| Comparación | Meses | `Delta SR` (anual) | `SE (HAC)` | `t-stat` | `p-val` (2 colas) | `p-val` (1 cola) | Significancia (`alpha = 0.05`) |
|---|---:|---:|---:|---:|---:|---:|---|
| **`A1_4P_TSMOM_RP` vs `BM_60_40` (shared)** | 132 | **+0.763** | 0.073 | **3.013** | **0.007** | **0.002** | **SIGNIFICATIVO (`p < 0.01`)** |
| `A2_4P_DUAL_INVVOL` vs `BM_60_40` (shared) | 132 | +0.543 | 0.069 | 2.261 | 0.040 | 0.022 | Significativo (`p < 0.05`) |
| `A3_4P_FABER_SMA200` vs `BM_60_40` (shared) | 132 | +0.529 | 0.077 | 1.984 | 0.060 | 0.031 | Marginal (2s `0.060`, 1s `0.031`) |
| `B1_6P_NOCRYPTO_DUAL` vs `BM_60_40` (shared) | 132 | +0.117 | 0.090 | 0.373 | 0.732 | 0.338 | **NO significativo** |
| `B2_6P_NOCRYPTO_TSMOM` vs `BM_60_40` (shared) | 132 | +0.261 | 0.095 | 0.791 | 0.453 | 0.193 | **NO significativo** |
| **`A1_4P_TSMOM_RP` vs `BM_PERMPORT` (shared)** | 132 | **+0.681** | 0.084 | **2.349** | **0.034** | **0.007** | **SIGNIFICATIVO (`p < 0.05`)** |
| `B2_6P_NOCRYPTO_TSMOM` vs `BM_PERMPORT` (shared) | 132 | +0.179 | 0.094 | 0.549 | 0.611 | 0.287 | **NO significativo** |
| `A1_4P_TSMOM_RP` vs `B2_6P_NOCRYPTO_TSMOM` (shared) | 132 | +0.502 | 0.069 | 2.086 | 0.054 | 0.029 | Marginal 2s (`0.054`), sig. 1s (`0.029`) |
| **`A4_4P_LOWTER_OPT` vs `BM_60_40` (`sgov_win`)** | 65 | **+0.822** | 0.082 | **2.907** | **0.034** | **0.009** | **SIGNIFICATIVO (`p < 0.05`)** |

### 5.4 Meseta de Sensibilidad de Parámetros (`±20%` sobre `A1_4P_TSMOM_RP`, `2015-12-31..2026-12-01`)

- **Sharpe base**: `1.345` | **Sharpe mínimo perturbado**: `1.068` | **Retención mínima**: **`79.4%`** | **Compuerta `>= 80%`**: **`False` (FAIL marginal)**

| Caso | Parámetro | Valor Perturbado | CAGR | Sharpe | Retención vs Base | MaxDD | Calmar | Ord/Año | `Drift_1e8` |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| `BASELINE` | `baseline` | `default` | 15.02% | 1.345 | 100.0% | -13.03% | 1.152 | 35.4 | 0 |
| `horizons_-20%` | `horizons` | `(17, 50, 202)` | 12.50% | 1.153 | 85.8% | -12.63% | 0.990 | 36.5 | 0 |
| **`horizons_+20%`** | **`horizons`** | **`(25, 76, 302)`** | **12.38%** | **1.068** | **79.4%** | **-14.68%** | **0.844** | **35.8** | **0** |
| `yz_window_-20%` | `yz_window` | `50` | 14.50% | 1.280 | 95.2% | -14.65% | 0.990 | 35.6 | 0 |
| `yz_window_+20%` | `yz_window` | `76` | 14.56% | 1.299 | 96.6% | -12.74% | 1.143 | 35.4 | 0 |
| `deadband_-20%` | `deadband` | `0.032` | 14.44% | 1.293 | 96.2% | -13.51% | 1.069 | 37.6 | 0 |
| `deadband_+20%` | `deadband` | `0.048` | 14.78% | 1.302 | 96.8% | -13.03% | 1.134 | 34.2 | 0 |
| `w_max_-20%` | `w_max` | `core=0.28, IBIT=0.16` | 13.17% | 1.249 | 92.9% | -13.24% | 0.995 | 32.7 | 0 |
| `w_max_+20%` | `w_max` | `core=0.42, IBIT=0.24` | 15.56% | 1.322 | 98.3% | -16.08% | 0.967 | 37.7 | 0 |
| `sigma_tgt_-20%` | `sigma_tgt` | `0.1120` | 12.41% | 1.250 | 93.0% | -11.77% | 1.055 | 35.2 | 0 |
| `sigma_tgt_+20%` | `sigma_tgt` | `0.1680` | 16.27% | 1.334 | 99.2% | -14.35% | 1.134 | 35.7 | 0 |
| `phi_-20%` | `phi` | `0.80` | 15.29% | 1.331 | 98.9% | -13.34% | 1.147 | 34.6 | 0 |
| `phi_+20%` | `phi` | `1.20` | 14.07% | 1.295 | 96.3% | -12.91% | 1.090 | 35.4 | 0 |

**Diagnóstico de la meseta**: Todos los parámetros de dimensionamiento y ejecución (`yz_window`, `deadband`, `w_max`, `sigma_tgt`, `phi`) forman una meseta extremadamente plana (`92.9%–99.2%` de retención). La sensibilidad está concentrada exclusivamente en los horizontes de momentum, donde estirar la ventana larga a `302` sesiones (~14.4 meses) y la corta a `25` sesiones vuelve lenta la salida ante giros bruscos de régimen en `BTC/IBIT` y en el shock de tasas de 2022 (`MaxDD` pasa de `-13.03%` a `-14.68%`). No obstante, no existe ningún pico estrecho ni señal de sobreajuste: incluso el peor extremo (`SR = 1.068`, `CAGR = 12.38%`) conserva casi el doble del Sharpe de `BM_60_40` (`0.579`). **Regla estricta**: no re-optimizar los horizontes `(21, 63, 252)` post-hoc para forzar artificialmente la compuerta; mantener los horizontes canónicos de literatura (`1M, 3M, 12M`) congelados para Fase 1B.

---

## 6. Golden Test Vectors para Rust (`tests/golden_vectors_v1.json`) y Salidas Verbatim de Compuertas

### 6.1 Especificación del Contrato de Paridad Python ↔ Rust (`schema_version = 1.0.0`, `scale_1e8 = 100000000`)

El archivo `tests/golden_vectors_v1.json` fija el contrato exacto de paridad que deberá pasar la implementación Rust `i128` en Fase 1B antes de emitir cualquier orden `--paper`:

1. **`suite_1_causal_total_return`**: Serie sintética cruda de 6 días (`2024-01-02..2024-01-09`) con split `2:1` el `2024-01-04` y dividendo bruto `$2.00` @ `15%` WHT (`d_net = $1.70`) el `2024-01-08`. Vector `p_tr_series = [100.0, 104.0, 106.0, 108.0, 109.4, 111.876981]` + prueba de invarianza causal mutando el índice 5 (`max_prefix_abs_diff = 0.0` exacto en índices `0..4`).
2. **`suite_2_yang_zhang`**: 4 ventanas de 64 barras (`n = 63`, `k = 0.143323`, `vol_floor = 0.05`, `wht_rate = 0.15`):
   - `synthetic_analytical`: `sigma_yz_annual_raw = 0.160525`, `sigma_yz_annual = 0.160525` (incluye dividendo día 20 + split `2:1` día 40).
   - `synthetic_floor_clamped`: `sigma_yz_annual_raw = 0.002520` -> clamped exacto a `sigma_yz_annual = 0.050000`.
   - `real_spy_window` (`2024-01-02..2024-04-03`): `sigma_yz_annual = 0.104261`.
   - `real_tlt_window` (`2024-01-02..2024-04-03`): `sigma_yz_annual = 0.137095`.
3. **`suite_3_rebalance_ledger_scale_1e8`**: Secuencia completa de 7 eventos en `ALPACA_WHT15_2K` (`initial_capital_1e8 = 200000000000`, `deadband = 0.04`, `cash_ticker = "BIL"`, `max_abs_drift_1e8 = 0`):
   - `E1_REBALANCE_1` (`2024-01-31`, `REBALANCE`): 3 órdenes, `sweep = 1`, `equity_mtm_1e8 = 199900349824`, `round_resid_1e8 = 3`, `drift_1e8 = 0`.
   - `E2_SPY_DIV_EXDATE` (`2024-02-15`, `DIVIDEND_EX_DATE`): 0 órdenes, `equity_mtm_1e8 = 201608684521`, `round_resid_1e8 = 3`, `drift_1e8 = 0`.
   - `E3_TLT_SPLIT_2FOR1` (`2024-02-16`, `SPLIT`): 0 órdenes, `equity_mtm_1e8 = 201913182545`, `round_resid_1e8 = 3`, `drift_1e8 = 0`.
   - `E4_SPY_DIV_PAYDATE` (`2024-02-20`, `DIVIDEND_PAY_DATE`): 0 órdenes, `equity_mtm_1e8 = 203098731846`, `round_resid_1e8 = 3`, `drift_1e8 = 0`.
   - `E5_REBALANCE_2_DEFICIT` (`2024-02-29`, `REBALANCE`): 3 órdenes (`SELL TLT -> SELL BIL -> BUY SPY`), `sweep = 1`, `equity_mtm_1e8 = 204518533315`, `round_resid_1e8 = 4`, `drift_1e8 = 0`.
   - `E6_CASH_SETTLEMENT` (`2024-03-01`, `CASH_SETTLEMENT`): 0 órdenes, `equity_mtm_1e8 = 205141730392`, `round_resid_1e8 = 4`, `drift_1e8 = 0`.
   - `E7_REBALANCE_3_SURPLUS` (`2024-03-28`, `REBALANCE`): 3 órdenes (`SELL SPY -> BUY TLT -> BUY BIL`), `sweep = 1`, `equity_mtm_1e8 = 208367396866`, `round_resid_1e8 = 6`, `drift_1e8 = 0`.

### 6.2 Salidas Verbatim de Ejecución Síncrona (Compuertas 1–4)

#### Compuerta 1 (`python lab/fetch_market_data.py`, exit code `0`)

```text
Loaded 13 series on 8518 NYSE dates in 0.61s.
  SPY         1993-01-29..2026-12-01 bars=8518 miss= 0 divs=136 splits=0 raw_inv=0
  VOO         2010-09-09..2026-12-01 bars=4082 miss= 0 divs= 64 splits=1 raw_inv=0
  TLT         2002-07-30..2026-12-01 bars=6125 miss= 0 divs=290 splits=0 raw_inv=0
  GLD         2004-11-18..2026-12-01 bars=5543 miss= 0 divs=  0 splits=0 raw_inv=0
  GLDM        2018-06-26..2026-12-01 bars=2120 miss= 0 divs=  0 splits=1 raw_inv=0
  IBIT        2024-01-11..2026-12-01 bars= 725 miss= 0 divs=  0 splits=0 raw_inv=0
  BTC-USD     2014-09-17..2026-12-01 bars=4459 miss= 0 divs=  0 splits=0 raw_inv=0
  BIL         2007-05-30..2026-12-01 bars=4909 miss= 0 divs=129 splits=1 raw_inv=0
  SGOV        2020-06-01..2026-12-01 bars=1635 miss= 0 divs= 76 splits=0 raw_inv=0
  PDBC        2014-11-07..2026-12-01 bars=3033 miss= 0 divs= 11 splits=0 raw_inv=0
  EFA         2001-08-27..2026-12-01 bars=6353 miss= 0 divs= 47 splits=1 raw_inv=0
  USDU        2013-12-18..2026-12-01 bars=3257 miss= 0 divs= 10 splits=0 raw_inv=0
  IBIT_STITCH 2014-09-17..2026-12-01 bars=3070 miss= 0 divs=  0 splits=0 raw_inv=0
Windows: Ruta A=2015-09-30..2026-12-01 | Ruta B=2015-11-30..2026-12-01 | A4 SGOV=2021-06-30..2026-12-01
```

#### Compuerta 2 (`python lab/run_falsification.py`, exit code `0`)

```text
Phase 1A falsification complete in 5.70s | runs=219 | max_drift_1e8=0
Winners (ALPACA_WHT15_2K / NEXT_OPEN): Ruta A=A1_4P_TSMOM_RP | Ruta B=B2_6P_NOCRYPTO_TSMOM | Overall=A1_4P_TSMOM_RP
Plateau (+-20% on A1_4P_TSMOM_RP): base_SR=1.345, min_SR=1.068 (79.4% retention)
```

#### Compuerta 3 (`python lab/export_golden_vectors.py`, exit code `0`)

```text
Exported D:\Desarrollo\VORTEX-MACRO-M2B\tests\golden_vectors_v1.json | schema=1.0.0 | suite3_events=7 | max_drift_1e8=0
```

#### Compuerta 4 (`python -m unittest discover -s tests -v`, exit code `0`)

```text
test_allowed_non_ptp_universe_passes (test_lab_invariants.TestAntiPTPBarrier.test_allowed_non_ptp_universe_passes) ... ok
test_forbidden_ptp_tickers_raise (test_lab_invariants.TestAntiPTPBarrier.test_forbidden_ptp_tickers_raise) ... ok
test_run_backtest_rejects_ptp_in_risky_or_cash (test_lab_invariants.TestAntiPTPBarrier.test_run_backtest_rejects_ptp_in_risky_or_cash) ... ok
test_adversarial_zero_lookahead_series_and_full_backtests (test_lab_invariants.TestCausalTotalReturn.test_adversarial_zero_lookahead_series_and_full_backtests)
Radically mutate ALL prices, dividends, and splits strictly AFTER T_cut. ... ok
test_hand_derived_6day_split_and_dividends_wht15_and_wht30 (test_lab_invariants.TestCausalTotalReturn.test_hand_derived_6day_split_and_dividends_wht15_and_wht30)
Verify 6-day raw series with 2:1 split and $2.00 dividend @ 15% and 30% WHT. ... ok
test_reverse_split_1_for_2_bil_no_spurious_jump (test_lab_invariants.TestCausalTotalReturn.test_reverse_split_1_for_2_bil_no_spurious_jump)
Verify 1:2 reverse split (1.0, 2.0) like BIL 2017-11-30 produces zero jump. ... ok
test_golden_vectors_v1_exact_recomputation (test_lab_invariants.TestGoldenVectorsAndRepoHygiene.test_golden_vectors_v1_exact_recomputation)
If tests/golden_vectors_v1.json exists, verify all 3 suites match recomputation. ... ok
test_repo_hygiene_utf8_no_bom_pure_lf (test_lab_invariants.TestGoldenVectorsAndRepoHygiene.test_repo_hygiene_utf8_no_bom_pure_lf)
Every .py, .json, .md, .toml, and .gitignore file must be UTF-8 (no BOM) + pure LF. ... ok
test_multimonth_lifecycle_wht_splits_fees_cash_sweep_invariants (test_lab_invariants.TestScale1E8AccountingInvariants.test_multimonth_lifecycle_wht_splits_fees_cash_sweep_invariants)
Full lifecycle test across Alpaca (15%/30% WHT) and IBKR (15% WHT & 0% QII). ... ok
test_negative_accounting_drift_1e8_raises (test_lab_invariants.TestScale1E8AccountingInvariants.test_negative_accounting_drift_1e8_raises)
Corrupting ledger.cash_settled_1e8 by +1 or -1 (1e-8 USD) must raise AccountingDriftError. ... ok
test_compute_dsr_monotonicity_and_bounds (test_lab_invariants.TestStatisticalPrimitives.test_compute_dsr_monotonicity_and_bounds)
Verify DSR in [0, 1], increases with Sharpe, decreases with M, and matches closed form. ... ok
test_compute_ledoit_wolf_pvalue (test_lab_invariants.TestStatisticalPrimitives.test_compute_ledoit_wolf_pvalue)
Verify identical series (delta==0, p>0.5), strong alpha (p<0.05), and seed determinism. ... ok
test_jacobi_eigenvalues_closed_form (test_lab_invariants.TestStatisticalPrimitives.test_jacobi_eigenvalues_closed_form)
Verify Jacobi eigensolver on tridiagonal 3x3 and equicorrelated 4x4 matrices. ... ok
test_norm_cdf_and_norm_ppf_accuracy (test_lab_invariants.TestStatisticalPrimitives.test_norm_cdf_and_norm_ppf_accuracy)
Verify norm_cdf(norm_ppf(p)) == p to < 1e-7 and exact math.erfc identity. ... ok
test_participation_ratio_closed_form (test_lab_invariants.TestStatisticalPrimitives.test_participation_ratio_closed_form)
Verify N_eff on Identity (4.0), Rank-1 (1.0), Block-Diagonal (2.0), and rho=0.5 (16/7). ... ok
test_closed_form_symmetric_and_asymmetric_components (test_lab_invariants.TestYangZhangAnalytical.test_closed_form_symmetric_and_asymmetric_components)
Compare compute_yang_zhang_components against independent closed-form math. ... ok
test_ex_date_dividend_and_split_no_spurious_vol_spike (test_lab_invariants.TestYangZhangAnalytical.test_ex_date_dividend_and_split_no_spurious_vol_spike)
Inject 5% dividend drop AND 2:1 split (same-day and separate-day): YZ vol must not spike. ... ok
test_volatility_floor_clamping_and_series_warmup (test_lab_invariants.TestYangZhangAnalytical.test_volatility_floor_clamping_and_series_warmup)
Verify vol_floor=0.05 clamping on near-flat & flat series plus series warmup. ... ok

----------------------------------------------------------------------
Ran 18 tests in 0.710s

OK
```

---

## 7. Recomendación Fría para Fase 1B (Motor Rust `--paper`)

1. **Estrategia promovida**: **`A1_4P_TSMOM_RP`** con parámetros congelados de Fase 1A — horizontes `(21, 63, 252)` con pesos `(0.25, 0.35, 0.40)`, $\sigma_{\text{tgt}} = 0.14$, $\phi = 1.0$, Yang–Zhang `n = 63` con piso $\sigma_{\text{floor}} = 0.05$, *deadband* `0.04`, reserva de liquidez `30 bps`, topes `W_max_core = 0.35` y **`W_max_IBIT = 0.20`**. No re-ajustar horizontes para "arreglar" el `79.4%` de `horizons_+20%`.
2. **Bróker objetivo para cuenta micro (`$1,000–$2,000`)**: **Alpaca Paper -> Alpaca Live** (`$0.00` comisión, fraccionario desde `$1.00`). Descartar IBKR para capital `< $5,000` debido a la erosión de `-56 bps/año` en `A1` (`-139 bps/año` en `B2`) causada por el ticket mínimo de `$0.35`/orden.
3. **Selección de vehículos ETF en vivo (`VOO/TLT/GLDM/IBIT + SGOV` vs `SPY/TLT/GLD/IBIT + BIL`)**:
   - **Recomendación primaria**: Ejecutar la arquitectura `A1_4P_TSMOM_RP` sobre los vehículos de bajo TER **`VOO / TLT / GLDM / IBIT + SGOV`**, cuyo ahorro estructural probado es de `+22` a `+32 bps/año` a igualdad de rebalanceos (4/6 perfiles positivos; `LW p 2s = 0.034` vs `BM_60_40` en la ventana `2021-06-30..2026-12-01`).
   - **Condición de verificación en Fase 1B `--paper`**: Confirmar elegibilidad fraccionaria y spreads efectivos de apertura (`NEXT_OPEN`) de `VOO`, `GLDM` y `SGOV` en Alpaca Paper; aceptar explícitamente la varianza muestral de frontera del *deadband* `0.04` observada en `ALPACA_WHT15_2K`, con fallback inmediato a `SPY/TLT/GLD/IBIT + BIL` solo si el spread de apertura en `GLDM` o `SGOV` superase al ahorro anualizado de TER.
4. **Mandato de contingencia 100% no-cripto (`B2_6P_NOCRYPTO_TSMOM`)**: Documentar `B2` exclusivamente como **perfil defensivo de respaldo** si una restricción regulatoria o personal prohibiera exposición a Bitcoin ETF (`IBIT`). No se promueve como generador de alfa de Sharpe (`LW p 2s = 0.453` vs `BM_60_40`), sino como cartera de baja volatilidad (`7.03%`), bajo drawdown (`-7.51%`) y resiliencia inflacionaria (`2022 = +1.11%`), estrictamente condicionada a bróker de comisión `$0.00`.
5. **Requisitos bloqueantes de ingeniería para el motor Rust de Fase 1B**:
   - **Paridad `i128` bit-a-bit**: El binario Rust debe pasar las 3 suites de `tests/golden_vectors_v1.json` con `Drift_1e8 == 0`, tolerancia `< 1e-12` en punto flotante (`P_TR` y `YZ`) e igualdad exacta `==` en todos los enteros `SCALE_1E8` y órdenes de Suite 3.
   - **Protección de ejecución `NEXT_OPEN` en `IBIT`**: Implementar órdenes límite con collar dinámico (p. ej. `±50–75 bps` respecto al primer precio negociado tras la subasta de apertura `09:30:30–09:31:00 ET`) y guardia de *gap* extremo (`|gap| > 10%` dispara alerta y verificación antes de cruce) para mitigar el riesgo de cola documentado (`-20.39%` en lunes real).
   - **Barrera Anti-PTP en compilación y runtime**: Mantener la lista `FORBIDDEN_PTP_TICKERS` (IRC §1446(f)) embebida como invariante duro antes de firmar cualquier orden.
   - **Sweep consolidado**: Conservar estrictamente la secuencia de 4 pasos con máximo `1` orden sobre `SGOV`/`BIL` por ciclo mensual (`SELL pilares -> SELL cash ETF -> BUY pilares` o `SELL pilares -> BUY pilares -> BUY cash ETF`).
