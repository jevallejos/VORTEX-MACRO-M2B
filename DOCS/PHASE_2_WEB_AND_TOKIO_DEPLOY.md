# VORTEX-MACRO-M2B — Fase 2: Observatorio Web Solo Lectura y Despliegue Aislado en Tokio

- **Proyecto**: `VORTEX-MACRO-M2B` (Motor Determinista Hexagonal Multi-Activo Macro Retail)
- **Fase**: Fase 2 — Observatorio Institucional Web Solo Lectura (`127.0.0.1:8790`, `Python 3.12 stdlib-only`) + Despliegue Aislado Linux `systemd` y CLI `vmacro` en `Sniper-Tokio-AWS`
- **Commit base congelado (Fase 1B.1)**: `f46fb6f` (`fix(rust): enforce cash-0x limit buying-power clamp, /v2/clock EST/EDT guard, and 30d paper burn-in lock`)
- **Principio rector**: **ZERO-TOUCH** sobre el núcleo matemático/contable de Fase 1A (`lab/`), el binario determinista Rust de Fase 1B (`src/`, `Cargo.toml`, `tests/golden_vectors_v1.json`) y los servicios hermanos residentes en Tokio (`vortex-m2b-spot`, `vortex-m2b-web`, `/home/ubuntu/vortex-rs`, puertos `8787`/`8788`/`8789`).

---

## 1. Resumen Ejecutivo y Garantías Constitucionales de Fase 2

La Fase 2 dota a `VORTEX-MACRO-M2B` de observabilidad institucional en tiempo real y despliegue repetible en el servidor Linux `Sniper-Tokio-AWS` sin introducir ni una sola dependencia externa ni alterar un solo byte del motor Rust verificado en el commit `f46fb6f`.

| Garantía Constitucional | Mecanismo Estructural de Cumplimiento | Verificación Automatizada |
|---|---|---|
| **ZERO-TOUCH del motor Rust (`f46fb6f`)** | Cero ediciones en `src/`, `Cargo.toml`, `lab/`, `tests/golden_vectors_v1.json` y `tests/test_lab_invariants.py`. Toda la observabilidad vive aislada en `web/` y `deploy/`. | `cargo clippy --all-targets -- -D warnings`, `cargo test -- --test-threads=1`, `vortex-macro-m2b --verify-golden` |
| **Observatorio estrictamente solo lectura** | Servidor HTTP `ThreadingHTTPServer` con único manejador `do_GET`; rechazo uniforme `405 Method Not Allowed` para `POST`, `PUT`, `DELETE`, `PATCH`; toda llamada saliente a Alpaca (`urllib.request.Request`) carece de `data=` y usa exclusivamente `GET` (`/v2/orders?status=all`). | `TestWebObservatoryStaticAndReadOnly` (AST) + pruebas vivas `405` en `TestWebObservatoryLiveEndpointsAndSecretCanaries` |
| **Cero dependencias externas y cero CDNs** | `web/vortex_macro_web.py` importa únicamente biblioteca estándar de Python 3.12; interfaz oscura institucional (`#0b1220` / `#111a2e`) con gráficos `<canvas>` nativos y cero enlaces a `cdnjs`, `unpkg`, `jsdelivr` o `googleapis`. | Auditoría AST contra `sys.stdlib_module_names` + escaneo de HTML |
| **Aislamiento loopback + cero fugas de secretos** | Bind exclusivo en `127.0.0.1:8790` (inaccesible desde Internet; acceso únicamente vía túnel SSH `-L`). Las claves `APCA_API_KEY_ID`, `APCA_API_SECRET_KEY`, `TELEGRAM_TOKEN` y `TELEGRAM_BOT_TOKEN` jamás se serializan y se redactan antes de cualquier salida. | Pruebas de 4 secretos canario en cuerpo y cabeceras de todos los endpoints |
| **Integridad criptográfica y contable** | Verificación en tiempo real de `Drift_1e8 == 0` sobre `state/state.json`, sellos `FNV-1a` 64-bit línea por línea sobre `state/audit_ledger.jsonl` y huella `SHA-256` del binario desplegado. | `TestAuditJournalFNV1aIntegrity` (vectores FNV-1a + manipulación de 1 campo) |
| **Coexistencia ZERO-TOUCH en Tokio** | Árbol dedicado `/home/ubuntu/vortex-macro-m2b/`, puerto dedicado `8790`, compilación `nice -n 19 ionice -c 3`, límites `MemoryMax=128M`, `Nice=19`, `IOSchedulingClass=best-effort`, `IOSchedulingPriority=7`, sin tocar `vortex-m2b-spot`, `vortex-m2b-web` ni puertos `8787`–`8789`. | `TestLinuxTokioInstallerAndRepoHygiene` (`bash -n` + auditoría de aislamiento) |

