"""Independent adversarial QA suite for VORTEX-MACRO-M2B Phase 2.

Validates the read-only Web Observatory (`web/vortex_macro_web.py`), the isolated
Tokio AWS Linux installer (`deploy/install_tokio_macro.sh`), and repository hygiene
using strictly Python 3.12 standard library modules:

  1. TestWebObservatoryStaticAndReadOnly:
     - AST parsing & stdlib-only imports against `sys.stdlib_module_names`.
     - Structural read-only guarantees (no do_POST/PUT/DELETE/PATCH handlers,
       no write HTTP methods, no Request `data` payloads, `/v2/orders` strictly
       read-only `status=all`).
     - Zero external CDN dependencies in embedded dashboard HTML.
  2. TestWebObservatoryLiveEndpointsAndSecretCanaries:
     - Isolated temporary `run_dir` with Rust-schema `state/state.json`
       (`Drift_1e8 == 0`, 30+ day burn-in), FNV-1a signed `state/audit_ledger.jsonl`,
       280-day synthetic Yahoo v8 `data_cache/*.json` (VOO uptrend, TLT downtrend,
       GLDM uptrend, IBIT -11.5% last-day gap -> CRITICAL alert, SGOV steady yield),
       and `.env` populated with 4 distinct canary secrets.
     - Live HTTP checks across `/`, `/api/health`, `/api/state`, `/api/series`,
       `/api/audit`, PTP blocking (`400`), write-method rejection (`405`),
       zero canary secret leakage in ANY response body or header, `DRAIN_MODE.lock`
       detection, and `run_self_test() == 0`.
  3. TestAuditJournalFNV1aIntegrity:
     - Canonical FNV-1a 64-bit vectors matching `tests/golden_parity.rs`.
     - Audit journal verification and single-field tamper detection (`drift_1e8`,
       `details`, malformed JSON lines).
     - `sha256_file` parity and numerical parity (`< 1e-12`) between
       `web/vortex_macro_web.py` and Phase 1A `lab/backtest_engine.py`
       (plus Golden Vectors V1 Suite 1 & Suite 2).
  4. TestLinuxTokioInstallerAndRepoHygiene:
     - UTF-8 (no BOM) + pure LF (`\n`, zero `\r`) across all Phase 2 deliverables.
     - `bash -n` syntax validation of `deploy/install_tokio_macro.sh` when available.
     - Required systemd hardening, directory layout, port 8791, and `vmacro` CLI.
     - Strict ZERO-TOUCH isolation from existing Tokio services (`vortex-m2b-spot`,
       `vortex-m2b-web`, `/home/ubuntu/vortex-rs`, ports `8787`/`8788`/`8789`/`8790`).
"""

from __future__ import annotations

import ast
import datetime as dt
import hashlib
import http.client
import inspect
import json
import math
import os
import pathlib
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

WEB_MODULE_PATH = REPO_ROOT / "web" / "vortex_macro_web.py"
INSTALLER_PATH = REPO_ROOT / "deploy" / "install_tokio_macro.sh"

FNV1A64_OFFSET_BASIS = 0xCBF29CE484222325
FNV1A64_PRIME = 0x0100000001B3
MASK64 = 0xFFFFFFFFFFFFFFFF

SECRET_CANARIES: dict[str, str] = {
    "APCA_API_KEY_ID": "PK_SECRET_CANARY_999",
    "APCA_API_SECRET_KEY": "SK_SECRET_CANARY_777",
    "TELEGRAM_TOKEN": "TG_SECRET_CANARY_888",
    "TELEGRAM_BOT_TOKEN": "TG_BOT_CANARY_666",
}


# ---------------------------------------------------------------------------
# Independent Reference Helpers (Never Import Target Implementation Logic)
# ---------------------------------------------------------------------------

def _import_web() -> Any:
    import web.vortex_macro_web as mod
    return mod


def _import_lab_engine() -> Any:
    import lab.backtest_engine as mod
    return mod


def _independent_fnv1a64_hex(data: bytes) -> str:
    """Independent FNV-1a 64-bit reference implementation."""
    h = FNV1A64_OFFSET_BASIS
    for b in data:
        h ^= b
        h = (h * FNV1A64_PRIME) & MASK64
    return f"{h:016x}"


def _independent_sign_audit_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Compute canonical FNV-1a 64-bit checksum matching Rust `AuditLedgerEntry`."""
    details_json = json.dumps(
        entry["details"],
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
    )
    canonical = (
        f"{entry['timestamp_unix']}|{entry['run_id']}|{entry['mode']}|"
        f"{entry['event']}|{entry['date']}|{entry['drift_1e8']}|{details_json}"
    )
    signed = dict(entry)
    signed["checksum_fnv1a64"] = _independent_fnv1a64_hex(canonical.encode("utf-8"))
    return signed


def _make_weekdays_ending(end_date: dt.date, count: int) -> list[str]:
    """Generate `count` chronological Mon-Fri ISO dates ending on/before `end_date`."""
    dates: list[str] = []
    cur = end_date
    while len(dates) < count:
        if cur.weekday() < 5:
            dates.append(cur.isoformat())
        cur -= dt.timedelta(days=1)
    dates.reverse()
    return dates


def _date_to_ny_open_unix(date_str: str) -> int:
    """Convert YYYY-MM-DD to 14:30 UTC (09:30 EST), mapping identically in UTC and EST."""
    y, m, d = (int(p) for p in date_str.split("-"))
    return int(dt.datetime(y, m, d, 14, 30, tzinfo=dt.timezone.utc).timestamp())


def _generate_synthetic_bars(
    dates: list[str],
    *,
    start_price: float,
    daily_drift: float,
    daily_vol: float,
    seed: int,
    last_day_gap_pct: float | None = None,
) -> list[dict[str, Any]]:
    """Generate deterministic positive OHLCV bars, optionally injecting a final-day open gap."""
    rng = random.Random(seed)
    bars: list[dict[str, Any]] = []
    prev_close = start_price
    n = len(dates)

    for i, d_str in enumerate(dates):
        if i == 0:
            o = start_price
            c = o * math.exp(daily_drift)
            h = max(o, c) * (1.0 + max(0.0004, daily_vol * 0.5))
            lo = min(o, c) * (1.0 - max(0.0004, daily_vol * 0.5))
        elif i == n - 1 and last_day_gap_pct is not None:
            o = prev_close * (1.0 + last_day_gap_pct)
            c = o * 1.002
            h = max(o, c) * 1.008
            lo = min(o, c) * 0.992
        else:
            o = prev_close * math.exp(rng.gauss(daily_drift * 0.25, daily_vol * 0.35))
            c = o * math.exp(rng.gauss(daily_drift * 0.75, daily_vol * 0.65))
            pad_hi = abs(rng.gauss(daily_vol * 0.35, daily_vol * 0.20)) + 0.0003
            pad_lo = abs(rng.gauss(daily_vol * 0.35, daily_vol * 0.20)) + 0.0003
            h = max(o, c) * math.exp(pad_hi)
            lo = min(o, c) * math.exp(-pad_lo)

        bars.append(
            {
                "date": d_str,
                "open": round(o, 6),
                "high": round(h, 6),
                "low": round(lo, 6),
                "close": round(c, 6),
                "volume": 1_500_000 + i * 250,
            }
        )
        prev_close = bars[-1]["close"]
    return bars


def _bars_to_yahoo_v8_json(
    ticker: str,
    bars: list[dict[str, Any]],
    dividends: dict[str, float] | None = None,
    splits: dict[str, tuple[float, float]] | None = None,
) -> dict[str, Any]:
    """Build a valid Yahoo Finance v8 `/v8/finance/chart` JSON payload."""
    timestamps = [_date_to_ny_open_unix(b["date"]) for b in bars]
    events: dict[str, Any] = {}
    if dividends:
        events["dividends"] = {
            str(_date_to_ny_open_unix(d_str)): {
                "amount": amt,
                "date": _date_to_ny_open_unix(d_str),
            }
            for d_str, amt in dividends.items()
        }
    if splits:
        events["splits"] = {
            str(_date_to_ny_open_unix(d_str)): {
                "date": _date_to_ny_open_unix(d_str),
                "numerator": num,
                "denominator": den,
                "splitRatio": f"{num}:{den}",
            }
            for d_str, (num, den) in splits.items()
        }

    return {
        "chart": {
            "result": [
                {
                    "meta": {
                        "currency": "USD",
                        "symbol": ticker,
                        "exchangeName": "PCX",
                        "dataGranularity": "1d",
                        "range": "max",
                    },
                    "timestamp": timestamps,
                    "events": events,
                    "indicators": {
                        "quote": [
                            {
                                "open": [b["open"] for b in bars],
                                "high": [b["high"] for b in bars],
                                "low": [b["low"] for b in bars],
                                "close": [b["close"] for b in bars],
                                "volume": [b["volume"] for b in bars],
                            }
                        ]
                    },
                }
            ],
            "error": None,
        }
    }


def _populate_isolated_run_dir(root: pathlib.Path, *, create_drain_lock: bool = False) -> dict[str, Any]:
    """Create a complete synthetic VORTEX-MACRO-M2B runtime directory for live tests."""
    state_dir = root / "state"
    cache_dir = root / "data_cache"
    logs_dir = root / "logs"
    state_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)

    # 280 weekday daily bars ending 2026-11-30 across all 5 low-ter ETFs
    dates = _make_weekdays_ending(dt.date(2026, 11, 30), 280)
    specs: list[tuple[str, float, float, float, int, float | None]] = [
        ("VOO", 440.0, +0.0011, 0.0085, 701, None),       # strong uptrend -> z > 0, flip < 0
        ("TLT", 112.0, -0.0010, 0.0075, 702, None),       # clear downtrend -> z < 0, flip > 0
        ("GLDM", 44.0, +0.0009, 0.0080, 703, None),       # clear uptrend -> z > 0
        ("IBIT", 42.0, +0.0007, 0.0220, 704, -0.115),     # -11.5% final-day gap -> CRITICAL
        ("SGOV", 100.0, +0.00018, 0.0003, 705, None),     # steady short-T-Bill cash sleeve
    ]
    bars_by_ticker: dict[str, list[dict[str, Any]]] = {}
    for ticker, px0, drift, vol, seed, gap in specs:
        bars = _generate_synthetic_bars(
            dates,
            start_price=px0,
            daily_drift=drift,
            daily_vol=vol,
            seed=seed,
            last_day_gap_pct=gap,
        )
        bars_by_ticker[ticker] = bars
        payload = _bars_to_yahoo_v8_json(ticker, bars)
        (cache_dir / f"{ticker}.json").write_text(
            json.dumps(payload, separators=(",", ":")) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    # Exact Rust PersistedState schema with SCALE_1E8 ledger reconciling to Drift_1e8 == 0
    # initial_capital_1e8 = $2,000.00
    # VOO: 1.0 share @ $500.00 cost basis; SGOV: 10.0 shares @ $1,000.00 cost basis; cash = $500.00
    # Sum(cash + cost_basis) = 500 + 500 + 1000 = 2000 -> Drift_1e8 == 0 for ANY market prices!
    scale = 100_000_000
    persisted_state = {
        "schema_version": "1.0.0",
        "universe": "LowTer",
        "last_rebalance_month": "2026-11",
        "last_signal_date": "2026-10-30",
        "last_exec_date": "2026-11-02",
        "first_paper_run_date": {"year": 2026, "month": 10, "day": 1},
        "ledger": {
            "initial_capital_1e8": 2000 * scale,
            "cash_settled_1e8": 500 * scale,
            "cash_unsettled_1e8": 0,
            "unsettled_lots": [],
            "div_receivables": [],
            "positions": {
                "SGOV": {
                    "qty_1e8": 10 * scale,
                    "cost_basis_1e8": 1000 * scale,
                    "unsettled_lock_until_date": None,
                },
                "VOO": {
                    "qty_1e8": 1 * scale,
                    "cost_basis_1e8": 500 * scale,
                    "unsettled_lock_until_date": None,
                },
            },
            "realized_pnl_1e8": 0,
            "cum_div_net_1e8": 0,
            "cum_fees_1e8": 0,
            "round_resid_1e8": 0,
            "orders": [
                {
                    "date": "2026-11-02",
                    "ticker": "VOO",
                    "side": "BUY",
                    "qty_1e8": 1 * scale,
                    "raw_price_1e8": 500 * scale,
                    "exec_price_1e8": 500 * scale,
                    "notional_1e8": 500 * scale,
                    "fee_1e8": 0,
                    "round_resid_1e8": 0,
                    "phase": "BUY_RISKY",
                },
                {
                    "date": "2026-11-02",
                    "ticker": "SGOV",
                    "side": "BUY",
                    "qty_1e8": 10 * scale,
                    "raw_price_1e8": 100 * scale,
                    "exec_price_1e8": 100 * scale,
                    "notional_1e8": 1000 * scale,
                    "fee_1e8": 0,
                    "round_resid_1e8": 0,
                    "phase": "CASH_SWEEP_BUY",
                },
            ],
            "max_abs_drift_1e8": 0,
        },
        "submitted_client_order_ids": [
            "VORTEX-202611-BUY_RISKY-VOO",
            "VORTEX-202611-CASH_SWEEP_BUY-SGOV",
        ],
        "last_target_weights": {
            "GLDM": 0.0,
            "IBIT": 0.0,
            "TLT": 0.0,
            "VOO": 0.25,
        },
    }
    (state_dir / "state.json").write_text(
        json.dumps(persisted_state, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    # 2 valid independently FNV-1a signed AuditLedgerEntry lines
    entry_1 = _independent_sign_audit_entry(
        {
            "timestamp_unix": 1790860860,
            "run_id": "run-20261001-paper",
            "mode": "paper",
            "event": "CYCLE_COMPLETE",
            "date": "2026-10-01",
            "drift_1e8": 0,
            "details": {
                "n_submitted": 1,
                "signal_date": "2026-09-30",
                "universe": "low-ter",
            },
        }
    )
    entry_2 = _independent_sign_audit_entry(
        {
            "timestamp_unix": 1793629860,
            "run_id": "run-20261102-paper",
            "mode": "paper",
            "event": "CYCLE_COMPLETE",
            "date": "2026-11-02",
            "drift_1e8": 0,
            "details": {
                "n_submitted": 2,
                "signal_date": "2026-10-30",
                "universe": "low-ter",
            },
        }
    )
    audit_lines = [
        json.dumps(entry_1, separators=(",", ":"), sort_keys=True),
        json.dumps(entry_2, separators=(",", ":"), sort_keys=True),
    ]
    (state_dir / "audit_ledger.jsonl").write_text(
        "\n".join(audit_lines) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    # .env populated with canary secrets (must NEVER leak in any HTTP body or header)
    env_lines = [
        f"APCA_API_KEY_ID={SECRET_CANARIES['APCA_API_KEY_ID']}",
        f"APCA_API_SECRET_KEY={SECRET_CANARIES['APCA_API_SECRET_KEY']}",
        "APCA_API_BASE_URL=https://paper-api.alpaca.markets",
        f"TELEGRAM_TOKEN={SECRET_CANARIES['TELEGRAM_TOKEN']}",
        f"TELEGRAM_BOT_TOKEN={SECRET_CANARIES['TELEGRAM_BOT_TOKEN']}",
        "VORTEX_UNIVERSE=low-ter",
    ]
    (root / ".env").write_text("\n".join(env_lines) + "\n", encoding="utf-8", newline="\n")

    if create_drain_lock:
        (root / "DRAIN_MODE.lock").write_text("drain\n", encoding="utf-8", newline="\n")

    return {
        "dates": dates,
        "bars_by_ticker": bars_by_ticker,
        "state": persisted_state,
        "audit_entries": [entry_1, entry_2],
    }


def _reconstruct_ast_string_template(node: ast.AST) -> str | None:
    """Return literal text of an ast.Constant(str) or ast.JoinedStr (f-string)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for val in node.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                parts.append(val.value)
            else:
                parts.append("{}")
        return "".join(parts)
    return None


