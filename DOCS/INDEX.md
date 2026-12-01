# VORTEX-MACRO-M2B — Índice de Documentación y Arquitectura

Índice maestro de artefactos, laboratorio cuantitativo de **Fase 1A** (`Python 3.12 stdlib-only`), motor de ejecución determinista en Rust de **Fase 1B** (Arquitectura Hexagonal Clean DDD, `i128` `SCALE_1E8`, `#![forbid(unsafe_code)]`), suites de paridad y chaos, unidades `systemd` y salidas auditadas de `VORTEX-MACRO-M2B` (codificación UTF-8 sin BOM y saltos de línea LF puro `\n`).

---

## 1. Documentación Forense (`DOCS/`)

| Documento | Descripción |
|---|---|
| [`PHASE_1A_QUANT_FALSIFICATION_REPORT.md`](PHASE_1A_QUANT_FALSIFICATION_REPORT.md) | Informe forense completo de Fase 1A: matriz binaria de compuertas (`PASS`/`FAIL`), auditoría de datos y splits, análisis de *weekend gaps* de `IBIT`, resultados Ruta A vs Ruta B vs benchmarks, matriz de 6 perfiles de fricción retail, diagnóstico de `A4_4P_LOWTER_OPT`, falsación estadística (`N_eff`, `DSR`, `Ledoit–Wolf 2008`), meseta `±20%`, contrato de Golden Vectors y recomendación fría para Fase 1B (Rust `--paper`). |
| [`PHASE_1B_RUST_ENGINE_REPORT.md`](PHASE_1B_RUST_ENGINE_REPORT.md) | Informe forense completo de Fase 1B: matriz binaria de las 8 compuertas de cierre (`8/8 PASS`), arquitectura hexagonal Clean DDD (`24` módulos Rust en `src/`), paridad bit-a-bit contra Golden Vectors V1 (`S1 max_diff=1.42e-14`, `S2 max_diff=3.47e-16`, `S3 Drift=0`) y verificación cruzada en vivo `--dry-run` (`2026-11-30`), controles de seguridad/chaos, despliegue `systemd` y evidencia verbatim de Gates 1–8. |
| [`INDEX.md`](INDEX.md) | Este índice maestro de documentación y arquitectura del repositorio. |

---

## 2. Motor de Ejecución en Rust — Fase 1B (`src/`, `Cargo.toml`, `deploy/`, `.env.example`)

### 2.1 Manifiesto, Configuración y Despliegue `systemd`

| Archivo | Responsabilidad Principal |
|---|---|
| [`Cargo.toml`](../Cargo.toml) | Manifiesto Rust (`edition = "2021"`, `vortex-macro-m2b v0.1.0`), 4 dependencias mínimas (`serde`, `serde_json`, `thiserror`, `ureq` con `rustls`, cero `tokio`/OpenSSL C/`chrono`) y perfil `release` endurecido (`opt-level = 3`, `lto = "thin"`, `codegen-units = 1`, `panic = "abort"`, `strip = "symbols"`). |
| [`.env.example`](../.env.example) | Plantilla limpia de variables de entorno para Alpaca Paper/Live, perfil de universo (`low-ter`/`classic`), rutas locales de estado/caché/locks (`DRAIN_MODE.lock`, `LIVE_ARMED.lock`) y alertas opcionales de Telegram (sin secretos reales). |
| [`.gitignore`](../.gitignore) | Exclusiones de artefactos compilados (`target/`), credenciales (`.env`), estado local y cachés temporales. |
| [`deploy/systemd/vortex-macro-m2b.service`](../deploy/systemd/vortex-macro-m2b.service) | Unidad `systemd` `Type=oneshot` endurecida (`ProtectSystem=strict`, `MemoryDenyWriteExecute=true`, `NoNewPrivileges=true`) configurada por defecto en modo `--paper --universe low-ter`. |
| [`deploy/systemd/vortex-macro-m2b.timer`](../deploy/systemd/vortex-macro-m2b.timer) | Temporizador `systemd` L–V a `13:31 UTC` y `14:31 UTC` cubriendo apertura NYSE `09:31 ET` en EDT y EST (protegido por calendario NYSE e idempotencia mensual). |

