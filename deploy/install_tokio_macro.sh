#!/usr/bin/env bash
# VORTEX-MACRO-M2B Isolated Idempotent Installer for Sniper-Tokio-AWS (User=ubuntu)
# Strict zero-touch isolation: manages ONLY VORTEX-MACRO-M2B paths, port 8791, and units.

set -euo pipefail

readonly TARGET_USER="ubuntu"
readonly TARGET_GROUP="ubuntu"
readonly REPO_URL="https://github.com/jevallejos/VORTEX-MACRO-M2B.git"
readonly REPO_DIR="/home/${TARGET_USER}/VORTEX-MACRO-M2B"
readonly RUN_DIR="/home/${TARGET_USER}/vortex-macro-m2b"
readonly DEFAULT_WEB_PORT="8791"
readonly WEB_PORT="${DEFAULT_WEB_PORT}"
readonly SYSTEMD_DIR="/etc/systemd/system"
readonly VMACRO_BIN="/usr/local/bin/vmacro"

log() {
    printf '[VORTEX-MACRO-M2B] %s\n' "$*"
}

die() {
    printf '[VORTEX-MACRO-M2B] ERROR: %s\n' "$*" >&2
    exit 1
}

if [[ "$(id -u)" -ne 0 ]]; then
    die "This installer must be executed with root privileges (e.g. sudo bash deploy/install_tokio_macro.sh)."
fi

if ! id -u "${TARGET_USER}" >/dev/null 2>&1; then
    die "Required Linux user '${TARGET_USER}' does not exist."
fi

for cmd in git systemctl curl python3 nice ionice sudo; do
    if ! command -v "${cmd}" >/dev/null 2>&1; then
        die "Required command '${cmd}' not found in PATH."
    fi
done

run_as_ubuntu() {
    sudo -u "${TARGET_USER}" -H bash -lc "$1"
}

atomic_install_file() {
    local src="$1"
    local dst="$2"
    local mode="$3"
    local owner="$4"
    local dst_dir
    dst_dir="$(dirname "${dst}")"
    local tmp="${dst}.tmp.$$"

    [[ -f "${src}" ]] || die "Missing source artifact: ${src}"
    mkdir -p "${dst_dir}"
    cp -f "${src}" "${tmp}"
    chmod "${mode}" "${tmp}"
    chown "${owner}" "${tmp}"
    mv -f "${tmp}" "${dst}"
}

atomic_write_stdin() {
    local dst="$1"
    local mode="$2"
    local owner="$3"
    local dst_dir
    dst_dir="$(dirname "${dst}")"
    local tmp="${dst}.tmp.$$"

    mkdir -p "${dst_dir}"
    cat > "${tmp}"
    chmod "${mode}" "${tmp}"
    chown "${owner}" "${tmp}"
    mv -f "${tmp}" "${dst}"
}

# 1. Clone or fast-forward update repository as ubuntu
log "Syncing repository into ${REPO_DIR}..."
if [[ -d "${REPO_DIR}/.git" ]]; then
    run_as_ubuntu "cd '${REPO_DIR}' && git fetch origin && git checkout main && git pull --ff-only origin main"
else
    run_as_ubuntu "git clone --branch main --single-branch '${REPO_URL}' '${REPO_DIR}'"
fi

# 2. Provision isolated runtime directory hierarchy
log "Ensuring isolated runtime directories under ${RUN_DIR}..."
mkdir -p \
    "${RUN_DIR}/bin" \
    "${RUN_DIR}/state" \
    "${RUN_DIR}/logs" \
    "${RUN_DIR}/data_cache" \
    "${RUN_DIR}/web" \
    "${RUN_DIR}/tests"
chown -R "${TARGET_USER}:${TARGET_GROUP}" "${RUN_DIR}"

