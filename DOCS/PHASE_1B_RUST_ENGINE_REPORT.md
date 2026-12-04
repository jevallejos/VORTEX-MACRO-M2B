# VORTEX-MACRO-M2B — Informe Forense del Motor de Ejecución en Rust (Fase 1B)

- **Proyecto**: `VORTEX-MACRO-M2B` (Motor Determinista Hexagonal Multi-Activo Macro Retail)
- **Fase**: Fase 1B — Implementación en Rust (`edition = "2021"`, `i128` `SCALE_1E8`), Paridad Bit-a-Bit contra Vectores Dorados de Fase 1A, Pruebas Chaos y Despliegue `systemd` (`--paper` listo, `--live` bloqueado por cerraduras múltiples)
- **Toolchain verificado**: `rustc 1.99.1`, `cargo 1.99.1`, `clippy 0.1.99`
- **Binario release auditado**: `target\release\vortex-macro-m2b.exe` (`2,757,632` bytes / `2.63 MiB`, `SHA256 = 6b8f7478548614f884097cc3bb675ba1897e828e4ee98b0a71958661f1268f65`)
- **Estrategia congelada**: `A1_4P_TSMOM_RP` sobre perfil primario `low-ter` (`VOO, TLT, GLDM, IBIT + SGOV`) con fallback `classic` (`SPY, TLT, GLD, IBIT + BIL`)
- **Veredicto de Fase 1B**: **APROBADO (`8/8` compuertas de cierre en `PASS`, `0` advertencias Clippy, `14/14` pruebas Rust + `18/18` pruebas Python en `OK`, `Drift = 0`, `FORBIDDEN_HITS = 0`, `SECRET_HITS = 0`)**.

---

## 1. Resumen Ejecutivo y Matriz Binaria de Compuertas (G1–G8)

La Fase 1B traduce el algoritmo ganador congelado de Fase 1A (`A1_4P_TSMOM_RP`) a un binario autónomo en Rust con arquitectura Hexagonal Clean DDD, aritmética entera exacta `i128` (`SCALE_1E8 = 100_000_000`), cero `unsafe`, cero `.unwrap()`/`.expect()`/`panic!()` en producción (`src/`), e integración lista para Alpaca Paper (`$0.00` comisión, órdenes fraccionarias estrictamente `Limit Day` por cantidad `qty`, nunca `notional`).

| Compuerta | Comando / Auditoría | Resultado Medido (Real Verificado) | Umbral / Requisito | Veredicto |
|---|---|---|---|:---:|
| **G1. Linting estricto Clippy** | `cargo clippy --all-targets -- -D warnings` | Exit code `0`, **`0` warnings** en `0.25s` sobre `src/` y `tests/` | `0` warnings con `-D warnings` | **PASS** |
| **G2. Suite de integración Rust (Paridad + Chaos + Higiene)** | `cargo test -- --test-threads=1` | Exit code `0`, **`14/14` pruebas PASS** (`8/8` `chaos_and_lifecycle.rs` en `0.04s` + `6/6` `golden_parity.rs` en `0.02s`) | `100%` tests PASS | **PASS** |
| **G3. Compilación `release` optimizada** | `cargo build --release` | Exit code `0` en `0.15s`; `target\release\vortex-macro-m2b.exe` = **`2,757,632` bytes (`2.63 MiB`)**, `lto = "thin"`, `panic = "abort"`, `strip = "symbols"` | Compilación limpia, binario compacto | **PASS** |
| **G4. Paridad Golden Vectors V1 (CLI)** | `.\target\release\vortex-macro-m2b.exe --verify-golden` | `Drift=0`, `schema=1.0.0`, `S1_steps=6 (max_diff=1.42e-14)`, `S2_windows=4 (max_diff=3.47e-16)`, `S3_events=7`, `S3_orders=9` | Flotantes `< 1e-12`, enteros `==`, `Drift=0` | **PASS** |
| **G5. Telemetría de salud y huella SHA-256** | `.\target\release\vortex-macro-m2b.exe --health` | `Binary Version: 0.1.0`, `SHA256: 6b8f7478...1268f65`, parámetros `A1_4P_TSMOM_RP` congelados, `Drift=0`, `ALPACA_CREDS=NOT_CONFIGURED` | Huella reproducible, `Drift=0`, sin fugas | **PASS** |
| **G6. Simulación `--dry-run` y cruce vivo Python** | `.\target\release\vortex-macro-m2b.exe --dry-run` | `exec_date=2026-12-01`, `signal_date=2026-11-30`, `Drift=0`, `100.00% SGOV`, `1` orden `CASH_SWEEP_BUY` (`19.789529` @ `~$100.71`), **100% idéntico** a Python Fase 1A | Paridad señal/plan en vivo y `<= 1` sweep | **PASS** |
| **G7. Regresión congelada Fase 1A (Python)** | `python -m unittest discover -s tests -v` | Exit code `0`, **`18/18` pruebas PASS** en `0.996s` (incluye higiene UTF-8 sin BOM + LF puro en todo el repo) | `18/18` intactos sin regresión | **PASS** |
| **G8. Auditoría estática `src/` y secretos** | Escaneo estático sobre `src/` y repositorio | `SRC_FILES=24`, `FORBID_UNSAFE_LIB=True`, `FORBID_UNSAFE_MAIN=True`, `FORBIDDEN_HITS=0`, `SECRET_HITS=0` | `#![forbid(unsafe_code)]`, `0` panics/unwraps, `0` secretos | **PASS** |

---

## 2. Arquitectura Hexagonal Clean DDD (`src/`)

El motor (`24` archivos fuente bajo `src/`) separa estrictamente el dominio financiero determinista de todo acceso a red, sistema de archivos o credenciales externas mediante puertos (*traits*) explícitos, dejando el sistema preparado para incorporar un adaptador secundario (por ejemplo, IBKR Client Portal / TWS en cuentas `>= $5,000`) sin modificar una sola línea del núcleo matemático.

### 2.1 Mapa de Capas y Módulos

```text
src/
├── lib.rs                        # #![forbid(unsafe_code)] — raíz de librería hexagonal
├── main.rs                       # #![forbid(unsafe_code)] — parser CLI puro en std (cero crate CLI)
├── domain/                       # 100% determinista, puro, cero I/O, cero dependencias de red
│   ├── mod.rs
│   ├── types.rs                  # SCALE_1E8 (i128), Usd1e8, Qty1e8, Price1e8, Side, OrderType,
│   │                             # UniverseProfile (LowTer/Classic), RawBar, StrategyConfig, DomainError
│   ├── date.rs                   # IsoDate en std puro (algoritmo civil Howard Hinnant + NY EST UTC-5)
│   ├── ptp_guard.rs              # FORBIDDEN_PTP_TICKERS (20 tickers IRC §1446(f)), validate_no_ptp
│   ├── total_return.rs           # compute_causal_total_return (P_TR), compute_c_prev_ex
│   ├── yang_zhang.rs             # YangZhangComponents, compute_yang_zhang_components (n=63, floor=0.05)
│   ├── strategy.rs               # SignalOutput, compute_tsmom_rp_signals (A1_4P_TSMOM_RP exacto)
│   ├── ledger.rs                 # PortfolioLedger (i128, Drift_1e8 == 0, ROUND_HALF_EVEN, guardia GFV T+1)
│   ├── rebalancer.rs             # RebalanceParams, PlannedOrder, rebalance_consolidated (4 pasos, <= 1 sweep)
│   └── gap_guard.rs              # QuoteSnapshot, GapDecision, evaluate_open_gap_and_collar, format_6dp/2dp
├── ports/
│   └── mod.rs                    # Traits agnósticos: BrokerPort, MarketDataPort, StateStorePort, NotifierPort
│                                 # + DTOs: LimitOrderRequest (to_alpaca_json_value sin notional),
│                                 #   PersistedState, AuditLedgerEntry (checksum FNV-1a 64-bit)
├── application/                  # Orquestación de casos de uso y cerraduras de seguridad
│   ├── mod.rs
│   ├── safety_lock.rs            # RunMode, LiveLockContext, SafetyLockError, verify_live_safety_lock,
│   │                             # validate_alpaca_base_url (aislamiento estricto paper vs live)
│   ├── golden_verifier.rs        # GoldenVerificationReport, verify_golden_vectors_file (Suites 1, 2 y 3)
│   └── cycle_runner.rs           # CycleOptions, CycleOutcome, build_client_order_id,
│                                 # is_first_trading_day_of_month, run_cycle
└── adapters/                     # Implementaciones concretas de infraestructura y dobles de prueba
    ├── mod.rs
    ├── hash_std.rs               # SHA-256 (FIPS 180-4) y FNV-1a 64-bit en Rust std puro (cero crate crypto)
    ├── file_store.rs             # FileStateStore: escritura atómica state.json.tmp -> sync_all -> rename
    │                             # + journal append-only audit_ledger.jsonl + lectura de DRAIN_MODE.lock
    ├── yahoo_history.rs          # YahooMarketDataAdapter: v8 chart period1=0, guarda dataGranularity=="1d"
    │                             # y des-ajuste retroactivo causal de splits (100% paridad Fase 1A)
    ├── alpaca_client.rs          # AlpacaBrokerClient (REST v2 + Market Data, Debug redactado, solo Limit Day)
    ├── telegram.rs               # TelegramNotifier opcional + redact_secrets ([REDACTED])
    └── mock_broker.rs            # MockBroker, MockMarketData, InMemoryStateStore, RecordingNotifier
```