---

## 2. Arquitectura del Observatorio Web Solo Lectura (`web/vortex_macro_web.py`)

`web/vortex_macro_web.py` es un módulo autónomo de un solo archivo (`Python 3.12 stdlib-only`) que ofrece una consola institucional oscura de solo lectura y una API JSON/texto plana diseñada tanto para monitoreo humano como para auditoría automatizada.

### 2.1 Diseño de Proceso, Red y Concurrencia

- **Escucha estricta en loopback**: `127.0.0.1:8790` por defecto (interfaz `127.0.0.1` fijada estructuralmente en código; únicamente el puerto es configurable vía `--port` / `VORTEX_WEB_PORT`, permitiendo puerto efímero `0` en pruebas). No admite exposición en `0.0.0.0`.
- **Servidor HTTP multihilo (`ThreadingHTTPServer`)**: Atiende solicitudes concurrentes sin bloquear el refresco de paneles ni el endpoint `/api/health`.
- **Solo lectura por construcción**:
  - Únicamente implementa `do_GET`. Cualquier verbo de escritura (`POST`, `PUT`, `DELETE`, `PATCH`) responde de forma inmediata `405 Method Not Allowed`.
  - No existe ruta de envío ni cancelación de órdenes, ni modificación de `state.json`, ni alteración de `DRAIN_MODE.lock` / `LIVE_ARMED.lock`.
  - Cuando las credenciales Paper están presentes en `.env` (y `--no-network` está desactivado), consulta exclusivamente endpoints `GET` de Alpaca (`/v2/clock`, `/v2/account`, `/v2/positions`, `/v2/orders?status=all`) sin enviar ningún payload `data=`.
- **Cachés en memoria protegidas por `threading.Lock`**:
  - **Caché de estado y bróker (`30s` TTL)**: Amortigua las consultas `GET` a Alpaca (`clock`, `account`, `positions`, `orders`) y el estado de `systemd`, evitando saturar cuotas de API o despertar I/O innecesario.
  - **Caché de series de mercado e indicadores (`300s` TTL)**: Reutiliza la deserialización de `data_cache/{TICKER}.json`, los cálculos causales de `P_TR`, la volatilidad Yang–Zhang (`63d`) y las puntuaciones `TSMOM-RP`.
- **Redacción defensiva de secretos**: Toda cadena de error, telemetría de estado o texto de auditoría pasa por redacción determinista antes de abandonar el proceso, garantizando que `APCA_API_KEY_ID`, `APCA_API_SECRET_KEY`, `TELEGRAM_TOKEN` y `TELEGRAM_BOT_TOKEN` nunca aparezcan en cuerpos ni cabeceras HTTP.
- **Interfaz visual institucional sin dependencias**:
  - Paleta oscura de alto contraste (`#0b1220` fondo principal, `#111a2e` tarjetas y paneles) sin tipografías remotas ni librerías externas.
  - Gráficos interactivos renderizados directamente sobre `<canvas>` HTML5 (curva de patrimonio, pesos actuales vs objetivo y serie diaria con `P_TR`, `YZ 63d` y señal `TSMOM`).
  - Control de un clic para copiar el informe completo `/api/audit` (`1/6`..`6/6`) al portapapeles.

### 2.2 Verificación de Integridad (`FNV-1a` 64-bit, `SHA-256` y `SCALE_1E8`)

El observatorio re-verifica de forma independiente los invariantes persistidos por el motor Rust:

1. **Huella `SHA-256` del binario (`sha256_file`)**: Calcula en lectura por bloques el digest SHA-256 del ejecutable desplegado (`bin/vortex-macro-m2b` o `target/release/vortex-macro-m2b`) para detectar discrepancias de versión o despliegues incompletos.
2. **Integridad del journal `state/audit_ledger.jsonl` (`verify_audit_journal`)**:
   - Recalcula el sello `FNV-1a` 64-bit (`offset = 0xcbf29ce484222325`, `prime = 0x0100000001b3`) sobre la cadena canónica idéntica a `src/ports/mod.rs::AuditLedgerEntry::compute_checksum_hex`:
     `"{timestamp_unix}|{run_id}|{mode}|{event}|{date}|{drift_1e8}|{details_compact_sorted_json}"`.
   - Expone `journal_entries`, `journal_checksum_ok`, `journal_corrupt_lines` y `errors`. Cualquier alteración de un solo bit (por ejemplo, cambiar `drift_1e8` de `0` a `1` o editar un campo en `details`) invalida inmediatamente `journal_checksum_ok = false`.
