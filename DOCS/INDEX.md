# VORTEX-MACRO-M2B — Índice de Documentación y Arquitectura

Índice maestro de artefactos, laboratorio cuantitativo de **Fase 1A** (`Python 3.12 stdlib-only`), motor de ejecución determinista en Rust de **Fase 1B / 1B.1** (Arquitectura Hexagonal Clean DDD, `i128` `SCALE_1E8`, `#![forbid(unsafe_code)]`), observatorio web institucional solo lectura y despliegue aislado en Tokio de **Fase 2** (`127.0.0.1:8790`, `Python 3.12 stdlib-only`, CLI `vmacro`), suites de paridad/chaos/observabilidad, unidades `systemd` y salidas auditadas de `VORTEX-MACRO-M2B` (codificación UTF-8 sin BOM y saltos de línea LF puro `\n`).

---

## 1. Documentación Forense (`DOCS/`)

| Documento | Descripción |
|---|---|
| [`PHASE_1A_QUANT_FALSIFICATION_REPORT.md`](PHASE_1A_QUANT_FALSIFICATION_REPORT.md) | Informe forense completo de Fase 1A: matriz binaria de compuertas (`PASS`/`FAIL`), auditoría de datos y splits, análisis de *weekend gaps* de `IBIT`, resultados Ruta A vs Ruta B vs benchmarks, matriz de 6 perfiles de fricción retail, diagnóstico de `A4_4P_LOWTER_OPT`, falsación estadística (`N_eff`, `DSR`, `Ledoit–Wolf 2008`), meseta `±20%`, contrato de Golden Vectors y recomendación fría para Fase 1B (Rust `--paper`). |
| [`PHASE_1B_RUST_ENGINE_REPORT.md`](PHASE_1B_RUST_ENGINE_REPORT.md) | Informe forense completo de Fase 1B y adenda Fase 1B.1 (`f46fb6f`): matriz binaria de las 8 compuertas de cierre (`8/8 PASS`), arquitectura hexagonal Clean DDD (`24` módulos Rust en `src/`), paridad bit-a-bit contra Golden Vectors V1 (`S1 max_diff=1.42e-14`, `S2 max_diff=3.47e-16`, `S3 Drift=0`), verificación cruzada en vivo `--dry-run`, controles de seguridad/chaos (clamp Cash `0x`, `/v2/clock` EST/EDT, burn-in `>= 30d`), despliegue `systemd` y evidencia verbatim. |
| [`PHASE_2_WEB_AND_TOKIO_DEPLOY.md`](PHASE_2_WEB_AND_TOKIO_DEPLOY.md) | Informe de ingeniería y operación de Fase 2: garantías constitucionales `ZERO-TOUCH` sobre el motor Rust (`f46fb6f`) y servicios Tokio hermanos, arquitectura del observatorio web solo lectura (`web/vortex_macro_web.py` en `127.0.0.1:8790`, `do_GET`-only con `405`, cachés `30s`/`300s`, redacción de secretos, `FNV-1a` y `SHA-256`, fórmula `distance_to_flip_pct` y alertas `IBIT` `>5%`/`>10%`), contrato HTTP completo, acceso por túnel SSH loopback, instalador aislado `deploy/install_tokio_macro.sh`, referencia del CLI `vmacro` y suite adversarial `tests/test_web_observatory.py`. |
| [`INDEX.md`](INDEX.md) | Este índice maestro de documentación y arquitectura del repositorio. |

---

## 2. Observatorio Web Solo Lectura y Despliegue Aislado Tokio — Fase 2 (`web/`, `deploy/`)