# 3. Verify & build Rust binary at lowest CPU/IO priority
log "Running clippy, tests, and release build at nice=19 / ionice=idle..."
run_as_ubuntu "
    set -euo pipefail
    if [[ -f \"\$HOME/.cargo/env\" ]]; then
        # shellcheck disable=SC1091
        source \"\$HOME/.cargo/env\"
    fi
    cd '${REPO_DIR}'
    nice -n 19 ionice -c 3 cargo clippy --all-targets -- -D warnings
    nice -n 19 ionice -c 3 cargo test -- --test-threads=1
    nice -n 19 ionice -c 3 cargo build --release
"

# 4. Atomically install runtime artifacts
log "Atomically installing binary, golden vectors, and read-only web observatory..."
atomic_install_file \
    "${REPO_DIR}/target/release/vortex-macro-m2b" \
    "${RUN_DIR}/bin/vortex-macro-m2b" \
    "0755" \
    "${TARGET_USER}:${TARGET_GROUP}"

atomic_install_file \
    "${REPO_DIR}/tests/golden_vectors_v1.json" \
    "${RUN_DIR}/tests/golden_vectors_v1.json" \
    "0644" \
    "${TARGET_USER}:${TARGET_GROUP}"

atomic_install_file \
    "${REPO_DIR}/web/vortex_macro_web.py" \
    "${RUN_DIR}/web/vortex_macro_web.py" \
    "0755" \
    "${TARGET_USER}:${TARGET_GROUP}"

# 5. Preserve or seed .env with strict 0600 permissions and safe Paper-only defaults
ENV_FILE="${RUN_DIR}/.env"
if [[ -f "${ENV_FILE}" ]]; then
    log "Preserving existing ${ENV_FILE} (enforcing ownership and chmod 600)."
    chown "${TARGET_USER}:${TARGET_GROUP}" "${ENV_FILE}"
    chmod 0600 "${ENV_FILE}"
else
    log "Seeding new ${ENV_FILE} from .env.example (Paper mode; live trading disabled)."
    ENV_TMP="${ENV_FILE}.tmp.$$"
    cp -f "${REPO_DIR}/.env.example" "${ENV_TMP}"
    sed -i 's/^[[:space:]]*VORTEX_ALLOW_LIVE_TRADING=/# VORTEX_ALLOW_LIVE_TRADING=/' "${ENV_TMP}"
    chown "${TARGET_USER}:${TARGET_GROUP}" "${ENV_TMP}"
    chmod 0600 "${ENV_TMP}"
    mv -f "${ENV_TMP}" "${ENV_FILE}"
fi

# 6. Install isolated systemd units (home directory remains readable/writable for WorkingDirectory in /home/ubuntu)
log "Installing isolated systemd service and timer units..."

atomic_write_stdin "${SYSTEMD_DIR}/vortex-macro-m2b.service" "0644" "root:root" <<'EOF'
[Unit]
Description=VORTEX-MACRO-M2B Monthly Macro Rebalance Execution Cycle (Paper)
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=ubuntu
Group=ubuntu
WorkingDirectory=/home/ubuntu/vortex-macro-m2b
EnvironmentFile=/home/ubuntu/vortex-macro-m2b/.env
ExecStart=/home/ubuntu/vortex-macro-m2b/bin/vortex-macro-m2b --paper --universe low-ter
Nice=19
IOSchedulingClass=best-effort
IOSchedulingPriority=7
MemoryMax=128M
NoNewPrivileges=true
PrivateTmp=true
StandardOutput=journal
StandardError=journal
SyslogIdentifier=vortex-macro-m2b
TimeoutStartSec=120
EOF

atomic_write_stdin "${SYSTEMD_DIR}/vortex-macro-m2b.timer" "0644" "root:root" <<'EOF'
[Unit]
Description=VORTEX-MACRO-M2B Weekday NYSE Open Trigger (EDT 13:31 UTC & EST 14:31 UTC)

[Timer]
OnCalendar=Mon..Fri *-*-* 13:31:00 UTC
OnCalendar=Mon..Fri *-*-* 14:31:00 UTC
AccuracySec=5s
Persistent=false
Unit=vortex-macro-m2b.service

[Install]
WantedBy=timers.target
EOF

atomic_write_stdin "${SYSTEMD_DIR}/vortex-macro-web.service" "0644" "root:root" <<'EOF'
[Unit]
Description=VORTEX-MACRO-M2B Read-Only Institutional Web Observatory (127.0.0.1:8791)
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=ubuntu
Group=ubuntu
WorkingDirectory=/home/ubuntu/vortex-macro-m2b
ExecStart=/usr/bin/python3 /home/ubuntu/vortex-macro-m2b/web/vortex_macro_web.py --run-dir /home/ubuntu/vortex-macro-m2b --port 8791
Restart=on-failure
RestartSec=3
Nice=19
IOSchedulingClass=best-effort
IOSchedulingPriority=7
MemoryMax=128M
NoNewPrivileges=true
PrivateTmp=true
StandardOutput=journal
StandardError=journal
SyslogIdentifier=vortex-macro-web

[Install]
WantedBy=multi-user.target
EOF

# 7. Install /usr/local/bin/vmacro operational CLI
log "Installing ${VMACRO_BIN} operational CLI..."
atomic_write_stdin "${VMACRO_BIN}" "0755" "root:root" <<'EOF'
#!/usr/bin/env bash
# VORTEX-MACRO-M2B Operator CLI (/usr/local/bin/vmacro)

set -euo pipefail

readonly RUN_DIR="/home/ubuntu/vortex-macro-m2b"
readonly BIN_PATH="${RUN_DIR}/bin/vortex-macro-m2b"
readonly ENV_PATH="${RUN_DIR}/.env"
readonly GOLDEN_PATH="${RUN_DIR}/tests/golden_vectors_v1.json"
readonly STATE_PATH="${RUN_DIR}/state/state.json"
readonly AUDIT_LOG_PATH="${RUN_DIR}/state/audit_ledger.jsonl"
readonly WEB_BASE="http://127.0.0.1:8791"

usage() {
    cat <<'USAGE'
VORTEX-MACRO-M2B Operator CLI (vmacro)
Usage:
  vmacro health          Run binary --health with .env loaded
  vmacro dry-run         Run causal --dry-run evaluation (zero broker writes)
  vmacro reconcile       Reconcile pending Alpaca fills into state.json (Drift=0)
  vmacro verify-golden   Verify golden_vectors_v1.json numerical & Drift=0 parity
  vmacro timer           Show systemd timer status and next trigger schedule
  vmacro logs [N]        Show last N journald lines (default: 80) for macro units
  vmacro web-status      Show observatory service status and /api/health probe
  vmacro audit           Print 6-section plain-text audit from local observatory
  vmacro ledger [N]      Show state.json summary and last N audit_ledger.jsonl entries (default: 20)
  vmacro force-paper     Interactive confirmation required to run forced Paper cycle
USAGE
}

exec_as_ubuntu_with_env() {
    local subcmd="$1"
    if [[ "$(id -un)" == "ubuntu" ]]; then
        (
            cd "${RUN_DIR}"
            if [[ -f "${ENV_PATH}" ]]; then
                set -a
                # shellcheck disable=SC1090
                source "${ENV_PATH}"
                set +a
            fi
            eval "${subcmd}"
        )
    else
        sudo -u ubuntu -H bash -lc "
            set -euo pipefail
            cd '${RUN_DIR}'
            if [[ -f '${ENV_PATH}' ]]; then
                set -a
                source '${ENV_PATH}'
                set +a
            fi
            ${subcmd}
        "
    fi
}

is_positive_int() {
    [[ "$1" =~ ^[1-9][0-9]*$ ]]
}

cmd="${1:-help}"
shift || true

case "${cmd}" in
    health)
        exec_as_ubuntu_with_env "'${BIN_PATH}' --health --universe \"\${VORTEX_UNIVERSE:-low-ter}\""
        ;;
    dry-run)
        exec_as_ubuntu_with_env "'${BIN_PATH}' --dry-run --universe \"\${VORTEX_UNIVERSE:-low-ter}\""
        ;;
    reconcile)
        exec_as_ubuntu_with_env "'${BIN_PATH}' --reconcile-pending --paper --universe \"\${VORTEX_UNIVERSE:-low-ter}\""
        ;;
    verify-golden)
        exec_as_ubuntu_with_env "'${BIN_PATH}' --verify-golden --path '${GOLDEN_PATH}'"
        ;;
    timer)
        systemctl status vortex-macro-m2b.timer --no-pager || true
        echo ""
        systemctl list-timers vortex-macro-m2b.timer --no-pager || true
        ;;
    logs)
        lines="${1:-80}"
        if ! is_positive_int "${lines}"; then
            echo "ERROR: logs count must be a positive integer, got '${lines}'" >&2
            exit 1
        fi
        journalctl -u vortex-macro-m2b.service -u vortex-macro-web.service -n "${lines}" --no-pager
        ;;
    web-status)
        systemctl status vortex-macro-web.service --no-pager || true
        echo ""
        printf 'Health probe (%s/api/health): ' "${WEB_BASE}"
        curl -fsS "${WEB_BASE}/api/health"
        ;;
    audit)
        curl -fsS "${WEB_BASE}/api/audit"
        ;;
    ledger)
        count="${1:-20}"
        if ! is_positive_int "${count}"; then
            echo "ERROR: ledger count must be a positive integer, got '${count}'" >&2
            exit 1
        fi
        echo "=== State Snapshot (${STATE_PATH}) ==="
        if [[ -f "${STATE_PATH}" ]]; then
            python3 - "${STATE_PATH}" <<'PYEOF'