3. **Reconciliación `SCALE_1E8` (`Drift_1e8 == 0`) y Burn-In de 30 días**:
   - Lee `state/state.json` en formato exacto `PersistedState` de Rust (`SCALE_1E8 = 100_000_000`), valida la identidad contable de doble entrada y calcula el contador de maduración `--paper` (`first_paper_run_date`, `elapsed_days`, `required_days = 30`, `ready_for_live`).
4. **Barrera Anti-PTP IRC §1446(f)**:
   - Mantiene congelada la lista `FORBIDDEN_PTP_TICKERS` (los 20 ETFs PTP prohibidos) y rechaza con `HTTP 400` cualquier consulta `/api/series?symbol=...` dirigida a un ticker PTP.

### 2.3 Paridad Matemática, `distance_to_flip_pct` y Alertas de Gap `IBIT`

Las funciones matemáticas exportadas (`parse_unadjusted_series`, `compute_causal_total_return`, `compute_yang_zhang_components`, `compute_yang_zhang_series`, `compute_tsmom_rp_signals`) replican bit-a-bit (`< 1e-12`) las fórmulas congeladas de Fase 1A (`lab/backtest_engine.py`) y Fase 1B (`src/domain/`):

- **Fórmula exacta de `distance_to_flip_pct`**:
  Para cada pilar de riesgo $i$ con serie de retorno total causal $P_{\mathrm{TR},i}(t)$, horizontes $H = \{21, 63, 252\}$, pesos $w_h \in \{0.25, 0.35, 0.40\}$, retornos del ETF defensivo de caja $r_{\mathrm{cash}}(h) = P_{\mathrm{TR},\mathrm{cash}}(t) / P_{\mathrm{TR},\mathrm{cash}}(t - h) - 1$ y volatilidad anualizada Yang–Zhang $\sigma_{\mathrm{YZ},i} \ge 0.05$:

  $$z_i(P) = \sum_{h \in H} w_h \frac{\left(\frac{P}{P_{t-h}} - 1\right) - r_{\mathrm{cash}}(h)}{\sigma_{\mathrm{YZ},i} \sqrt{h / 252}}$$

  Resolviendo exactamente la raíz $z_i(P_{\mathrm{flip}}) = 0$ (donde el denominador positivo $\sigma_{\mathrm{YZ},i}$ se cancela de forma exacta):

  $$P_{\mathrm{flip}} = \frac{\sum_{h \in H} \dfrac{w_h \left(1 + r_{\mathrm{cash}}(h)\right)}{\sqrt{h / 252}}}{\sum_{h \in H} \dfrac{w_h}{P_{t-h} \sqrt{h / 252}}}, \qquad \text{distance\_to\_flip\_pct} = \left(\frac{P_{\mathrm{flip}}}{P_t} - 1\right) \times 100$$

  - Si `tsmom_score > 0` (pilar activo), entonces $P_{\mathrm{flip}} < P_t$ y **`distance_to_flip_pct < 0`**: indica la caída porcentual desde el precio actual necesaria para apagar la señal ($s_i \to 0$).
  - Si `tsmom_score < 0` (pilar apagado), entonces $P_{\mathrm{flip}} > P_t$ y **`distance_to_flip_pct > 0`**: indica la subida porcentual requerida para reactivar el pilar ($s_i > 0$).

- **Clasificación de alertas de apertura (`gap_alert`, especial vigilancia en `IBIT`)**:
  Sobre el salto overnight/weekend más reciente $\text{gap\_last\_pct} = \left(\frac{O_t}{C_{t-1}} - 1\right) \times 100$:
  - `|gap_last_pct| > 10.0%` -> **`CRITICAL`**: equivale al umbral de parada automática de ejecución del motor Rust (`ibit_gap_halt_pct = 0.10`, `GapDecision::HaltForManualReview`).
  - `5.0% < |gap_last_pct| <= 10.0%` -> **`WARN`**: zona de advertencia temprana ante choques de volatilidad de fin de semana.
  - `|gap_last_pct| <= 5.0%` -> **`OK`**: apertura dentro de parámetros normales.