| Archivo / Componente | Responsabilidad Principal |
|---|---|
| [`web/vortex_macro_web.py`](../web/vortex_macro_web.py) | Observatorio web institucional estrictamente solo lectura (`Python 3.12 stdlib-only`, `127.0.0.1:8790`, cero CDNs externos, `do_GET`-only con `405 Method Not Allowed` en verbos de escritura). Expone dashboard oscuro (`#0b1220`/`#111a2e`, `<canvas>` nativo, copia de auditoría), endpoints `/`, `/api/health`, `/api/state`, `/api/series` (bloqueo PTP `400`), `/api/audit` (`1/6`..`6/6`) y autodiagnóstico `--self-test`, con verificación `FNV-1a` 64-bit, `SHA-256`, paridad matemática `P_TR`/`Yang–Zhang`/`TSMOM-RP`, `distance_to_flip_pct`, alertas `IBIT` (`>5%`/`>10%`) y redacción total de secretos. |
| [`deploy/install_tokio_macro.sh`](../deploy/install_tokio_macro.sh) | Instalador aislado Linux para `Sniper-Tokio-AWS` (`#!/usr/bin/env bash`, `set -euo pipefail`, UTF-8 sin BOM, LF puro). Despliega el árbol dedicado `/home/ubuntu/vortex-macro-m2b/{bin,state,logs,data_cache,web,tests}`, compila Rust en baja prioridad (`nice -n 19 ionice -c 3`), valida `--verify-golden`, preserva `.env` (`chmod 600`), instala unidades `systemd` endurecidas (`vortex-macro-m2b.service`, `vortex-macro-m2b.timer`, `vortex-macro-web.service` en puerto `8790` con `User=ubuntu`, `MemoryMax=128M`, `Nice=19`, `IOSchedulingClass=best-effort`, `IOSchedulingPriority=7`, `NoNewPrivileges=true`, `PrivateTmp=true`) y mantiene aislamiento estricto `ZERO-TOUCH` frente a `vortex-m2b-spot`, `vortex-m2b-web`, `/home/ubuntu/vortex-rs` y puertos `8787`–`8789`. |
| `/usr/local/bin/vmacro` *(instalado por `deploy/install_tokio_macro.sh`)* | CLI operativo en Tokio con 9 subcomandos: `health`, `dry-run`, `verify-golden`, `timer`, `logs`, `web-status`, `audit`, `ledger` y `force-paper` (nunca expone `--live`). |

---

## 3. Motor de Ejecución en Rust — Fase 1B (`src/`, `Cargo.toml`, `deploy/`, `.env.example`)

### 3.1 Manifiesto, Configuración y Despliegue `systemd`

| Archivo | Responsabilidad Principal |
|---|---|
| [`Cargo.toml`](../Cargo.toml) | Manifiesto Rust (`edition = "2021"`, `vortex-macro-m2b v0.1.0`), 4 dependencias mínimas (`serde`, `serde_json`, `thiserror`, `ureq` con `rustls`, cero `tokio`/OpenSSL C/`chrono`) y perfil `release` endurecido (`opt-level = 3`, `lto = "thin"`, `codegen-units = 1`, `panic = "abort"`, `strip = "symbols"`). |
| [`.env.example`](../.env.example) | Plantilla limpia de variables de entorno para Alpaca Paper/Live, perfil de universo (`low-ter`/`classic`), rutas locales de estado/caché/locks (`DRAIN_MODE.lock`, `LIVE_ARMED.lock`) y alertas opcionales de Telegram (sin secretos reales). |
| [`.gitignore`](../.gitignore) | Exclusiones de artefactos compilados (`target/`), credenciales (`.env`), estado local y cachés temporales. |
| [`deploy/systemd/vortex-macro-m2b.service`](../deploy/systemd/vortex-macro-m2b.service) | Unidad `systemd` `Type=oneshot` endurecida (`ProtectSystem=strict`, `MemoryDenyWriteExecute=true`, `NoNewPrivileges=true`) configurada por defecto en modo `--paper --universe low-ter`. |
| [`deploy/systemd/vortex-macro-m2b.timer`](../deploy/systemd/vortex-macro-m2b.timer) | Temporizador `systemd` L–V a `13:31 UTC` y `14:31 UTC` cubriendo apertura NYSE `09:31 ET` en EDT y EST (protegido por calendario NYSE e idempotencia mensual). |