### 2.2 Política de Dependencias Mínimas y Artefacto `release`

`Cargo.toml` mantiene únicamente **4 dependencias directas** seleccionadas para máxima auditabilidad, tiempo de compilación reducido y cero superficie de ataque C/OpenSSL:

| Dependencia | Versión | Propósito exacto | Justificación de seguridad |
|---|---|---|---|
| `serde` (`features = ["derive"]`) | `1` | Serialización/deserialización de DTOs, estado y Golden Vectors | Estándar de facto en Rust seguro |
| `serde_json` | `1` | Parsing JSON de Alpaca v2, Yahoo Finance v8, `state.json` y `audit_ledger.jsonl` | Sin código `unsafe` en lógica de dominio |
| `thiserror` | `2` | Errores fuertemente tipados (`DomainError`, `PortError`, `SafetyLockError`, `AppError`) | Cero errores silenciosos o cadenas opacas |
| `ureq` (`default-features = false`, `features = ["tls"]`) | `2` | Cliente HTTP síncrono TLS (`rustls` puro) para Alpaca, Yahoo y Telegram | Elimina `tokio` (runtime async innecesario para `oneshot` mensual) y OpenSSL C |

- **Exclusiones deliberadas**: cero `tokio`, cero `openssl-sys`, cero `chrono`/`time` (calendario proleptico gregoriano `IsoDate` en `std` puro), cero `clap` (parser CLI determinista en `std`), cero crate criptográfico externo (`SHA-256` FIPS 180-4 y `FNV-1a` 64-bit en `src/adapters/hash_std.rs`).
- **Perfil de producción (`[profile.release]`)**: `opt-level = 3`, `lto = "thin"`, `codegen-units = 1`, `panic = "abort"`, `strip = "symbols"`.
- **Artefacto compilado verificado**:
  - Ruta: `target\release\vortex-macro-m2b.exe`
  - Tamaño: **`2,757,632` bytes (`2.63 MiB`)**
  - `SHA256`: `6b8f7478548614f884097cc3bb675ba1897e828e4ee98b0a71958661f1268f65`

---

## 3. Paridad Matemática Python ↔ Rust (`i128` `SCALE_1E8`)

El cumplimiento contra el contrato congelado [`tests/golden_vectors_v1.json`](../tests/golden_vectors_v1.json) (`schema_version = 1.0.0`, `scale_1e8 = 100000000`) se verifica tanto mediante la suite independiente `tests/golden_parity.rs` (`6/6` tests PASS) como mediante el comando integrado `--verify-golden` del binario `release`.

### 3.1 Resumen de Paridad de las 3 Suites Doradas (`--verify-golden`)

| Suite de Contrato | Alcance Verificado | Métrica Real Medida en Rust | Tolerancia / Regla | Estado |
|---|---|---|---|:---:|
| **Suite 1 (`suite_1_causal_total_return`)** | 6 sesiones crudas con split `2:1` (`2024-01-04`), dividendo `$2.00` @ `15%` WHT (`2024-01-08`), `c_prev_ex`, `r_tr`, `p_tr` + prueba adversarial de mutación futura en `idx = 5` | `S1_steps = 6`, **`max_diff = 1.42e-14`**; invarianza de prefijo `0..=4` exacta bit-a-bit (`to_bits() ==`, diff `0.0`) | `< 1e-12` y prefijo `0.0` exacto | **PASS** |
| **Suite 2 (`suite_2_yang_zhang`)** | 4 ventanas de 64 barras (`n = 63`, `k = 0.143323...`, `vol_floor = 0.05`): `synthetic_analytical`, `synthetic_floor_clamped`, `real_spy_window` y `real_tlt_window` (`2024-01-02..2024-04-03`) | `S2_windows = 4`, **`max_diff = 3.47e-16`** en todos los componentes (`k`, `sigma_o2`, `sigma_c2`, `sigma_rs2`, `sigma_yz_daily2`, `sigma_yz_annual_raw`, `sigma_yz_annual`), piso `0.05` exacto bit-a-bit | `< 1e-12` y clamp `0.05` exacto | **PASS** |
| **Suite 3 (`suite_3_rebalance_ledger_scale_1e8`)** | 7 eventos (`E1_REBALANCE_1` .. `E7_REBALANCE_3_SURPLUS`): compras iniciales + sweep `BIL`, ex-date/pay-date dividendo `SPY` @ `15%` WHT, split `2:1` `TLT`, rebalanceo en déficit (`SELL TLT -> SELL BIL -> BUY SPY`), liquidación `T+1`, rebalanceo en superávit (`SELL SPY -> BUY TLT -> BUY BIL`) | `S3_events = 7`, `S3_orders = 9`, **igualdad entera `i128` bit-a-bit (`==`)** en cada campo de cada `OrderRecord` y `LedgerSnapshot`, `cash_sweep_orders <= 1`, **`max_abs_drift_1e8 = 0`** | Igualdad exacta `==` y `Drift_1e8 == 0` | **PASS** |

Adicionalmente, `tests/golden_parity.rs` valida:
- **`tsmom_rp_strategy_closed_form_parity`**: derivación cerrada independiente de `z_i`, `s_i = max(0, tanh(z_i / phi))`, escalado `sigma_tgt / sqrt(4) / yz_i`, topes `0.35` (core) / `0.20` (`IBIT`), mapeo exacto a `0.0` para momentum negativo (`TLT`), peso residual `cash_weight` y normalización proporcional cuando `sum(w) > 1.0` (`1.25 -> [0.28, 0.28, 0.28, 0.16]`).
- **`std_hash_vectors_nist_and_fnv1a64`**: validación de `sha256_hex`/`sha256_bytes` frente a los vectores canónicos NIST FIPS 180-4 (`""`, `"abc"`, bloque doble `"abcdbcde..."`) y `fnv1a64`/`fnv1a64_hex` frente a los vectores estándar (`""`, `"a"`, `"foobar"`).

### 3.2 Verificación Cruzada en Vivo (`--dry-run` sobre `2026-11-30`)

Al ejecutar `.\target\release\vortex-macro-m2b.exe --dry-run` sobre la caché real del repositorio (`725` sesiones comunes alineadas con cierre de señal `signal_date = 2026-11-30` y ejecución simulada `exec_date = 2026-12-01`), tanto el motor Rust como la verificación independiente en Python Fase 1A producen exactamente el mismo diagnóstico defensivo (`100.00% SGOV`):