---

## 3. Contrato Completo de Endpoints HTTP y `--self-test`

Todos los endpoints aceptan exclusivamente `GET`. Cualquier solicitud `POST`, `PUT`, `DELETE` o `PATCH` sobre cualquier ruta devuelve **`405 Method Not Allowed`**.

| Endpoint | Método | `Content-Type` | Descripción y Esquema Exacto |
|---|---:|---|---|
| `/` | `GET` | `text/html; charset=utf-8` | Dashboard institucional oscuro (`#0b1220`, `#111a2e`), gráficos `<canvas>` nativos, botón de copia de `/api/audit`, cero CDNs externas. |
| `/api/health` | `GET` | `application/json` | Sonda liviana de vida: `{"ok": true, "readonly": true, "port": <puerto_escucha>}`. |
| `/api/state` | `GET` | `application/json` | Estado integral consolidado (ver estructura detallada abajo). |
| `/api/series?symbol=<SYM>&limit=<N>` | `GET` | `application/json` | Serie diaria (`data_granularity == "1d"`) con `symbol`, `data_granularity` y `bars` (`date`, `open`, `high`, `low`, `close`, `volume`, `p_tr`, `yz_63d`, `tsmom_score`, `signal_s`). Rechaza tickers PTP prohibidos con **`400 Bad Request`**. |
| `/api/audit` | `GET` | `text/plain; charset=utf-8` | Informe forense de texto plano estructurado en 6 secciones numeradas **`1/6`** .. **`6/6`** (estado general/burn-in, reloj/cuenta Alpaca, ledger `SCALE_1E8` y `Drift`, matriz de los 5 pilares + `distance_to_flip` + alertas de gap, verificación `FNV-1a` del journal y órdenes recientes). |

### 3.1 Esquema del Payload `GET /api/state`

```json
{
  "meta": {
    "universe": "low-ter",
    "binary_sha256": "<64-hex-or-UNAVAILABLE>",
    "timer_status": "<systemd-status-or-WINDOWS_LOCAL>",
    "drain_mode": false,
    "live_armed": false,
    "burn_in": {
      "first_paper_run_date": "2026-10-01",
      "elapsed_days": 61,
      "required_days": 30,
      "ready_for_live": true
    }
  },
  "clock": {},
  "account": {},
  "ledger": {
    "drift_1e8": 0,
    "cash_settled": 500.0,
    "cash_unsettled": 0.0,
    "div_receivable_net": 0.0,
    "last_rebalance_month": "2026-11",
    "journal_entries": 2,
    "journal_checksum_ok": true,
    "journal_corrupt_lines": 0
  },
  "pillars": [
    {
      "symbol": "VOO",
      "role": "RISKY",
      "last_price": 500.0,
      "alpaca_qty": 1.0,
      "ledger_qty": 1.0,
      "current_weight_pct": 25.0,
      "target_weight_pct": 35.0,
      "yz_63d_ann": 0.16,
      "tsmom_score": 1.42,
      "signal_s": 0.89,
      "excess_21d": 0.02,
      "excess_63d": 0.06,
      "excess_252d": 0.18,
      "gap_last_pct": 0.15,
      "gap_alert": "OK",
      "distance_to_flip_pct": -8.45
    }
  ],
  "orders": {
    "alpaca_orders": [],
    "journal_entries": []
  },
  "equity_curve": []
}
```

### 3.2 Modo de Autodiagnóstico (`--self-test`)

El observatorio incluye la bandera `--self-test` (`run_self_test(run_dir, universe, no_network)`), que levanta un servidor efímero en `127.0.0.1:0`, ejerce `/`, `/api/health`, `/api/state`, `/api/series`, `/api/audit` y el bloqueo `405` sobre métodos de escritura, valida la estructura de respuestas y sale con `exit code 0` (sin dejar procesos residentes):

```bash
python3 web/vortex_macro_web.py --self-test --run-dir . --no-network
```

---

## 4. Acceso Seguro Mediante Túnel SSH Loopback (Windows / Linux / macOS)

El servicio `vortex-macro-web.service` escucha exclusivamente en `127.0.0.1:8790` dentro de `Sniper-Tokio-AWS`. No requiere abrir ningún puerto en el Security Group de AWS ni exponer certificados HTTP públicos.