def _find_working_bash() -> str | None:
    """Locate a working bash binary on Linux/macOS/Windows (preferring Git Bash over WSL shim)."""
    candidates: list[str] = []
    if sys.platform == "win32":
        for win_path in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
            r"C:\Program Files (x86)\Git\bin\bash.exe",
        ):
            if pathlib.Path(win_path).is_file():
                candidates.append(win_path)
    which_bash = shutil.which("bash")
    if which_bash and which_bash not in candidates:
        candidates.append(which_bash)

    for cand in candidates:
        try:
            probe = subprocess.run(
                [cand, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if probe.returncode == 0 and "bash" in (probe.stdout + probe.stderr).lower():
                return cand
        except OSError:
            continue
    return None


# ---------------------------------------------------------------------------
# 1. TestWebObservatoryStaticAndReadOnly
# ---------------------------------------------------------------------------

class TestWebObservatoryStaticAndReadOnly(unittest.TestCase):
    """Static AST, stdlib-only, structural read-only, and zero-CDN audit."""

    @classmethod
    def setUpClass(cls) -> None:
        if not WEB_MODULE_PATH.is_file():
            raise AssertionError(f"Missing Phase 2 web observatory module: {WEB_MODULE_PATH}")
        cls.source = WEB_MODULE_PATH.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source, filename=str(WEB_MODULE_PATH))

    def test_ast_parse_and_stdlib_only_imports(self) -> None:
        """web/vortex_macro_web.py must parse cleanly and import ONLY Python stdlib modules."""
        stdlib_names = set(sys.stdlib_module_names)
        non_stdlib: list[str] = []

        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top not in stdlib_names:
                        non_stdlib.append(f"line {node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    non_stdlib.append(
                        f"line {node.lineno}: relative import (level={node.level}) {node.module}"
                    )
                    continue
                if node.module:
                    top = node.module.split(".")[0]
                    if top not in stdlib_names:
                        non_stdlib.append(f"line {node.lineno}: from {node.module} import ...")

        self.assertEqual(
            non_stdlib,
            [],
            msg="Non-stdlib imports detected in web/vortex_macro_web.py:\n  "
            + "\n  ".join(non_stdlib),
        )

    def test_structural_readonly_no_write_handlers_or_http_mutations(self) -> None:
        """Enforce read-only structure: no do_POST/PUT/DELETE/PATCH, no Request data/write methods."""
        forbidden_handlers = {"do_POST", "do_PUT", "do_DELETE", "do_PATCH"}
        defined_funcs: set[str] = set()
        violations: list[str] = []

        for node in ast.walk(self.tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defined_funcs.add(node.name)
                if node.name in forbidden_handlers:
                    violations.append(f"line {node.lineno}: forbidden write handler {node.name}")

            if isinstance(node, ast.Call):
                callee_name: str | None = None
                if isinstance(node.func, ast.Name):
                    callee_name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    callee_name = node.func.attr

                if callee_name == "Request":
                    # Positional arg index 1 is `data` in urllib.request.Request(url, data=None, ...)
                    if len(node.args) >= 2:
                        arg_data = node.args[1]
                        if not (isinstance(arg_data, ast.Constant) and arg_data.value is None):
                            violations.append(
                                f"line {node.lineno}: Request() passed positional data argument"
                            )
                    for kw in node.keywords:
                        if kw.arg == "data":
                            if not (isinstance(kw.value, ast.Constant) and kw.value.value is None):
                                violations.append(
                                    f"line {node.lineno}: Request() passed non-None data= payload"
                                )
                        if kw.arg == "method":
                            if not (
                                isinstance(kw.value, ast.Constant)
                                and isinstance(kw.value.value, str)
                                and kw.value.value.upper() == "GET"
                            ):
                                violations.append(
                                    f"line {node.lineno}: Request() passed non-GET method="
                                )

        self.assertIn("do_GET", defined_funcs, "Expected do_GET handler in web/vortex_macro_web.py")

        # Regex scan for method="POST"|"PUT"|"DELETE"|"PATCH" in source
        write_method_matches = re.findall(
            r"""method\s*=\s*['"](POST|PUT|DELETE|PATCH)['"]""",
            self.source,
            flags=re.IGNORECASE,
        )
        if write_method_matches:
            violations.append(f"Write HTTP method literal found: {write_method_matches}")

        # Any /v2/orders URL reference must be strictly a read-only query (`status=all`)
        for node in ast.walk(self.tree):
            tmpl = _reconstruct_ast_string_template(node)
            if tmpl is not None and "/v2/orders" in tmpl:
                if "status=all" not in tmpl:
                    violations.append(
                        f"line {getattr(node, 'lineno', '?')}: /v2/orders reference missing "
                        f"read-only query 'status=all': {tmpl!r}"
                    )

        self.assertEqual(
            violations,
            [],
            msg="Structural read-only violations in web/vortex_macro_web.py:\n  "
            + "\n  ".join(violations),
        )

    def test_zero_external_cdn_links_in_source(self) -> None:
        """Embedded dashboard HTML must have zero external CDN scripts, stylesheets, or fonts."""
        forbidden_substrings = [
            "cdnjs",
            "unpkg",
            "jsdelivr",
            "googleapis",
            "fonts.gstatic",
            "cdn.tailwindcss",
            "bootstrapcdn",
            "code.jquery",
        ]
        lower_src = self.source.lower()
        hits: list[str] = [tok for tok in forbidden_substrings if tok in lower_src]

        ext_script = re.findall(r"""<script[^>]+src\s*=\s*['"]https?://""", self.source, flags=re.I)
        ext_link = re.findall(
            r"""<link[^>]+rel\s*=\s*['"]stylesheet['"][^>]+href\s*=\s*['"]https?://""",
            self.source,
            flags=re.I,
        )
        ext_link_rev = re.findall(
            r"""<link[^>]+href\s*=\s*['"]https?://""",
            self.source,
            flags=re.I,
        )
        if ext_script:
            hits.append(f"external <script src>: {ext_script}")
        if ext_link or ext_link_rev:
            hits.append(f"external <link href>: {ext_link or ext_link_rev}")

        self.assertEqual(hits, [], msg=f"External CDN/asset references found: {hits}")


# ---------------------------------------------------------------------------
# 2. TestWebObservatoryLiveEndpointsAndSecretCanaries
# ---------------------------------------------------------------------------

class TestWebObservatoryLiveEndpointsAndSecretCanaries(unittest.TestCase):
    """Live HTTP endpoint, payload invariant, 405 block, and canary secret-leak tests."""

    def _http_request(
        self,
        port: int,
        method: str,
        path: str,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            headers = {"Host": f"127.0.0.1:{port}"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, raw
        finally:
            conn.close()

    def _assert_no_canary_leaks(
        self,
        endpoint_label: str,
        headers: dict[str, str],
        raw_body: bytes,
    ) -> None:
        text_body = raw_body.decode("utf-8", errors="replace")
        header_blob = "\n".join(f"{k}: {v}" for k, v in headers.items())
        for env_key, secret_val in SECRET_CANARIES.items():
            self.assertNotIn(
                secret_val,
                text_body,
                msg=f"CRITICAL SECRET LEAK ({env_key}) in HTTP body of {endpoint_label}",
            )
            self.assertNotIn(
                secret_val,
                header_blob,
                msg=f"CRITICAL SECRET LEAK ({env_key}) in HTTP headers of {endpoint_label}",
            )

    def _create_loopback_server(
        self,
        web: Any,
        run_path: pathlib.Path,
        *,
        no_network: bool = True,
    ) -> Any:
        params = inspect.signature(web.create_server).parameters
        kwargs: dict[str, Any] = {
            "port": 0,
            "run_dir": run_path,
            "no_network": no_network,
        }
        if "host" in params:
            kwargs["host"] = "127.0.0.1"
        server = web.create_server(**kwargs)
        self.assertEqual(
            server.server_address[0],
            "127.0.0.1",
            msg=f"Observatory server must bind strictly to 127.0.0.1, got {server.server_address!r}",
        )
        return server

    def test_live_server_endpoints_invariants_405_and_zero_secret_leaks(self) -> None:
        """Exercise all GET/non-GET endpoints on an isolated temp run_dir with canary secrets."""
        web = _import_web()

        with tempfile.TemporaryDirectory(prefix="vortex_obs_qa_") as tmpdir:
            run_path = pathlib.Path(tmpdir)
            _populate_isolated_run_dir(run_path, create_drain_lock=False)

            server = self._create_loopback_server(web, run_path, no_network=True)
            bound_port = int(server.server_address[1])
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
            )
            thread.start()

            try:
                # --- 1. GET / (Institutional Dark Dashboard HTML) ---
                st, hdrs, raw = self._http_request(bound_port, "GET", "/")
                self._assert_no_canary_leaks("GET /", hdrs, raw)
                self.assertEqual(st, 200)
                html = raw.decode("utf-8")
                self.assertIn("<canvas", html.lower())
                self.assertIn("#0b1220", html.lower())
                self.assertIn("#111a2e", html.lower())
                self.assertIn("/api/audit", html)
                for bad_cdn in ("cdnjs", "unpkg", "jsdelivr", "googleapis"):
                    self.assertNotIn(bad_cdn, html.lower())
                self.assertIsNone(
                    re.search(r"""<script[^>]+src\s*=\s*['"]https?://""", html, flags=re.I)
                )
                self.assertIsNone(
                    re.search(r"""<link[^>]+href\s*=\s*['"]https?://""", html, flags=re.I)
                )

                # --- 2. GET /api/health ---
                st, hdrs, raw = self._http_request(bound_port, "GET", "/api/health")
                self._assert_no_canary_leaks("GET /api/health", hdrs, raw)
                self.assertEqual(st, 200)
                health = json.loads(raw.decode("utf-8"))
                self.assertIs(health["ok"], True)
                self.assertIs(health["readonly"], True)
                self.assertEqual(health["port"], bound_port)

                # --- 3. GET /api/state ---
                st, hdrs, raw = self._http_request(bound_port, "GET", "/api/state")
                self._assert_no_canary_leaks("GET /api/state", hdrs, raw)
                self.assertEqual(st, 200)
                state = json.loads(raw.decode("utf-8"))

                for top_key in ("meta", "clock", "account", "ledger", "pillars", "orders", "equity_curve"):
                    self.assertIn(top_key, state, msg=f"/api/state missing top-level key {top_key!r}")

                # meta + 30-day paper burn-in checks
                meta = state["meta"]
                self.assertEqual(meta["universe"], "low-ter")
                self.assertIs(meta["drain_mode"], False)
                self.assertIs(meta["live_armed"], False)
                self.assertIn("binary_sha256", meta)
                self.assertIn("timer_status", meta)
                burn_in = meta["burn_in"]
                self.assertEqual(burn_in["first_paper_run_date"], "2026-10-01")
                self.assertEqual(burn_in["required_days"], 30)
                self.assertGreaterEqual(burn_in["elapsed_days"], 30)
                self.assertIs(burn_in["ready_for_live"], True)

                # ledger + FNV-1a audit journal checks
                ledger = state["ledger"]
                self.assertEqual(ledger["drift_1e8"], 0)
                self.assertEqual(ledger["last_rebalance_month"], "2026-11")
                self.assertEqual(ledger["journal_entries"], 2)
                self.assertIs(ledger["journal_checksum_ok"], True)
                self.assertEqual(ledger["journal_corrupt_lines"], 0)
                for l_key in ("cash_settled", "cash_unsettled", "div_receivable_net"):
                    self.assertIn(l_key, ledger)

                # pillars checks (5 ETFs, IBIT CRITICAL gap, TLT flip > 0, VOO flip < 0, sum ~ 100%)
                pillars = state["pillars"]
                self.assertEqual(len(pillars), 5)
                by_sym = {p["symbol"]: p for p in pillars}
                self.assertEqual(set(by_sym.keys()), {"VOO", "TLT", "GLDM", "IBIT", "SGOV"})

                req_pillar_keys = (
                    "symbol",
                    "role",
                    "last_price",
                    "alpaca_qty",
                    "ledger_qty",
                    "current_weight_pct",
                    "target_weight_pct",
                    "yz_63d_ann",
                    "tsmom_score",
                    "signal_s",
                    "excess_21d",
                    "excess_63d",
                    "excess_252d",
                    "gap_last_pct",
                    "gap_alert",
                    "distance_to_flip_pct",
                )
                for sym, p in by_sym.items():
                    for k in req_pillar_keys:
                        self.assertIn(k, p, msg=f"Pillar {sym} missing key {k!r}")

                # IBIT -11.5% gap triggers CRITICAL alert
                ibit = by_sym["IBIT"]
                self.assertEqual(ibit["gap_alert"], "CRITICAL")
                self.assertLess(ibit["gap_last_pct"], -10.0)

                # TLT downtrend -> negative TSMOM -> signal 0 -> positive distance_to_flip_pct
                tlt = by_sym["TLT"]
                self.assertLess(tlt["tsmom_score"], 0.0)
                self.assertAlmostEqual(tlt["signal_s"], 0.0, delta=1e-12)
                self.assertGreater(tlt["distance_to_flip_pct"], 0.0)

                # VOO uptrend -> positive TSMOM -> signal > 0 -> negative distance_to_flip_pct
                voo = by_sym["VOO"]
                self.assertGreater(voo["tsmom_score"], 0.0)
                self.assertGreater(voo["signal_s"], 0.0)
                self.assertLess(voo["distance_to_flip_pct"], 0.0)
                self.assertAlmostEqual(voo["ledger_qty"], 1.0, delta=1e-8)
                self.assertAlmostEqual(by_sym["SGOV"]["ledger_qty"], 10.0, delta=1e-8)

                # Sum of all target weights (4 risky + cash sleeve) == ~100%
                total_target_pct = sum(float(p["target_weight_pct"]) for p in pillars)
                self.assertAlmostEqual(total_target_pct, 100.0, delta=0.5)

                # orders & equity_curve structure
                self.assertIn("alpaca_orders", state["orders"])
                self.assertIn("journal_entries", state["orders"])
                self.assertEqual(len(state["orders"]["journal_entries"]), 2)
                self.assertIsInstance(state["equity_curve"], list)

                # --- 4. GET /api/series?symbol=VOO&limit=120 ---
                st, hdrs, raw = self._http_request(
                    bound_port, "GET", "/api/series?symbol=VOO&limit=120"
                )
                self._assert_no_canary_leaks("GET /api/series?symbol=VOO&limit=120", hdrs, raw)
                self.assertEqual(st, 200)
                series = json.loads(raw.decode("utf-8"))
                self.assertEqual(series["symbol"], "VOO")
                self.assertEqual(series["data_granularity"], "1d")
                bars = series["bars"]
                self.assertEqual(len(bars), 120)
                for b_key in (
                    "date",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "p_tr",
                    "yz_63d",
                    "tsmom_score",
                    "signal_s",
                ):
                    self.assertIn(b_key, bars[-1], msg=f"/api/series bar missing {b_key!r}")
                self.assertIsNotNone(bars[-1]["yz_63d"])
                self.assertIsNotNone(bars[-1]["tsmom_score"])

                # --- 5. GET /api/series?symbol=DBC&limit=60 (Forbidden PTP -> 400) ---
                for ptp_sym in ("DBC", "uup", "USO"):
                    st, hdrs, raw = self._http_request(
                        bound_port, "GET", f"/api/series?symbol={ptp_sym}&limit=60"
                    )
                    self._assert_no_canary_leaks(f"GET /api/series?symbol={ptp_sym}", hdrs, raw)
                    self.assertEqual(
                        st, 400, msg=f"Forbidden PTP ticker {ptp_sym} must return HTTP 400"
                    )

                # --- 6. GET /api/audit (text/plain 6 sections + Drift=0) ---
                st, hdrs, raw = self._http_request(bound_port, "GET", "/api/audit")
                self._assert_no_canary_leaks("GET /api/audit", hdrs, raw)
                self.assertEqual(st, 200)
                self.assertTrue(
                    hdrs.get("content-type", "").lower().startswith("text/plain"),
                    msg=f"Expected text/plain Content-Type, got {hdrs.get('content-type')!r}",
                )
                audit_text = raw.decode("utf-8")
                for sec in ("1/6", "2/6", "3/6", "4/6", "5/6", "6/6"):
                    self.assertIn(sec, audit_text, msg=f"/api/audit missing section {sec}")
                self.assertRegex(
                    audit_text,
                    r"(?i)(drift\s*=\s*0|drift_1e8\s*[=:]\s*0)",
                    msg="/api/audit must report exact Drift=0 / drift_1e8=0",
                )

                # --- 7. Non-GET HTTP methods MUST return 405 Method Not Allowed ---
                for method in ("POST", "PUT", "DELETE", "PATCH"):
                    for target_path in ("/api/state", "/api/health", "/", "/api/audit"):
                        st, hdrs, raw = self._http_request(
                            bound_port, method, target_path, body=b'{"test":true}'
                        )
                        self._assert_no_canary_leaks(f"{method} {target_path}", hdrs, raw)
                        self.assertEqual(
                            st,
                            405,
                            msg=f"{method} {target_path} must return 405 Method Not Allowed, got {st}",
                        )

                # --- 8. Self-test entrypoint returns 0 cleanly ---
                rc = web.run_self_test(run_dir=run_path, no_network=True)
                self.assertEqual(rc, 0)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_default_port_8791_and_next_first_nyse_advances_after_close(self) -> None:
        """Default observatory port must be 8791 and Next 1st NYSE must advance after market close."""
        web = _import_web()
        self.assertEqual(
            inspect.signature(web.ObservatoryService.__init__).parameters["port"].default,
            8791,
        )
        self.assertEqual(
            inspect.signature(web.create_server).parameters["port"].default,
            8791,
        )

        with tempfile.TemporaryDirectory(prefix="vortex_clk_qa_") as tmpdir:
            svc = web.ObservatoryService(run_dir=tmpdir, no_network=True)
            cal_dec_jan = [
                {"date": "2026-12-01", "open": "09:30", "close": "16:00"},
                {"date": "2026-12-02", "open": "09:30", "close": "16:00"},
                {"date": "2027-01-04", "open": "09:30", "close": "16:00"},
            ]
            d_dec1 = dt.date(2026, 12, 1)

            # 1. Pre-open on 2026-12-01 (08:31 EST) -> same day 2026-12-01
            clk_pre = svc._build_clock_block(
                {
                    "clock": {
                        "is_open": False,
                        "timestamp": "2026-12-01T13:31:00Z",
                        "next_open": "2026-12-01T14:30:00Z",
                        "next_close": "2026-12-01T21:00:00Z",
                    },
                    "calendar": cal_dec_jan,
                },
                d_dec1,
            )
            self.assertEqual(clk_pre["next_first_trading_day"], "2026-12-01")

            # 2. Intraday open on 2026-12-01 (11:00 EST) -> same day 2026-12-01
            clk_open = svc._build_clock_block(
                {
                    "clock": {
                        "is_open": True,
                        "timestamp": "2026-12-01T16:00:00Z",
                        "next_open": "2026-12-02T14:30:00Z",
                        "next_close": "2026-12-01T21:00:00Z",
                    },
                    "calendar": cal_dec_jan,
                },
                d_dec1,
            )
            self.assertEqual(clk_open["next_first_trading_day"], "2026-12-01")

            # 3. Post-close on 2026-12-01 (16:05 EST) -> advances to 2027-01-04
            clk_post = svc._build_clock_block(
                {
                    "clock": {
                        "is_open": False,
                        "timestamp": "2026-12-01T21:05:00Z",
                        "next_open": "2026-12-02T14:30:00Z",
                        "next_close": "2026-12-02T21:00:00Z",
                    },
                    "calendar": cal_dec_jan,
                },
                d_dec1,
            )
            self.assertEqual(clk_post["next_first_trading_day"], "2027-01-04")

            # 4. Early close on 1st trading day (13:30 EST, next_open on next day) -> advances to 2027-01-04
            clk_early = svc._build_clock_block(
                {
                    "clock": {
                        "is_open": False,
                        "timestamp": "2026-12-01T18:30:00Z",
                        "next_open": "2026-12-02T14:30:00Z",
                        "next_close": "2026-12-02T21:00:00Z",
                    },
                    "calendar": cal_dec_jan,
                },
                d_dec1,
            )
            self.assertEqual(clk_early["next_first_trading_day"], "2027-01-04")

            # 5. LOCAL_FALLBACK before vs after 16:00 ET
            fb_pre = svc._build_clock_block(
                {"clock": None, "calendar": []},
                d_dec1,
                now_utc=dt.datetime(2026, 12, 1, 14, 0, tzinfo=dt.timezone.utc),
            )
            self.assertEqual(fb_pre["next_first_trading_day"], "2026-12-01")

            fb_post = svc._build_clock_block(
                {"clock": None, "calendar": []},
                d_dec1,
                now_utc=dt.datetime(2026, 12, 1, 21, 5, tzinfo=dt.timezone.utc),
            )
            self.assertEqual(fb_post["next_first_trading_day"], "2027-01-04")

    def test_drain_mode_lock_detected_in_meta(self) -> None:
        """Presence of DRAIN_MODE.lock must surface immediately as meta.drain_mode == True."""
        web = _import_web()
        with tempfile.TemporaryDirectory(prefix="vortex_obs_drain_") as tmpdir:
            run_path = pathlib.Path(tmpdir)
            _populate_isolated_run_dir(run_path, create_drain_lock=True)

            server = self._create_loopback_server(web, run_path, no_network=True)
            bound_port = int(server.server_address[1])
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
            )
            thread.start()
            try:
                st, hdrs, raw = self._http_request(bound_port, "GET", "/api/state")
                self._assert_no_canary_leaks("GET /api/state (drain)", hdrs, raw)
                self.assertEqual(st, 200)
                state = json.loads(raw.decode("utf-8"))
                self.assertIs(state["meta"]["drain_mode"], True)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_default_port_8791_and_next_first_nyse_advances_after_close(self) -> None:
        """Default observatory port must be 8791 and Next 1st NYSE must advance after market close."""
        web = _import_web()
        self.assertEqual(
            inspect.signature(web.ObservatoryService.__init__).parameters["port"].default,
            8791,
        )
        self.assertEqual(
            inspect.signature(web.create_server).parameters["port"].default,
            8791,
        )

        with tempfile.TemporaryDirectory(prefix="vortex_clk_qa_") as tmpdir:
            svc = web.ObservatoryService(run_dir=tmpdir, no_network=True)
            cal_dec_jan = [
                {"date": "2026-12-01", "open": "09:30", "close": "16:00"},
                {"date": "2026-12-02", "open": "09:30", "close": "16:00"},
                {"date": "2027-01-04", "open": "09:30", "close": "16:00"},
            ]
            d_dec1 = dt.date(2026, 12, 1)

            # 1. Pre-open on 2026-12-01 (08:31 EST) -> same day 2026-12-01
            clk_pre = svc._build_clock_block(
                {
                    "clock": {
                        "is_open": False,
                        "timestamp": "2026-12-01T13:31:00Z",
                        "next_open": "2026-12-01T14:30:00Z",
                        "next_close": "2026-12-01T21:00:00Z",
                    },
                    "calendar": cal_dec_jan,
                },
                d_dec1,
            )
            self.assertEqual(clk_pre["next_first_trading_day"], "2026-12-01")

            # 2. Intraday open on 2026-12-01 (11:00 EST) -> same day 2026-12-01
            clk_open = svc._build_clock_block(
                {
                    "clock": {
                        "is_open": True,
                        "timestamp": "2026-12-01T16:00:00Z",
                        "next_open": "2026-12-02T14:30:00Z",
                        "next_close": "2026-12-01T21:00:00Z",
                    },
                    "calendar": cal_dec_jan,
                },
                d_dec1,
            )
            self.assertEqual(clk_open["next_first_trading_day"], "2026-12-01")

            # 3. Post-close on 2026-12-01 (16:05 EST) -> advances to 2027-01-04
            clk_post = svc._build_clock_block(
                {
                    "clock": {
                        "is_open": False,
                        "timestamp": "2026-12-01T21:05:00Z",
                        "next_open": "2026-12-02T14:30:00Z",
                        "next_close": "2026-12-02T21:00:00Z",
                    },
                    "calendar": cal_dec_jan,
                },
                d_dec1,
            )
            self.assertEqual(clk_post["next_first_trading_day"], "2027-01-04")

            # 4. Early close on 1st trading day (13:30 EST, next_open on next day) -> advances to 2027-01-04
            clk_early = svc._build_clock_block(
                {
                    "clock": {
                        "is_open": False,
                        "timestamp": "2026-12-01T18:30:00Z",
                        "next_open": "2026-12-02T14:30:00Z",
                        "next_close": "2026-12-02T21:00:00Z",
                    },
                    "calendar": cal_dec_jan,
                },
                d_dec1,
            )
            self.assertEqual(clk_early["next_first_trading_day"], "2027-01-04")

            # 5. LOCAL_FALLBACK before vs after 16:00 ET
            fb_pre = svc._build_clock_block(
                {"clock": None, "calendar": []},
                d_dec1,
                now_utc=dt.datetime(2026, 12, 1, 14, 0, tzinfo=dt.timezone.utc),
            )
            self.assertEqual(fb_pre["next_first_trading_day"], "2026-12-01")

            fb_post = svc._build_clock_block(
                {"clock": None, "calendar": []},
                d_dec1,
                now_utc=dt.datetime(2026, 12, 1, 21, 5, tzinfo=dt.timezone.utc),
            )
            self.assertEqual(fb_post["next_first_trading_day"], "2027-01-04")


# ---------------------------------------------------------------------------
# 2b. TestYahooAnti429Resilience
# ---------------------------------------------------------------------------

class TestYahooAnti429Resilience(unittest.TestCase):
    """Deterministic offline tests for Yahoo query2 priority, 429 cooldown, and serialization."""

    def _http_get(self, port: int, path: str) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def _snapshot_dir(self, directory: pathlib.Path) -> dict[str, tuple[int, int, str]]:
        snap: dict[str, tuple[int, int, str]] = {}
        for p in sorted(directory.iterdir()):
            if p.is_file():
                st = p.stat()
                snap[p.name] = (
                    st.st_mtime_ns,
                    st.st_size,
                    hashlib.sha256(p.read_bytes()).hexdigest(),
                )
        return snap

    def _make_429_error(self, url: str) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            url,
            429,
            "Too Many Requests",
            http.client.HTTPMessage(),
            None,
        )

    def test_yahoo_hosts_prioritize_query2_and_ttl_is_one_hour(self) -> None:
        """_YAHOO_HOSTS must put query2 first; _USER_AGENT=Mozilla/5.0; TTL=3600s, cooldown=1800s."""
        web = _import_web()
        self.assertEqual(
            web._YAHOO_HOSTS,
            ("query2.finance.yahoo.com", "query1.finance.yahoo.com"),
        )
        self.assertEqual(web._USER_AGENT, "Mozilla/5.0")
        self.assertEqual(web.YAHOO_CACHE_TTL_SECS, 3600.0)
        self.assertEqual(web.YAHOO_429_COOLDOWN_SECS, 1800.0)
        self.assertEqual(web.YAHOO_SEQ_PACING_SECS, 0.4)

    def test_yahoo_429_sets_host_cooldown_and_falls_back_cleanly(self) -> None:
        """HTTP 429 puts the penalized host in cooldown, falls back cleanly, and never writes disk."""
        web = _import_web()

        # Scenario A: query2 returns HTTP 429, query1 succeeds -> YAHOO_Q1 + query2 cooldown
        with tempfile.TemporaryDirectory(prefix="vortex_429_q1_") as tmpdir:
            run_path = pathlib.Path(tmpdir)
            info = _populate_isolated_run_dir(run_path, create_drain_lock=False)
            cache_dir = run_path / "data_cache"
            stale_epoch = time.time() - (web.DISK_CACHE_SOFT_MAX_AGE_SECS + 3600.0)
            for p in cache_dir.iterdir():
                if p.is_file():
                    os.utime(p, (stale_epoch, stale_epoch))
            before_snap = self._snapshot_dir(cache_dir)

            server = web.create_server(run_dir=run_path, port=0, no_network=False)
            server.service._yahoo_seq_pacing_secs = 0.0
            bound_port = int(server.server_address[1])

            calls_lock = threading.Lock()
            host_calls: dict[str, list[str]] = {
                "query2.finance.yahoo.com": [],
                "query1.finance.yahoo.com": [],
            }
            payloads_by_sym = {
                sym: _bars_to_yahoo_v8_json(sym, bars)
                for sym, bars in info["bars_by_ticker"].items()
            }

            def fake_http_get_json_a(
                url: str,
                headers: dict[str, str],
                timeout: float = 8.0,
            ) -> Any:
                parsed = urllib.parse.urlsplit(url)
                host = (parsed.hostname or "").lower()
                if host not in web._YAHOO_HOSTS:
                    raise OSError("Alpaca disabled in offline unit test")
                sym = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1]).upper()
                with calls_lock:
                    host_calls[host].append(sym)
                if host == "query2.finance.yahoo.com":
                    raise self._make_429_error(url)
                return payloads_by_sym[sym]

            server.service._http_get_json = fake_http_get_json_a  # type: ignore[method-assign]
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
            )
            thread.start()
            try:
                st, raw = self._http_get(bound_port, "/api/state")
                self.assertEqual(st, 200)
                state = json.loads(raw.decode("utf-8"))
                mkt = state["market_data"]
                self.assertEqual(mkt["source"], "YAHOO_Q1")
                self.assertEqual(mkt["last_bar_date"], "2026-11-30")
                self.assertEqual(mkt["yahoo_cooldown_hosts"], ["query2.finance.yahoo.com"])
                self.assertEqual(len(host_calls["query2.finance.yahoo.com"]), 1)
                self.assertEqual(len(host_calls["query1.finance.yahoo.com"]), 5)

                st_aud, raw_aud = self._http_get(bound_port, "/api/audit")
                self.assertEqual(st_aud, 200)
                audit_lines = raw_aud.decode("utf-8").splitlines()
                sec4_idx = audit_lines.index("4/6 MATRIZ 5 PILARES A1_4P_TSMOM_RP")
                self.assertEqual(
                    audit_lines[sec4_idx + 2],
                    "Data Source    : YAHOO_Q1 | LastBar=2026-11-30 | Cooldown429=query2.finance.yahoo.com",
                )

                # Warm RAM cache hit: zero extra Yahoo requests
                st2, _ = self._http_get(bound_port, "/api/state")
                self.assertEqual(st2, 200)
                self.assertEqual(len(host_calls["query2.finance.yahoo.com"]), 1)
                self.assertEqual(len(host_calls["query1.finance.yahoo.com"]), 5)

                # Even after clearing RAM cache, query2 remains in cooldown and is NOT called again
                with server.service._lock:
                    server.service._yahoo_cache.clear()
                st3, raw3 = self._http_get(bound_port, "/api/state")
                self.assertEqual(st3, 200)
                state3 = json.loads(raw3.decode("utf-8"))
                self.assertEqual(state3["market_data"]["source"], "YAHOO_Q1")
                self.assertEqual(len(host_calls["query2.finance.yahoo.com"]), 1)
                self.assertEqual(len(host_calls["query1.finance.yahoo.com"]), 10)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

            self.assertEqual(self._snapshot_dir(cache_dir), before_snap)

        # Scenario B: both query2 and query1 return HTTP 429 -> clean DISK_CACHE fallback
        with tempfile.TemporaryDirectory(prefix="vortex_429_disk_") as tmpdir:
            run_path = pathlib.Path(tmpdir)
            _populate_isolated_run_dir(run_path, create_drain_lock=False)
            cache_dir = run_path / "data_cache"
            stale_epoch = time.time() - (web.DISK_CACHE_SOFT_MAX_AGE_SECS + 3600.0)
            for p in cache_dir.iterdir():
                if p.is_file():
                    os.utime(p, (stale_epoch, stale_epoch))
            before_snap = self._snapshot_dir(cache_dir)

            server = web.create_server(run_dir=run_path, port=0, no_network=False)
            server.service._yahoo_seq_pacing_secs = 0.0
            bound_port = int(server.server_address[1])

            calls_lock = threading.Lock()
            host_calls = {
                "query2.finance.yahoo.com": [],
                "query1.finance.yahoo.com": [],
            }

            def fake_http_get_json_b(
                url: str,
                headers: dict[str, str],
                timeout: float = 8.0,
            ) -> Any:
                parsed = urllib.parse.urlsplit(url)
                host = (parsed.hostname or "").lower()
                if host not in web._YAHOO_HOSTS:
                    raise OSError("Alpaca disabled in offline unit test")
                sym = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1]).upper()
                with calls_lock:
                    host_calls[host].append(sym)
                raise self._make_429_error(url)

            server.service._http_get_json = fake_http_get_json_b  # type: ignore[method-assign]
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
            )
            thread.start()
            try:
                st, raw = self._http_get(bound_port, "/api/state")
                self.assertEqual(st, 200)
                state = json.loads(raw.decode("utf-8"))
                mkt = state["market_data"]
                self.assertEqual(mkt["source"], "DISK_CACHE")
                self.assertEqual(mkt["last_bar_date"], "2026-11-30")
                self.assertEqual(
                    mkt["yahoo_cooldown_hosts"],
                    ["query2.finance.yahoo.com", "query1.finance.yahoo.com"],
                )
                for p in state["pillars"]:
                    self.assertIsNotNone(p["last_price"])
                    self.assertGreater(p["last_price"], 0.0)
                self.assertEqual(len(host_calls["query2.finance.yahoo.com"]), 1)
                self.assertEqual(len(host_calls["query1.finance.yahoo.com"]), 1)

                st_aud, raw_aud = self._http_get(bound_port, "/api/audit")
                self.assertEqual(st_aud, 200)
                audit_lines = raw_aud.decode("utf-8").splitlines()
                sec4_idx = audit_lines.index("4/6 MATRIZ 5 PILARES A1_4P_TSMOM_RP")
                self.assertEqual(
                    audit_lines[sec4_idx + 2],
                    "Data Source    : DISK_CACHE | LastBar=2026-11-30 | "
                    "Cooldown429=query2.finance.yahoo.com,query1.finance.yahoo.com",
                )

                # Subsequent queries (warm RAM and even post-RAM-clear) must not hit cooled-down hosts
                st2, _ = self._http_get(bound_port, "/api/state")
                self.assertEqual(st2, 200)
                with server.service._lock:
                    server.service._yahoo_cache.clear()
                st3, raw3 = self._http_get(bound_port, "/api/state")
                self.assertEqual(st3, 200)
                self.assertEqual(json.loads(raw3.decode("utf-8"))["market_data"]["source"], "DISK_CACHE")
                self.assertEqual(len(host_calls["query2.finance.yahoo.com"]), 1)
                self.assertEqual(len(host_calls["query1.finance.yahoo.com"]), 1)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

            self.assertEqual(self._snapshot_dir(cache_dir), before_snap)

    def test_concurrent_yahoo_requests_are_serialized_without_burst(self) -> None:
        """5 concurrent cold-cache fetches must serialize with max_in_flight == 1."""
        web = _import_web()
        tickers = ("VOO", "TLT", "GLDM", "IBIT", "SGOV")
        dates = _make_weekdays_ending(dt.date(2026, 11, 30), 265)
        payloads = {
            sym: _bars_to_yahoo_v8_json(
                sym,
                _generate_synthetic_bars(
                    dates,
                    start_price=100.0 + i * 10.0,
                    daily_drift=0.0004,
                    daily_vol=0.008,
                    seed=800 + i,
                ),
            )
            for i, sym in enumerate(tickers)
        }

        with tempfile.TemporaryDirectory(prefix="vortex_serial_qa_") as tmpdir:
            run_path = pathlib.Path(tmpdir)
            cache_dir = run_path / "data_cache"
            cache_dir.mkdir(parents=True, exist_ok=True)

            svc = web.ReadOnlyObservatoryService(
                run_path,
                no_network=False,
                yahoo_seq_pacing_secs=0.0,
            )

            counter_lock = threading.Lock()
            in_flight = 0
            max_in_flight = 0
            total_calls = 0

            def fake_http_get_json(
                url: str,
                headers: dict[str, str],
                timeout: float = 8.0,
            ) -> Any:
                nonlocal in_flight, max_in_flight, total_calls
                parsed = urllib.parse.urlsplit(url)
                sym = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1]).upper()
                with counter_lock:
                    in_flight += 1
                    total_calls += 1
                    if in_flight > max_in_flight:
                        max_in_flight = in_flight
                try:
                    time.sleep(0.03)
                    return payloads[sym]
                finally:
                    with counter_lock:
                        in_flight -= 1

            svc._http_get_json = fake_http_get_json  # type: ignore[method-assign]

            # 1. Five distinct symbols launched simultaneously -> max_in_flight == 1, 5 calls
            barrier_5 = threading.Barrier(len(tickers))
            results: list[tuple[str, dict[str, Any] | None, str | None]] = []
            res_lock = threading.Lock()

            def worker(sym: str) -> None:
                barrier_5.wait(timeout=5.0)
                series, err = svc._load_market_series(sym, cache_dir, [])
                with res_lock:
                    results.append((sym, series, err))

            threads = [threading.Thread(target=worker, args=(s,)) for s in tickers]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)

            self.assertEqual(len(results), 5)
            self.assertEqual(max_in_flight, 1)
            self.assertEqual(total_calls, 5)
            for _sym, ser, err in results:
                self.assertIsNone(err)
                assert ser is not None
                self.assertEqual(ser["source"], "YAHOO_Q2")

            # 2. Five threads concurrently requesting the SAME symbol on cold RAM cache -> 1 fetch
            with svc._lock:
                svc._yahoo_cache.clear()
            same_results: list[tuple[dict[str, Any] | None, str | None]] = []
            barrier_same = threading.Barrier(5)

            def same_worker() -> None:
                barrier_same.wait(timeout=5.0)
                series, err = svc._load_market_series("VOO", cache_dir, [])
                with res_lock:
                    same_results.append((series, err))

            same_threads = [threading.Thread(target=same_worker) for _ in range(5)]
            for t in same_threads:
                t.start()
            for t in same_threads:
                t.join(timeout=10.0)

            self.assertEqual(len(same_results), 5)
            self.assertEqual(max_in_flight, 1)
            self.assertEqual(total_calls, 6)
            for ser, err in same_results:
                self.assertIsNone(err)
                assert ser is not None
                self.assertEqual(ser["source"], "YAHOO_Q2")

            # 3. Verify courtesy sequential pacing enforces inter-request gap when > 0
            with svc._lock:
                svc._yahoo_cache.clear()
            svc._yahoo_seq_pacing_secs = 0.05
            svc._yahoo_last_req_mono = 0.0
            t0 = time.monotonic()
            svc._load_market_series("VOO", cache_dir, [])
            svc._load_market_series("TLT", cache_dir, [])
            elapsed = time.monotonic() - t0
            self.assertGreaterEqual(elapsed, 0.045)

    def test_alpaca_sip_primary_loader_parses_bars_and_dividends_without_touching_yahoo(
        self,
    ) -> None:
        """Primary ALPACA_SIP batch loader fetches bars + corporate actions with 0 Yahoo calls & 0 leaks."""
        web = _import_web()
        with tempfile.TemporaryDirectory(prefix="vortex_alpaca_sip_") as tmpdir:
            run_path = pathlib.Path(tmpdir)
            _populate_isolated_run_dir(run_path, create_drain_lock=False)
            cache_dir = run_path / "data_cache"
            before_snap = self._snapshot_dir(cache_dir)

            dates = _make_weekdays_ending(dt.date(2026, 12, 1), 270)
            specs: list[tuple[str, float, float, float, int]] = [
                ("VOO", 440.0, +0.0010, 0.0085, 901),
                ("TLT", 112.0, -0.0009, 0.0075, 902),
                ("GLDM", 44.0, +0.0008, 0.0080, 903),
                ("IBIT", 42.0, +0.0006, 0.0200, 904),
                ("SGOV", 100.30, +0.00018, 0.0002, 905),
            ]
            bars_by_sym: dict[str, list[dict[str, Any]]] = {}
            for sym, px0, drift, vol, seed in specs:
                bars = _generate_synthetic_bars(
                    dates, start_price=px0, daily_drift=drift, daily_vol=vol, seed=seed
                )
                bars_by_sym[sym] = bars

            bars_page_1 = {
                "bars": {
                    sym: [
                        {
                            "t": f"{b['date']}T05:00:00Z",
                            "o": b["open"],
                            "h": b["high"],
                            "l": b["low"],
                            "c": b["close"],
                            "v": b["volume"],
                        }
                        for b in bars_by_sym[sym][:150]
                    ]
                    for sym in ("VOO", "TLT", "GLDM", "IBIT", "SGOV")
                },
                "next_page_token": "sip-page-2",
            }
            bars_page_2 = {
                "bars": {
                    sym: [
                        {
                            "t": f"{b['date']}T05:00:00Z",
                            "o": b["open"],
                            "h": b["high"],
                            "l": b["low"],
                            "c": b["close"],
                            "v": b["volume"],
                        }
                        for b in bars_by_sym[sym][150:]
                    ]
                    for sym in ("VOO", "TLT", "GLDM", "IBIT", "SGOV")
                },
                "next_page_token": None,
            }
            ca_page_1 = {
                "corporate_actions": {
                    "cash_dividends": [
                        {
                            "id": "sgov-div-20261201",
                            "symbol": "SGOV",
                            "ex_date": "2026-12-01",
                            "payable_date": "2026-12-04",
                            "process_date": "2026-12-04",
                            "rate": 0.323116,
                        }
                    ],
                    "forward_splits": [],
                    "reverse_splits": [],
                },
                "next_page_token": None,
            }

            server = web.create_server(run_dir=run_path, port=0, no_network=False)
            server.service._yahoo_seq_pacing_secs = 0.0
            bound_port = int(server.server_address[1])

            calls_lock = threading.Lock()
            alpaca_urls: list[str] = []
            yahoo_urls: list[str] = []

            def fake_http_get_json(
                url: str,
                headers: dict[str, str],
                timeout: float = 8.0,
            ) -> Any:
                parsed = urllib.parse.urlsplit(url)
                host = (parsed.hostname or "").lower()
                if host in web._YAHOO_HOSTS:
                    with calls_lock:
                        yahoo_urls.append(url)
                    raise AssertionError(f"Yahoo must NOT be called when ALPACA_SIP succeeds: {url}")
                if host == "data.alpaca.markets":
                    self.assertEqual(
                        headers.get("APCA-API-KEY-ID"),
                        SECRET_CANARIES["APCA_API_KEY_ID"],
                    )
                    self.assertEqual(
                        headers.get("APCA-API-SECRET-KEY"),
                        SECRET_CANARIES["APCA_API_SECRET_KEY"],
                    )
                    with calls_lock:
                        alpaca_urls.append(url)
                    if parsed.path == "/v2/stocks/bars":
                        qs = urllib.parse.parse_qs(parsed.query)
                        self.assertEqual(qs.get("feed"), ["sip"])
                        self.assertEqual(qs.get("adjustment"), ["raw"])
                        self.assertEqual(qs.get("timeframe"), ["1Day"])
                        if qs.get("page_token") == ["sip-page-2"]:
                            return bars_page_2
                        return bars_page_1
                    if parsed.path == "/v1/corporate-actions":
                        return ca_page_1
                raise OSError(f"unexpected host {host} in offline test")

            server.service._http_get_json = fake_http_get_json  # type: ignore[method-assign]
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
            )
            thread.start()
            try:
                st, raw = self._http_get(bound_port, "/api/state")
                self.assertEqual(st, 200)
                body_state = raw.decode("utf-8")
                for sec in SECRET_CANARIES.values():
                    self.assertNotIn(sec, body_state)
                state = json.loads(body_state)
                mkt = state["market_data"]
                self.assertEqual(mkt["source"], "ALPACA_SIP")
                self.assertEqual(mkt["last_bar_date"], "2026-12-01")
                self.assertEqual(mkt["yahoo_cooldown_hosts"], [])
                self.assertEqual(len(yahoo_urls), 0)
                self.assertEqual(len(alpaca_urls), 3)

                st_ser, raw_ser = self._http_get(bound_port, "/api/series?symbol=SGOV&limit=63")
                self.assertEqual(st_ser, 200)
                body_ser = raw_ser.decode("utf-8")
                for sec in SECRET_CANARIES.values():
                    self.assertNotIn(sec, body_ser)
                ser = json.loads(body_ser)
                self.assertEqual(ser["source"], "ALPACA_SIP")
                self.assertEqual(ser["last_date"], "2026-12-01")
                self.assertAlmostEqual(
                    float(ser["dividends"].get("2026-12-01", 0.0)),
                    0.323116,
                    delta=1e-9,
                )

                st_aud, raw_aud = self._http_get(bound_port, "/api/audit")
                self.assertEqual(st_aud, 200)
                body_aud = raw_aud.decode("utf-8")
                for sec in SECRET_CANARIES.values():
                    self.assertNotIn(sec, body_aud)
                audit_lines = body_aud.splitlines()
                sec4_idx = audit_lines.index("4/6 MATRIZ 5 PILARES A1_4P_TSMOM_RP")
                self.assertEqual(
                    audit_lines[sec4_idx + 2],
                    "Data Source    : ALPACA_SIP | LastBar=2026-12-01 | Cooldown429=NONE",
                )

                # Warm 1h RAM cache: /api/state + /api/series + /api/audit make 0 extra HTTP requests
                self.assertEqual(len(alpaca_urls), 3)
                self.assertEqual(len(yahoo_urls), 0)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

            self.assertEqual(self._snapshot_dir(cache_dir), before_snap)

    def test_alpaca_sip_failure_falls_back_to_yahoo_mozilla_then_disk_cache(self) -> None:
        """Full cascade: ALPACA_SIP (fail) -> YAHOO_Q2 (Mozilla/5.0) -> DISK_CACHE (0 disk writes)."""
        web = _import_web()
        with tempfile.TemporaryDirectory(prefix="vortex_sip_cascade_") as tmpdir:
            run_path = pathlib.Path(tmpdir)
            info = _populate_isolated_run_dir(run_path, create_drain_lock=False)
            cache_dir = run_path / "data_cache"
            before_snap = self._snapshot_dir(cache_dir)

            server = web.create_server(run_dir=run_path, port=0, no_network=False)
            server.service._yahoo_seq_pacing_secs = 0.0
            bound_port = int(server.server_address[1])

            payloads_by_sym = {
                sym: _bars_to_yahoo_v8_json(sym, bars)
                for sym, bars in info["bars_by_ticker"].items()
            }
            calls_lock = threading.Lock()
            yahoo_user_agents: list[str] = []
            fail_all_yahoo = False

            def fake_http_get_json(
                url: str,
                headers: dict[str, str],
                timeout: float = 8.0,
            ) -> Any:
                parsed = urllib.parse.urlsplit(url)
                host = (parsed.hostname or "").lower()
                if host == "data.alpaca.markets":
                    raise urllib.error.HTTPError(
                        url,
                        403,
                        f"Forbidden {SECRET_CANARIES['APCA_API_KEY_ID']}",
                        http.client.HTTPMessage(),
                        None,
                    )
                if host in web._YAHOO_HOSTS:
                    with calls_lock:
                        yahoo_user_agents.append(headers.get("User-Agent", ""))
                    if fail_all_yahoo:
                        raise self._make_429_error(url)
                    if host == "query2.finance.yahoo.com":
                        sym = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1]).upper()
                        return payloads_by_sym[sym]
                    raise self._make_429_error(url)
                raise OSError("broker disabled in offline test")

            server.service._http_get_json = fake_http_get_json  # type: ignore[method-assign]
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
            )
            thread.start()
            try:
                # Stage 1: ALPACA_SIP fails -> YAHOO_Q2 succeeds using User-Agent == "Mozilla/5.0"
                st1, raw1 = self._http_get(bound_port, "/api/state")
                self.assertEqual(st1, 200)
                body1 = raw1.decode("utf-8")
                for sec in SECRET_CANARIES.values():
                    self.assertNotIn(sec, body1)
                st1_json = json.loads(body1)
                self.assertEqual(st1_json["market_data"]["source"], "YAHOO_Q2")
                self.assertEqual(st1_json["market_data"]["last_bar_date"], "2026-11-30")
                self.assertEqual(len(yahoo_user_agents), 5)
                self.assertTrue(all(ua == "Mozilla/5.0" for ua in yahoo_user_agents))

                st_aud1, raw_aud1 = self._http_get(bound_port, "/api/audit")
                self.assertEqual(st_aud1, 200)
                aud1 = raw_aud1.decode("utf-8")
                for sec in SECRET_CANARIES.values():
                    self.assertNotIn(sec, aud1)
                self.assertIn(
                    "Data Source    : YAHOO_Q2 | LastBar=2026-11-30 | Cooldown429=NONE",
                    aud1,
                )

                # Stage 2: Clear RAM cache + fail ALPACA_SIP + fail YAHOO_Q2 & Q1 (429) -> DISK_CACHE
                fail_all_yahoo = True
                with server.service._lock:
                    server.service._yahoo_cache.clear()
                st2, raw2 = self._http_get(bound_port, "/api/state")
                self.assertEqual(st2, 200)
                body2 = raw2.decode("utf-8")
                for sec in SECRET_CANARIES.values():
                    self.assertNotIn(sec, body2)
                st2_json = json.loads(body2)
                self.assertEqual(st2_json["market_data"]["source"], "DISK_CACHE")
                self.assertEqual(
                    st2_json["market_data"]["yahoo_cooldown_hosts"],
                    ["query2.finance.yahoo.com", "query1.finance.yahoo.com"],
                )

                st_aud2, raw_aud2 = self._http_get(bound_port, "/api/audit")
                self.assertEqual(st_aud2, 200)
                aud2 = raw_aud2.decode("utf-8")
                for sec in SECRET_CANARIES.values():
                    self.assertNotIn(sec, aud2)
                self.assertIn(
                    "Data Source    : DISK_CACHE | LastBar=2026-11-30 | "
                    "Cooldown429=query2.finance.yahoo.com,query1.finance.yahoo.com",
                    aud2,
                )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

            self.assertEqual(self._snapshot_dir(cache_dir), before_snap)