### 3.2 Raíz del Crate y Capa de Dominio Puro (`src/domain/`, cero I/O)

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
| [`src/domain/gap_guard.rs`](../src/domain/gap_guard.rs) | Circuito de apertura `IBIT` (`|gap| > 10%` -> `HaltForManualReview`), higiene de frescura (`<= 60s`) y spread NBBO (`<= 50 bps`), collar protector `±60 bps` (`±15 bps` caja) alineado a `$0.01`, clamp Cash `0x` y formateadores `format_fractional_qty_6dp` / `format_limit_price_2dp`. |

### 3.3 Puertos, Aplicación y Adaptadores (`src/ports/`, `src/application/`, `src/adapters/`)

| Módulo | Responsabilidad Principal |
|---|---|
| [`src/ports/mod.rs`](../src/ports/mod.rs) | Traits hexagonales agnósticos de bróker (`BrokerPort`, `MarketDataPort`, `StateStorePort`, `NotifierPort`), `PortError`, `LimitOrderRequest` (`to_alpaca_json_value` sin campo `notional`), `PersistedState` y `AuditLedgerEntry` (con `compute_checksum_hex`). |
| [`src/application/mod.rs`](../src/application/mod.rs) | Exportación pública de casos de uso de aplicación. |
| [`src/application/safety_lock.rs`](../src/application/safety_lock.rs) | Cerradura múltiple de capital real (`RunMode`, `LiveLockContext`, `SafetyLockError`, `verify_live_safety_lock` incluyendo burn-in `--paper >= 30d`) y aislamiento estricto de URLs HTTPS (`validate_alpaca_base_url`). |
| [`src/application/golden_verifier.rs`](../src/application/golden_verifier.rs) | Verificador integrado de paridad (`GoldenVerificationReport`, `verify_golden_vectors_file`) sobre las 3 suites de `tests/golden_vectors_v1.json`. |
| [`src/application/cycle_runner.rs`](../src/application/cycle_runner.rs) | Orquestador mensual (`CycleOptions`, `CycleOutcome`, `AppError`, `build_client_order_id`, `is_first_trading_day_of_month`, `run_cycle`) con guardia `/v2/clock`, idempotencia `YYYY-MM`, reconciliación `Drift = 0` y sellado de auditoría. |
| [`src/adapters/mod.rs`](../src/adapters/mod.rs) | Exportación pública de adaptadores de infraestructura. |
| [`src/adapters/hash_std.rs`](../src/adapters/hash_std.rs) | Implementación en `std` puro de SHA-256 (FIPS 180-4: `sha256_bytes`, `sha256_hex`, `sha256_file`) y FNV-1a 64-bit (`fnv1a64`, `fnv1a64_hex`). |
| [`src/adapters/file_store.rs`](../src/adapters/file_store.rs) | Adaptador `FileStateStore` con escritura atómica (`state.json.tmp` -> `sync_all` -> `rename`), journal append-only `audit_ledger.jsonl` y detección de `DRAIN_MODE.lock`. |
| [`src/adapters/yahoo_history.rs`](../src/adapters/yahoo_history.rs) | Adaptador `YahooMarketDataAdapter` (`period1=0`, guarda dura `dataGranularity == "1d"` y des-ajuste retroactivo de splits en paridad con Fase 1A). |
| [`src/adapters/alpaca_client.rs`](../src/adapters/alpaca_client.rs) | Adaptador REST v2 `AlpacaBrokerClient` con `ureq` (`rustls`), validación estricta de endpoint por modo, `Debug` redactado y envío exclusivo de `Limit Day` (`qty` + `limit_price`). |
| [`src/adapters/telegram.rs`](../src/adapters/telegram.rs) | Notificador opcional `TelegramNotifier` y función determinista `redact_secrets` (`[REDACTED]`). |
| [`src/adapters/mock_broker.rs`](../src/adapters/mock_broker.rs) | Dobles deterministas en memoria para pruebas E2E/chaos (`MockBroker`, `MockMarketData`, `InMemoryStateStore`, `RecordingNotifier`). |