### 4.1 Apertura del Túnel desde la Estación del Operador

**Windows (PowerShell / Windows Terminal), Linux o macOS:**

```bash
ssh -N -L 8790:127.0.0.1:8790 ubuntu@<TOKIO_HOST>
```

Si se utiliza una clave PEM dedicada:

```bash
ssh -i ~/.ssh/sniper-tokio.pem -N -L 8790:127.0.0.1:8790 ubuntu@<TOKIO_HOST>
```

Una vez abierto el túnel, abrir localmente en el navegador:

- Dashboard visual: `http://127.0.0.1:8790/`
- Sonda de salud JSON: `http://127.0.0.1:8790/api/health`
- Informe forense plano (`1/6`..`6/6`): `http://127.0.0.1:8790/api/audit`

> [!NOTE]
> El puerto `8790` está estrictamente separado de los puertos reservados del stack hermano (`8787`, `8788`, `8789`), permitiendo mantener múltiples túneles SSH simultáneos sin colisión local ni remota.

---

## 5. Despliegue Aislado en `Sniper-Tokio-AWS` (`deploy/install_tokio_macro.sh`)

El instalador [`deploy/install_tokio_macro.sh`](../deploy/install_tokio_macro.sh) (`#!/usr/bin/env bash`, `set -euo pipefail`, UTF-8 sin BOM, LF puro) realiza un despliegue reproducible e idempotente dentro del servidor Tokio manteniendo aislamiento absoluto frente a los servicios existentes.

### 5.1 Árbol de Directorios Aislado

```text
/home/ubuntu/vortex-macro-m2b/
├── bin/
│   └── vortex-macro-m2b           # Binario release Rust compilado in-situ
├── state/
│   ├── state.json                 # Estado atómico PersistedState (Drift_1e8 == 0)
│   └── audit_ledger.jsonl         # Journal append-only sellado con FNV-1a 64-bit
├── logs/                          # Registros locales y diagnósticos
├── data_cache/                    # Caché diaria Yahoo v8 (dataGranularity == "1d")
├── web/
│   └── vortex_macro_web.py        # Observatorio web solo lectura (127.0.0.1:8790)
├── tests/
│   └── golden_vectors_v1.json     # Vectores dorados congelados para --verify-golden
└── .env                           # Credenciales Paper (chmod 600, preservado en re-instalaciones)
```

### 5.2 Compilación No Invasiva y Preservación de Credenciales

- **Compilación de baja prioridad**: `cargo clippy --all-targets -- -D warnings`, `cargo test -- --test-threads=1` y `cargo build --release` se ejecutan bajo `nice -n 19 ionice -c 3` para garantizar que la compilación en Tokio no compita por CPU ni I/O con procesos de baja latencia existentes.
- **Compuerta post-instalación obligatoria**: Al finalizar el despliegue y activar las unidades `systemd`, el instalador ejecuta `/home/ubuntu/vortex-macro-m2b/bin/vortex-macro-m2b --verify-golden --path /home/ubuntu/vortex-macro-m2b/tests/golden_vectors_v1.json`, valida `systemctl is-active` de ambas unidades y sondea `http://127.0.0.1:8790/api/health`; ante cualquier fallo, `set -euo pipefail` aborta con código distinto de cero.
- **Preservación de `.env` (`chmod 600`)**: Si `/home/ubuntu/vortex-macro-m2b/.env` ya existe, el instalador jamás lo sobrescribe; si no existe, copia `.env.example` y aplica estrictamente `chmod 600`.

### 5.3 Unidades `systemd` Endurecidas

El instalador escribe y habilita tres unidades dedicadas bajo `/etc/systemd/system/`:

| Unidad | Tipo | Puerto / Calendario | Endurecimiento y Aislamiento |
|---|---|---|---|
| `vortex-macro-m2b.service` | `oneshot` | Ejecución `--paper --universe low-ter` | `User=ubuntu`, `Nice=19`, `IOSchedulingClass=best-effort`, `IOSchedulingPriority=7`, `MemoryMax=128M`, `NoNewPrivileges=true`, `PrivateTmp=true`. |
| `vortex-macro-m2b.timer` | `timer` | `Mon..Fri 13:31 UTC` y `14:31 UTC` (`09:31 ET` EDT/EST) | Respaldado por guardia real `GET /v2/clock` e idempotencia mensual `YYYY-MM` (`Persistent=false`). |
| `vortex-macro-web.service` | `simple` | `127.0.0.1:8790` (`python3 web/vortex_macro_web.py --port 8790 --run-dir /home/ubuntu/vortex-macro-m2b`) | `User=ubuntu`, `Nice=19`, `IOSchedulingClass=best-effort`, `IOSchedulingPriority=7`, `MemoryMax=128M`, `NoNewPrivileges=true`, `PrivateTmp=true`, reinicio automático ante fallo (`Restart=on-failure`). |