| Activo | `YZ (63d)` | Retorno `21d` vs `SGOV (+0.28%)` | Retorno `63d` vs `SGOV (+0.82%)` | Retorno `252d` vs `SGOV (+3.20%)` | Peso Python (Fase 1A) | Peso Rust (Fase 1B) |
|---|---:|---:|---:|---:|---:|---:|
| `VOO` | `18.22%` | `-4.87%` | `-4.34%` | `+8.72%` | `0.00%` | `0.00%` |
| `TLT` | `11.86%` | `+0.38%` | `-0.21%` | `-6.48%` | `0.00%` | `0.00%` |
| `GLDM` | `26.29%` | `-9.84%` | `-18.59%` | `-12.98%` | `0.00%` | `0.00%` |
| `IBIT` | `43.99%` | `-27.98%` | `-26.30%` | `-35.49%` | `0.00%` | `0.00%` |
| `SGOV` (Cash) | — | `+0.28%` | `+0.82%` | `+3.20%` | **`100.00%`** | **`100.00%`** |

En consecuencia, el planificador emite exactamente **1 orden consolidada** respetando la reserva de efectivo de `30 bps` (`$6.00` sobre `$2,000.00` iniciales, más `$1.00` de margen de ejecución):
`[CASH_SWEEP_BUY ] BUY SGOV qty=19.789529 @ ~$100.71 (~$1993.00)` con `Drift = 0`.

---

## 4. Controles de Seguridad, Microestructura y Pruebas Chaos (`tests/chaos_and_lifecycle.rs`)

Cada fallo crítico de microestructura, cumplimiento regulatorio o corrupción contable está cubierto por una prueba adversarial determinista en [`tests/chaos_and_lifecycle.rs`](../tests/chaos_and_lifecycle.rs) (`8/8` PASS):

1. **Circuito de Apertura `IBIT` (`-20.39%` Weekend Gap Guard) y Collar Protector (`±60 bps`)**:
   - Replica el peor salto empírico real de apertura de lunes de `IBIT` medido en Fase 1A (`-20.39%`, p. ej. cierre previo `$50.00` -> apertura `$39.805`).
   - `evaluate_open_gap_and_collar` devuelve inmediatamente `GapDecision::HaltForManualReview` cuando `|gap_pct| > 10.0%` en `IBIT`/`IBIT_STITCH`. En el ciclo completo (`run_cycle`), el evento aborta con `AppError::HaltedForManualReview`, envía **0 órdenes** al bróker, emite alerta `"CRITICAL"` vía `NotifierPort` y sella un registro `"GAP_HALT"` en el journal de auditoría.
   - Cotizaciones obsoletas (`quote_age_secs > 60` o `< 0`) y spreads NBBO anchos (`spread_bps > 50.0`, probado con `200 bps`) devuelven `GapDecision::RejectStaleOrWideQuote`.
   - En aperturas normales (`+2.00%`), devuelve `GapDecision::Allow` con precio límite colareado `±60 bps` (`ask * 1.006` redondeado hacia arriba al centavo para `BUY`, `bid * 0.994` redondeado hacia abajo al centavo para `SELL`), estrictamente múltiplo de `$0.01` (`limit_price_1e8 % 1_000_000 == 0`) y formateado a `2` decimales (`format_limit_price_2dp`).

2. **Órdenes Fraccionarias `Limit Day` (Estrictamente `qty` 6dp, Nunca `notional`)**:
   - Alpaca rechaza el campo `notional` en órdenes `limit`. Por diseño tipado, `LimitOrderRequest` **no posee campo `notional`**, y su método `to_alpaca_json_value()` emite exclusivamente `symbol`, `qty` (truncado conservadoramente a 6 decimales sin notación científica mediante `format_fractional_qty_6dp`), `side`, `type = "limit"`, `time_in_force = "day"`, `limit_price` (2dp) y `client_order_id`.
   - Verificado tanto en `LimitOrderRequest::to_alpaca_json_value()` como en los payloads JSON crudos capturados por `MockBroker::submitted_raw_json()`.

3. **Guardia Reg T de Good Faith Violation (`T+1`)**:
   - `PortfolioLedger` propaga `unsettled_lock_until_date` cuando una compra consume fondos provenientes de lotes `unsettled_lots` pendientes de liquidación `T+1`.
   - Comprar `SPY` con efectivo liquidado, vender `SPY` el `2024-02-29` (`settle_date = 2024-03-01`) y comprar `TLT` el mismo `2024-02-29` con esos fondos está permitido; intentar vender `TLT` el `2024-02-29` antes de `2024-03-01` aborta inmediatamente con `Err(DomainError::GoodFaithViolation { .. })`. Tras `settle_cash("2024-03-01")`, la venta procede con `Drift_1e8 == 0`.

4. **Barrera Estructural Anti-PTP (IRC §1446(f))**:
   - `FORBIDDEN_PTP_TICKERS` contiene los 20 ETFs PTP sujetos a retención del `10%` sobre importe bruto vendido (`DBC`, `UUP`, `USO`, `UNG`, `DBA`, `DBB`, `DBE`, `DBP`, `DBO`, `GSG`, `USL`, `UCO`, `SCO`, `BOIL`, `KOLD`, `UVXY`, `SVXY`, `VIXY`, `VIXM`, `UDN`).
   - `validate_no_ptp` y `validate_universe_no_ptp` bloquean de forma insensible a mayúsculas/espacios (`"uup"`, `" dbc "`, universos mixtos) devolviendo `DomainError::PtpViolation`, validando el paso limpio de los 8 vehículos permitidos (`VOO`, `SPY`, `TLT`, `GLDM`, `GLD`, `IBIT`, `SGOV`, `BIL`).

5. **Cerradura Múltiple de Capital Real (`verify_live_safety_lock`) y Aislamiento de Endpoint**:
   - `--live` exige simultáneamente **5 condiciones independientes** (cada fallo individual es rechazado con su variante `SafetyLockError`):
     1. Ausencia del archivo kill-switch `DRAIN_MODE.lock` (`SafetyLockError::DrainModeActive` — bloquea también `--paper`).
     2. Flag CLI explícito `--live --confirm-live-capital` (`SafetyLockError::MissingCliConfirmation`).
     3. Variable de entorno exacta `VORTEX_ALLOW_LIVE_TRADING=YES_LIVE_CAPITAL` (`SafetyLockError::MissingEnvAuthorization`).
     4. Presencia en disco del archivo de desbloqueo del operador `LIVE_ARMED.lock` (`SafetyLockError::MissingUnlockFile`).
     5. Endpoint HTTPS validado estrictamente contra el modo (`validate_alpaca_base_url`: `--paper` exige `https://paper-api.alpaca.markets` y rechaza `https://api.alpaca.markets`; `--live` exige `https://api.alpaca.markets` y rechaza `https://paper-api.alpaca.markets`; `http://` y hosts arbitrarios siempre rechazados).

6. **Detección Determinista de Deriva Contable (`1e-8` USD)**:
   - Corromper `ledger.cash_settled_1e8` en `+1` o `-1` (`±$0.00000001`) provoca aborto inmediato en `assert_zero_drift` con `Err(DomainError::AccountingDrift { drift_1e8: 1 | -1, .. })`.

7. **Idempotencia Mensual, Persistencia Atómica, Journal Sellado y Redacción de Secretos**:
   - La re-ejecución en el mismo mes calendario `YYYY-MM` detecta `PersistedState.last_rebalance_month == Some(ym)`, retorna `executed = false` (`"already completed (idempotent skip)"`) y emite **0 órdenes nuevas**.
   - Cada orden lleva un `client_order_id` determinista `VORTEX-{YYYYMM}-{STEP}-{SYM}` (`<= 48` caracteres, consultado previamente con `get_order_by_client_id`).
   - El estado se persiste mediante escritura atómica `state.json.tmp` -> `sync_all()` -> `rename()` (`FileStateStore`), acompañado de un journal append-only `state/audit_ledger.jsonl` donde cada entrada lleva su sello `checksum_fnv1a64` (`compute_checksum_hex()`), más la huella `Binary SHA256` emitida por `--health`.
   - `redact_secrets` sustituye claves de Alpaca y tokens de Telegram por `"[REDACTED]"` antes de cualquier envío saliente, y tanto `AlpacaBrokerClient` como `TelegramNotifier` redactan credenciales en `fmt::Debug`.