---

## 4. Laboratorio Cuantitativo — Fase 1A (`lab/`, congelado)

| Módulo | Responsabilidad Principal |
|---|---|
| [`lab/__init__.py`](../lab/__init__.py) | Inicialización del paquete `lab`. |
| [`lab/fetch_market_data.py`](../lab/fetch_market_data.py) | Ingesta de 13 series desde Yahoo Finance v8 (`period1=0&period2=now&interval=1d&events=div,split`, guarda dura `dataGranularity == "1d"`), reconstrucción cruda sin ajuste de splits (`BIL`, `VOO`, `GLDM`, `EFA`), empalme `IBIT_STITCH` (`TER 0.25%`), auditoría de *weekend gaps*, barrera Anti-PTP IRC §1446(f) (`FORBIDDEN_PTP_TICKERS`, `validate_no_ptp`) y exportación de `results/data_audit.json`. |
| [`lab/backtest_engine.py`](../lab/backtest_engine.py) | Motor causal de backtest: retorno total causal `P_TR` post-WHT, volatilidad Yang–Zhang (2000) ajustada por dividendos ex-date y splits (`YZ_WINDOW = 63`, `YZ_FLOOR = 0.05`), `PortfolioLedger` entero exacto `SCALE_1E8` (`100,000,000 = $1.00`) con aserción dura `Drift_1e8 == 0`, rebalanceador consolidado de 4 pasos (`<= 1` orden cash-sweep) y los 6 perfiles de fricción retail (`FRICTION_PROFILES`). |
| [`lab/run_falsification.py`](../lab/run_falsification.py) | Ejecutor maestro de Fase 1A (`219` corridas en `5.70s`): estrategias `A1..A4`, `B1..B2`, benchmarks `BM_60_40`, `BM_PERMPORT`, `BM_BIL_ONLY`, `CLOSE_M` vs `NEXT_OPEN`, ventana compartida, autovalores de Jacobi + `N_eff`, `DSR (M=6)`, bootstrap circular de `Ledoit–Wolf (2008)` (`b=6`, `B=2000`), meseta `±20%` y generación de `results/fase1a_summary.json` y `results/fase1a_tables.md`. |
| [`lab/export_golden_vectors.py`](../lab/export_golden_vectors.py) | Exportador determinista de `tests/golden_vectors_v1.json` (`schema_version = 1.0.0`) con 3 suites de paridad exacta Python ↔ Rust (`i128`). |

---

## 5. Suites de Pruebas y Vectores Dorados (`tests/`)