### 2.2 Raíz del Crate y Capa de Dominio Puro (`src/domain/`, cero I/O)

| Módulo | Responsabilidad Principal |
|---|---|
| [`src/lib.rs`](../src/lib.rs) | Raíz de librería con `#![forbid(unsafe_code)]`; expone las 4 capas hexagonales (`domain`, `ports`, `application`, `adapters`). |
| [`src/main.rs`](../src/main.rs) | Punto de entrada CLI con `#![forbid(unsafe_code)]` y parser de argumentos en `std` puro (`--health`, `--verify-golden`, `--dry-run`, `--paper`, `--live --confirm-live-capital`). |
| [`src/domain/mod.rs`](../src/domain/mod.rs) | Exportación pública de módulos del dominio financiero puro. |
| [`src/domain/types.rs`](../src/domain/types.rs) | Constantes congeladas (`SCALE_1E8: i128`, `ANNUAL_TRADING_DAYS`), tipos de valor (`Usd1e8`, `Qty1e8`, `Price1e8`, `Side`, `OrderType`, `UniverseProfile`, `RawBar`, `StrategyConfig`) y errores tipados (`DomainError`). |
| [`src/domain/date.rs`](../src/domain/date.rs) | Aritmética gregoriana proleptica `IsoDate` en `std` puro (Howard Hinnant + conversión fija NY EST UTC-5). |
| [`src/domain/ptp_guard.rs`](../src/domain/ptp_guard.rs) | Barrera estructural IRC §1446(f): lista congelada de 20 tickers PTP (`FORBIDDEN_PTP_TICKERS`), `validate_no_ptp` y `validate_universe_no_ptp`. |
| [`src/domain/total_return.rs`](../src/domain/total_return.rs) | Retorno total estrictamente causal post-WHT (`compute_causal_total_return`) y cierre previo ajustado ex-dividendo/split (`compute_c_prev_ex`). |
| [`src/domain/yang_zhang.rs`](../src/domain/yang_zhang.rs) | Estimador causal de volatilidad Yang–Zhang (2000) (`YangZhangComponents`, `compute_yang_zhang_components`, `n = 63`, piso `0.05`). |
| [`src/domain/strategy.rs`](../src/domain/strategy.rs) | Señal causal multi-horizonte `A1_4P_TSMOM_RP` (`SignalOutput`, `compute_tsmom_rp_signals`) con topes `0.35` core / `0.20` `IBIT` y normalización proporcional. |
| [`src/domain/ledger.rs`](../src/domain/ledger.rs) | Doble entrada entera exacta `PortfolioLedger` (`i128` `SCALE_1E8`), redondeo `to_1e8_round_half_even`, `compute_exec_price_1e8`, aserción dura `assert_zero_drift` (`Drift_1e8 == 0`) y guardia Reg T `T+1` Good Faith Violation. |
| [`src/domain/rebalancer.rs`](../src/domain/rebalancer.rs) | Rebalanceador consolidado de 4 pasos (`RebalanceParams`, `PlannedOrder`, `rebalance_consolidated`, `plan_rebalance_orders`) con máximo `1` orden cash-sweep por ciclo. |
| [`src/domain/gap_guard.rs`](../src/domain/gap_guard.rs) | Circuito de apertura `IBIT` (`|gap| > 10%` -> `HaltForManualReview`), higiene de frescura (`<= 60s`) y spread NBBO (`<= 50 bps`), collar protector `±60 bps` alineado a `$0.01` y formateadores `format_fractional_qty_6dp` / `format_limit_price_2dp`. |

### 2.3 Puertos, Aplicación y Adaptadores (`src/ports/`, `src/application/`, `src/adapters/`)

