# VORTEX-MACRO-M2B — Índice de Documentación y Arquitectura

Índice maestro de artefactos, módulos cuantitativos, pruebas invariantes y salidas auditadas de la **Fase 1A** de `VORTEX-MACRO-M2B` (implementación determinista en Python 3.12 `stdlib-only`, cero dependencias externas, codificación UTF-8 sin BOM y saltos de línea LF `\n`).

---

## 1. Documentación Forense (`DOCS/`)

| Documento | Descripción |
|---|---|
| [`PHASE_1A_QUANT_FALSIFICATION_REPORT.md`](PHASE_1A_QUANT_FALSIFICATION_REPORT.md) | Informe forense completo de Fase 1A: matriz binaria de compuertas (`PASS`/`FAIL`), auditoría de datos y splits, análisis de *weekend gaps* de `IBIT`, resultados Ruta A vs Ruta B vs benchmarks, matriz de 6 perfiles de fricción retail, diagnóstico de `A4_4P_LOWTER_OPT`, falsación estadística (`N_eff`, `DSR`, `Ledoit–Wolf 2008`), meseta `±20%`, contrato de Golden Vectors y recomendación fría para Fase 1B (Rust `--paper`). |
| [`INDEX.md`](INDEX.md) | Este índice maestro de documentación y arquitectura del repositorio. |

---

## 2. Laboratorio Cuantitativo (`lab/`)

| Módulo | Responsabilidad Principal |
|---|---|
| [`lab/__init__.py`](../lab/__init__.py) | Inicialización del paquete `lab`. |
| [`lab/fetch_market_data.py`](../lab/fetch_market_data.py) | Ingesta de 13 series desde Yahoo Finance v8 (`period1=0&period2=now&interval=1d&events=div,split`, guarda dura `dataGranularity == "1d"`), reconstrucción cruda sin ajuste de splits (`BIL`, `VOO`, `GLDM`, `EFA`), empalme `IBIT_STITCH` (`TER 0.25%`), auditoría de *weekend gaps*, barrera Anti-PTP IRC §1446(f) (`FORBIDDEN_PTP_TICKERS`, `validate_no_ptp`) y exportación de `results/data_audit.json`. |
| [`lab/backtest_engine.py`](../lab/backtest_engine.py) | Motor causal de backtest: retorno total causal `P_TR` post-WHT, volatilidad Yang–Zhang (2000) ajustada por dividendos ex-date y splits (`YZ_WINDOW = 63`, `YZ_FLOOR = 0.05`), `PortfolioLedger` entero exacto `SCALE_1E8` (`100,000,000 = $1.00`) con aserción dura `Drift_1e8 == 0`, rebalanceador consolidado de 4 pasos (`<= 1` orden cash-sweep) y los 6 perfiles de fricción retail (`FRICTION_PROFILES`). |
| [`lab/run_falsification.py`](../lab/run_falsification.py) | Ejecutor maestro de Fase 1A (`219` corridas en `5.70s`): estrategias `A1..A4`, `B1..B2`, benchmarks `BM_60_40`, `BM_PERMPORT`, `BM_BIL_ONLY`, `CLOSE_M` vs `NEXT_OPEN`, ventana compartida, autovalores de Jacobi + `N_eff`, `DSR (M=6)`, bootstrap circular de `Ledoit–Wolf (2008)` (`b=6`, `B=2000`), meseta `±20%` y generación de `results/fase1a_summary.json` y `results/fase1a_tables.md`. |
| [`lab/export_golden_vectors.py`](../lab/export_golden_vectors.py) | Exportador determinista de `tests/golden_vectors_v1.json` (`schema_version = 1.0.0`) con 3 suites de paridad exacta Python ↔ Rust (`i128`). |

---

## 3. Suite de Pruebas Adversariales y Vectores Dorados (`tests/`)