| Archivo | Propósito |
|---|---|
| [`tests/__init__.py`](../tests/__init__.py) | Inicialización del paquete de pruebas Python `tests`. |
| [`tests/test_lab_invariants.py`](../tests/test_lab_invariants.py) | Suite `unittest` de Fase 1A (6 clases, `18` pruebas analíticas independientes): `TestCausalTotalReturn`, `TestYangZhangAnalytical`, `TestScale1E8AccountingInvariants`, `TestAntiPTPBarrier`, `TestStatisticalPrimitives` y `TestGoldenVectorsAndRepoHygiene`. |
| [`tests/test_web_observatory.py`](../tests/test_web_observatory.py) | Suite `unittest` adversarial de Fase 2 (4 clases, `Python 3.12 stdlib-only`): `TestWebObservatoryStaticAndReadOnly` (AST stdlib-only, solo lectura, cero CDNs), `TestWebObservatoryLiveEndpointsAndSecretCanaries` (servidor en vivo sobre `run_dir` aislado, `/`, `/api/health`, `/api/state`, `/api/series`, bloqueo PTP `400`, `/api/audit`, rechazo `405`, `DRAIN_MODE.lock`, `run_self_test == 0` y cero fugas de 4 secretos canario), `TestAuditJournalFNV1aIntegrity` (vectores `FNV-1a`, manipulación de journal, `sha256_file` y paridad matemática `< 1e-12` contra Fase 1A) y `TestLinuxTokioInstallerAndRepoHygiene` (UTF-8/LF, `bash -n`, endurecimiento `systemd`, CLI `vmacro` y aislamiento `ZERO-TOUCH` en Tokio). |
| [`tests/golden_vectors_v1.json`](../tests/golden_vectors_v1.json) | Contrato dorado congelado (`schema_version = 1.0.0`, `scale_1e8 = 100000000`) con Suite 1 (`P_TR` + prueba causal), Suite 2 (4 ventanas Yang–Zhang incluyendo `SPY` y `TLT` reales `2024-01-02..2024-04-03`) y Suite 3 (7 eventos `SCALE_1E8` con `max_abs_drift_1e8 = 0`). |
| [`tests/golden_parity.rs`](../tests/golden_parity.rs) | Suite de integración Rust de Fase 1B (`6` pruebas): paridad exacta Suite 1 (`P_TR`, `r_tr`, `c_prev_ex` + prefijo causal bit-a-bit), Suite 2 (4 ventanas Yang–Zhang), Suite 3 (7 eventos y 9 órdenes `i128` bit-a-bit), `verify_golden_vectors_file`, fórmula cerrada `TSMOM-RP` y vectores NIST SHA-256 / FNV-1a 64-bit. |
| [`tests/chaos_and_lifecycle.rs`](../tests/chaos_and_lifecycle.rs) | Suite de integración Chaos y ciclo de vida Rust de Fase 1B / 1B.1 (`12` pruebas): gap `-20.39%` `IBIT` + cotizaciones obsoletas/anchas + collar `$0.01`, clamp Cash `0x`, guardia `/v2/clock` EST/EDT, arranque en frío fail-closed, candado burn-in `30d`, bloqueo Reg T GFV `T+1`, barrera Anti-PTP de 20 tickers, cerraduras de seguridad `--live`/`--paper` + URLs Alpaca, aborto por deriva `±1e-8` USD, ciclo mensual E2E, redacción de secretos e higiene estática `src/` + UTF-8/LF del repositorio. |

---

## 6. Resultados Auditados de Fase 1A (`results/`, congelados)

| Artefacto | Contenido |
|---|---|
| [`results/data_audit.json`](../results/data_audit.json) | Auditoría completa de las 13 series (`8,518` fechas NYSE, `0` faltantes, `0` inválidos), metadatos de `IBIT_STITCH`, ventanas comunes (`route_a`, `route_b`, `route_a_b_shared`, `a4_sgov`, `oos_2024`) y distribución de *weekend gaps* / *weekday overnights*. |
| [`results/fase1a_summary.json`](../results/fase1a_summary.json) | Resultados estructurados completos de las `219` corridas de Fase 1A (`accounting_audit`, `matrices`, `shared_window_comparison`, `a4_ter_comparison`, `statistics`, `plateau_sensitivity`, `selection`). |
| [`results/fase1a_tables.md`](../results/fase1a_tables.md) | Tablas resumen generadas directamente por `lab/run_falsification.py` para las 7 secciones analíticas. |

---

## 7. Comandos Exactos de Reproducción

Ejecutar desde la raíz del repositorio (`D:\Desarrollo\VORTEX-MACRO-M2B`):

### 7.1 Compuertas Fase 2 (Observatorio Web Solo Lectura y Despliegue Tokio)

```bash
# Autodiagnóstico integrado del observatorio web (servidor efímero local, sin red)
python web/vortex_macro_web.py --self-test

# Suite completa Python (Fase 1A congelada + Fase 2 observatorio/instalador/higiene)
python -m unittest discover -s tests -v
```