8. **Higiene Estática Verificada en Compilación y Test**:
   - `static_hygiene_src_zero_unwrap_panic_unsafe_and_repo_utf8_lf` confirma `#![forbid(unsafe_code)]` en `src/lib.rs` y `src/main.rs`, `0` apariciones en `src/` de `.unwrap(`, `.expect(`, `panic!(`, `todo!(`, `unimplemented!(`, `unsafe {`, `unsafe fn`, `unsafe trait`, `unsafe impl`, y codificación UTF-8 sin BOM + LF puro (`\n`, cero `\r`) en todos los archivos `.rs`, `.toml`, `.md`, `.service`, `.timer`, `.env.example` y `.gitignore` del repositorio.

---

## 5. Despliegue Linux `systemd` (`deploy/systemd/`) y Runbook `--paper` -> `--live`

### 5.1 Unidades `systemd` Endurecidas

- **[`deploy/systemd/vortex-macro-m2b.service`](../deploy/systemd/vortex-macro-m2b.service)**:
  - `Type=oneshot` bajo usuario dedicado sin privilegios (`User=vortex`, `Group=vortex`), `WorkingDirectory=/opt/vortex-macro-m2b`, `EnvironmentFile=/etc/vortex-macro-m2b/vortex.env`, `TimeoutStartSec=120`.
  - Ejecución por defecto en **Paper**: `ExecStart=/opt/vortex-macro-m2b/bin/vortex-macro-m2b --paper --universe low-ter` (la línea `--live --confirm-live-capital` permanece comentada como barrera operativa adicional).
  - Sandboxing completo: `NoNewPrivileges=true`, `PrivateTmp=true`, `ProtectSystem=strict`, `ProtectHome=true`, `ProtectKernelTunables=true`, `ProtectKernelModules=true`, `ProtectControlGroups=true`, `RestrictSUIDSGID=true`, `LockPersonality=true`, `MemoryDenyWriteExecute=true`, escritura restringida exclusivamente a `ReadWritePaths=/opt/vortex-macro-m2b/state /opt/vortex-macro-m2b/data_cache /opt/vortex-macro-m2b/logs`.
- **[`deploy/systemd/vortex-macro-m2b.timer`](../deploy/systemd/vortex-macro-m2b.timer)**:
  - Disparos `OnCalendar=Mon..Fri *-*-* 13:31:00 UTC` y `OnCalendar=Mon..Fri *-*-* 14:31:00 UTC` (`AccuracySec=5s`, `Persistent=false`), cubriendo exactamente `09:31 ET` tanto en horario de verano **EDT** (Mar–Nov) como en horario estándar **EST** (Nov–Mar).
  - La combinación de consulta al calendario oficial NYSE (`is_first_trading_day_of_month`) e idempotencia mensual (`last_rebalance_month == Some(ym)`) garantiza que en los días hábiles restantes y en el segundo disparo UTC del mismo día el proceso salga limpiamente con `0` órdenes.

### 5.2 Runbook de Activación `--paper` y Promoción Controlada a `--live`

1. **Preparación de credenciales Paper (fuera de banda, nunca en git)**:
   ```bash
   cp .env.example /etc/vortex-macro-m2b/vortex.env
   chmod 600 /etc/vortex-macro-m2b/vortex.env
   # Configurar APCA_API_KEY_ID, APCA_API_SECRET_KEY y APCA_API_BASE_URL=https://paper-api.alpaca.markets
   # Mantener VORTEX_ALLOW_LIVE_TRADING sin definir y sin archivo LIVE_ARMED.lock
   ```
2. **Verificación previa al encendido del timer**:
   ```bash
   /opt/vortex-macro-m2b/bin/vortex-macro-m2b --verify-golden --path /opt/vortex-macro-m2b/tests/golden_vectors_v1.json
   /opt/vortex-macro-m2b/bin/vortex-macro-m2b --health --universe low-ter
   /opt/vortex-macro-m2b/bin/vortex-macro-m2b --dry-run --universe low-ter
   ```
3. **Instalación y activación de `systemd` en modo `--paper`**:
   ```bash
   sudo cp deploy/systemd/vortex-macro-m2b.service deploy/systemd/vortex-macro-m2b.timer /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now vortex-macro-m2b.timer
   sudo systemctl list-timers vortex-macro-m2b.timer
   ```
4. **Parada de emergencia inmediata (Kill-Switch)**:
   ```bash
   touch /opt/vortex-macro-m2b/DRAIN_MODE.lock
   ```
   Mientras `DRAIN_MODE.lock` exista, `verify_live_safety_lock` bloquea toda orden tanto en `--paper` como en `--live`.
5. **Criterios obligatorios antes de promover de `--paper` a `--live`**:
   - Completar **`>= 30` días calendario** de operación limpia en `--paper` cubriendo al menos un ciclo mensual completo de rebalanceo real en Alpaca Paper.
   - Confirmar en `state/audit_ledger.jsonl` que `drift_1e8 == 0` en el 100% de las entradas y que todos los sellos `checksum_fnv1a64` verifican sin anomalías.
   - Auditar spreads efectivos y fills de apertura (`NEXT_OPEN`) de `VOO`, `GLDM`, `IBIT` y `SGOV` en Alpaca Paper (fallback a `--universe classic` solo si el spread efectivo de `GLDM` o `SGOV` erosionara el ahorro anualizado de TER).
   - Solo tras cumplir los 3 puntos anteriores, armar explícitamente las 4 llaves de `--live`: cambiar `APCA_API_BASE_URL=https://api.alpaca.markets`, establecer `VORTEX_ALLOW_LIVE_TRADING=YES_LIVE_CAPITAL`, crear `/opt/vortex-macro-m2b/LIVE_ARMED.lock` y habilitar `ExecStart=... --live --confirm-live-capital --universe low-ter`.

---

## 6. Evidencia Verbatim de las 8 Compuertas de Cierre

Todas las compuertas fueron ejecutadas síncronamente con **`exit code 0`**.

### Compuerta 1 (`cargo clippy --all-targets -- -D warnings`, exit code `0`)

```text
    Finished `dev` profile [unoptimized + debuginfo] target(s) in 0.25s
```

### Compuerta 2 (`cargo test -- --test-threads=1`, exit code `0`)

```text
    Finished `test` profile [unoptimized + debuginfo] target(s) in 0.25s
     Running unittests src\lib.rs (target\debug\deps\vortex_macro_m2b-5d7014e69d509eb7.exe)

running 0 tests

test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

     Running unittests src\main.rs (target\debug\deps\vortex_macro_m2b-536de6d20fcdbab0.exe)

running 0 tests

test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

     Running tests\chaos_and_lifecycle.rs (target\debug\deps\chaos_and_lifecycle-38c1434efcf27f21.exe)

running 8 tests
test chaos_accounting_drift_1e8_aborts ... ok
test chaos_double_safety_lock_live_mode ... ok
test chaos_good_faith_violation_t_plus_1_blocked ... ok
test chaos_ibit_weekend_gap_minus_20_39_pct_halts_execution ... ok
test chaos_monthly_cycle_idempotency_limit_orders_never_notional_and_ibit_halt_e2e ... ok
test chaos_ptp_guard_blocks_all_20_forbidden_tickers ... ok
test chaos_secret_redaction ... ok
test static_hygiene_src_zero_unwrap_panic_unsafe_and_repo_utf8_lf ... ok

test result: ok. 8 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.04s

     Running tests\golden_parity.rs (target\debug\deps\golden_parity-ab25f978242ff46d.exe)

running 6 tests
test golden_suite_1_causal_total_return_exact_parity ... ok
test golden_suite_2_yang_zhang_all_4_windows_exact_parity ... ok
test golden_suite_3_rebalance_ledger_scale_1e8_bit_for_bit_parity ... ok
test golden_verifier_entrypoint_passes ... ok
test std_hash_vectors_nist_and_fnv1a64 ... ok
test tsmom_rp_strategy_closed_form_parity ... ok

test result: ok. 6 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.02s

   Doc-tests vortex_macro_m2b

running 0 tests

test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
```

### Compuerta 3 (`cargo build --release`, exit code `0`)

- **Binario**: `target\release\vortex-macro-m2b.exe` (`2,757,632` bytes / `2.63 MiB`)
- **Toolchain**: `rustc 1.99.1`, `cargo 1.99.1`, `clippy 0.1.99`

```text
    Finished `release` profile [optimized] target(s) in 0.15s
```

### Compuerta 4 (`.\target\release\vortex-macro-m2b.exe --verify-golden`, exit code `0`)