| Archivo | Propósito |
|---|---|
| [`tests/__init__.py`](../tests/__init__.py) | Inicialización del paquete de pruebas `tests`. |
| [`tests/test_lab_invariants.py`](../tests/test_lab_invariants.py) | Suite `unittest` de 6 clases y 18 pruebas analíticas independientes: `TestCausalTotalReturn` (derivación manual + cero *look-ahead* con mutaciones futuras `10x/0.1x` en `P_TR`, `YZ` y backtests completos), `TestYangZhangAnalytical` (fórmula cerrada + inmunidad a dividendos/splits + piso `0.05`), `TestScale1E8AccountingInvariants` (ciclo multi-mes, WHT/QII, splits `2:1` y `1:2`, secuenciación sweep y corrupción negativa de `1e-8` USD), `TestAntiPTPBarrier`, `TestStatisticalPrimitives` (`Jacobi`, `N_eff` Walsh–Hadamard, `norm_cdf`/`norm_ppf`, `DSR`, `Ledoit–Wolf`) y `TestGoldenVectorsAndRepoHygiene` (recomputación de Golden Vectors + higiene UTF-8 sin BOM / LF puro). |
| [`tests/golden_vectors_v1.json`](../tests/golden_vectors_v1.json) | Contrato dorado congelado (`schema_version = 1.0.0`, `scale_1e8 = 100000000`) con Suite 1 (`P_TR` + prueba causal), Suite 2 (4 ventanas Yang–Zhang incluyendo `SPY` y `TLT` reales `2024-01-02..2024-04-03`) y Suite 3 (7 eventos `SCALE_1E8` con `max_abs_drift_1e8 = 0`). |

---

## 4. Resultados Auditados (`results/`)

| Artefacto | Contenido |
|---|---|
| [`results/data_audit.json`](../results/data_audit.json) | Auditoría completa de las 13 series (`8,518` fechas NYSE, `0` faltantes, `0` inválidos), metadatos de `IBIT_STITCH`, ventanas comunes (`route_a`, `route_b`, `route_a_b_shared`, `a4_sgov`, `oos_2024`) y distribución de *weekend gaps* / *weekday overnights*. |
| [`results/fase1a_summary.json`](../results/fase1a_summary.json) | Resultados estructurados completos de las `219` corridas de Fase 1A (`accounting_audit`, `matrices`, `shared_window_comparison`, `a4_ter_comparison`, `statistics`, `plateau_sensitivity`, `selection`). |
| [`results/fase1a_tables.md`](../results/fase1a_tables.md) | Tablas resumen generadas directamente por `lab/run_falsification.py` para las 7 secciones analíticas. |

---

## 5. Comandos Exactos de Reproducción (Compuertas 1–4)

Ejecutar desde la raíz del repositorio (`D:\Desarrollo\VORTEX-MACRO-M2B`) con Python 3.12 (sin dependencias externas):

```bash
# Compuerta 1: Ingesta, reconstrucción cruda de splits, IBIT_STITCH y auditoría de gaps
python lab/fetch_market_data.py

# Compuerta 2: Falsación cuantitativa completa (219 backtests, DSR, Ledoit-Wolf, meseta +-20%)
python lab/run_falsification.py

# Compuerta 3: Exportación de vectores dorados para paridad Rust (i128 / SCALE_1E8)
python lab/export_golden_vectors.py

# Compuerta 4: Suite completa de 18 pruebas adversariales e higiene del repositorio
python -m unittest discover -s tests -v
```

---

## 6. Invariantes de Ingeniería del Repositorio

- **Dependencias**: Exclusivamente biblioteca estándar de Python 3.12 (`stdlib-only`).
- **Codificación y finales de línea**: UTF-8 sin BOM y saltos de línea LF puro (`\n`) en todos los archivos `.py`, `.json`, `.md`, `.toml` y `.gitignore`, validado automáticamente en `TestGoldenVectorsAndRepoHygiene`.
- **Exactitud contable**: Aritmética entera exacta `SCALE_1E8` (`100_000_000`) con parada inmediata (`AccountingDriftError`) ante cualquier deriva de `1e-8` USD (`Drift_1e8 != 0`).
- **Cumplimiento fiscal estructural**: Bloqueo duro IRC §1446(f) (`PTPViolationError`) contra todos los ETFs estructurados como *Publicly Traded Partnerships* (PTP).