import json, sys
p = sys.argv[1]
with open(p, "r", encoding="utf-8") as fh:
    st = json.load(fh)
ld = st.get("ledger") or {}
s = 100_000_000
print(f"schema_version       : {st.get('schema_version')}")
print(f"universe             : {st.get('universe')}")
print(f"first_paper_run_date : {st.get('first_paper_run_date')}")
print(f"last_rebalance_month : {st.get('last_rebalance_month')}")
print(f"last_exec_date       : {st.get('last_exec_date')}")
print(f"cash_settled_usd     : {ld.get('cash_settled_1e8', 0) / s:.2f}")
print(f"cash_unsettled_usd   : {ld.get('cash_unsettled_1e8', 0) / s:.2f}")
print(f"max_abs_drift_1e8    : {ld.get('max_abs_drift_1e8', 0)}")
pos = ld.get("positions") or {}
print(f"positions            : {len(pos)}")
for sym, info in sorted(pos.items()):
    q = info.get("qty_1e8", 0) / s
    cb = info.get("cost_basis_1e8", 0) / s
    print(f"  {sym:<6} qty={q:.6f} cost_basis=${cb:.2f}")
PYEOF
        else
            echo "(state.json not present yet - cold start)"
        fi
        echo ""
        echo "=== Audit Journal (${AUDIT_LOG_PATH}, last ${count}) ==="
        if [[ -f "${AUDIT_LOG_PATH}" ]]; then
            tail -n "${count}" "${AUDIT_LOG_PATH}"
        else
            echo "(audit_ledger.jsonl not present yet)"
        fi
        ;;
    force-paper)
        echo "WARNING: This will execute a forced VORTEX-MACRO-M2B Paper rebalance cycle"
        echo "         (--paper --universe low-ter --force-cycle-for-paper-test)."
        printf 'Type FORCE_PAPER to continue: '
        IFS= read -r confirm || true
        if [[ "${confirm}" != "FORCE_PAPER" ]]; then
            echo "Aborted: confirmation did not match 'FORCE_PAPER'." >&2
            exit 1
        fi
        exec_as_ubuntu_with_env "'${BIN_PATH}' --paper --universe low-ter --force-cycle-for-paper-test"
        ;;
    -h|--help|help)
        usage
        ;;
    *)
        echo "ERROR: Unknown vmacro subcommand '${cmd}'." >&2
        usage >&2
        exit 1
        ;;