### 5.4 Verificación de Coexistencia Sin Alteraciones

- El script no contiene ninguna referencia a `/home/ubuntu/vortex-m2b-spot`, `/home/ubuntu/vortex-rs` ni a los puertos `8787`, `8788` o `8789`.
- Nunca ejecuta `stop`, `disable`, `restart`, `reload`, `mask`, `kill`, `rm`, `mv`, `cp`, `sed`, `chmod` ni `chown` sobre `vortex-m2b-spot` ni `vortex-m2b-web`.
- Al finalizar el despliegue, imprime únicamente una comprobación de solo lectura `systemctl is-active` para confirmar que los servicios hermanos permanecen intactos y activos junto a las nuevas unidades de `vortex-macro-m2b`.

---

## 6. Referencia Operativa del CLI `/usr/local/bin/vmacro`

El instalador despliega el envoltorio operativo `/usr/local/bin/vmacro` para administrar el sistema desde consola SSH sin memorizar rutas ni flags largos:

| Subcomando | Acción Ejecutada | Efecto en Bróker / Estado |
|---|---|---|
| `vmacro health` | Ejecuta `vortex-macro-m2b --health` (huella `SHA-256`, parámetros congelados, reloj NYSE, saldo Cash `0x`, elegibilidad fraccionaria de los 5 ETFs). | Solo lectura (`0` órdenes) |
| `vmacro dry-run` | Ejecuta `vortex-macro-m2b --dry-run` sobre la caché diaria local e imprime pesos objetivo y órdenes planificadas. | Solo lectura (`0` órdenes) |
| `vmacro verify-golden` | Ejecuta `vortex-macro-m2b --verify-golden` contra `tests/golden_vectors_v1.json` (Suites 1, 2 y 3). | Solo lectura (`0` órdenes) |
| `vmacro timer` | Muestra estado y próximos disparos de `vortex-macro-m2b.timer` vía `systemctl list-timers` / `systemctl status`. | Solo lectura |
| `vmacro logs` | Consulta el registro reciente de `vortex-macro-m2b.service` y `vortex-macro-web.service` en `journalctl`. | Solo lectura |
| `vmacro web-status` | Verifica estado `systemd` de `vortex-macro-web.service` y sondea `http://127.0.0.1:8790/api/health`. | Solo lectura |
| `vmacro audit` | Recupera e imprime el informe forense plano de 6 secciones desde `http://127.0.0.1:8790/api/audit`. | Solo lectura |
| `vmacro ledger` | Inspecciona el estado contable `SCALE_1E8` (`state/state.json`) y las últimas entradas selladas de `state/audit_ledger.jsonl`. | Solo lectura |
| `vmacro force-paper` | Dispara un ciclo controlado en modo `--paper` (bajo las cerraduras de sesión NYSE, `DRAIN_MODE.lock` y Cash `0x`) para pruebas de burn-in supervisadas. | **Escritura Paper únicamente** (nunca `--live`) |

> [!CAUTION]
> Ningún subcomando de `vmacro` ni del observatorio web permite activar `--live`. La promoción a capital real sigue exigiendo cumplir las 6 cerraduras independientes de Fase 1B.1 (incluido el burn-in programático de `>= 30` días en `--paper`, `LIVE_ARMED.lock`, `VORTEX_ALLOW_LIVE_TRADING=YES_LIVE_CAPITAL`, URL `https://api.alpaca.markets` y flag explícito `--live --confirm-live-capital`).

---

## 7. Suite de Pruebas Adversariales y Compuertas de Verificación Local

La verificación independiente de Fase 2 reside en [`tests/test_web_observatory.py`](../tests/test_web_observatory.py) (`Python 3.12 stdlib-only`) y se integra automáticamente en el descubrimiento global de pruebas del repositorio:

| Clase de Prueba | Cobertura Adversarial Exacta |
|---|---|
| `TestWebObservatoryStaticAndReadOnly` | Valida `ast.parse()`, importaciones estrictamente en `sys.stdlib_module_names`, ausencia total de `do_POST`/`do_PUT`/`do_DELETE`/`do_PATCH`, ausencia de `method="POST|PUT|DELETE|PATCH"` y `data=` en `urllib.request.Request`, `/v2/orders` restringido a consulta `status=all` y cero enlaces a CDNs externos. |
| `TestWebObservatoryLiveEndpointsAndSecretCanaries` | Construye un `run_dir` temporal aislado con `state.json` (esquema Rust, `Drift_1e8 == 0`, burn-in `2026-10-01` -> `>= 30d`), `audit_ledger.jsonl` firmado independientemente con `FNV-1a`, 5 series sintéticas Yahoo v8 de 280 días (`VOO` alcista -> `distance_to_flip_pct < 0`, `TLT` bajista -> `distance_to_flip_pct > 0`, `GLDM` alcista, `IBIT` con gap final `-11.5%` -> `gap_alert == "CRITICAL"`, `SGOV` caja) y `.env` con 4 secretos canario. Levanta servidor real en `127.0.0.1:0`, verifica `/`, `/api/health`, `/api/state`, `/api/series`, bloqueo PTP (`400`), `/api/audit` (`1/6`..`6/6` y `Drift=0`), rechazo `405` en todos los verbos de escritura, detección de `DRAIN_MODE.lock`, `run_self_test() == 0` y **cero fugas de canarios en cuerpos o cabeceras**. |
| `TestAuditJournalFNV1aIntegrity` | Verifica vectores canónicos `FNV-1a` 64-bit (`""`, `"a"`, `"foobar"`), validación de journal sano y detección inmediata de manipulación de un único campo (`drift_1e8: 0 -> 1`, mutación de `details` o JSON truncado), paridad de `sha256_file` y paridad numérica (`< 1e-12`) de `P_TR`, `Yang–Zhang (63d)` y `TSMOM-RP` contra `lab/backtest_engine.py` y `tests/golden_vectors_v1.json`. |
| `TestLinuxTokioInstallerAndRepoHygiene` | Verifica codificación UTF-8 sin BOM + LF puro (`\n`, cero `\r`) en todos los archivos de Fase 2, sintaxis `bash -n deploy/install_tokio_macro.sh`, presencia de todas las directivas de endurecimiento `systemd` y subcomandos `vmacro`, y aislamiento **ZERO-TOUCH** frente a `/home/ubuntu/vortex-m2b-spot`, `/home/ubuntu/vortex-rs`, puertos `8787`–`8789` y comandos destructivos sobre `vortex-m2b-spot`/`vortex-m2b-web`. |

### 7.1 Comandos de Verificación Local de Cierre de Fase 2

Ejecutar desde la raíz del repositorio (`D:\Desarrollo\VORTEX-MACRO-M2B`):

```bash
# 1. Autodiagnóstico integrado del Observatorio Web Solo Lectura (sin red)
python web/vortex_macro_web.py --self-test --no-network

# 2. Suite completa de pruebas Python (Fase 1A congelada + Fase 2 adversarial)
python -m unittest discover -s tests -v

# 3. Verificación de no regresión ZERO-TOUCH del motor Rust (Fase 1B.1)
cargo clippy --all-targets -- -D warnings
cargo test -- --test-threads=1
./target/release/vortex-macro-m2b --verify-golden
```

---

## 8. Adenda Fase 2.2 — Blindaje Anti-429 en Observatorio Web

Para impedir errores `HTTP 429 Too Many Requests` en Yahoo Finance sin perder la lectura solo-memoria (`0` escrituras en `data_cache/`), `web/vortex_macro_web.py` incorpora en Fase 2.2 las siguientes garantías operativas:

- **Prioridad de hosts y cachés anti-ráfaga**:
  - `_YAHOO_HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")` (prioriza `query2` antes que `query1`).
  - `YAHOO_CACHE_TTL_SECS = 3600.0` (1 hora de caché en RAM por símbolo).
  - `YAHOO_429_COOLDOWN_SECS = 1800.0` (30 minutos de enfriamiento por host tras cualquier respuesta `HTTP 429`).
  - `YAHOO_SEQ_PACING_SECS = 0.4` (pausa mínima de cortesía entre peticiones de red secuenciales a Yahoo; configurable por instancia en pruebas unitarias).