```text
GOLDEN VECTORS V1 PARITY OK | Drift=0 | schema=1.0.0 | S1_steps=6 (max_diff=1.42e-14) | S2_windows=4 (max_diff=3.47e-16) | S3_events=7 | S3_orders=9
```

### Compuerta 5 (`.\target\release\vortex-macro-m2b.exe --health`, exit code `0`)

```text
Binary Version: 0.1.0
Binary SHA256: 6b8f7478548614f884097cc3bb675ba1897e828e4ee98b0a71958661f1268f65
Strategy Params: A1_4P_TSMOM_RP | horizons=[21, 63, 252] | weights=[0.25, 0.35, 0.4] | yz=63d(floor=0.05) | sigma_tgt=0.14 | phi=1.00 | deadband=0.04 | reserve=30bps | w_max_core=0.35 | w_max_ibit=0.20 | collar=60bps | ibit_gap_halt=10.0%
Universe: low-ter (VOO, TLT, GLDM, IBIT + SGOV)
Drift=0
ALPACA_CREDS=NOT_CONFIGURED
```

### Compuerta 6 (`.\target\release\vortex-macro-m2b.exe --dry-run` + Verificación Cruzada Python `2026-11-30`, exit code `0`)

```text
VORTEX-MACRO-M2B | mode=dry-run | universe=low-ter | exec_date=2026-12-01 | signal_date=2026-11-30 | executed=false | Drift=0
Status: dry-run
Target Weights:
  GLDM  :   0.00%
  IBIT  :   0.00%
  TLT   :   0.00%
  VOO   :   0.00%
  SGOV  : 100.00% (cash sleeve)
Planned Orders (1):
  [CASH_SWEEP_BUY ] BUY  SGOV  qty=19.789529 @ ~$100.71 (~$1993.00)
```

Verificación cruzada independiente en Python Fase 1A sobre `2026-11-30`:

```text
common len: 725 last 3: ['2026-11-27', '2026-11-30', '2026-12-01'] eval: 2026-11-30
Python A1 weights on 2026-11-30: {'VOO': 0.0, 'TLT': 0.0, 'GLDM': 0.0, 'IBIT': 0.0} SGOV: 100.0
Returns (21,63,252) vs SGOV:
VOO yz= 0.1822 [(21, -4.87, 0.28), (63, -4.34, 0.82), (252, 8.72, 3.2)]
TLT yz= 0.1186 [(21, 0.38, 0.28), (63, -0.21, 0.82), (252, -6.48, 3.2)]
GLDM yz= 0.2629 [(21, -9.84, 0.28), (63, -18.59, 0.82), (252, -12.98, 3.2)]
IBIT yz= 0.4399 [(21, -27.98, 0.28), (63, -26.3, 0.82), (252, -35.49, 3.2)]
```

### Compuerta 7 (`python -m unittest discover -s tests -v`, exit code `0`)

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
Ran 18 tests in 0.996s

OK
```

### Compuerta 8 (Auditoría Estática de `src/` y Secretos en Repositorio, exit code `0`)

```text
SRC_FILES=24 FORBID_UNSAFE_LIB=True FORBID_UNSAFE_MAIN=True FORBIDDEN_HITS=0 SECRET_HITS=0
```

---

## 7. Adenda Pre-Paper Hardening (Fase 1B.1)

Antes del encendido en `--paper` sobre Alpaca Markets, se aplicó una misión quirúrgica de endurecimiento (**Fase 1B.1**) manteniendo intactos bit a bit `lab/`, `tests/golden_vectors_v1.json`, `tests/test_lab_invariants.py`, `src/domain/total_return.rs`, `src/domain/yang_zhang.rs`, `src/domain/strategy.rs`, `src/domain/rebalancer.rs` y `src/domain/ledger.rs`.

- **Nuevo binario release auditado**: `target\release\vortex-macro-m2b.exe` (`2,776,064` bytes / `2.65 MiB`)
- **Nuevo `Binary SHA256`**: `2befc9eaa45c6605cea16fd18f01043a07dcd6de15ae4711060ac29f3875e11f`
- **Veredicto Fase 1B.1**: **APROBADO (`0` advertencias Clippy, `18/18` pruebas Rust PASS, `18/18` pruebas Python PASS, `Drift = 0`)**.

### 7.1 Correcciones Quirúrgicas Implementadas

1. **Sello anti-HTTP 403 `insufficient buying power` en `BUY Limit`** (`src/domain/types.rs`, `src/domain/gap_guard.rs`, `src/application/cycle_runner.rs`, `src/adapters/mock_broker.rs`):
   - Collar diferenciado por clase de activo mediante `StrategyConfig::collar_bps_for`: **`15 bps`** para ETFs de caja (`SGOV`/`BIL`, `cash_collar_bps = 15`) y **`60 bps`** para pilares de riesgo (`VOO`/`SPY`/`TLT`/`GLDM`/`GLD`/`IBIT`).
   - Clamp duro de poder de compra Cash `0x` en `clamp_buy_limit_qty_1e8` antes de enviar cualquier `BUY Limit`:
     `max_qty_1e8 = floor((available_cash_1e8 - 1_000_000) * SCALE_1E8 / limit_price_1e8)` (conservando `$0.01` de holgura por redondeo) con recorte `qty_1e8 = planned_qty_1e8.min(max_qty_1e8)` truncado a `6` decimales (`(clamped / 100) * 100`), garantizando matemáticamente `qty_formatted * limit_price <= available_cash_1e8` en el `100%` de los envíos.
   - `MockBroker::submit_limit_order` hace cumplir estrictamente la validación Cash `0x` real de Alpaca (`qty * limit_price > cash_available` -> `Err(PortError::Broker("insufficient buying power ..."))`) y sincroniza `non_marginable_buying_power_usd` en fills y órdenes abiertas.

2. **Guardia de sesión NYSE real vía `GET /v2/clock`** (`src/ports/mod.rs`, `src/adapters/alpaca_client.rs`, `src/adapters/mock_broker.rs`, `src/application/cycle_runner.rs`, `src/main.rs`):
   - Añadido DTO `MarketClock { is_open, timestamp_utc, next_open_utc, next_close_utc }` y `BrokerPort::get_clock(&self)` implementado sobre `GET /v2/clock` en `AlpacaBrokerClient` y en `MockBroker`.
   - En `run_cycle` (`--paper` y `--live`), se consulta `broker.get_clock()?` antes de evaluar *quotes* o enviar órdenes: si `!clock.is_open`, sale limpiamente con `executed = false`, estado `"MARKET_CLOSED_PRE_OR_POST_SESSION"`, `exit code 0`, **0 órdenes** y sin alerta `CRITICAL`, resolviendo limpiamente el disparo invernal `13:31 UTC = 08:31 EST` del `systemd.timer`.
   - En `--health` con credenciales Alpaca configuradas, imprime además `NYSE_CLOCK: is_open=...`, `ACCOUNT_CASH`, `NON_MARGINABLE_BP` y la tabla `tradable`/`fractionable` de los 5 ETFs del universo activo.

3. **Aislamiento estricto Cash `0x` y Bootstrap en frío fail-closed** (`src/ports/mod.rs`, `src/adapters/alpaca_client.rs`, `src/application/cycle_runner.rs`):
   - `AlpacaBrokerClient::get_account()` lee exclusivamente `cash` y `non_marginable_buying_power` de `GET /v2/account` (nunca `buying_power` apalancado `2x`/`4x`). El techo efectivo de compra en cada orden `BUY` es `min(cash, non_marginable_buying_power)` acotado por el efectivo disponible en el ledger local `T+1` (`AccountInfo::cash_0x_buying_power_1e8`).
   - En arranque en frío (sin `state.json` persistido), se inicializa `PortfolioLedger` con `account.cash_1e8()` únicamente tras comprobar `positions.is_empty()` en el bróker; si el bróker ya tiene posiciones previas no rastreadas, aborta fail-closed con `AppError::UntrackedBrokerPositions` (`UNTRACKED_BROKER_POSITIONS`), `0` órdenes y sin escribir `state.json`.

4. **Candado programático de `>= 30` días `--paper` (6.ª llave `--live`)** (`src/ports/mod.rs`, `src/application/safety_lock.rs`, `src/application/cycle_runner.rs`, `src/main.rs`):
   - Añadido `first_paper_run_date: Option<IsoDate>` (`#[serde(default)]`) en `PersistedState`, grabado exclusivamente en modo `--paper` cuando era `None`.
   - Añadida la 6.ª verificación en `verify_live_safety_lock`: `days_elapsed_in_paper(first_paper_run_date, today_ny) >= 30`, devolviendo `SafetyLockError::InsufficientPaperBurnIn { elapsed_days, required_days: 30 }` si faltan días (validada tanto en fail-fast en `main.rs` como dentro de `run_cycle`).