| Módulo | Responsabilidad Principal |
|---|---|
| [`src/ports/mod.rs`](../src/ports/mod.rs) | Traits hexagonales agnósticos de bróker (`BrokerPort`, `MarketDataPort`, `StateStorePort`, `NotifierPort`), `PortError`, `LimitOrderRequest` (`to_alpaca_json_value` sin campo `notional`), `PersistedState` y `AuditLedgerEntry` (con `compute_checksum_hex`). |
| [`src/application/mod.rs`](../src/application/mod.rs) | Exportación pública de casos de uso de aplicación. |
| [`src/application/safety_lock.rs`](../src/application/safety_lock.rs) | Cerradura múltiple de capital real (`RunMode`, `LiveLockContext`, `SafetyLockError`, `verify_live_safety_lock`) y aislamiento estricto de URLs HTTPS (`validate_alpaca_base_url`). |
| [`src/application/golden_verifier.rs`](../src/application/golden_verifier.rs) | Verificador integrado de paridad (`GoldenVerificationReport`, `verify_golden_vectors_file`) sobre las 3 suites de `tests/golden_vectors_v1.json`. |
| [`src/application/cycle_runner.rs`](../src/application/cycle_runner.rs) | Orquestador mensual (`CycleOptions`, `CycleOutcome`, `AppError`, `build_client_order_id`, `is_first_trading_day_of_month`, `run_cycle`) con idempotencia `YYYY-MM`, reconciliación `Drift = 0` y sellado de auditoría. |
| [`src/adapters/mod.rs`](../src/adapters/mod.rs) | Exportación pública de adaptadores de infraestructura. |
| [`src/adapters/hash_std.rs`](../src/adapters/hash_std.rs) | Implementación en `std` puro de SHA-256 (FIPS 180-4: `sha256_bytes`, `sha256_hex`, `sha256_file`) y FNV-1a 64-bit (`fnv1a64`, `fnv1a64_hex`). |
| [`src/adapters/file_store.rs`](../src/adapters/file_store.rs) | Adaptador `FileStateStore` con escritura atómica (`state.json.tmp` -> `sync_all` -> `rename`), journal append-only `audit_ledger.jsonl` y detección de `DRAIN_MODE.lock`. |
| [`src/adapters/yahoo_history.rs`](../src/adapters/yahoo_history.rs) | Adaptador `YahooMarketDataAdapter` (`period1=0`, guarda dura `dataGranularity == "1d"` y des-ajuste retroactivo de splits en paridad con Fase 1A). |
| [`src/adapters/alpaca_client.rs`](../src/adapters/alpaca_client.rs) | Adaptador REST v2 `AlpacaBrokerClient` con `ureq` (`rustls`), validación estricta de endpoint por modo, `Debug` redactado y envío exclusivo de `Limit Day` (`qty` + `limit_price`). |
| [`src/adapters/telegram.rs`](../src/adapters/telegram.rs) | Notificador opcional `TelegramNotifier` y función determinista `redact_secrets` (`[REDACTED]`). |
| [`src/adapters/mock_broker.rs`](../src/adapters/mock_broker.rs) | Dobles deterministas en memoria para pruebas E2E/chaos (`MockBroker`, `MockMarketData`, `InMemoryStateStore`, `RecordingNotifier`). |

---

## 3. Laboratorio Cuantitativo — Fase 1A (`lab/`, congelado)