### 7.2 Compuertas Fase 1B / 1B.1 (Rust `rustc 1.99.1` / `cargo 1.99.1` / `clippy 0.1.99`)

```bash
# Compuerta 1: Linting estricto con cero advertencias
cargo clippy --all-targets -- -D warnings

# Compuerta 2: Suite completa de integración Rust (18 pruebas: paridad + chaos + higiene)
cargo test -- --test-threads=1

# Compuerta 3: Compilación release optimizada (panic=abort, lto=thin)
cargo build --release

# Compuerta 4: Verificación CLI de paridad bit-a-bit contra Golden Vectors V1
./target/release/vortex-macro-m2b --verify-golden

# Compuerta 5: Telemetría de salud, huella SHA-256 del binario y parámetros congelados
./target/release/vortex-macro-m2b --health

# Compuerta 6: Simulación mensual --dry-run (sin credenciales ni envío de órdenes)
./target/release/vortex-macro-m2b --dry-run
```

### 7.3 Compuertas Fase 1A (Python 3.12 `stdlib-only`, congeladas)

```bash
# Ingesta, reconstrucción cruda de splits, IBIT_STITCH y auditoría de gaps
python lab/fetch_market_data.py

# Falsación cuantitativa completa (219 backtests, DSR, Ledoit-Wolf, meseta +-20%)
python lab/run_falsification.py

# Exportación de vectores dorados para paridad Rust (i128 / SCALE_1E8)
python lab/export_golden_vectors.py

# Suite completa de pruebas Python (incluye las 18 pruebas congeladas de Fase 1A)
python -m unittest discover -s tests -v
```

---

## 8. Invariantes de Ingeniería del Repositorio

- **Dependencias mínimas**: Python 3.12 `stdlib-only` en Fase 1A (`lab/`) y Fase 2 (`web/`, `tests/`); únicamente `serde`, `serde_json`, `thiserror` y `ureq` (`rustls`) en Fase 1B Rust (cero `tokio`, cero OpenSSL C, cero `chrono`, cero `unsafe`, cero CDNs externos).
- **Seguridad de memoria y ausencia de pánicos en producción**: `#![forbid(unsafe_code)]` en `src/lib.rs` y `src/main.rs`, con `0` ocurrencias en `src/` de `.unwrap(`, `.expect(`, `panic!(`, `todo!(`, `unimplemented!(` o bloques `unsafe`, verificado automáticamente en `tests/chaos_and_lifecycle.rs`.
- **Aislamiento solo lectura y ZERO-TOUCH en Tokio**: El observatorio web (`127.0.0.1:8790`) implementa únicamente `do_GET` (`405` para escrituras), redacta cualquier credencial y el instalador `deploy/install_tokio_macro.sh` opera exclusivamente bajo `/home/ubuntu/vortex-macro-m2b/` sin modificar `vortex-m2b-spot`, `vortex-m2b-web`, `/home/ubuntu/vortex-rs` ni puertos `8787`–`8789`.
- **Codificación y finales de línea**: UTF-8 sin BOM y saltos de línea LF puro (`\n`, cero `\r`) en todos los archivos `.rs`, `.py`, `.sh`, `.json`, `.md`, `.toml`, `.service`, `.timer`, `.env.example` y `.gitignore`, validado automáticamente por las suites Rust y Python.
- **Exactitud contable**: Aritmética entera exacta `i128` `SCALE_1E8` (`100_000_000`) con parada inmediata (`DomainError::AccountingDrift` / `AccountingDriftError`) ante cualquier deriva de `1e-8` USD (`Drift_1e8 != 0`).
- **Cumplimiento fiscal estructural**: Bloqueo duro IRC §1446(f) (`DomainError::PtpViolation` / `PTPViolationError` / `HTTP 400`) contra los 20 ETFs estructurados como *Publicly Traded Partnerships* (PTP) en ingesta, backtest, señal, ledger, rebalanceador, bróker y observatorio web.