### 7.2 Evidencia Verbatim de Compuertas Fase 1B.1 (`exit code 0`)

#### 1. `cargo clippy --all-targets -- -D warnings` (`exit code 0`)

```text
    Checking vortex-macro-m2b v0.1.0 (D:\Desarrollo\VORTEX-MACRO-M2B)
    Finished `dev` profile [unoptimized + debuginfo] target(s) in 0.71s
```

#### 2. `cargo test -- --test-threads=1` (`18/18` PASS, `exit code 0`)

```text
   Compiling vortex-macro-m2b v0.1.0 (D:\Desarrollo\VORTEX-MACRO-M2B)
    Finished `test` profile [unoptimized + debuginfo] target(s) in 11.82s
     Running unittests src\lib.rs (target\debug\deps\vortex_macro_m2b-5d7014e69d509eb7.exe)

running 0 tests

test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

     Running unittests src\main.rs (target\debug\deps\vortex_macro_m2b-536de6d20fcdbab0.exe)

running 0 tests

test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

     Running tests\chaos_and_lifecycle.rs (target\debug\deps\chaos_and_lifecycle-38c1434efcf27f21.exe)

running 12 tests
test chaos_accounting_drift_1e8_aborts ... ok
test chaos_buy_limit_collar_never_exceeds_cash_buying_power ... ok
test chaos_cold_start_aborts_on_untracked_broker_positions ... ok
test chaos_double_safety_lock_live_mode ... ok
test chaos_good_faith_violation_t_plus_1_blocked ... ok
test chaos_ibit_weekend_gap_minus_20_39_pct_halts_execution ... ok
test chaos_live_safety_lock_enforces_30_day_paper_burn_in ... ok
test chaos_market_closed_clock_skips_cleanly_in_winter_est ... ok
test chaos_monthly_cycle_idempotency_limit_orders_never_notional_and_ibit_halt_e2e ... ok
test chaos_ptp_guard_blocks_all_20_forbidden_tickers ... ok
test chaos_secret_redaction ... ok
test static_hygiene_src_zero_unwrap_panic_unsafe_and_repo_utf8_lf ... ok

test result: ok. 12 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.08s

     Running tests\golden_parity.rs (target\debug\deps\golden_parity-ab25f978242ff46d.exe)

running 6 tests
test golden_suite_1_causal_total_return_exact_parity ... ok
test golden_suite_2_yang_zhang_all_4_windows_exact_parity ... ok
test golden_suite_3_rebalance_ledger_scale_1e8_bit_for_bit_parity ... ok
test golden_verifier_entrypoint_passes ... ok
test std_hash_vectors_nist_and_fnv1a64 ... ok
test tsmom_rp_strategy_closed_form_parity ... ok

test result: ok. 6 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.02s

   Doc-tests vortex_macro_m2b

running 0 tests

test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
```

#### 3. `cargo build --release` (`exit code 0`)

```text
   Compiling vortex-macro-m2b v0.1.0 (D:\Desarrollo\VORTEX-MACRO-M2B)
    Finished `release` profile [optimized] target(s) in 36.03s
```

- Tamaño: `2,776,064` bytes (`2.65 MiB`)
- `Binary SHA256`: `2befc9eaa45c6605cea16fd18f01043a07dcd6de15ae4711060ac29f3875e11f`

#### 4. `.\target\release\vortex-macro-m2b.exe --verify-golden` (`exit code 0`)

```text
GOLDEN VECTORS V1 PARITY OK | Drift=0 | schema=1.0.0 | S1_steps=6 (max_diff=1.42e-14) | S2_windows=4 (max_diff=3.47e-16) | S3_events=7 | S3_orders=9
```

#### 5. `.\target\release\vortex-macro-m2b.exe --health` y `--dry-run` (`exit code 0`)

```text
Binary Version: 0.1.0
Binary SHA256: 2befc9eaa45c6605cea16fd18f01043a07dcd6de15ae4711060ac29f3875e11f
Strategy Params: A1_4P_TSMOM_RP | horizons=[21, 63, 252] | weights=[0.25, 0.35, 0.4] | yz=63d(floor=0.05) | sigma_tgt=0.14 | phi=1.00 | deadband=0.04 | reserve=30bps | w_max_core=0.35 | w_max_ibit=0.20 | collar=60bps(cash=15bps) | ibit_gap_halt=10.0%
Universe: low-ter (VOO, TLT, GLDM, IBIT + SGOV)
Drift=0
ALPACA_CREDS=NOT_CONFIGURED
```

```text
VORTEX-MACRO-M2B | mode=dry-run | universe=low-ter | exec_date=2026-12-01 | signal_date=2026-11-30 | executed=false | Drift=0
Status: dry-run
Target Weights:
  GLDM  :   0.00%
  IBIT  :   0.00%
  TLT   :   0.00%
  VOO   :   0.00%
  SGOV  : 100.00% (cash sleeve)
Planned Orders (1):
  [CASH_SWEEP_BUY ] BUY  SGOV  qty=19.789529 @ ~$100.71 (~$1993.00)
```

#### 6. `python -m unittest discover -s tests -v` (`18/18` PASS, `exit code 0`)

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
Ran 18 tests in 1.092s

OK
```

---

## 8. Adenda Reconciliación Asíncrona de Fills & Puerto 8791 (Fase 2.1)

Para resolver la desincronización asíncrona medida en Tokio (`2026-12-02`) cuando Alpaca Paper respondió `status="new", filled_qty=0` en `POST /v2/orders` y llenó la orden `VORTEX-202612-CASH_SWEEP_BUY-SGOV` segundos después (`19.84569 @ $100.43`), además de eliminar la colisión del puerto `8790` con `vortex-m2b-web-lab16`, se ejecutó la misión quirúrgica **Fase 2.1** preservando bit a bit todos los archivos congelados `ZERO-TOUCH` (`lab/`, `tests/golden_vectors_v1.json`, `tests/test_lab_invariants.py`, `src/domain/total_return.rs`, `src/domain/yang_zhang.rs`, `src/domain/strategy.rs`, `src/domain/rebalancer.rs`, `src/domain/ledger.rs`).

- **Nuevo binario release auditado**: `target\release\vortex-macro-m2b.exe` (`2,830,848` bytes / `2.70 MiB`)
- **Nuevo `Binary SHA256`**: `7d0a2846cdbae4cae34084d9a5312de4a702dfce7f2d99ed2418ce75ea13294c`
- **Veredicto Fase 2.1**: **APROBADO (`0` advertencias Clippy, `21/21` pruebas Rust PASS, `33/33` pruebas Python PASS, `Drift = 0`)**.

### 8.1 Correcciones Quirúrgicas Implementadas

1. **Polling asíncrono de fills y seguimiento idempotente de órdenes** (`src/ports/mod.rs`, `src/adapters/alpaca_client.rs`, `src/adapters/mock_broker.rs`, `src/application/cycle_runner.rs`):
   - Añadido `BrokerPort::list_orders(&self, status: &str, limit: usize) -> Result<Vec<BrokerOrder>, PortError>` implementado en `AlpacaBrokerClient` (`GET /v2/orders?status={status}&limit={limit}&direction=asc`) y en `MockBroker` (incluyendo control determinista `set_fill_after_polls`, `fill_open_order`, `seed_order` y `submitted_at`/`filled_at`).
   - Añadidos campos retrocompatibles `#[serde(default)]` en `PersistedState`: `pending_client_order_ids: Vec<String>` y `applied_client_order_ids: Vec<String>`.
   - `CycleOptions` incorpora `fill_poll_attempts` (`30` en CLI = hasta `15 s`) y `fill_poll_interval_ms` (`500` ms). Tras `submit_limit_order`, `run_cycle` consulta `get_order_by_client_id(&cid)` mientras el estado sea no terminal (`new`, `accepted`, `pending_new`, `accepted_for_bidding`, `partially_filled`).
   - Si alcanza `status == "filled"` con `filled_qty > 0` y `filled_avg_price > 0`, aplica el fill en `PortfolioLedger`, aserta `Drift_1e8 == 0`, registra `cid` en `applied_client_order_ids` y emite entrada sellada `"ORDER_FILL"` en `audit_ledger.jsonl`; si agota el polling en estado abierto, registra `cid` en `pending_client_order_ids` y emite `"ORDER_PENDING"`.