| Módulo | Responsabilidad Principal |
|---|---|
| [`lab/__init__.py`](../lab/__init__.py) | Inicialización del paquete `lab`. |
| [`lab/fetch_market_data.py`](../lab/fetch_market_data.py) | Ingesta de 13 series desde Yahoo Finance v8 (`period1=0&period2=now&interval=1d&events=div,split`, guarda dura `dataGranularity == "1d"`), reconstrucción cruda sin ajuste de splits (`BIL`, `VOO`, `GLDM`, `EFA`), empalme `IBIT_STITCH` (`TER 0.25%`), auditoría de *weekend gaps*, barrera Anti-PTP IRC §1446(f) (`FORBIDDEN_PTP_TICKERS`, `validate_no_ptp`) y exportación de `results/data_audit.json`. |
| [`lab/backtest_engine.py`](../lab/backtest_engine.py) | Motor causal de backtest: retorno total causal `P_TR` post-WHT, volatilidad Yang–Zhang (2000) ajustada por dividendos ex-date y splits (`YZ_WINDOW = 63`, `YZ_FLOOR = 0.05`), `PortfolioLedger` entero exacto `SCALE_1E8` (`100,000,000 = $1.00`) con aserción dura `Drift_1e8 == 0`, rebalanceador consolidado de 4 pasos (`<= 1` orden cash-sweep) y los 6 perfiles de fricción retail (`FRICTION_PROFILES`). |
| [`lab/run_falsification.py`](../lab/run_falsification.py) | Ejecutor maestro de Fase 1A (`219` corridas en `5.70s`): estrategias `A1..A4`, `B1..B2`, benchmarks `BM_60_40`, `BM_PERMPORT`, `BM_BIL_ONLY`, `CLOSE_M` vs `NEXT_OPEN`, ventana compartida, autovalores de Jacobi + `N_eff`, `DSR (M=6)`, bootstrap circular de `Ledoit–Wolf (2008)` (`b=6`, `B=2000`), meseta `±20%` y generación de `results/fase1a_summary.json` y `results/fase1a_tables.md`. |
| [`lab/export_golden_vectors.py`](../lab/export_golden_vectors.py) | Exportador determinista de `tests/golden_vectors_v1.json` (`schema_version = 1.0.0`) con 3 suites de paridad exacta Python ↔ Rust (`i128`). |

---

## 4. Suites de Pruebas y Vectores Dorados (`tests/`)

| Archivo | Propósito |
|---|---|
| [`tests/__init__.py`](../tests/__init__.py) | Inicialización del paquete de pruebas Python `tests`. |
| [`tests/test_lab_invariants.py`](../tests/test_lab_invariants.py) | Suite `unittest` de Fase 1A (6 clases, `18` pruebas analíticas independientes): `TestCausalTotalReturn`, `TestYangZhangAnalytical`, `TestScale1E8AccountingInvariants`, `TestAntiPTPBarrier`, `TestStatisticalPrimitives` y `TestGoldenVectorsAndRepoHygiene`. |
| [`tests/golden_vectors_v1.json`](../tests/golden_vectors_v1.json) | Contrato dorado congelado (`schema_version = 1.0.0`, `scale_1e8 = 100000000`) con Suite 1 (`P_TR` + prueba causal), Suite 2 (4 ventanas Yang–Zhang incluyendo `SPY` y `TLT` reales `2024-01-02..2024-04-03`) y Suite 3 (7 eventos `SCALE_1E8` con `max_abs_drift_1e8 = 0`). |
| [`tests/golden_parity.rs`](../tests/golden_parity.rs) | Suite de integración Rust de Fase 1B (`6` pruebas): paridad exacta Suite 1 (`P_TR`, `r_tr`, `c_prev_ex` + prefijo causal bit-a-bit), Suite 2 (4 ventanas Yang–Zhang), Suite 3 (7 eventos y 9 órdenes `i128` bit-a-bit), `verify_golden_vectors_file`, fórmula cerrada `TSMOM-RP` y vectores NIST SHA-256 / FNV-1a 64-bit. |
| [`tests/chaos_and_lifecycle.rs`](../tests/chaos_and_lifecycle.rs) | Suite de integración Chaos y ciclo de vida Rust de Fase 1B (`8` pruebas): gap `-20.39%` `IBIT` + cotizaciones obsoletas/anchas + collar `$0.01`, bloqueo Reg T GFV `T+1`, barrera Anti-PTP de 20 tickers, cerraduras de seguridad `--live`/`--paper` + URLs Alpaca, aborto por deriva `±1e-8` USD, ciclo mensual E2E (4 pasos, `LimitDay`/`qty` sin `notional`, idempotencia y halt `IBIT` con alerta + auditoría sellada), redacción de secretos e higiene estática `src/` + UTF-8/LF del repositorio. |

---

## 5. Resultados Auditados de Fase 1A (`results/`, congelados)