# ---------------------------------------------------------------------------
# 3. TestAuditJournalFNV1aIntegrity
# ---------------------------------------------------------------------------

class TestAuditJournalFNV1aIntegrity(unittest.TestCase):
    """FNV-1a 64-bit vectors, audit tamper detection, SHA-256, and math parity."""

    def test_fnv1a64_canonical_vectors_match_rust_golden_parity(self) -> None:
        """Verify standard FNV-1a 64-bit vectors matching tests/golden_parity.rs."""
        web = _import_web()
        vectors = [
            (b"", "cbf29ce484222325"),
            (b"a", "af63dc4c8601ec8c"),
            (b"foobar", "85944171f73967e8"),
        ]
        for payload, expected_hex in vectors:
            self.assertEqual(web.fnv1a64_hex(payload), expected_hex)
            self.assertEqual(_independent_fnv1a64_hex(payload), expected_hex)

    def test_audit_journal_valid_and_single_field_tamper_detection(self) -> None:
        """Valid 2-line journal passes; mutating drift_1e8 or details fails immediately."""
        web = _import_web()

        base_e1 = _independent_sign_audit_entry(
            {
                "timestamp_unix": 1790860860,
                "run_id": "run-1",
                "mode": "paper",
                "event": "CYCLE_COMPLETE",
                "date": "2026-10-01",
                "drift_1e8": 0,
                "details": {"n_submitted": 1, "universe": "low-ter"},
            }
        )
        base_e2 = _independent_sign_audit_entry(
            {
                "timestamp_unix": 1793629860,
                "run_id": "run-2",
                "mode": "paper",
                "event": "CYCLE_COMPLETE",
                "date": "2026-11-02",
                "drift_1e8": 0,
                "details": {"n_submitted": 2, "universe": "low-ter"},
            }
        )

        # Verify compute_audit_entry_checksum agrees with independent FNV-1a calculation
        self.assertEqual(web.compute_audit_entry_checksum(base_e1), base_e1["checksum_fnv1a64"])
        self.assertEqual(web.compute_audit_entry_checksum(base_e2), base_e2["checksum_fnv1a64"])

        with tempfile.TemporaryDirectory(prefix="vortex_audit_qa_") as tmpdir:
            audit_path = pathlib.Path(tmpdir) / "audit_ledger.jsonl"

            # Case A: Clean 2-line journal
            audit_path.write_text(
                json.dumps(base_e1, separators=(",", ":"), sort_keys=True)
                + "\n"
                + json.dumps(base_e2, separators=(",", ":"), sort_keys=True)
                + "\n",
                encoding="utf-8",
                newline="\n",
            )
            res_ok = web.verify_audit_journal(audit_path)
            self.assertEqual(res_ok["journal_entries"], 2)
            self.assertIs(res_ok["journal_checksum_ok"], True)
            self.assertEqual(res_ok["corrupt_lines"], 0)
            self.assertEqual(res_ok["errors"], [])

            # Case B: Tamper drift_1e8: 0 -> 1 while keeping original checksum
            tampered_drift = dict(base_e2)
            tampered_drift["drift_1e8"] = 1
            audit_path.write_text(
                json.dumps(base_e1, separators=(",", ":"), sort_keys=True)
                + "\n"
                + json.dumps(tampered_drift, separators=(",", ":"), sort_keys=True)
                + "\n",
                encoding="utf-8",
                newline="\n",
            )
            res_bad_drift = web.verify_audit_journal(audit_path)
            self.assertIs(res_bad_drift["journal_checksum_ok"], False)
            self.assertEqual(res_bad_drift["corrupt_lines"], 1)
            self.assertGreaterEqual(len(res_bad_drift["errors"]), 1)

            # Case C: Tamper a detail value while keeping original checksum
            tampered_detail = json.loads(json.dumps(base_e1))
            tampered_detail["details"]["n_submitted"] = 99
            audit_path.write_text(
                json.dumps(tampered_detail, separators=(",", ":"), sort_keys=True)
                + "\n"
                + json.dumps(base_e2, separators=(",", ":"), sort_keys=True)
                + "\n",
                encoding="utf-8",
                newline="\n",
            )
            res_bad_detail = web.verify_audit_journal(audit_path)
            self.assertIs(res_bad_detail["journal_checksum_ok"], False)
            self.assertEqual(res_bad_detail["corrupt_lines"], 1)
            self.assertGreaterEqual(len(res_bad_detail["errors"]), 1)

            # Case D: Malformed JSON line appended
            audit_path.write_text(
                json.dumps(base_e1, separators=(",", ":"), sort_keys=True)
                + "\n{corrupt-json-line\n",
                encoding="utf-8",
                newline="\n",
            )
            res_bad_json = web.verify_audit_journal(audit_path)
            self.assertIs(res_bad_json["journal_checksum_ok"], False)
            self.assertGreaterEqual(res_bad_json["corrupt_lines"], 1)

    def test_sha256_file_and_exported_constants(self) -> None:
        """Verify sha256_file matches hashlib and required module constants exist."""
        web = _import_web()
        self.assertEqual(web.SCALE_1E8, 100_000_000)
        self.assertIn("low-ter", web.UNIVERSES)
        self.assertIn("classic", web.UNIVERSES)
        self.assertGreaterEqual(len(web.FORBIDDEN_PTP_TICKERS), 20)
        self.assertIn("DBC", web.FORBIDDEN_PTP_TICKERS)
        self.assertIn("UUP", web.FORBIDDEN_PTP_TICKERS)

        with tempfile.TemporaryDirectory(prefix="vortex_sha_qa_") as tmpdir:
            sample = pathlib.Path(tmpdir) / "binary.bin"
            payload = b"VORTEX-MACRO-M2B-SHA256-QA-PAYLOAD"
            sample.write_bytes(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()
            self.assertEqual(web.sha256_file(sample), expected_sha)
            self.assertIsNone(web.sha256_file(pathlib.Path(tmpdir) / "nonexistent.bin"))

    def test_math_parity_between_web_observatory_and_phase1a_backtest_engine(self) -> None:
        """P_TR and Yang-Zhang (63d) in web/vortex_macro_web.py must match lab/backtest_engine.py (< 1e-12)."""
        web = _import_web()
        lab = _import_lab_engine()

        # 1. Synthetic 90-day series with 2:1 split and $1.75 dividend @ 15% WHT
        dates = _make_weekdays_ending(dt.date(2026, 6, 30), 90)
        bars = _generate_synthetic_bars(
            dates, start_price=120.0, daily_drift=0.0005, daily_vol=0.012, seed=4242
        )
        # Apply a raw 2:1 split on index 40 (halve raw prices from idx 40 onward)
        for idx in range(40, len(bars)):
            for fld in ("open", "high", "low", "close"):
                bars[idx][fld] = round(bars[idx][fld] * 0.5, 6)
        splits = {dates[40]: (2.0, 1.0)}
        dividends = {dates[55]: 1.75}

        web_ptr = web.compute_causal_total_return(bars, dividends, splits, wht_rate=0.15)
        lab_ptr = lab.compute_causal_total_return(bars, dividends, splits, wht_rate=0.15)
        self.assertEqual(len(web_ptr), len(lab_ptr))
        for i, (wp, lp) in enumerate(zip(web_ptr, lab_ptr)):
            self.assertAlmostEqual(wp, lp, delta=1e-12, msg=f"P_TR mismatch at idx={i}")

        web_yz = web.compute_yang_zhang_components(
            bars, dividends, splits, 0.15, end_idx=89, window=63, vol_floor=0.05
        )
        lab_yz = lab.compute_yang_zhang_components(
            bars, dividends, splits, 0.15, end_idx=89, window=63, vol_floor=0.05
        )
        self.assertEqual(web_yz["n"], lab_yz["n"])
        for key in (
            "k",
            "sigma_o2",
            "sigma_c2",
            "sigma_rs2",
            "sigma_yz_daily2",
            "sigma_yz_annual_raw",
            "sigma_yz_annual",
        ):
            self.assertAlmostEqual(
                web_yz[key], lab_yz[key], delta=1e-12, msg=f"YZ component {key!r} mismatch"
            )

        web_yz_ser = web.compute_yang_zhang_series(
            bars, dividends, splits, 0.15, window=63, vol_floor=0.05
        )
        lab_yz_ser = lab.compute_yang_zhang_series(
            bars, dividends, splits, 0.15, window=63, vol_floor=0.05
        )
        self.assertEqual(len(web_yz_ser), len(lab_yz_ser))
        for i, (wy, ly) in enumerate(zip(web_yz_ser, lab_yz_ser)):
            if ly is None:
                self.assertIsNone(wy, msg=f"YZ warmup None mismatch at idx={i}")
            else:
                self.assertIsNotNone(wy)
                self.assertAlmostEqual(wy, ly, delta=1e-12, msg=f"YZ series mismatch at idx={i}")

        # 2. Cross-check against Golden Vectors V1 Suite 1 & Suite 2 if present
        gv_path = REPO_ROOT / "tests" / "golden_vectors_v1.json"
        if gv_path.is_file():
            gv = json.loads(gv_path.read_text(encoding="utf-8"))
            s1 = gv["suite_1_causal_total_return"]
            s1_splits = {k: (float(v[0]), float(v[1])) for k, v in s1["splits"].items()}
            s1_divs = {k: float(v) for k, v in s1["dividends"].items()}
            got_s1 = web.compute_causal_total_return(
                s1["bars"], s1_divs, s1_splits, float(s1["wht_rate"])
            )
            for i, (g, e) in enumerate(zip(got_s1, s1["p_tr_series"])):
                self.assertAlmostEqual(g, e, delta=1e-12, msg=f"Golden S1[{i}] web mismatch")

            for win_name, case in gv["suite_2_yang_zhang"].items():
                c_splits = {k: (float(v[0]), float(v[1])) for k, v in case.get("splits", {}).items()}
                c_divs = {k: float(v) for k, v in case.get("dividends", {}).items()}
                got_s2 = web.compute_yang_zhang_components(
                    case["bars"],
                    c_divs,
                    c_splits,
                    float(case["wht_rate"]),
                    end_idx=len(case["bars"]) - 1,
                    window=int(case["window"]),
                    vol_floor=float(case["vol_floor"]),
                )
                self.assertAlmostEqual(
                    got_s2["sigma_yz_annual"],
                    case["expected"]["sigma_yz_annual"],
                    delta=1e-12,
                    msg=f"Golden S2.{win_name} web mismatch",
                )

    def test_parse_unadjusted_series_and_tsmom_rp_signals_contract(self) -> None:
        """Verify Yahoo v8 parsing and TSMOM-RP closed-form signal parity."""
        web = _import_web()
        dates = _make_weekdays_ending(dt.date(2026, 11, 30), 260)
        bars = _generate_synthetic_bars(
            dates, start_price=100.0, daily_drift=0.0008, daily_vol=0.009, seed=99
        )
        raw_yahoo = _bars_to_yahoo_v8_json("VOO", bars)
        parsed = web.parse_unadjusted_series(raw_yahoo, "VOO")
        self.assertEqual(len(parsed["bars"]), 260)
        self.assertAlmostEqual(parsed["bars"][-1]["close"], bars[-1]["close"], delta=1e-6)

        # Reject non-1d granularity
        bad_yahoo = json.loads(json.dumps(raw_yahoo))
        bad_yahoo["chart"]["result"][0]["meta"]["dataGranularity"] = "1wk"
        with self.assertRaises(Exception):
            web.parse_unadjusted_series(bad_yahoo, "VOO")

        # Verify compute_tsmom_rp_signals on exact known returns
        def _ptr_with_returns(r21: float, r63: float, r252: float) -> list[float]:
            arr = [100.0] * 253
            arr[252] = 100.0
            arr[252 - 21] = 100.0 / (1.0 + r21)
            arr[252 - 63] = 100.0 / (1.0 + r63)
            arr[0] = 100.0 / (1.0 + r252)
            return arr

        ptr_map = {
            "VOO": _ptr_with_returns(0.08, 0.16, 0.35),
            "TLT": _ptr_with_returns(-0.03, -0.06, -0.10),
            "GLDM": _ptr_with_returns(0.02, 0.04, 0.10),
            "IBIT": _ptr_with_returns(0.20, 0.45, 1.10),
            "SGOV": _ptr_with_returns(0.004, 0.012, 0.048),
        }
        yz_map = {"VOO": 0.12, "TLT": 0.14, "GLDM": 0.18, "IBIT": 0.30}
        sig = web.compute_tsmom_rp_signals(
            ["VOO", "TLT", "GLDM", "IBIT"],
            "SGOV",
            ptr_map,
            yz_map,
            eval_idx=252,
        )
        risky_w = sig["risky_weights"]
        cash_w = sig["cash_weight"]
        self.assertAlmostEqual(risky_w["VOO"], 0.35, delta=1e-12)
        self.assertAlmostEqual(risky_w["TLT"], 0.0, delta=1e-12)
        self.assertAlmostEqual(risky_w["IBIT"], 0.20, delta=1e-12)
        self.assertGreater(risky_w["GLDM"], 0.0)
        self.assertLess(risky_w["GLDM"], 0.35)
        self.assertAlmostEqual(sum(risky_w.values()) + cash_w, 1.0, delta=1e-12)


# ---------------------------------------------------------------------------
# 4. TestLinuxTokioInstallerAndRepoHygiene
# ---------------------------------------------------------------------------

class TestLinuxTokioInstallerAndRepoHygiene(unittest.TestCase):
    """Verify Tokio installer syntax, hardening, ZERO-TOUCH isolation, and UTF-8/LF hygiene."""

    def test_phase2_files_utf8_no_bom_pure_lf(self) -> None:
        """All Phase 2 files must be strict UTF-8 (no BOM) with pure LF (zero CR)."""
        phase2_files = [
            REPO_ROOT / "web" / "vortex_macro_web.py",
            REPO_ROOT / "deploy" / "install_tokio_macro.sh",
            REPO_ROOT / "tests" / "test_web_observatory.py",
            REPO_ROOT / "DOCS" / "PHASE_2_WEB_AND_TOKIO_DEPLOY.md",
            REPO_ROOT / "DOCS" / "INDEX.md",
        ]
        violations: list[str] = []
        for path in phase2_files:
            rel = path.relative_to(REPO_ROOT)
            if not path.is_file():
                violations.append(f"{rel}: file does not exist")
                continue
            raw = path.read_bytes()
            if raw.startswith(b"\xef\xbb\xbf"):
                violations.append(f"{rel}: contains UTF-8 BOM")
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                violations.append(f"{rel}: invalid UTF-8 ({exc})")
            if b"\r\n" in raw:
                violations.append(f"{rel}: contains CRLF (\\r\\n)")
            elif b"\r" in raw:
                violations.append(f"{rel}: contains bare CR (\\r)")

        self.assertEqual(
            violations,
            [],
            msg="Phase 2 UTF-8 / LF hygiene violations:\n  " + "\n  ".join(violations),
        )

    def test_installer_bash_syntax_when_bash_available(self) -> None:
        """Run `bash -n deploy/install_tokio_macro.sh` whenever bash is installed."""
        self.assertTrue(INSTALLER_PATH.is_file(), f"Missing installer: {INSTALLER_PATH}")
        bash_exe = _find_working_bash()
        if bash_exe is None:
            self.skipTest("No working bash executable available on PATH or Git Bash")

        proc = subprocess.run(
            [bash_exe, "-n", str(INSTALLER_PATH)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"`{bash_exe} -n deploy/install_tokio_macro.sh` failed:\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )

    def test_installer_required_structure_hardening_and_vmacro_cli(self) -> None:
        """Installer must include strict bash flags, systemd hardening, port 8791, and vmacro CLI."""
        self.assertTrue(INSTALLER_PATH.is_file(), f"Missing installer: {INSTALLER_PATH}")
        text = INSTALLER_PATH.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertGreater(len(lines), 20)
        self.assertEqual(lines[0], "#!/usr/bin/env bash", "Installer shebang must be #!/usr/bin/env bash")

        required_tokens = [
            "set -euo pipefail",
            "/home/ubuntu/vortex-macro-m2b",
            "vortex-macro-m2b.service",
            "vortex-macro-m2b.timer",
            "vortex-macro-web.service",
            "/usr/local/bin/vmacro",
            'DEFAULT_WEB_PORT="8791"',
            "--port 8791",
            "--reconcile-pending",
            "User=ubuntu",
            "MemoryMax=128M",
            "Nice=19",
            "IOSchedulingClass=best-effort",
            "IOSchedulingPriority=7",
            "NoNewPrivileges=true",
            "PrivateTmp=true",
            "--verify-golden",
            "health",
            "dry-run",
            "reconcile",
            "verify-golden",
            "timer",
            "logs",
            "web-status",
            "audit",
            "ledger",
            "force-paper",
        ]
        missing = [tok for tok in required_tokens if tok not in text]
        self.assertEqual(
            missing,
            [],
            msg=f"deploy/install_tokio_macro.sh missing required tokens: {missing}",
        )

    def test_installer_zero_touch_isolation_from_existing_tokio_services(self) -> None:
        """Installer must NEVER touch existing Tokio directories, ports 8787-8790, or spot/web services."""
        self.assertTrue(INSTALLER_PATH.is_file(), f"Missing installer: {INSTALLER_PATH}")
        text = INSTALLER_PATH.read_text(encoding="utf-8")

        # 1. Zero references to forbidden sibling directories
        for forbidden_dir in ("/home/ubuntu/vortex-m2b-spot", "/home/ubuntu/vortex-rs"):
            self.assertNotIn(
                forbidden_dir,
                text,
                msg=f"ZERO-TOUCH violation: installer references forbidden path {forbidden_dir!r}",
            )

        # 2. Zero references to reserved sibling ports 8787, 8788, 8789, 8790
        port_hits = re.findall(r"(?<!\d)(8787|8788|8789|8790)(?!\d)", text)
        self.assertEqual(
            port_hits,
            [],
            msg=f"ZERO-TOUCH violation: installer references reserved sibling ports {port_hits}",
        )

        # 3. Any non-comment line mentioning vortex-m2b-spot or vortex-m2b-web must be strictly read-only
        destructive_patterns = [
            r"\bstop\b",
            r"\bdisable\b",
            r"\brestart\b",
            r"\breload\b",
            r"\bmask\b",
            r"\brm\b",
            r"\bmv\b",
            r"\bcp\b",
            r"\bsed\b",
            r"\bchmod\b",
            r"\bchown\b",
            r"\bkill\b",
            r"\bpkill\b",
            r"\btruncate\b",
            r"\bunlink\b",
        ]
        destructive_re = re.compile("|".join(destructive_patterns))

        violations: list[str] = []
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if "vortex-m2b-spot" in stripped or "vortex-m2b-web" in stripped:
                if destructive_re.search(stripped):
                    violations.append(f"line {lineno}: destructive op on sibling service: {stripped}")
                elif "systemctl" in stripped and "is-active" not in stripped:
                    violations.append(
                        f"line {lineno}: non-read-only systemctl call on sibling service: {stripped}"
                    )

        self.assertEqual(
            violations,
            [],
            msg="ZERO-TOUCH isolation violations in deploy/install_tokio_macro.sh:\n  "
            + "\n  ".join(violations),
        )


if __name__ == "__main__":
    unittest.main()