esac
EOF

# 8. Reload systemd and activate VORTEX-MACRO-M2B units ONLY
log "Reloading systemd daemon and activating VORTEX-MACRO-M2B timer + web observatory..."
systemctl daemon-reload
systemctl enable --now vortex-macro-m2b.timer
systemctl enable vortex-macro-web.service
systemctl restart vortex-macro-web.service

# 9. End-to-end verification
log "Verifying golden vectors parity (Drift=0)..."
run_as_ubuntu "cd '${RUN_DIR}' && '${RUN_DIR}/bin/vortex-macro-m2b' --verify-golden --path '${RUN_DIR}/tests/golden_vectors_v1.json'"

log "Verifying systemd unit active state..."
systemctl is-active vortex-macro-m2b.timer
systemctl is-active vortex-macro-web.service

log "Waiting for local read-only observatory health endpoint on 127.0.0.1:${WEB_PORT}..."
health_ok=0
for _attempt in $(seq 1 10); do
    if health_resp="$(curl -fsS "http://127.0.0.1:${WEB_PORT}/api/health" 2>/dev/null)"; then
        log "Observatory health OK: ${health_resp}"
        health_ok=1
        break
    fi
    sleep 1
done
if [[ "${health_ok}" -ne 1 ]]; then
    die "Observatory failed to respond on http://127.0.0.1:${WEB_PORT}/api/health within 10s."
fi

# 10. Read-only confirmation that pre-existing unrelated services were never altered
log "Read-only isolation check on pre-existing services (untouched):"
spot_timer_state="$(systemctl is-active vortex-m2b-spot.timer 2>/dev/null || true)"
spot_web_state="$(systemctl is-active vortex-m2b-web.service 2>/dev/null || true)"
log "  vortex-m2b-spot.timer : ${spot_timer_state:-not-installed}"
log "  vortex-m2b-web.service: ${spot_web_state:-not-installed}"

log "VORTEX-MACRO-M2B installation complete."