| Artefacto | Contenido |
|---|---|
| [`results/data_audit.json`](../results/data_audit.json) | Auditoría completa de las 13 series (`8,518` fechas NYSE, `0` faltantes, `0` inválidos), metadatos de `IBIT_STITCH`, ventanas comunes (`route_a`, `route_b`, `route_a_b_shared`, `a4_sgov`, `oos_2024`) y distribución de *weekend gaps* / *weekday overnights*. |
| [`results/fase1a_summary.json`](../results/fase1a_summary.json) | Resultados estructurados completos de las `219` corridas de Fase 1A (`accounting_audit`, `matrices`, `shared_window_comparison`, `a4_ter_comparison`, `statistics`, `plateau_sensitivity`, `selection`). |
| [`results/fase1a_tables.md`](../results/fase1a_tables.md) | Tablas resumen generadas directamente por `lab/run_falsification.py` para las 7 secciones analíticas. |

---

## 6. Comandos Exactos de Reproducción

Ejecutar desde la raíz del repositorio (`D:\Desarrollo\VORTEX-MACRO-M2B`):

### 6.1 Compuertas Fase 1B (Rust `rustc 1.99.1` / `cargo 1.99.1` / `clippy 0.1.99`)

```bash
# Compuerta 1: Linting estricto con cero advertencias
cargo clippy --all-targets -- -D warnings

# Compuerta 2: Suite completa de integración Rust (14 pruebas: paridad + chaos + higiene)
cargo test -- --test-threads=1

# Compuerta 3: Compilación release optimizada (2.63 MiB, panic=abort, lto=thin)
cargo build --release

# Compuerta 4: Verificación CLI de paridad bit-a-bit contra Golden Vectors V1
./target/release/vortex-macro-m2b --verify-golden

# Compuerta 5: Telemetría de salud, huella SHA-256 del binario y parámetros congelados
./target/release/vortex-macro-m2b --health

# Compuerta 6: Simulación mensual --dry-run (sin credenciales ni envío de órdenes)
./target/release/vortex-macro-m2b --dry-run
```

### 6.2 Compuertas Fase 1A (Python 3.12 `stdlib-only`, congeladas)

```bash
# Ingesta, reconstrucción cruda de splits, IBIT_STITCH y auditoría de gaps
python lab/fetch_market_data.py

# Falsación cuantitativa completa (219 backtests, DSR, Ledoit-Wolf, meseta +-20%)
python lab/run_falsification.py

# Exportación de vectores dorados para paridad Rust (i128 / SCALE_1E8)
python lab/export_golden_vectors.py

# Compuerta 7: Suite completa de 18 pruebas adversariales e higiene del repositorio
python -m unittest discover -s tests -v
```

---

## 7. Invariantes de Ingeniería del Repositorio

- **Dependencias mínimas**: Python 3.12 `stdlib-only` en Fase 1A; únicamente `serde`, `serde_json`, `thiserror` y `ureq` (`rustls`) en Fase 1B Rust (cero `tokio`, cero OpenSSL C, cero `chrono`, cero `unsafe`).
- **Seguridad de memoria y ausencia de pánicos en producción**: `#![forbid(unsafe_code)]` en `src/lib.rs` y `src/main.rs`, con `0` ocurrencias en `src/` de `.unwrap(`, `.expect(`, `panic!(`, `todo!(`, `unimplemented!(` o bloques `unsafe`, verificado automáticamente en `tests/chaos_and_lifecycle.rs`.
- **Codificación y finales de línea**: UTF-8 sin BOM y saltos de línea LF puro (`\n`, cero `\r`) en todos los archivos `.rs`, `.py`, `.json`, `.md`, `.toml`, `.service`, `.timer`, `.env.example` y `.gitignore`, validado por ambas suites (Rust y Python).
- **Exactitud contable**: Aritmética entera exacta `i128` `SCALE_1E8` (`100_000_000`) con parada inmediata (`DomainError::AccountingDrift` / `AccountingDriftError`) ante cualquier deriva de `1e-8` USD (`Drift_1e8 != 0`).
- **Cumplimiento fiscal estructural**: Bloqueo duro IRC §1446(f) (`DomainError::PtpViolation` / `PTPViolationError`) contra los 20 ETFs estructurados como *Publicly Traded Partnerships* (PTP) en ingesta, backtest, señal, ledger, rebalanceador y bróker.