2. **Reconciliación idempotente automática y CLI `--reconcile-pending`** (`src/application/cycle_runner.rs`, `src/main.rs`):
   - Implementado `reconcile_pending_orders(...)` invocado automáticamente al inicio de cualquier corrida `--paper`/`--live` (antes de `clock.is_open` y antes de `is_first_trading_day_of_month`) cuando `pending_client_order_ids` no está vacío, y explícitamente mediante `vortex-macro-m2b --reconcile-pending [--paper|--live] [--universe low-ter|classic]`.
   - Filtra estrictamente órdenes `VORTEX-*` ordenadas cronológicamente (`SELL` antes que `BUY` en empate), aplica cada fill pendiente exactamente una vez (`Drift_1e8 == 0`), limpia terminales sin fill (`ORDER_TERMINAL_NO_FILL`), recupera estados `v0.1.0` heredados sin campos nuevos, compara contra `list_positions()` y `get_account()` tolerando redondeos a centavo (`<= $0.05`) y persiste `state.json` atómicamente solo si hubo cambios.

3. **Puerto `8791`, subcomando `vmacro reconcile` y fix `Next 1st NYSE`** (`deploy/install_tokio_macro.sh`, `web/vortex_macro_web.py`):
   - Migrado el puerto por defecto del observatorio de `8790` a **`8791`** (`DEFAULT_WEB_PORT="8791"`, `vortex-macro-web.service`, `vmacro`, `web/vortex_macro_web.py`) manteniendo aislamiento `ZERO-TOUCH` sobre `8787`–`8790`.
   - Añadido subcomando `vmacro reconcile` que carga `.env` y ejecuta `--reconcile-pending --paper --universe "$VORTEX_UNIVERSE"`.
   - Corregido `Next 1st NYSE` en `_build_clock_block` / `compute_next_first_trading_day_fallback` usando conversión exacta US Eastern (`_utc_to_ny_et`) para avanzar al primer día hábil del mes siguiente cuando hoy es el 1.º día hábil pero el mercado ya cerró (`is_open == False` y `>= 16:00 ET` o `next_open` posterior).

4. **Cobertura adversarial ampliada** (`tests/chaos_and_lifecycle.rs`, `tests/test_web_observatory.py`):
   - Añadidas `3` pruebas deterministas Rust (`chaos_async_new_order_polls_and_reconciles_fill_with_zero_drift`, `chaos_pending_order_timeout_reconciles_idempotently_on_next_run`, `chaos_legacy_v010_state_recovers_filled_order_via_reconcile_pending`).
   - Añadida prueba unitaria Python `test_default_port_8791_and_next_first_nyse_advances_after_close` y actualizado el guard `ZERO-TOUCH` para proteger también el puerto `8790`.

### 8.2 Evidencia Verbatim de Compuertas Fase 2.1 (`exit code 0`)

#### 1. `cargo clippy --all-targets -- -D warnings` (`exit code 0`)

```text
    Checking vortex-macro-m2b v0.1.0 (D:\Desarrollo\VORTEX-MACRO-M2B)
    Finished `dev` profile [unoptimized + debuginfo] target(s) in 6.91s
```

#### 2. `cargo test -- --test-threads=1` (`21/21` PASS, `exit code 0`)

```text
   Compiling vortex-macro-m2b v0.1.0 (D:\Desarrollo\VORTEX-MACRO-M2B)
    Finished `test` profile [unoptimized + debuginfo] target(s) in 17.90s
     Running unittests src\lib.rs (target\debug\deps\vortex_macro_m2b-5d7014e69d509eb7.exe)

running 0 tests

test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

     Running unittests src\main.rs (target\debug\deps\vortex_macro_m2b-536de6d20fcdbab0.exe)

running 0 tests

test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

     Running tests\chaos_and_lifecycle.rs (target\debug\deps\chaos_and_lifecycle-38c1434efcf27f21.exe)

running 15 tests
test chaos_accounting_drift_1e8_aborts ... ok
test chaos_async_new_order_polls_and_reconciles_fill_with_zero_drift ... ok
test chaos_buy_limit_collar_never_exceeds_cash_buying_power ... ok
test chaos_cold_start_aborts_on_untracked_broker_positions ... ok
test chaos_double_safety_lock_live_mode ... ok
test chaos_good_faith_violation_t_plus_1_blocked ... ok
test chaos_ibit_weekend_gap_minus_20_39_pct_halts_execution ... ok
test chaos_legacy_v010_state_recovers_filled_order_via_reconcile_pending ... ok
test chaos_live_safety_lock_enforces_30_day_paper_burn_in ... ok
test chaos_market_closed_clock_skips_cleanly_in_winter_est ... ok
test chaos_monthly_cycle_idempotency_limit_orders_never_notional_and_ibit_halt_e2e ... ok
test chaos_pending_order_timeout_reconciles_idempotently_on_next_run ... ok
test chaos_ptp_guard_blocks_all_20_forbidden_tickers ... ok
test chaos_secret_redaction ... ok
test static_hygiene_src_zero_unwrap_panic_unsafe_and_repo_utf8_lf ... ok

test result: ok. 15 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.10s

     Running tests\golden_parity.rs (target\debug\deps\golden_parity-ab25f978242ff46d.exe)

running 6 tests
test golden_suite_1_causal_total_return_exact_parity ... ok
test golden_suite_2_yang_zhang_all_4_windows_exact_parity ... ok
test golden_suite_3_rebalance_ledger_scale_1e8_bit_for_bit_parity ... ok
test golden_verifier_entrypoint_passes ... ok
test std_hash_vectors_nist_and_fnv1a64 ... ok
test tsmom_rp_strategy_closed_form_parity ... ok

test result: ok. 6 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.02s

   Doc-tests vortex_macro_m2b

running 0 tests

test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
```

#### 3. `cargo build --release` (`exit code 0`)

```text
   Compiling vortex-macro-m2b v0.1.0 (D:\Desarrollo\VORTEX-MACRO-M2B)
    Finished `release` profile [optimized] target(s) in 45.24s
```

- Tamaño: `2,830,848` bytes (`2.70 MiB`)
- `Binary SHA256`: `7d0a2846cdbae4cae34084d9a5312de4a702dfce7f2d99ed2418ce75ea13294c`

#### 4. `.\target\release\vortex-macro-m2b.exe --verify-golden` (`exit code 0`)

```text
GOLDEN VECTORS V1 PARITY OK | Drift=0 | schema=1.0.0 | S1_steps=6 (max_diff=1.42e-14) | S2_windows=4 (max_diff=3.47e-16) | S3_events=7 | S3_orders=9
```

#### 5. `python web/vortex_macro_web.py --self-test` (`exit code 0`)

```text
SELF-TEST PASS | port=127.0.0.1:61771 | universe=low-ter | pillars=5 | POST=405 | secrets_checked=3
```