- **Serialización estricta y fallback limpio (`ReadOnlyObservatoryService` / `ObservatoryService`)**:
  - Toda descarga saliente a Yahoo adquiere `self._yahoo_net_lock` (eliminando ráfagas simultáneas de 5 hilos al expirar la caché) y re-verifica `self._yahoo_cache` antes de abrir el socket.
  - Los hosts en cooldown activo (`cooldown_until > time.monotonic()`) se omiten sin abrir socket; ante un `HTTPError(429)`, el host entra inmediatamente en enfriamiento de 30 minutos y se intenta el siguiente host sin reintentos sobre el host castigado.
  - Si todos los hosts fallan o están en cooldown y existe `data_cache/{TICKER}.json`, el servicio hace fallback a `DISK_CACHE` y lo retiene en RAM con TTL efectivo (`min(YAHOO_CACHE_TTL_SECS, remaining_cooldown)`) manteniendo **cero escrituras en disco**.
- **Visibilidad forense en API, auditoría y dashboard**:
  - `GET /api/state` expone `market_data` (`source`, `last_bar_date`, `yahoo_cooldown_hosts`, `sources_by_symbol`, `last_date_by_symbol`) además de `data_source` por pilar.
  - `GET /api/audit` añade en la cabecera de la sección `4/6 MATRIZ 5 PILARES A1_4P_TSMOM_RP`: `Data Source    : <source> | LastBar=<YYYY-MM-DD> | Cooldown429=<NONE|hosts>`.
  - El dashboard `/` muestra el estado compacto de fuente, última barra y cooldowns en la cabecera de la matriz de 5 pilares.
- **Cobertura adversarial (`tests/test_web_observatory.py`)**: `TestYahooAnti429Resilience` añade 3 pruebas deterministas sin red real (`test_yahoo_hosts_prioritize_query2_and_ttl_is_one_hour`, `test_yahoo_429_sets_host_cooldown_and_falls_back_cleanly` y `test_concurrent_yahoo_requests_are_serialized_without_burst`).

---

## 9. Adenda Fase 2.3 (Alpaca SIP Primary + Yahoo Mozilla/5.0 Fallback)

Manteniendo el observatorio web (`web/vortex_macro_web.py`) estrictamente **solo lectura** (`do_GET`, `0` escrituras en disco, `stdlib-only`, cero CDNs), la Fase 2.3 introduce descarga primaria autenticada **Alpaca SIP** con cascada determinista hacia **Yahoo `Mozilla/5.0`** y **caché en disco**:

- **Cargador primario batched `ALPACA_SIP` (`_fetch_alpaca_sip_batch` / `parse_alpaca_batched_series`)**:
  - Cuando existen credenciales `APCA_API_KEY_ID` / `APCA_API_SECRET_KEY` válidas en `.env` y `not self.no_network`, ejecuta una sola consulta batched para los 5 símbolos del universo activo a `/v2/stocks/bars?timeframe=1Day&start={today-900d}&end={now_utc-20m}&adjustment=raw&feed=sip&limit=10000` (siguiendo `next_page_token`) y una sola consulta batched a `/v1/corporate-actions?types=cash_dividend,forward_split,reverse_split&start={today-900d}&end={today+30d}&limit=1000` (siguiendo `next_page_token`).
  - Reutiliza directamente `compute_causal_total_return`, `compute_yang_zhang_series` y `compute_tsmom_rp_signals`, protegido bajo el lock de red (`_yahoo_net_lock`) y la caché en RAM de 1 hora (`YAHOO_CACHE_TTL_SECS = 3600.0`).
- **Fallback Yahoo endurecido y prioridad determinista**:
  - `_USER_AGENT` actualizado a `"Mozilla/5.0"`.
  - Cadena de prioridad estricta con red habilitada: **`ALPACA_SIP` -> `YAHOO_Q2` -> `YAHOO_Q1` -> `DISK_CACHE`**.
- **Visibilidad en API y auditoría**:
  - `/api/state` (`market_data.source`), `/api/series` (`source`) y la sección `4/6` de `/api/audit` exponen `"ALPACA_SIP"` (`Data Source    : ALPACA_SIP | LastBar=<YYYY-MM-DD> | Cooldown429=NONE`).
- **Cobertura adversarial (`tests/test_web_observatory.py`)**:
  - Añadidas 2 pruebas offline deterministas: `test_alpaca_sip_primary_loader_parses_bars_and_dividends_without_touching_yahoo` y `test_alpaca_sip_failure_falls_back_to_yahoo_mozilla_then_disk_cache` (`38/38` tests Python PASS).