#### 6. `python -m unittest discover -s tests -v` (`33/33` PASS, `exit code 0`)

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
test_audit_journal_valid_and_single_field_tamper_detection (test_web_observatory.TestAuditJournalFNV1aIntegrity.test_audit_journal_valid_and_single_field_tamper_detection)
Valid 2-line journal passes; mutating drift_1e8 or details fails immediately. ... ok
test_fnv1a64_canonical_vectors_match_rust_golden_parity (test_web_observatory.TestAuditJournalFNV1aIntegrity.test_fnv1a64_canonical_vectors_match_rust_golden_parity)
Verify standard FNV-1a 64-bit vectors matching tests/golden_parity.rs. ... ok
test_math_parity_between_web_observatory_and_phase1a_backtest_engine (test_web_observatory.TestAuditJournalFNV1aIntegrity.test_math_parity_between_web_observatory_and_phase1a_backtest_engine)
P_TR and Yang-Zhang (63d) in web/vortex_macro_web.py must match lab/backtest_engine.py (< 1e-12). ... ok
test_parse_unadjusted_series_and_tsmom_rp_signals_contract (test_web_observatory.TestAuditJournalFNV1aIntegrity.test_parse_unadjusted_series_and_tsmom_rp_signals_contract)
Verify Yahoo v8 parsing and TSMOM-RP closed-form signal parity. ... ok
test_sha256_file_and_exported_constants (test_web_observatory.TestAuditJournalFNV1aIntegrity.test_sha256_file_and_exported_constants)
Verify sha256_file matches hashlib and required module constants exist. ... ok
test_installer_bash_syntax_when_bash_available (test_web_observatory.TestLinuxTokioInstallerAndRepoHygiene.test_installer_bash_syntax_when_bash_available)
Run `bash -n deploy/install_tokio_macro.sh` whenever bash is installed. ... ok
test_installer_required_structure_hardening_and_vmacro_cli (test_web_observatory.TestLinuxTokioInstallerAndRepoHygiene.test_installer_required_structure_hardening_and_vmacro_cli)
Installer must include strict bash flags, systemd hardening, port 8791, and vmacro CLI. ... ok
test_installer_zero_touch_isolation_from_existing_tokio_services (test_web_observatory.TestLinuxTokioInstallerAndRepoHygiene.test_installer_zero_touch_isolation_from_existing_tokio_services)
Installer must NEVER touch existing Tokio directories, ports 8787-8790, or spot/web services. ... ok
test_phase2_files_utf8_no_bom_pure_lf (test_web_observatory.TestLinuxTokioInstallerAndRepoHygiene.test_phase2_files_utf8_no_bom_pure_lf)
All Phase 2 files must be strict UTF-8 (no BOM) with pure LF (zero CR). ... ok
test_default_port_8791_and_next_first_nyse_advances_after_close (test_web_observatory.TestWebObservatoryLiveEndpointsAndSecretCanaries.test_default_port_8791_and_next_first_nyse_advances_after_close)
Default observatory port must be 8791 and Next 1st NYSE must advance after market close. ... ok
test_drain_mode_lock_detected_in_meta (test_web_observatory.TestWebObservatoryLiveEndpointsAndSecretCanaries.test_drain_mode_lock_detected_in_meta)
Presence of DRAIN_MODE.lock must surface immediately as meta.drain_mode == True. ... ok
test_live_server_endpoints_invariants_405_and_zero_secret_leaks (test_web_observatory.TestWebObservatoryLiveEndpointsAndSecretCanaries.test_live_server_endpoints_invariants_405_and_zero_secret_leaks)
Exercise all GET/non-GET endpoints on an isolated temp run_dir with canary secrets. ... ok
test_ast_parse_and_stdlib_only_imports (test_web_observatory.TestWebObservatoryStaticAndReadOnly.test_ast_parse_and_stdlib_only_imports)
web/vortex_macro_web.py must parse cleanly and import ONLY Python stdlib modules. ... ok
test_structural_readonly_no_write_handlers_or_http_mutations (test_web_observatory.TestWebObservatoryStaticAndReadOnly.test_structural_readonly_no_write_handlers_or_http_mutations)
Enforce read-only structure: no do_POST/PUT/DELETE/PATCH, no Request data/write methods. ... ok
test_zero_external_cdn_links_in_source (test_web_observatory.TestWebObservatoryStaticAndReadOnly.test_zero_external_cdn_links_in_source)
Embedded dashboard HTML must have zero external CDN scripts, stylesheets, or fonts. ... ok

----------------------------------------------------------------------
Ran 33 tests in 2.279s

OK
SELF-TEST PASS | port=127.0.0.1:61821 | universe=low-ter | pillars=5 | POST=405 | secrets_checked=4
```

#### 7. Verificación `ZERO-TOUCH` (`git diff e59cc0e -- ...`, salida vacía, `exit code 0`)

```text
(0 diferencias en lab/, tests/golden_vectors_v1.json, tests/test_lab_invariants.py, src/domain/total_return.rs, src/domain/yang_zhang.rs, src/domain/strategy.rs, src/domain/rebalancer.rs, src/domain/ledger.rs)
```

---

## 9. Adenda Fase 2.3 (Alpaca SIP Primary + Yahoo Mozilla/5.0 Fallback)

Para eliminar la dependencia exclusiva de Yahoo Finance en entornos AWS (`HTTP 429` con User-Agent de navegador) preservando intactos bit a bit todos los archivos congelados `ZERO-TOUCH` (`lab/`, `tests/golden_vectors_v1.json`, `tests/test_lab_invariants.py`, `src/domain/total_return.rs`, `src/domain/yang_zhang.rs`, `src/domain/strategy.rs`, `src/domain/rebalancer.rs`, `src/domain/ledger.rs`), se incorporó la capa resiliente de datos históricos **Fase 2.3**:

- **Nuevo binario release auditado**: `target\release\vortex-macro-m2b.exe` (`2,870,272` bytes / `2.74 MiB`)
- **Nuevo `Binary SHA256`**: `4ce71bd7582e4df3fb067dc055dbc49ec1d2747e9059da9cfd065ec4b0e14f26`
- **Veredicto Fase 2.3**: **`0` advertencias Clippy, `24/24` pruebas Rust PASS (`18/18` `chaos_and_lifecycle.rs` + `6/6` `golden_parity.rs`), `38/38` pruebas Python PASS, `Drift = 0`**.

### 9.1 Cambios en Adaptadores (`src/adapters/` + `src/main.rs`)

1. **Endurecimiento de `src/adapters/yahoo_history.rs`**:
   - `YAHOO_HOSTS` prioriza `query2.finance.yahoo.com` antes que `query1.finance.yahoo.com`.
   - `USER_AGENT` actualizado a `"Mozilla/5.0"`.
2. **Adaptador primario `AlpacaMarketDataAdapter` y composición `ResilientMarketDataAdapter` (`src/adapters/alpaca_history.rs`, `src/adapters/mod.rs`)**:
   - Barras diarias crudas (`GET /v2/stocks/bars?...&timeframe=1Day&adjustment=raw&feed=sip&limit=10000` paginado vía `next_page_token`) con ventana segura anti-403 `start = today_utc - 900 días` y `end = now_utc - 20 minutos` (RFC3339 UTC).
   - Dividendos y splits oficiales (`GET /v1/corporate-actions?...&types=cash_dividend,forward_split,reverse_split&end={today_utc + 30 días}&limit=1000` paginado vía `next_page_token`), mapeando `cash_dividends` por `ex_date` (`rate > 0`) y `forward_splits`/`reverse_splits` por `ex_date` (`new_rate / old_rate`) sin des-ajustar retroactivamente barras ya crudas.
   - `ResilientMarketDataAdapter<P, S>` conmuta automáticamente del primario (`AlpacaMarketDataAdapter`) al secundario (`YahooMarketDataAdapter`) manteniendo barrera anti-PTP y redacción estricta de credenciales en `Debug` y mensajes de error.
   - `src/main.rs`: cuando existen credenciales `APCA_API_KEY_ID` y `APCA_API_SECRET_KEY` válidas (en `--paper`, `--live` o `--dry-run`), instancia `ResilientMarketDataAdapter(AlpacaMarketDataAdapter, YahooMarketDataAdapter)`; sin credenciales usa `YahooMarketDataAdapter`.
3. **Cobertura adversarial (`tests/chaos_and_lifecycle.rs`)**:
   - Añadidas 3 pruebas deterministas: `yahoo_history_uses_query2_first_and_mozilla_5_0_user_agent`, `alpaca_sip_parser_reconstructs_bars_dividends_and_splits_with_exact_tr_parity` (incluyendo `SGOV ex_date=2026-12-01, rate=0.323116`, `payable_date=2026-12-04` y split `2:1`) y `resilient_market_data_falls_back_from_primary_error_to_secondary_cleanly`.
