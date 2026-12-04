#!/usr/bin/env python3
"""VORTEX-MACRO-M2B Read-Only Institutional Web Observatory (100% Python stdlib).

Standalone read-only monitoring server bound strictly to 127.0.0.1 (default port 8791).
Implements exact causal market math parity with the Rust execution engine and Phase 1A
research lab without importing `lab.*` so it runs standalone on Tokio Linux.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Iterable
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------------------
# Frozen Institutional Constants (exact parity with Rust domain & Phase 1A)
# ---------------------------------------------------------------------------

SCALE_1E8: int = 100_000_000
ANNUAL_TRADING_DAYS: int = 252
YZ_WINDOW: int = 63
YZ_FLOOR: float = 0.05
STRATEGY_HORIZONS: tuple[int, ...] = (21, 63, 252)
STRATEGY_HORIZON_WEIGHTS: tuple[float, ...] = (0.25, 0.35, 0.40)
SIGMA_TGT: float = 0.14
PHI: float = 1.0
W_MAX_CORE: float = 0.35
W_MAX_IBIT: float = 0.20
DEFAULT_WHT: float = 0.15
REQUIRED_BURN_IN_DAYS: int = 30

UNIVERSES: dict[str, dict[str, Any]] = {
    "low-ter": {"risky": ("VOO", "TLT", "GLDM", "IBIT"), "cash": "SGOV"},
    "classic": {"risky": ("SPY", "TLT", "GLD", "IBIT"), "cash": "BIL"},
}

FORBIDDEN_PTP_TICKERS: frozenset[str] = frozenset(
    {
        "DBC",
        "UUP",
        "USO",
        "UNG",
        "DBA",
        "DBB",
        "DBE",
        "DBP",
        "DBO",
        "GSG",
        "USL",
        "UCO",
        "SCO",
        "BOIL",
        "KOLD",
        "UVXY",
        "SVXY",
        "VIXY",
        "VIXM",
        "UDN",
    }
)

ALL_ALLOWED_TICKERS: frozenset[str] = frozenset(
    t
    for spec in UNIVERSES.values()
    for t in (*spec["risky"], spec["cash"])
)

FNV1A64_OFFSET_BASIS: int = 0xCBF29CE484222325
FNV1A64_PRIME: int = 0x0100000001B3
FNV1A64_MASK: int = 0xFFFFFFFFFFFFFFFF

_NY_FIXED_TZ = timezone(timedelta(hours=-5))
_YAHOO_HOSTS: tuple[str, ...] = (
    "query2.finance.yahoo.com",
    "query1.finance.yahoo.com",
)
_USER_AGENT: str = "Mozilla/5.0"
_ALLOWED_ALPACA_HOSTS: frozenset[str] = frozenset(
    {"paper-api.alpaca.markets", "api.alpaca.markets"}
)
_ALLOWED_ALPACA_DATA_HOSTS: frozenset[str] = frozenset({"data.alpaca.markets"})
DEFAULT_ALPACA_DATA_BASE_URL: str = "https://data.alpaca.markets"
ALPACA_HISTORY_LOOKBACK_DAYS: int = 900
ALPACA_SIP_DELAY_MINUTES: int = 20
ALPACA_CORP_ACTIONS_LOOKAHEAD_DAYS: int = 30
ALPACA_MAX_PAGINATION_PAGES: int = 64
_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdefABCDEF")
_REQUIRED_AUDIT_FIELDS: tuple[str, ...] = (
    "timestamp_unix",
    "run_id",
    "mode",
    "event",
    "date",
    "drift_1e8",
    "details",
    "checksum_fnv1a64",
)
_SECRET_KEY_TOKENS: tuple[str, ...] = ("KEY", "SECRET", "TOKEN", "PASS")
_EXPLICIT_SECRET_KEYS: tuple[str, ...] = (
    "APCA_API_KEY_ID",
    "APCA_API_SECRET_KEY",
    "TELEGRAM_TOKEN",
    "TELEGRAM_BOT_TOKEN",
)
_DEC_SCALE = Decimal(SCALE_1E8)
_DEC_ONE = Decimal("1")

ALPACA_CACHE_TTL_SECS: float = 30.0
YAHOO_CACHE_TTL_SECS: float = 3600.0
YAHOO_429_COOLDOWN_SECS: float = 1800.0
YAHOO_SEQ_PACING_SECS: float = 0.4
DISK_CACHE_SOFT_MAX_AGE_SECS: float = 6.0 * 3600.0


# ---------------------------------------------------------------------------
# Pure Crypto, Checksum, Redaction & Fixed-Point Helpers
# ---------------------------------------------------------------------------


def fnv1a64_hex(data: bytes) -> str:
    """Compute 16-character lowercase hex FNV-1a 64-bit checksum (Rust parity)."""
    h = FNV1A64_OFFSET_BASIS
    for b in data:
        h ^= b
        h = (h * FNV1A64_PRIME) & FNV1A64_MASK
    return f"{h:016x}"


def compute_audit_entry_checksum(entry: dict[str, Any]) -> str:
    """Compute canonical FNV-1a 64-bit hex checksum matching Rust AuditLedgerEntry."""
    details_json = json.dumps(
        entry.get("details"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    canonical = (
        f"{entry['timestamp_unix']}|{entry['run_id']}|{entry['mode']}|"
        f"{entry['event']}|{entry['date']}|{entry['drift_1e8']}|{details_json}"
    )
    return fnv1a64_hex(canonical.encode("utf-8"))


def verify_audit_journal(audit_path: Path | str) -> dict[str, Any]:
    """Verify every JSONL entry in audit_ledger.jsonl against FNV-1a 64-bit checksums."""
    path = Path(audit_path)
    if not path.exists():
        return {
            "entries": [],
            "journal_entries": 0,
            "journal_checksum_ok": True,
            "corrupt_lines": 0,
            "errors": [],
        }

    entries: list[dict[str, Any]] = []
    errors: list[str] = []
    corrupt_lines = 0
    total_non_empty = 0

    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {
            "entries": [],
            "journal_entries": 0,
            "journal_checksum_ok": False,
            "corrupt_lines": 1,
            "errors": [f"failed to read audit journal: {exc}"],
        }

    for lineno, raw_line in enumerate(raw_text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        total_non_empty += 1
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            corrupt_lines += 1
            errors.append(f"line {lineno}: invalid JSON ({exc.msg})")
            continue

        if not isinstance(parsed, dict):
            corrupt_lines += 1
            errors.append(f"line {lineno}: entry is not a JSON object")
            continue

        missing = [k for k in _REQUIRED_AUDIT_FIELDS if k not in parsed]
        if missing:
            corrupt_lines += 1
            errors.append(
                f"line {lineno}: missing required fields ({', '.join(missing)})"
            )
            tagged = dict(parsed)
            tagged["checksum_ok"] = False
            entries.append(tagged)
            continue

        stored = parsed.get("checksum_fnv1a64")
        if (
            not isinstance(stored, str)
            or len(stored) != 16
            or not all(c in _HEX_CHARS for c in stored)
        ):
            corrupt_lines += 1
            errors.append(f"line {lineno}: malformed checksum_fnv1a64 field")
            tagged = dict(parsed)
            tagged["checksum_ok"] = False
            entries.append(tagged)
            continue

        try:
            expected = compute_audit_entry_checksum(parsed)
        except (KeyError, TypeError, ValueError) as exc:
            corrupt_lines += 1
            errors.append(f"line {lineno}: checksum computation error ({exc})")
            tagged = dict(parsed)
            tagged["checksum_ok"] = False
            entries.append(tagged)
            continue

        ok = stored.lower() == expected.lower()
        if not ok:
            corrupt_lines += 1
            errors.append(
                f"line {lineno}: FNV-1a mismatch (stored={stored.lower()}, expected={expected})"
            )
        tagged = dict(parsed)
        tagged["checksum_ok"] = ok
        entries.append(tagged)

    return {
        "entries": entries,
        "journal_entries": total_non_empty,
        "journal_checksum_ok": corrupt_lines == 0,
        "corrupt_lines": corrupt_lines,
        "errors": errors,
    }


def sha256_file(path: Path | str) -> str | None:
    """Compute streaming lowercase 64-char SHA-256 hex digest for a file, or None."""
    p = Path(path)
    if not p.is_file():
        return None
    h = hashlib.sha256()
    try:
        with p.open("rb") as fh:
            while True:
                chunk = fh.read(65_536)
                if not chunk:
                    break
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def redact_secrets(text: str, secrets: Iterable[str]) -> str:
    """Replace all secret values (len >= 4) in text with [REDACTED]."""
    if not text:
        return text
    unique = sorted(
        {s for s in secrets if isinstance(s, str) and len(s) >= 4},
        key=len,
        reverse=True,
    )
    out = text
    for secret in unique:
        if secret in out:
            out = out.replace(secret, "[REDACTED]")
    return out


def sanitize_value(value: Any, secrets: Iterable[str]) -> Any:
    """Recursively redact secrets from strings inside JSON-serializable payloads."""
    secret_list = sorted(
        {s for s in secrets if isinstance(s, str) and len(s) >= 4},
        key=len,
        reverse=True,
    )
    if not secret_list:
        return value

    def _walk(obj: Any) -> Any:
        if isinstance(obj, str):
            out = obj
            for sec in secret_list:
                if sec in out:
                    out = out.replace(sec, "[REDACTED]")
            return out
        if isinstance(obj, list):
            return [_walk(v) for v in obj]
        if isinstance(obj, tuple):
            return [_walk(v) for v in obj]
        if isinstance(obj, dict):
            return {k: _walk(v) for k, v in obj.items()}
        return obj

    return _walk(value)


def _to_1e8(value: float | int | Decimal | str) -> int:
    if isinstance(value, bool):
        raise TypeError("Boolean cannot be converted to SCALE_1E8")
    if isinstance(value, int):
        return value * SCALE_1E8
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"Non-finite float cannot be converted to SCALE_1E8: {value!r}")
    dec = Decimal(str(value)) * _DEC_SCALE
    return int(dec.quantize(_DEC_ONE, rounding=ROUND_HALF_EVEN))


def _from_1e8(value_1e8: int) -> float:
    return value_1e8 / SCALE_1E8


# ---------------------------------------------------------------------------
# Causal Market Data Parsing, Total Return, Yang-Zhang & TSMOM-RP Strategy
# (100% standalone parity with lab/fetch_market_data.py, lab/backtest_engine.py,
#  and src/domain/strategy.rs)
# ---------------------------------------------------------------------------


def _validate_no_ptp(tickers: Iterable[str | None] | str) -> None:
    items = [tickers] if isinstance(tickers, str) else list(tickers)
    violators = sorted(
        {
            t.upper().strip()
            for t in items
            if t is not None and t.upper().strip() in FORBIDDEN_PTP_TICKERS
        }
    )
    if violators:
        raise ValueError(
            f"Forbidden PTP (IRS Sec. 1446(f)) ticker(s) blocked: {', '.join(violators)}"
        )


def _ts_to_date_str(ts: int | float, ticker: str) -> str:
    tz = timezone.utc if ticker.upper().strip() == "BTC-USD" else _NY_FIXED_TZ
    return datetime.fromtimestamp(int(ts), tz=tz).strftime("%Y-%m-%d")


def _extract_chart_result(raw_json: dict[str, Any], ticker: str) -> dict[str, Any]:
    chart = raw_json.get("chart")
    if not isinstance(chart, dict):
        raise ValueError(f"{ticker}: malformed Yahoo Finance payload (missing 'chart')")
    if chart.get("error"):
        raise ValueError(f"{ticker}: Yahoo Finance API error: {chart['error']}")
    results = chart.get("result")
    if not results or not isinstance(results, list):
        raise ValueError(f"{ticker}: empty Yahoo Finance chart result")
    result = results[0]
    granularity = result.get("meta", {}).get("dataGranularity")
    if granularity != "1d":
        raise ValueError(
            f"{ticker}: expected dataGranularity=='1d', got {granularity!r}"
        )
    return result


def _clean_split_ratio_val(val: float | int) -> int | float:
    fval = float(val)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"Invalid split ratio component: {val!r}")
    if fval.is_integer():
        return int(fval)
    return fval


def parse_unadjusted_series(raw_json: dict[str, Any], ticker: str) -> dict[str, Any]:
    """Parse Yahoo v8 chart JSON into true raw unadjusted daily bars, dividends, splits."""
    result = _extract_chart_result(raw_json, ticker)
    timestamps = result.get("timestamp") or []
    indicators = result.get("indicators") or {}
    quotes = indicators.get("quote") or [{}]
    quote = quotes[0] if quotes else {}

    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    volumes = quote.get("volume") or []

    raw_invalid_count = 0
    bars_by_date: dict[str, dict[str, Any]] = {}

    for i, ts in enumerate(timestamps):
        o = opens[i] if i < len(opens) else None
        h = highs[i] if i < len(highs) else None
        lo = lows[i] if i < len(lows) else None
        c = closes[i] if i < len(closes) else None
        v = volumes[i] if i < len(volumes) else 0

        if ts is None or o is None or h is None or lo is None or c is None:
            raw_invalid_count += 1
            continue

        fo, fh, fl, fc = float(o), float(h), float(lo), float(c)
        if not (
            math.isfinite(fo)
            and math.isfinite(fh)
            and math.isfinite(fl)
            and math.isfinite(fc)
            and fo > 0.0
            and fh > 0.0
            and fl > 0.0
            and fc > 0.0
        ):
            raw_invalid_count += 1
            continue

        if v is None or not math.isfinite(float(v)) or float(v) < 0.0:
            vol = 0
        else:
            vol = int(round(float(v)))

        date_str = _ts_to_date_str(ts, ticker)
        bars_by_date[date_str] = {
            "date": date_str,
            "open": fo,
            "high": fh,
            "low": fl,
            "close": fc,
            "volume": vol,
        }

    bars = [bars_by_date[d] for d in sorted(bars_by_date.keys())]

    events = result.get("events") or {}
    raw_divs = events.get("dividends") or {}
    raw_splits = events.get("splits") or {}

    dividends: dict[str, float] = {}
    for item in raw_divs.values():
        if not isinstance(item, dict):
            continue
        amt = item.get("amount")
        ev_ts = item.get("date")
        if amt is None or ev_ts is None:
            continue
        famt = float(amt)
        if not math.isfinite(famt) or famt <= 0.0:
            continue
        div_date = _ts_to_date_str(ev_ts, ticker)
        dividends[div_date] = dividends.get(div_date, 0.0) + famt

    splits: dict[str, tuple[int | float, int | float]] = {}
    for item in raw_splits.values():
        if not isinstance(item, dict):
            continue
        ev_ts = item.get("date")
        num = item.get("numerator")
        den = item.get("denominator")
        if ev_ts is None or num is None or den is None:
            continue
        c_num = _clean_split_ratio_val(num)
        c_den = _clean_split_ratio_val(den)
        split_date = _ts_to_date_str(ev_ts, ticker)
        splits[split_date] = (c_num, c_den)

    # Reverse Yahoo Finance retroactive split adjustments strictly prior to split_date
    for split_date in sorted(splits.keys()):
        num, den = splits[split_date]
        kappa = float(num) / float(den)
        for bar in bars:
            if bar["date"] < split_date:
                bar["open"] *= kappa
                bar["high"] *= kappa
                bar["low"] *= kappa
                bar["close"] *= kappa
                if bar["volume"] > 0:
                    bar["volume"] = int(round(bar["volume"] / kappa))
        for div_date in list(dividends.keys()):
            if div_date < split_date:
                dividends[div_date] *= kappa

    ohlc_clamped_count = 0
    for bar in bars:
        clamped_high = max(bar["high"], bar["open"], bar["close"])
        clamped_low = min(bar["low"], bar["open"], bar["close"])
        if clamped_high != bar["high"] or clamped_low != bar["low"]:
            ohlc_clamped_count += 1
            bar["high"] = clamped_high
            bar["low"] = clamped_low

        if not (
            math.isfinite(bar["open"])
            and math.isfinite(bar["high"])
            and math.isfinite(bar["low"])
            and math.isfinite(bar["close"])
            and bar["low"] > 0.0
            and bar["low"] <= bar["open"] <= bar["high"]
            and bar["low"] <= bar["close"] <= bar["high"]
        ):
            raise ValueError(f"{ticker}: invalid clean bar on {bar['date']}: {bar}")

    return {
        "ticker": ticker,
        "bars": bars,
        "dividends": dict(sorted(dividends.items())),
        "splits": dict(sorted(splits.items())),
        "raw_invalid_count": raw_invalid_count,
        "ohlc_clamped_count": ohlc_clamped_count,
    }


def _parse_alpaca_iso_prefix(raw: Any, symbol: str, field_name: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{symbol}: missing or non-string {field_name}: {raw!r}")
    s = raw.strip()
    if len(s) < 10:
        raise ValueError(f"{symbol}: short {field_name} date string: {s!r}")
    d_str = s[:10]
    date.fromisoformat(d_str)
    return d_str


def parse_alpaca_batched_series(
    symbols: Iterable[str],
    bars_pages: list[dict[str, Any]],
    corp_action_pages: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Parse batched Alpaca /v2/stocks/bars (adjustment=raw, feed=sip) & /v1/corporate-actions."""
    sym_list: list[str] = []
    seen_syms: set[str] = set()
    for raw_sym in symbols:
        if isinstance(raw_sym, str):
            clean = raw_sym.strip().upper()
            if clean and clean not in seen_syms:
                seen_syms.add(clean)
                sym_list.append(clean)
    _validate_no_ptp(sym_list)

    bars_by_sym: dict[str, list[dict[str, Any]]] = {sym: [] for sym in sym_list}
    prev_date_by_sym: dict[str, str] = {}
    clamped_by_sym: dict[str, int] = {sym: 0 for sym in sym_list}
    divs_by_sym: dict[str, dict[str, float]] = {sym: {} for sym in sym_list}
    splits_by_sym: dict[str, dict[str, tuple[int | float, int | float]]] = {
        sym: {} for sym in sym_list
    }

    for page in bars_pages:
        if not isinstance(page, dict) or not isinstance(page.get("bars"), dict):
            raise ValueError("malformed Alpaca bars payload (missing 'bars' dict)")
        bars_map: dict[str, Any] = page["bars"]
        for raw_key, raw_arr in bars_map.items():
            sym = str(raw_key).strip().upper()
            if sym not in bars_by_sym or raw_arr is None:
                continue
            if not isinstance(raw_arr, list):
                raise ValueError(f"{sym}: Alpaca bars entry must be a list")
            for item in raw_arr:
                if not isinstance(item, dict):
                    raise ValueError(f"{sym}: Alpaca bar item must be an object")
                date_str = _parse_alpaca_iso_prefix(item.get("t"), sym, "bar.t")
                prev_date = prev_date_by_sym.get(sym)
                if prev_date is not None and date_str <= prev_date:
                    raise ValueError(
                        f"{sym}: Alpaca bars duplicate or out-of-order date '{date_str}' after '{prev_date}'"
                    )
                prev_date_by_sym[sym] = date_str

                o = item.get("o")
                h = item.get("h")
                lo = item.get("l")
                c = item.get("c")
                v = item.get("v", 0)
                if o is None or h is None or lo is None or c is None:
                    raise ValueError(f"{sym}: missing OHLC field on {date_str}")
                fo, fh, fl, fc = float(o), float(h), float(lo), float(c)
                if not (
                    math.isfinite(fo)
                    and math.isfinite(fh)
                    and math.isfinite(fl)
                    and math.isfinite(fc)
                    and fo > 0.0
                    and fh > 0.0
                    and fl > 0.0
                    and fc > 0.0
                ):
                    raise ValueError(f"{sym}: non-finite or non-positive OHLC on {date_str}")

                clamped_high = max(fh, fo, fc)
                clamped_low = min(fl, fo, fc)
                if clamped_high != fh or clamped_low != fl:
                    clamped_by_sym[sym] += 1

                if not (
                    clamped_low > 0.0
                    and clamped_low <= fo <= clamped_high
                    and clamped_low <= fc <= clamped_high
                ):
                    raise ValueError(f"{sym}: invalid clean bar on {date_str}")

                if v is None or not math.isfinite(float(v)) or float(v) < 0.0:
                    vol = 0
                else:
                    vol = int(round(float(v)))

                bars_by_sym[sym].append(
                    {
                        "date": date_str,
                        "open": fo,
                        "high": clamped_high,
                        "low": clamped_low,
                        "close": fc,
                        "volume": vol,
                    }
                )

    seen_action_ids: set[str] = set()
    for page in corp_action_pages:
        if not isinstance(page, dict) or "corporate_actions" not in page:
            raise ValueError(
                "malformed Alpaca corporate-actions payload (missing 'corporate_actions')"
            )
        ca_obj = page.get("corporate_actions")
        if ca_obj is None:
            continue
        if not isinstance(ca_obj, dict):
            raise ValueError("malformed Alpaca corporate-actions payload ('corporate_actions' not dict)")

        raw_divs = ca_obj.get("cash_dividends")
        if raw_divs is not None:
            if not isinstance(raw_divs, list):
                raise ValueError("Alpaca cash_dividends must be a list")
            for item in raw_divs:
                if not isinstance(item, dict):
                    raise ValueError("Alpaca cash_dividend entry must be an object")
                sym = str(item.get("symbol") or "").strip().upper()
                if sym not in divs_by_sym:
                    continue
                act_id = item.get("id")
                if isinstance(act_id, str) and act_id.strip():
                    clean_id = act_id.strip()
                    if clean_id in seen_action_ids:
                        continue
                    seen_action_ids.add(clean_id)
                ex_date = _parse_alpaca_iso_prefix(item.get("ex_date"), sym, "cash_dividend.ex_date")
                rate = item.get("rate")
                if rate is None:
                    raise ValueError(f"{sym}: Alpaca cash_dividend on {ex_date} missing rate")
                frate = float(rate)
                if not math.isfinite(frate) or frate < 0.0:
                    raise ValueError(f"{sym}: invalid Alpaca dividend rate {frate} on {ex_date}")
                if frate > 0.0:
                    divs_by_sym[sym][ex_date] = divs_by_sym[sym].get(ex_date, 0.0) + frate

        for split_key in ("forward_splits", "reverse_splits"):
            raw_splits = ca_obj.get(split_key)
            if raw_splits is None:
                continue
            if not isinstance(raw_splits, list):
                raise ValueError(f"Alpaca {split_key} must be a list")
            for item in raw_splits:
                if not isinstance(item, dict):
                    raise ValueError(f"Alpaca {split_key} entry must be an object")
                sym = str(item.get("symbol") or "").strip().upper()
                if sym not in splits_by_sym:
                    continue
                act_id = item.get("id")
                if isinstance(act_id, str) and act_id.strip():
                    clean_id = act_id.strip()
                    if clean_id in seen_action_ids:
                        continue
                    seen_action_ids.add(clean_id)
                ex_date = _parse_alpaca_iso_prefix(item.get("ex_date"), sym, f"{split_key}.ex_date")
                old_rate = item.get("old_rate")
                new_rate = item.get("new_rate")
                if old_rate is None or new_rate is None:
                    raise ValueError(f"{sym}: Alpaca {split_key} on {ex_date} missing ratio")
                c_old = _clean_split_ratio_val(old_rate)
                c_new = _clean_split_ratio_val(new_rate)
                if ex_date in splits_by_sym[sym]:
                    prev_num, prev_den = splits_by_sym[sym][ex_date]
                    splits_by_sym[sym][ex_date] = (
                        _clean_split_ratio_val(float(prev_num) * float(c_new)),
                        _clean_split_ratio_val(float(prev_den) * float(c_old)),
                    )
                else:
                    splits_by_sym[sym][ex_date] = (c_new, c_old)

    out: dict[str, dict[str, Any]] = {}
    for sym in sym_list:
        bars = bars_by_sym[sym]
        if not bars:
            continue
        out[sym] = {
            "ticker": sym,
            "bars": bars,
            "dividends": dict(sorted(divs_by_sym[sym].items())),
            "splits": dict(sorted(splits_by_sym[sym].items())),
            "raw_invalid_count": 0,
            "ohlc_clamped_count": clamped_by_sym[sym],
            "source": "ALPACA_SIP",
            "last_date": bars[-1]["date"],
        }
    return out


def compute_causal_total_return(
    bars: list[dict[str, Any]],
    dividends: dict[str, float],
    splits: dict[str, tuple[int | float, int | float]],
    wht_rate: float = DEFAULT_WHT,
) -> list[float]:
    """Compute strictly causal after-WHT total return series P_TR from raw bars."""
    n = len(bars)
    if n == 0:
        return []
    ptr = [0.0] * n
    ptr[0] = float(bars[0]["close"])
    one_minus_wht = 1.0 - float(wht_rate)

    for t in range(1, n):
        dt = bars[t]["date"]
        sp = splits.get(dt)
        kappa = (float(sp[0]) / float(sp[1])) if sp is not None else 1.0
        d_raw = float(dividends.get(dt, 0.0))
        d_net = one_minus_wht * d_raw
        prev_close = float(bars[t - 1]["close"])
        r_tr = (kappa * (float(bars[t]["close"]) + d_net)) / prev_close
        ptr[t] = ptr[t - 1] * r_tr

    return ptr


def _yz_step_returns(
    bars: list[dict[str, Any]],
    dividends: dict[str, float],
    splits: dict[str, tuple[int | float, int | float]],
    wht_rate: float,
    t: int,
) -> tuple[float, float, float, float]:
    dt = bars[t]["date"]
    d_t = float(dividends.get(dt, 0.0))
    sp = splits.get(dt)
    kappa_t = (float(sp[0]) / float(sp[1])) if sp is not None else 1.0
    d_pre = kappa_t * d_t
    prev_c = float(bars[t - 1]["close"])
    c_prev_ex = (prev_c - (1.0 - float(wht_rate)) * d_pre) / kappa_t
    if c_prev_ex <= 1e-12:
        c_prev_ex = max(1e-12, prev_c / kappa_t)

    o_p = float(bars[t]["open"])
    h_p = float(bars[t]["high"])
    l_p = float(bars[t]["low"])
    c_p = float(bars[t]["close"])

    o_t = math.log(o_p / c_prev_ex)
    c_t = math.log(c_p / o_p)
    u_t = math.log(h_p / o_p)
    dl_t = math.log(l_p / o_p)
    return o_t, c_t, u_t, dl_t


def compute_yang_zhang_components(
    bars: list[dict[str, Any]],
    dividends: dict[str, float],
    splits: dict[str, tuple[int | float, int | float]],
    wht_rate: float,
    end_idx: int,
    window: int = YZ_WINDOW,
    vol_floor: float = YZ_FLOOR,
) -> dict[str, Any]:
    """Compute exact causal Yang-Zhang volatility components ending at end_idx."""
    if window < 2:
        raise ValueError(f"Yang-Zhang window must be >= 2, got {window}")
    if end_idx < window or end_idx >= len(bars):
        raise ValueError(
            f"Invalid end_idx={end_idx} for window={window} and len(bars)={len(bars)}"
        )

    o_list: list[float] = []
    c_list: list[float] = []
    u_list: list[float] = []
    dl_list: list[float] = []

    for t in range(end_idx - window + 1, end_idx + 1):
        o_t, c_t, u_t, dl_t = _yz_step_returns(bars, dividends, splits, wht_rate, t)
        o_list.append(o_t)
        c_list.append(c_t)
        u_list.append(u_t)
        dl_list.append(dl_t)

    n = window
    o_bar = sum(o_list) / n
    c_bar = sum(c_list) / n
    sigma_o2 = sum((x - o_bar) ** 2 for x in o_list) / (n - 1)
    sigma_c2 = sum((x - c_bar) ** 2 for x in c_list) / (n - 1)
    sigma_rs2 = (
        sum(
            u * (u - c) + dl * (dl - c)
            for u, dl, c in zip(u_list, dl_list, c_list)
        )
        / n
    )
    k = 0.34 / (1.34 + (n + 1.0) / (n - 1.0))
    daily2 = sigma_o2 + k * sigma_c2 + (1.0 - k) * sigma_rs2
    raw_ann = math.sqrt(ANNUAL_TRADING_DAYS * max(0.0, daily2))
    floored_ann = max(float(vol_floor), raw_ann)

    return {
        "n": n,
        "k": k,
        "sigma_o2": sigma_o2,
        "sigma_c2": sigma_c2,
        "sigma_rs2": sigma_rs2,
        "sigma_yz_daily2": daily2,
        "sigma_yz_annual_raw": raw_ann,
        "sigma_yz_annual": floored_ann,
    }


def compute_yang_zhang_series(
    bars: list[dict[str, Any]],
    dividends: dict[str, float],
    splits: dict[str, tuple[int | float, int | float]],
    wht_rate: float,
    window: int = YZ_WINDOW,
    vol_floor: float = YZ_FLOOR,
    min_end_idx: int | None = None,
    month_ends_only: bool = False,
) -> list[float | None]:
    """Compute full causal Yang-Zhang annualized volatility series."""
    if window < 2:
        raise ValueError(f"Yang-Zhang window must be >= 2, got {window}")
    n_bars = len(bars)
    out: list[float | None] = [None] * n_bars
    if n_bars <= window:
        return out

    o_arr = [0.0] * n_bars
    c_arr = [0.0] * n_bars
    rs_arr = [0.0] * n_bars
    one_minus_wht = 1.0 - float(wht_rate)
    log = math.log

    loop_start_t = 1
    if min_end_idx is not None and min_end_idx > window:
        loop_start_t = max(1, min_end_idx - window + 1)

    for t in range(loop_start_t, n_bars):
        dt = bars[t]["date"]
        d_t = float(dividends.get(dt, 0.0))
        sp = splits.get(dt)
        kappa_t = (float(sp[0]) / float(sp[1])) if sp is not None else 1.0
        d_pre = kappa_t * d_t
        prev_c = float(bars[t - 1]["close"])
        c_prev_ex = (prev_c - one_minus_wht * d_pre) / kappa_t
        if c_prev_ex <= 1e-12:
            c_prev_ex = max(1e-12, prev_c / kappa_t)

        o_p = float(bars[t]["open"])
        h_p = float(bars[t]["high"])
        l_p = float(bars[t]["low"])
        c_p = float(bars[t]["close"])

        o_t = log(o_p / c_prev_ex)
        c_t = log(c_p / o_p)
        u_t = log(h_p / o_p)
        dl_t = log(l_p / o_p)

        o_arr[t] = o_t
        c_arr[t] = c_t
        rs_arr[t] = u_t * (u_t - c_t) + dl_t * (dl_t - c_t)

    k = 0.34 / (1.34 + (window + 1.0) / (window - 1.0))
    one_minus_k = 1.0 - k
    inv_n = 1.0 / window
    inv_nm1 = 1.0 / (window - 1)
    floor_f = float(vol_floor)

    o_pref = [0.0] * (n_bars + 1)
    c_pref = [0.0] * (n_bars + 1)
    rs_pref = [0.0] * (n_bars + 1)
    for t in range(loop_start_t, n_bars):
        o_pref[t + 1] = o_pref[t] + o_arr[t]
        c_pref[t + 1] = c_pref[t] + c_arr[t]
        rs_pref[t + 1] = rs_pref[t] + rs_arr[t]

    first_end = window if min_end_idx is None else max(window, min_end_idx)
    if month_ends_only:
        end_indices: Iterable[int] = [
            idx
            for idx in range(first_end, n_bars)
            if idx == n_bars - 1 or bars[idx]["date"][:7] != bars[idx + 1]["date"][:7]
        ]
    else:
        end_indices = range(first_end, n_bars)

    sqrt = math.sqrt
    for end_idx in end_indices:
        start_idx = end_idx - window + 1
        end_p1 = end_idx + 1
        o_bar = (o_pref[end_p1] - o_pref[start_idx]) * inv_n
        c_bar = (c_pref[end_p1] - c_pref[start_idx]) * inv_n
        sigma_rs2 = (rs_pref[end_p1] - rs_pref[start_idx]) * inv_n

        so_acc = 0.0
        for x in o_arr[start_idx:end_p1]:
            do = x - o_bar
            so_acc += do * do
        sc_acc = 0.0
        for x in c_arr[start_idx:end_p1]:
            dc = x - c_bar
            sc_acc += dc * dc

        daily2 = (so_acc * inv_nm1) + k * (sc_acc * inv_nm1) + one_minus_k * sigma_rs2
        raw_ann = sqrt(ANNUAL_TRADING_DAYS * (daily2 if daily2 > 0.0 else 0.0))
        out[end_idx] = raw_ann if raw_ann > floor_f else floor_f

    return out


def compute_tsmom_rp_signals(
    risky_tickers: Iterable[str],
    cash_ticker: str | None,
    ptr_by_ticker: dict[str, list[float]],
    yz_by_ticker: dict[str, float],
    eval_idx: int,
    *,
    horizons: tuple[int, ...] = STRATEGY_HORIZONS,
    horizon_weights: tuple[float, ...] = STRATEGY_HORIZON_WEIGHTS,
    sigma_tgt: float = SIGMA_TGT,
    phi: float = PHI,
    w_max_core: float = W_MAX_CORE,
    w_max_ibit: float = W_MAX_IBIT,
) -> dict[str, Any]:
    """Compute strictly causal A1_4P_TSMOM_RP signals matching src/domain/strategy.rs."""
    risky_list = list(risky_tickers)
    _validate_no_ptp(risky_list)
    if cash_ticker is not None:
        _validate_no_ptp(cash_ticker)

    if not math.isfinite(phi) or phi <= 0.0:
        raise ValueError(f"phi must be finite and > 0, got {phi}")
    if not math.isfinite(sigma_tgt) or sigma_tgt < 0.0:
        raise ValueError(f"sigma_tgt must be finite and >= 0, got {sigma_tgt}")

    max_h = max(horizons)
    if eval_idx < max_h:
        raise ValueError(
            f"Insufficient history for SIGNAL: have {eval_idx + 1}, need {max_h + 1}"
        )

    cash_ptr: list[float] | None = None
    if cash_ticker is not None:
        cash_ptr = ptr_by_ticker.get(cash_ticker)
        if cash_ptr is None or len(cash_ptr) <= eval_idx:
            have = 0 if cash_ptr is None else len(cash_ptr)
            raise ValueError(
                f"Insufficient cash history for {cash_ticker}: have {have}, need {eval_idx + 1}"
            )

    sqrt_n = math.sqrt(len(risky_list)) if risky_list else 1.0

    risky_weights: dict[str, float] = {}
    scores_z: dict[str, float] = {}
    signals_s: dict[str, float] = {}
    yz_vol_ann: dict[str, float] = {}
    excess_returns: dict[str, dict[int, float]] = {}
    distance_to_flip_pct: dict[str, float | None] = {}

    for ticker in risky_list:
        ptr_i = ptr_by_ticker.get(ticker)
        if ptr_i is None or len(ptr_i) <= eval_idx:
            have = 0 if ptr_i is None else len(ptr_i)
            raise ValueError(
                f"Insufficient history for {ticker}: have {have}, need {eval_idx + 1}"
            )
        if ticker not in yz_by_ticker:
            raise ValueError(f"Missing Yang-Zhang volatility for {ticker}")
        yz_i = float(yz_by_ticker[ticker])
        if not math.isfinite(yz_i) or yz_i <= 0.0:
            raise ValueError(f"Invalid Yang-Zhang volatility for {ticker}: {yz_i}")

        ptr_now = float(ptr_i[eval_idx])
        if not math.isfinite(ptr_now) or ptr_now <= 0.0:
            raise ValueError(f"Invalid P_TR for {ticker} at idx={eval_idx}: {ptr_now}")

        z_i = 0.0
        a_i = 0.0
        ex_map: dict[int, float] = {}

        for h, hw in zip(horizons, horizon_weights):
            past_idx = eval_idx - h
            ptr_past = float(ptr_i[past_idx])
            if not math.isfinite(ptr_past) or ptr_past <= 0.0:
                raise ValueError(
                    f"Invalid P_TR for {ticker} at past_idx={past_idx}: {ptr_past}"
                )
            r_i = ptr_now / ptr_past - 1.0

            if cash_ptr is not None:
                c_now = float(cash_ptr[eval_idx])
                c_past = float(cash_ptr[past_idx])
                if (
                    not math.isfinite(c_now)
                    or c_now <= 0.0
                    or not math.isfinite(c_past)
                    or c_past <= 0.0
                ):
                    raise ValueError(
                        f"Invalid cash P_TR for {cash_ticker} at {eval_idx}/{past_idx}"
                    )
                r_c = c_now / c_past - 1.0
            else:
                r_c = 0.0

            ex = r_i - r_c
            ex_map[h] = ex
            denom = yz_i * math.sqrt(float(h) / float(ANNUAL_TRADING_DAYS))
            z_i += hw * ex / denom
            a_i += hw * (1.0 + r_i) / denom

        s_i = max(0.0, math.tanh(z_i / phi))
        upper = ticker.strip().upper()
        w_cap = w_max_ibit if upper in ("IBIT", "IBIT_STITCH") else w_max_core
        w_raw = s_i * (sigma_tgt / sqrt_n) / yz_i
        w_capped = min(w_raw, w_cap)

        scores_z[ticker] = z_i
        signals_s[ticker] = s_i
        yz_vol_ann[ticker] = yz_i
        risky_weights[ticker] = w_capped
        excess_returns[ticker] = ex_map
        distance_to_flip_pct[ticker] = (
            (-z_i / a_i * 100.0) if (a_i > 0.0 and math.isfinite(a_i)) else None
        )

    total = sum(risky_weights.values())
    if total > 1.0:
        for k in list(risky_weights.keys()):
            risky_weights[k] /= total

    cash_weight = max(0.0, 1.0 - sum(risky_weights.values()))

    return {
        "risky_weights": risky_weights,
        "cash_weight": cash_weight,
        "scores_z": scores_z,
        "signals_s": signals_s,
        "yz_vol_ann": yz_vol_ann,
        "excess_returns": excess_returns,
        "distance_to_flip_pct": distance_to_flip_pct,
    }


# ---------------------------------------------------------------------------
# Environment, URL, Calendar & Date Utilities
# ---------------------------------------------------------------------------


def parse_dotenv_file(env_path: Path) -> dict[str, str]:
    """Parse a .env file into an isolated dict without mutating os.environ."""
    result: dict[str, str] = {}
    if not env_path.is_file():
        return result
    try:
        content = env_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        result[key] = val
    return result


def normalize_alpaca_base_url(raw_url: str | None) -> tuple[str | None, str | None, str | None]:
    """Normalize & strictly validate Alpaca trading base URL (strips trailing / and /v2)."""
    if not raw_url:
        return None, None, None
    cleaned = raw_url.strip().rstrip("/")
    if cleaned.lower().endswith("/v2"):
        cleaned = cleaned[:-3].rstrip("/")
    if not cleaned.startswith("https://"):
        return None, None, None
    parsed = urllib.parse.urlsplit(cleaned)
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_ALPACA_HOSTS:
        return None, None, None
    if parsed.path not in ("", "/"):
        return None, None, None
    mode_hint = "PAPER" if host == "paper-api.alpaca.markets" else "LIVE"
    return f"https://{host}", host, mode_hint


def normalize_alpaca_data_base_url(raw_url: str | None) -> str | None:
    """Normalize & strictly validate Alpaca Market Data API base URL."""
    cleaned = (raw_url or DEFAULT_ALPACA_DATA_BASE_URL).strip().rstrip("/")
    if not cleaned.startswith("https://"):
        return None
    parsed = urllib.parse.urlsplit(cleaned)
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_ALPACA_DATA_HOSTS:
        return None
    if parsed.path not in ("", "/"):
        return None
    return f"https://{host}"


def normalize_universe_name(raw: str | None) -> str:
    if not raw:
        return "low-ter"
    val = raw.strip().lower()
    if val in ("low-ter", "low_ter", "lowter", "a4"):
        return "low-ter"
    if val in ("classic", "a1"):
        return "classic"
    return "low-ter"


def parse_iso_date_field(val: Any) -> str | None:
    """Parse either Rust IsoDate {'year':Y,'month':M,'day':D} or 'YYYY-MM-DD' string."""
    if val is None:
        return None
    if isinstance(val, str):
        s = val.strip()
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            try:
                date.fromisoformat(s)
                return s
            except ValueError:
                return None
        return None
    if isinstance(val, dict):
        y, m, d = val.get("year"), val.get("month"), val.get("day")
        if (
            isinstance(y, int)
            and not isinstance(y, bool)
            and isinstance(m, int)
            and not isinstance(m, bool)
            and isinstance(d, int)
            and not isinstance(d, bool)
        ):
            try:
                return date(y, m, d).isoformat()
            except ValueError:
                return None
    return None


def _is_nyse_early_month_holiday(d: date) -> bool:
    """Check NYSE holidays that can fall in the first 3 calendar days of a month."""
    if d.month == 1:
        # New Year's Day (Jan 1) or observed Mon Jan 2 when Jan 1 is Sunday
        if d.day == 1:
            return True
        if d.day == 2 and d.weekday() == 0:
            return True
    if d.month == 9 and d.weekday() == 0 and d.day <= 7:
        # Labor Day: first Monday of September
        return True
    return False


def compute_first_nyse_trading_day(year: int, month: int) -> date:
    """Deterministic fallback for first NYSE trading session of (year, month)."""
    cur = date(year, month, 1)
    while cur.weekday() >= 5 or _is_nyse_early_month_holiday(cur):
        cur += timedelta(days=1)
    return cur


def _utc_to_ny_et(dt_utc: datetime) -> datetime:
    """Convert a UTC datetime to US/Eastern wall clock (EST -05:00 / EDT -04:00) using stdlib."""
    if dt_utc.tzinfo is None:
        utc_dt = dt_utc.replace(tzinfo=timezone.utc)
    else:
        utc_dt = dt_utc.astimezone(timezone.utc)
    year = utc_dt.year
    mar1_wd = date(year, 3, 1).weekday()
    dst_start_day = 1 + ((6 - mar1_wd) % 7) + 7
    dst_start_utc = datetime(year, 3, dst_start_day, 7, 0, 0, tzinfo=timezone.utc)
    nov1_wd = date(year, 11, 1).weekday()
    dst_end_day = 1 + ((6 - nov1_wd) % 7)
    dst_end_utc = datetime(year, 11, dst_end_day, 6, 0, 0, tzinfo=timezone.utc)
    offset_hours = -4 if dst_start_utc <= utc_dt < dst_end_utc else -5
    return utc_dt.astimezone(timezone(timedelta(hours=offset_hours)))


def compute_next_first_trading_day_fallback(
    today_ny: date,
    *,
    market_closed_for_day: bool = False,
) -> str:
    """Next upcoming (or active-day) 1st NYSE trading session of a month."""
    cand = compute_first_nyse_trading_day(today_ny.year, today_ny.month)
    if today_ny < cand or (today_ny == cand and not market_closed_for_day):
        return cand.isoformat()
    next_year = today_ny.year + (1 if today_ny.month == 12 else 0)
    next_month = 1 if today_ny.month == 12 else today_ny.month + 1
    return compute_first_nyse_trading_day(next_year, next_month).isoformat()


def _parse_iso_timestamp_utc(ts_str: str | None) -> datetime | None:
    if not ts_str or not isinstance(ts_str, str):
        return None
    s = ts_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _format_countdown(secs: int | None, is_open: bool | None) -> str:
    if is_open is True:
        return "MARKET OPEN"
    if secs is None:
        return "N/A"
    rem = max(0, int(secs))
    days, rem = divmod(rem, 86_400)
    hours, rem = divmod(rem, 3_600)
    mins, seconds = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours:02d}h {mins:02d}m {seconds:02d}s"
    return f"{hours:02d}h {mins:02d}m {seconds:02d}s"


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Read-Only Observatory Service (Thread-Safe TTL Caches + Zero Side Effects)
# ---------------------------------------------------------------------------


def _yahoo_host_source_label(host: str) -> str:
    h = host.strip().lower()
    if h == "query2.finance.yahoo.com":
        return "YAHOO_Q2"
    if h == "query1.finance.yahoo.com":
        return "YAHOO_Q1"
    return "YAHOO"


class ObservatoryService:
    """Read-only institutional state aggregator for VORTEX-MACRO-M2B."""

    def __init__(
        self,
        run_dir: Path | str,
        *,
        universe_override: str | None = None,
        no_network: bool = False,
        port: int = 8791,
        yahoo_seq_pacing_secs: float | None = None,
    ) -> None:
        self.run_dir: Path = Path(run_dir).resolve()
        self.universe_override: str | None = (
            normalize_universe_name(universe_override) if universe_override else None
        )
        self.no_network: bool = bool(no_network)
        self.port: int = int(port)

        self._lock = threading.Lock()
        self._yahoo_net_lock = threading.Lock()
        self._alpaca_cache: tuple[float, dict[str, Any]] | None = None
        # Maps symbol -> (expires_at_mono, parsed_series_with_source_and_last_date)
        self._yahoo_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._yahoo_host_cooldown_until: dict[str, float] = {}
        self._yahoo_last_req_mono: float = 0.0
        self._yahoo_seq_pacing_secs: float | None = (
            float(yahoo_seq_pacing_secs) if yahoo_seq_pacing_secs is not None else None
        )

    def _active_yahoo_cooldown_hosts(self) -> list[str]:
        now_mono = time.monotonic()
        with self._lock:
            return [
                host
                for host in _YAHOO_HOSTS
                if self._yahoo_host_cooldown_until.get(host, 0.0) > now_mono
            ]

    def _load_env_and_secrets(self) -> tuple[dict[str, str], list[str]]:
        file_env = parse_dotenv_file(self.run_dir / ".env")
        merged: dict[str, str] = {}
        # Start from relevant os.environ keys, then let <run_dir>/.env take precedence
        for k, v in os.environ.items():
            if k.startswith(("APCA_", "VORTEX_", "TELEGRAM_")):
                merged[k] = v
        merged.update(file_env)

        secrets: set[str] = set()
        for src in (file_env, os.environ):
            for k, v in src.items():
                if not isinstance(v, str):
                    continue
                ku = k.upper()
                if ku in _EXPLICIT_SECRET_KEYS or (
                    ku.startswith(("APCA_", "VORTEX_", "TELEGRAM_"))
                    and any(tok in ku for tok in _SECRET_KEY_TOKENS)
                ):
                    cleaned = v.strip()
                    if len(cleaned) >= 4:
                        secrets.add(cleaned)
        return merged, sorted(secrets, key=len, reverse=True)

    def _resolve_path(self, env_cfg: dict[str, str], key: str, default_rel: str) -> Path:
        raw = (env_cfg.get(key) or "").strip()
        p = Path(raw) if raw else Path(default_rel)
        if not p.is_absolute():
            p = (self.run_dir / p).resolve()
        return p

    def _active_universe(self, env_cfg: dict[str, str]) -> str:
        if self.universe_override:
            return self.universe_override
        return normalize_universe_name(env_cfg.get("VORTEX_UNIVERSE"))

    def _find_binary_info(self) -> tuple[str, str]:
        candidates = (
            self.run_dir / "bin" / "vortex-macro-m2b",
            self.run_dir / "bin" / "vortex-macro-m2b.exe",
            self.run_dir / "target" / "release" / "vortex-macro-m2b.exe",
            self.run_dir / "target" / "release" / "vortex-macro-m2b",
        )
        for cand in candidates:
            if cand.is_file():
                digest = sha256_file(cand)
                if digest is not None:
                    try:
                        rel = str(cand.relative_to(self.run_dir)).replace("\\", "/")
                    except ValueError:
                        rel = cand.name
                    return digest, rel
        return "UNAVAILABLE", "NOT_FOUND"

    def _get_timer_status(self) -> str:
        if not sys.platform.startswith("linux"):
            return "WINDOWS_LOCAL"
        try:
            proc = subprocess.run(
                ["systemctl", "is-active", "vortex-macro-m2b.timer"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            out = (proc.stdout or proc.stderr or "").strip()
            return out if out else ("active" if proc.returncode == 0 else "inactive")
        except (OSError, subprocess.SubprocessError):
            return "UNAVAILABLE"

    def _http_get_json(
        self,
        url: str,
        headers: dict[str, str],
        timeout: float = 8.0,
    ) -> Any:
        """Strictly read-only HTTP GET returning parsed JSON (zero write capability)."""
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = resp.read()
        return json.loads(raw_bytes.decode("utf-8"))

    def _fetch_alpaca_snapshot(
        self,
        env_cfg: dict[str, str],
        secrets: list[str],
    ) -> dict[str, Any]:
        now_mono = time.monotonic()
        with self._lock:
            if (
                self._alpaca_cache is not None
                and (now_mono - self._alpaca_cache[0]) < ALPACA_CACHE_TTL_SECS
            ):
                return self._alpaca_cache[1]

        key_id = (env_cfg.get("APCA_API_KEY_ID") or "").strip()
        secret_key = (env_cfg.get("APCA_API_SECRET_KEY") or "").strip()
        raw_base = (
            env_cfg.get("APCA_API_BASE_URL") or "https://paper-api.alpaca.markets"
        ).strip()
        base_url, host, mode_hint = normalize_alpaca_base_url(raw_base)

        has_creds = (
            bool(key_id)
            and bool(secret_key)
            and not key_id.startswith("REPLACE_WITH_")
            and not secret_key.startswith("REPLACE_WITH_")
        )

        snapshot: dict[str, Any] = {
            "mode": "NO_CREDS",
            "endpoint_host": host,
            "account": None,
            "positions": [],
            "clock": None,
            "orders": [],
            "calendar": [],
            "error": None,
        }

        if not has_creds:
            snapshot["mode"] = "NO_CREDS"
            with self._lock:
                self._alpaca_cache = (now_mono, snapshot)
            return snapshot

        if base_url is None or host is None or mode_hint is None:
            snapshot["mode"] = "OFFLINE"
            snapshot["error"] = redact_secrets(
                "Invalid APCA_API_BASE_URL (must be https://paper-api.alpaca.markets or https://api.alpaca.markets)",
                secrets,
            )
            with self._lock:
                self._alpaca_cache = (now_mono, snapshot)
            return snapshot

        if self.no_network:
            snapshot["mode"] = "OFFLINE"
            snapshot["error"] = "Offline mode (--no-network)"
            with self._lock:
                self._alpaca_cache = (now_mono, snapshot)
            return snapshot

        headers = {
            "APCA-API-KEY-ID": key_id,
            "APCA-API-SECRET-KEY": secret_key,
            "Accept": "application/json",
            "User-Agent": "VORTEX-MACRO-M2B-Observatory/1.0",
        }
        today_ny = datetime.now(tz=_NY_FIXED_TZ).date()
        cal_start = today_ny.replace(day=1).isoformat()
        cal_end = (today_ny + timedelta(days=45)).isoformat()

        endpoints: dict[str, tuple[str, bool]] = {
            "account": (f"{base_url}/v2/account", True),
            "positions": (f"{base_url}/v2/positions", True),
            "clock": (f"{base_url}/v2/clock", True),
            "orders": (f"{base_url}/v2/orders?status=all&limit=20", True),
            "calendar": (f"{base_url}/v2/calendar?start={cal_start}&end={cal_end}", False),
        }

        errors: list[str] = []
        ok_account = False

        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = {
                name: pool.submit(self._http_get_json, url, headers, 4.0)
                for name, (url, _req_err) in endpoints.items()
            }
            for name, (_url, report_err) in endpoints.items():
                try:
                    data = futures[name].result()
                    if name == "account" and isinstance(data, dict):
                        snapshot["account"] = data
                        ok_account = True
                    elif name == "positions" and isinstance(data, list):
                        snapshot["positions"] = data
                    elif name == "clock" and isinstance(data, dict):
                        snapshot["clock"] = data
                    elif name == "orders" and isinstance(data, list):
                        snapshot["orders"] = data[:20]
                    elif name == "calendar" and isinstance(data, list):
                        snapshot["calendar"] = data
                except Exception as exc:
                    if report_err:
                        errors.append(f"{name}: {exc}")

        snapshot["mode"] = mode_hint if ok_account else "OFFLINE"
        if errors:
            snapshot["error"] = redact_secrets("; ".join(errors), secrets)

        with self._lock:
            self._alpaca_cache = (now_mono, snapshot)
        return snapshot

    def _extract_alpaca_data_creds(
        self,
        env_cfg: dict[str, str] | None,
    ) -> tuple[str, str, str] | None:
        if not env_cfg:
            return None
        key_id = (env_cfg.get("APCA_API_KEY_ID") or "").strip()
        secret_key = (env_cfg.get("APCA_API_SECRET_KEY") or "").strip()
        if (
            not key_id
            or not secret_key
            or key_id.startswith("REPLACE_WITH_")
            or secret_key.startswith("REPLACE_WITH_")
        ):
            return None
        data_base = normalize_alpaca_data_base_url(env_cfg.get("APCA_DATA_BASE_URL"))
        if data_base is None:
            return None
        return data_base, key_id, secret_key

    def _fetch_alpaca_sip_batch(
        self,
        symbols: Iterable[str],
        env_cfg: dict[str, str] | None,
        secrets: list[str],
    ) -> dict[str, dict[str, Any]]:
        """Batch-fetch 1Day raw SIP bars + corporate actions into RAM cache (0 disk writes)."""
        sym_list: list[str] = []
        seen_syms: set[str] = set()
        for s in symbols:
            if isinstance(s, str):
                clean = s.strip().upper()
                if clean and clean not in seen_syms:
                    seen_syms.add(clean)
                    sym_list.append(clean)
        if not sym_list or self.no_network:
            return {}
        _validate_no_ptp(sym_list)

        creds = self._extract_alpaca_data_creds(env_cfg)
        if creds is None:
            return {}
        data_base, key_id, secret_key = creds

        now_mono = time.monotonic()
        with self._lock:
            cached_all: dict[str, dict[str, Any]] = {}
            for sym in sym_list:
                cached = self._yahoo_cache.get(sym)
                if cached is not None and now_mono < cached[0]:
                    cached_all[sym] = cached[1]
                else:
                    cached_all.clear()
                    break
            if len(cached_all) == len(sym_list):
                return cached_all

        with self._yahoo_net_lock:
            recheck_mono = time.monotonic()
            with self._lock:
                cached_all = {}
                for sym in sym_list:
                    cached = self._yahoo_cache.get(sym)
                    if cached is not None and recheck_mono < cached[0]:
                        cached_all[sym] = cached[1]
                    else:
                        cached_all.clear()
                        break
                if len(cached_all) == len(sym_list):
                    return cached_all

            now_utc = datetime.now(tz=timezone.utc)
            today_utc = now_utc.date()
            start_iso = (today_utc - timedelta(days=ALPACA_HISTORY_LOOKBACK_DAYS)).isoformat()
            end_iso = (now_utc - timedelta(minutes=ALPACA_SIP_DELAY_MINUTES)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            ca_end_iso = (today_utc + timedelta(days=ALPACA_CORP_ACTIONS_LOOKAHEAD_DAYS)).isoformat()
            symbols_param = urllib.parse.quote(",".join(sym_list), safe=",")
            headers = {
                "APCA-API-KEY-ID": key_id,
                "APCA-API-SECRET-KEY": secret_key,
                "Accept": "application/json",
                "User-Agent": "VORTEX-MACRO-M2B-Observatory/1.0",
            }

            try:
                bars_pages: list[dict[str, Any]] = []
                page_token: str | None = None
                for _ in range(ALPACA_MAX_PAGINATION_PAGES):
                    url = (
                        f"{data_base}/v2/stocks/bars?symbols={symbols_param}"
                        f"&timeframe=1Day&start={start_iso}&end={end_iso}"
                        f"&adjustment=raw&feed=sip&limit=10000"
                    )
                    if page_token:
                        url += "&page_token=" + urllib.parse.quote(page_token, safe="")
                    page = self._http_get_json(url, headers, timeout=8.0)
                    if not isinstance(page, dict):
                        raise ValueError("Alpaca bars response is not a JSON object")
                    bars_pages.append(page)
                    raw_next = page.get("next_page_token")
                    next_tok = raw_next.strip() if isinstance(raw_next, str) else ""
                    if not next_tok:
                        break
                    if next_tok == page_token:
                        raise ValueError("Alpaca bars pagination stalled on repeated token")
                    page_token = next_tok
                else:
                    raise ValueError("Alpaca bars pagination limit exceeded")

                ca_pages: list[dict[str, Any]] = []
                ca_token: str | None = None
                for _ in range(ALPACA_MAX_PAGINATION_PAGES):
                    url = (
                        f"{data_base}/v1/corporate-actions?symbols={symbols_param}"
                        f"&types=cash_dividend,forward_split,reverse_split"
                        f"&start={start_iso}&end={ca_end_iso}&limit=1000"
                    )
                    if ca_token:
                        url += "&page_token=" + urllib.parse.quote(ca_token, safe="")
                    page = self._http_get_json(url, headers, timeout=8.0)
                    if not isinstance(page, dict):
                        raise ValueError("Alpaca corporate-actions response is not a JSON object")
                    ca_pages.append(page)
                    raw_next = page.get("next_page_token")
                    next_tok = raw_next.strip() if isinstance(raw_next, str) else ""
                    if not next_tok:
                        break
                    if next_tok == ca_token:
                        raise ValueError(
                            "Alpaca corporate-actions pagination stalled on repeated token"
                        )
                    ca_token = next_tok
                else:
                    raise ValueError("Alpaca corporate-actions pagination limit exceeded")

                parsed_map = parse_alpaca_batched_series(sym_list, bars_pages, ca_pages)
                if not parsed_map:
                    return {}

                expires_at = time.monotonic() + YAHOO_CACHE_TTL_SECS
                with self._lock:
                    for sym, parsed in parsed_map.items():
                        self._yahoo_cache[sym] = (expires_at, parsed)
                return parsed_map
            except urllib.error.HTTPError as exc:
                try:
                    exc.close()
                except Exception:
                    pass
                _ = redact_secrets(f"HTTP {exc.code}", secrets)
                return {}
            except Exception as exc:
                _ = redact_secrets(str(exc), secrets)
                return {}

    def _load_market_series(
        self,
        ticker: str,
        cache_dir: Path,
        secrets: list[str],
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Load and parse daily unadjusted series from TTL cache, disk cache, or Yahoo v8 GET."""
        sym = ticker.strip().upper()
        _validate_no_ptp(sym)
        now_mono = time.monotonic()

        with self._lock:
            cached = self._yahoo_cache.get(sym)
            if cached is not None and now_mono < cached[0]:
                return cached[1], None

        cache_file = cache_dir / f"{sym}.json"
        if not cache_file.is_file():
            alt_file = self.run_dir / "data_cache" / f"{sym}.json"
            if alt_file.is_file():
                cache_file = alt_file

        disk_series: dict[str, Any] | None = None
        if cache_file.is_file():
            try:
                raw_disk = json.loads(cache_file.read_text(encoding="utf-8"))
                disk_series = parse_unadjusted_series(raw_disk, sym)
                disk_series["source"] = "DISK_CACHE"
                disk_series["last_date"] = (
                    disk_series["bars"][-1]["date"] if disk_series.get("bars") else None
                )
            except Exception:
                disk_series = None

        if disk_series is not None and self.no_network:
            with self._lock:
                self._yahoo_cache[sym] = (time.monotonic() + YAHOO_CACHE_TTL_SECS, disk_series)
            return disk_series, None

        if not self.no_network:
            with self._yahoo_net_lock:
                # Re-check RAM cache in case another thread populated this symbol while waiting
                recheck_mono = time.monotonic()
                with self._lock:
                    cached = self._yahoo_cache.get(sym)
                    if cached is not None and recheck_mono < cached[0]:
                        return cached[1], None

                period2 = int(time.time())
                encoded = urllib.parse.quote(sym, safe="-")
                headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
                last_err: str | None = None
                pacing = (
                    self._yahoo_seq_pacing_secs
                    if self._yahoo_seq_pacing_secs is not None
                    else YAHOO_SEQ_PACING_SECS
                )

                for host in _YAHOO_HOSTS:
                    with self._lock:
                        cooldown_until = self._yahoo_host_cooldown_until.get(host, 0.0)
                    if cooldown_until > time.monotonic():
                        last_err = f"Yahoo host {host} in 429 cooldown"
                        continue

                    if pacing > 0.0 and self._yahoo_last_req_mono > 0.0:
                        wait_secs = pacing - (time.monotonic() - self._yahoo_last_req_mono)
                        if wait_secs > 0.0:
                            time.sleep(wait_secs)
                    self._yahoo_last_req_mono = time.monotonic()

                    url = (
                        f"https://{host}/v8/finance/chart/{encoded}"
                        f"?period1=0&period2={period2}&interval=1d&events=div,split"
                    )
                    try:
                        raw_net = self._http_get_json(url, headers, timeout=4.0)
                        parsed = parse_unadjusted_series(raw_net, sym)
                        parsed["source"] = _yahoo_host_source_label(host)
                        parsed["last_date"] = (
                            parsed["bars"][-1]["date"] if parsed.get("bars") else None
                        )
                        with self._lock:
                            self._yahoo_cache[sym] = (
                                time.monotonic() + YAHOO_CACHE_TTL_SECS,
                                parsed,
                            )
                        return parsed, None
                    except urllib.error.HTTPError as exc:
                        try:
                            exc.close()
                        except Exception:
                            pass
                        if exc.code == 429:
                            with self._lock:
                                self._yahoo_host_cooldown_until[host] = (
                                    time.monotonic() + YAHOO_429_COOLDOWN_SECS
                                )
                        last_err = redact_secrets(f"HTTP {exc.code} ({host})", secrets)
                    except Exception as exc:
                        last_err = redact_secrets(str(exc), secrets)

                if disk_series is not None:
                    done_mono = time.monotonic()
                    with self._lock:
                        remaining = [
                            self._yahoo_host_cooldown_until.get(h, 0.0) - done_mono
                            for h in _YAHOO_HOSTS
                            if self._yahoo_host_cooldown_until.get(h, 0.0) > done_mono
                        ]
                        if len(remaining) == len(_YAHOO_HOSTS):
                            eff_ttl = max(0.0, min(YAHOO_CACHE_TTL_SECS, min(remaining)))
                        else:
                            eff_ttl = YAHOO_CACHE_TTL_SECS
                        self._yahoo_cache[sym] = (done_mono + eff_ttl, disk_series)
                    return disk_series, None
                return None, last_err

        return disk_series, (
            None if disk_series is not None else f"No cached market data for {sym}"
        )

    def _load_persisted_state(self, state_dir: Path) -> dict[str, Any] | None:
        for fname in ("state.json", "macro_state.json"):
            candidate = state_dir / fname
            if candidate.is_file():
                try:
                    data = json.loads(candidate.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return data
                except (OSError, json.JSONDecodeError):
                    return None
        return None

    def _compute_ledger_summary(
        self,
        persisted: dict[str, Any] | None,
        journal_info: dict[str, Any],
        latest_prices: dict[str, float],
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        """Recompute exact integer SCALE_1E8 double-entry drift & position MTM."""
        base_summary: dict[str, Any] = {
            "present": False,
            "schema_version": None,
            "scale_1e8": SCALE_1E8,
            "drift_1e8": 0,
            "max_abs_drift_1e8": 0,
            "initial_capital": 0.0,
            "cash_settled": 0.0,
            "cash_unsettled": 0.0,
            "div_receivable_net": 0.0,
            "equity_mtm": 0.0,
            "realized_pnl": 0.0,
            "cum_div_net": 0.0,
            "cum_fees": 0.0,
            "cash_settled_1e8": 0,
            "cash_unsettled_1e8": 0,
            "div_receivable_net_1e8": 0,
            "equity_mtm_1e8": 0,
            "last_rebalance_month": None,
            "last_signal_date": None,
            "last_exec_date": None,
            "journal_entries": journal_info["journal_entries"],
            "journal_checksum_ok": journal_info["journal_checksum_ok"],
            "journal_corrupt_lines": journal_info["corrupt_lines"],
            "journal_errors": list(journal_info["errors"]),
        }
        pos_mtm_map: dict[str, dict[str, Any]] = {}

        if persisted is None or not isinstance(persisted.get("ledger"), dict):
            return base_summary, pos_mtm_map

        ld = persisted["ledger"]
        e0_1e8 = _safe_int(ld.get("initial_capital_1e8"), 0)
        cash_settled_1e8 = _safe_int(ld.get("cash_settled_1e8"), 0)
        cash_unsettled_1e8 = _safe_int(ld.get("cash_unsettled_1e8"), 0)
        realized_pnl_1e8 = _safe_int(ld.get("realized_pnl_1e8"), 0)
        cum_div_net_1e8 = _safe_int(ld.get("cum_div_net_1e8"), 0)
        cum_fees_1e8 = _safe_int(ld.get("cum_fees_1e8"), 0)
        round_resid_1e8 = _safe_int(ld.get("round_resid_1e8"), 0)
        stored_max_drift = _safe_int(ld.get("max_abs_drift_1e8"), 0)

        div_recv_1e8 = 0
        for rec in ld.get("div_receivables") or []:
            if isinstance(rec, dict):
                div_recv_1e8 += _safe_int(rec.get("net_amount_1e8"), 0)

        pos_mtm_total = 0
        upl_1e8 = 0
        extra_drift_1e8 = 0
        raw_positions = ld.get("positions") or {}
        if isinstance(raw_positions, dict):
            for sym, pos in raw_positions.items():
                if not isinstance(pos, dict):
                    continue
                qty_1e8 = _safe_int(pos.get("qty_1e8"), 0)
                cost_basis_1e8 = _safe_int(pos.get("cost_basis_1e8"), 0)
                if qty_1e8 == 0:
                    if cost_basis_1e8 != 0:
                        extra_drift_1e8 += cost_basis_1e8
                    pos_mtm_map[sym] = {
                        "qty_1e8": 0,
                        "cost_basis_1e8": cost_basis_1e8,
                        "mtm_1e8": 0,
                    }
                    continue
                px_float = latest_prices.get(sym)
                if px_float is not None and px_float > 0.0:
                    price_1e8 = _to_1e8(px_float)
                else:
                    price_1e8 = (cost_basis_1e8 * SCALE_1E8) // qty_1e8 if qty_1e8 > 0 else 0
                mtm_i = (qty_1e8 * price_1e8) // SCALE_1E8
                pos_mtm_total += mtm_i
                upl_1e8 += mtm_i - cost_basis_1e8
                pos_mtm_map[sym] = {
                    "qty_1e8": qty_1e8,
                    "cost_basis_1e8": cost_basis_1e8,
                    "mtm_1e8": mtm_i,
                }

        equity_mtm_1e8 = cash_settled_1e8 + cash_unsettled_1e8 + div_recv_1e8 + pos_mtm_total
        reconciled_equity_1e8 = (
            e0_1e8
            + realized_pnl_1e8
            + upl_1e8
            + cum_div_net_1e8
            - cum_fees_1e8
            - round_resid_1e8
        )
        drift_1e8 = (equity_mtm_1e8 - reconciled_equity_1e8) + extra_drift_1e8
        max_abs_drift_1e8 = max(stored_max_drift, abs(drift_1e8))

        base_summary.update(
            {
                "present": True,
                "schema_version": persisted.get("schema_version"),
                "drift_1e8": drift_1e8,
                "max_abs_drift_1e8": max_abs_drift_1e8,
                "initial_capital": _from_1e8(e0_1e8),
                "cash_settled": _from_1e8(cash_settled_1e8),
                "cash_unsettled": _from_1e8(cash_unsettled_1e8),
                "div_receivable_net": _from_1e8(div_recv_1e8),
                "equity_mtm": _from_1e8(equity_mtm_1e8),
                "realized_pnl": _from_1e8(realized_pnl_1e8),
                "cum_div_net": _from_1e8(cum_div_net_1e8),
                "cum_fees": _from_1e8(cum_fees_1e8),
                "cash_settled_1e8": cash_settled_1e8,
                "cash_unsettled_1e8": cash_unsettled_1e8,
                "div_receivable_net_1e8": div_recv_1e8,
                "equity_mtm_1e8": equity_mtm_1e8,
                "last_rebalance_month": persisted.get("last_rebalance_month"),
                "last_signal_date": persisted.get("last_signal_date"),
                "last_exec_date": persisted.get("last_exec_date"),
            }
        )
        return base_summary, pos_mtm_map

    def _build_clock_block(
        self,
        alpaca_snap: dict[str, Any],
        today_ny: date,
        *,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        now_utc_dt = now_utc or datetime.now(tz=timezone.utc)
        if now_utc_dt.tzinfo is None:
            now_utc_dt = now_utc_dt.replace(tzinfo=timezone.utc)
        else:
            now_utc_dt = now_utc_dt.astimezone(timezone.utc)

        clk = alpaca_snap.get("clock")
        cal = alpaca_snap.get("calendar") or []

        is_open_opt: bool | None = bool(clk.get("is_open")) if isinstance(clk, dict) else None
        ts_dt = (
            _parse_iso_timestamp_utc(str(clk.get("timestamp") or ""))
            if isinstance(clk, dict)
            else None
        )
        ref_dt = ts_dt or now_utc_dt
        ref_et = _utc_to_ny_et(ref_dt)
        open_dt = _parse_iso_timestamp_utc(clk.get("next_open")) if isinstance(clk, dict) else None
        next_open_later_day = (
            _utc_to_ny_et(open_dt).date() > today_ny if open_dt is not None else False
        )
        past_regular_close_et = (
            ref_et.date() > today_ny
            or (ref_et.date() == today_ny and (ref_et.hour, ref_et.minute) >= (16, 0))
        )
        market_closed_for_day = (is_open_opt is not True) and (
            next_open_later_day or past_regular_close_et
        )

        next_first_td = compute_next_first_trading_day_fallback(
            today_ny, market_closed_for_day=market_closed_for_day
        )
        if isinstance(cal, list) and cal:
            today_iso = today_ny.isoformat()
            ym_cur = today_ny.strftime("%Y-%m")
            next_year = today_ny.year + (1 if today_ny.month == 12 else 0)
            next_month = 1 if today_ny.month == 12 else today_ny.month + 1
            ym_next = f"{next_year:04d}-{next_month:02d}"
            cur_month_dates = sorted(
                d["date"]
                for d in cal
                if isinstance(d, dict)
                and isinstance(d.get("date"), str)
                and d["date"].startswith(ym_cur)
            )
            next_month_dates = sorted(
                d["date"]
                for d in cal
                if isinstance(d, dict)
                and isinstance(d.get("date"), str)
                and d["date"].startswith(ym_next)
            )
            if cur_month_dates and (
                today_iso < cur_month_dates[0]
                or (today_iso == cur_month_dates[0] and not market_closed_for_day)
            ):
                next_first_td = cur_month_dates[0]
            elif next_month_dates:
                next_first_td = next_month_dates[0]

        if isinstance(clk, dict):
            is_open = bool(clk.get("is_open"))
            ts_utc = str(clk.get("timestamp") or now_utc_dt.isoformat())
            next_open = clk.get("next_open")
            next_close = clk.get("next_close")
            countdown_secs: int | None = None
            if open_dt is not None:
                countdown_secs = max(0, int((open_dt - ref_dt).total_seconds()))
            return {
                "is_open": is_open,
                "timestamp_utc": ts_utc,
                "next_open_utc": next_open,
                "next_close_utc": next_close,
                "countdown_to_next_open_secs": 0 if is_open else countdown_secs,
                "countdown_label": _format_countdown(countdown_secs, is_open),
                "next_first_trading_day": next_first_td,
                "source": "ALPACA_CLOCK",
            }

        return {
            "is_open": None,
            "timestamp_utc": now_utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "next_open_utc": None,
            "next_close_utc": None,
            "countdown_to_next_open_secs": None,
            "countdown_label": "LOCAL FALLBACK",
            "next_first_trading_day": next_first_td,
            "source": "LOCAL_FALLBACK",
        }

    def _build_equity_curve(
        self,
        persisted: dict[str, Any] | None,
        ledger_summary: dict[str, Any],
        account_block: dict[str, Any],
        series_map: dict[str, dict[str, Any]],
        today_ny_iso: str,
    ) -> list[dict[str, Any]]:
        points: list[dict[str, Any]] = []
        if persisted is not None and ledger_summary.get("present"):
            ld = persisted.get("ledger") or {}
            orders = ld.get("orders") or []
            e0 = float(ledger_summary.get("initial_capital") or 0.0)
            first_date = parse_iso_date_field(persisted.get("first_paper_run_date"))
            if not first_date and orders and isinstance(orders[0], dict):
                first_date = orders[0].get("date")
            if not first_date:
                first_date = persisted.get("last_exec_date") or today_ny_iso

            if e0 > 0.0:
                points.append(
                    {"date": first_date, "equity": round(e0, 2), "source": "ledger_initial"}
                )

            # Reconstruct daily MTM trajectory from order history + closes when orders exist
            if orders and series_map:
                order_dates = sorted(
                    {
                        o.get("date")
                        for o in orders
                        if isinstance(o, dict) and isinstance(o.get("date"), str)
                    }
                )
                start_d = order_dates[0] if order_dates else first_date
                all_dates = sorted(
                    {
                        b["date"]
                        for s in series_map.values()
                        for b in s.get("bars", [])
                        if b["date"] >= start_d
                    }
                )
                close_by_sym_date = {
                    sym: {b["date"]: float(b["close"]) for b in s.get("bars", [])}
                    for sym, s in series_map.items()
                }
                cash_running = e0
                qty_running: dict[str, float] = {}
                orders_by_date: dict[str, list[dict[str, Any]]] = {}
                for o in orders:
                    if isinstance(o, dict) and isinstance(o.get("date"), str):
                        orders_by_date.setdefault(o["date"], []).append(o)
                last_known_px: dict[str, float] = {}
                for d in all_dates:
                    for o in orders_by_date.get(d, []):
                        sym = str(o.get("ticker") or "")
                        side = str(o.get("side") or "").upper()
                        qty = _from_1e8(_safe_int(o.get("qty_1e8"), 0))
                        notional = _from_1e8(_safe_int(o.get("notional_1e8"), 0))
                        fee = _from_1e8(_safe_int(o.get("fee_1e8"), 0))
                        resid = _from_1e8(_safe_int(o.get("round_resid_1e8"), 0))
                        if side == "BUY":
                            cash_running -= notional + fee + resid
                            qty_running[sym] = qty_running.get(sym, 0.0) + qty
                        elif side == "SELL":
                            cash_running += notional - fee
                            qty_running[sym] = max(0.0, qty_running.get(sym, 0.0) - qty)
                    pos_val = 0.0
                    for sym, q in qty_running.items():
                        if q <= 0.0:
                            continue
                        px = close_by_sym_date.get(sym, {}).get(d)
                        if px is not None:
                            last_known_px[sym] = px
                        px_use = last_known_px.get(sym, 0.0)
                        pos_val += q * px_use
                    eq_d = round(cash_running + pos_val, 2)
                    if points and points[-1]["date"] == d:
                        points[-1] = {"date": d, "equity": eq_d, "source": "ledger_mtm"}
                    else:
                        points.append({"date": d, "equity": eq_d, "source": "ledger_mtm"})

            latest_eq = round(float(ledger_summary.get("equity_mtm") or 0.0), 2)
            latest_d = persisted.get("last_exec_date") or today_ny_iso
            if latest_eq > 0.0:
                if not points:
                    points.append(
                        {"date": latest_d, "equity": latest_eq, "source": "ledger_mtm"}
                    )
                elif points[-1]["date"] == latest_d:
                    points[-1] = {
                        "date": latest_d,
                        "equity": latest_eq,
                        "source": "ledger_mtm",
                    }
                elif latest_d > points[-1]["date"]:
                    points.append(
                        {"date": latest_d, "equity": latest_eq, "source": "ledger_mtm"}
                    )
            return points

        alpaca_eq = account_block.get("equity")
        if alpaca_eq is not None and alpaca_eq > 0.0:
            points.append(
                {
                    "date": today_ny_iso,
                    "equity": round(float(alpaca_eq), 2),
                    "source": "alpaca_cold_start",
                }
            )
        return points

    def build_state(self) -> dict[str, Any]:
        """Construct complete sanitized /api/state snapshot."""
        env_cfg, secrets = self._load_env_and_secrets()
        universe = self._active_universe(env_cfg)
        spec = UNIVERSES[universe]
        risky_tickers: tuple[str, ...] = spec["risky"]
        cash_ticker: str = spec["cash"]
        all_tickers: tuple[str, ...] = (*risky_tickers, cash_ticker)

        state_dir = self._resolve_path(env_cfg, "VORTEX_STATE_DIR", "state")
        cache_dir = self._resolve_path(env_cfg, "VORTEX_CACHE_DIR", "data_cache")
        drain_lock_path = self._resolve_path(env_cfg, "VORTEX_DRAIN_LOCK", "DRAIN_MODE.lock")
        live_armed_path = self._resolve_path(
            env_cfg, "VORTEX_LIVE_UNLOCK_FILE", "LIVE_ARMED.lock"
        )

        now_utc_dt = datetime.now(tz=timezone.utc)
        today_ny = _utc_to_ny_et(now_utc_dt).date()
        today_ny_iso = today_ny.isoformat()
        now_utc_iso = now_utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        persisted = self._load_persisted_state(state_dir)
        journal_info = verify_audit_journal(state_dir / "audit_ledger.jsonl")

        # Load Alpaca snapshot & all 5 daily ETF series (ALPACA_SIP batch primary -> Yahoo -> Disk)
        series_map: dict[str, dict[str, Any]] = {}
        ptr_full_map: dict[str, list[float]] = {}
        yz_full_map: dict[str, list[float | None]] = {}
        latest_prices: dict[str, float] = {}
        pillar_sources_by_sym: dict[str, str] = {}
        pillar_last_dates: dict[str, str | None] = {}

        def _load_universe_series() -> dict[str, tuple[dict[str, Any] | None, str | None]]:
            if not self.no_network:
                self._fetch_alpaca_sip_batch(all_tickers, env_cfg, secrets)
            return {
                sym: self._load_market_series(sym, cache_dir, secrets)
                for sym in all_tickers
            }

        with ThreadPoolExecutor(max_workers=2) as pool:
            alpaca_fut = pool.submit(self._fetch_alpaca_snapshot, env_cfg, secrets)
            series_fut = pool.submit(_load_universe_series)
            alpaca_snap = alpaca_fut.result()
            loaded_series = series_fut.result()

        for sym in all_tickers:
            s, _err = loaded_series[sym]
            if s is not None and s.get("bars"):
                series_map[sym] = s
                ptr_full_map[sym] = compute_causal_total_return(
                    s["bars"], s["dividends"], s["splits"], DEFAULT_WHT
                )
                yz_full_map[sym] = compute_yang_zhang_series(
                    s["bars"], s["dividends"], s["splits"], DEFAULT_WHT, YZ_WINDOW, YZ_FLOOR
                )
                latest_prices[sym] = float(s["bars"][-1]["close"])
                pillar_sources_by_sym[sym] = str(s.get("source") or "DISK_CACHE")
                pillar_last_dates[sym] = str(s.get("last_date") or s["bars"][-1]["date"])
            else:
                pillar_sources_by_sym[sym] = "ERROR"
                pillar_last_dates[sym] = None

        # Alpaca positions & account block
        alpaca_pos_map: dict[str, dict[str, Any]] = {}
        for p in alpaca_snap.get("positions") or []:
            if isinstance(p, dict) and p.get("symbol"):
                sym = str(p["symbol"]).upper()
                alpaca_pos_map[sym] = p
                cur_px = _safe_float(p.get("current_price"))
                if cur_px is not None and cur_px > 0.0:
                    latest_prices[sym] = cur_px

        acct_raw = alpaca_snap.get("account")
        if isinstance(acct_raw, dict):
            cash_val = _safe_float(acct_raw.get("cash"))
            nmbp_val = _safe_float(acct_raw.get("non_marginable_buying_power"))
            eq_val = _safe_float(acct_raw.get("equity"))
            cash_0x = (
                max(0.0, min(cash_val, nmbp_val))
                if (cash_val is not None and nmbp_val is not None)
                else cash_val
            )
            account_block: dict[str, Any] = {
                "mode": alpaca_snap["mode"],
                "status": str(acct_raw.get("status") or "UNKNOWN"),
                "currency": str(acct_raw.get("currency") or "USD"),
                "cash": cash_val,
                "non_marginable_buying_power": nmbp_val,
                "cash_0x_buying_power": cash_0x,
                "equity": eq_val,
                "pattern_day_trader": bool(acct_raw.get("pattern_day_trader", False)),
                "trading_blocked": bool(acct_raw.get("trading_blocked", False)),
                "account_blocked": bool(acct_raw.get("account_blocked", False)),
                "endpoint_host": alpaca_snap["endpoint_host"],
                "error": alpaca_snap["error"],
            }
        else:
            account_block = {
                "mode": alpaca_snap["mode"],
                "status": "NO_CREDS" if alpaca_snap["mode"] == "NO_CREDS" else "ERROR",
                "currency": "USD",
                "cash": None,
                "non_marginable_buying_power": None,
                "cash_0x_buying_power": None,
                "equity": None,
                "pattern_day_trader": None,
                "trading_blocked": None,
                "account_blocked": None,
                "endpoint_host": alpaca_snap["endpoint_host"],
                "error": alpaca_snap["error"],
            }

        ledger_summary, ledger_pos_mtm = self._compute_ledger_summary(
            persisted, journal_info, latest_prices
        )

        # Compute live causal TSMOM-RP signals across common intersection of dates
        common_dates: list[str] = []
        sig_out: dict[str, Any] | None = None
        if all(sym in series_map for sym in all_tickers):
            date_sets = [{b["date"] for b in series_map[sym]["bars"]} for sym in all_tickers]
            common_dates = sorted(set.intersection(*date_sets)) if date_sets else []
            if len(common_dates) >= max(STRATEGY_HORIZONS) + 1:
                eval_idx = len(common_dates) - 1
                eval_date = common_dates[eval_idx]
                ptr_aligned: dict[str, list[float]] = {}
                yz_at_eval: dict[str, float] = {}
                all_yz_ok = True
                for sym in all_tickers:
                    bars = series_map[sym]["bars"]
                    idx_by_d = {b["date"]: i for i, b in enumerate(bars)}
                    ptr_full = ptr_full_map[sym]
                    ptr_aligned[sym] = [ptr_full[idx_by_d[d]] for d in common_dates]
                    yz_val = yz_full_map[sym][idx_by_d[eval_date]]
                    if yz_val is None:
                        all_yz_ok = False
                        break
                    yz_at_eval[sym] = float(yz_val)
                if all_yz_ok:
                    try:
                        sig_out = compute_tsmom_rp_signals(
                            risky_tickers,
                            cash_ticker,
                            ptr_aligned,
                            yz_at_eval,
                            eval_idx,
                        )
                    except ValueError:
                        sig_out = None

        # Fallback target weights from persisted state if market data unavailable
        persisted_targets: dict[str, float] = {}
        if persisted and isinstance(persisted.get("last_target_weights"), dict):
            for k, v in persisted["last_target_weights"].items():
                fv = _safe_float(v)
                if fv is not None:
                    persisted_targets[k] = fv

        # Determine reference equity for current weight %
        alpaca_eq = account_block.get("equity")
        ledger_eq = ledger_summary.get("equity_mtm") if ledger_summary.get("present") else None

        pillars: list[dict[str, Any]] = []
        for sym in all_tickers:
            is_cash = sym == cash_ticker
            role = "CASH" if is_cash else "RISKY"
            s = series_map.get(sym)
            bars = s["bars"] if s else []

            last_date = bars[-1]["date"] if bars else None
            last_price = float(bars[-1]["close"]) if bars else latest_prices.get(sym)
            prev_close = float(bars[-2]["close"]) if len(bars) >= 2 else None
            gap_last_pct: float | None = None
            if len(bars) >= 2 and prev_close and prev_close > 0.0:
                gap_last_pct = (float(bars[-1]["open"]) / prev_close - 1.0) * 100.0

            if gap_last_pct is None:
                gap_alert = "OK"
            elif sym == "IBIT":
                if abs(gap_last_pct) > 10.0:
                    gap_alert = "CRITICAL"
                elif abs(gap_last_pct) > 5.0:
                    gap_alert = "WARN"
                else:
                    gap_alert = "OK"
            else:
                gap_alert = "WARN" if abs(gap_last_pct) > 5.0 else "OK"

            ap = alpaca_pos_map.get(sym)
            alpaca_qty = _safe_float(ap.get("qty")) if ap else 0.0
            alpaca_mv = _safe_float(ap.get("market_value")) if ap else 0.0
            alpaca_qty = alpaca_qty if alpaca_qty is not None else 0.0
            alpaca_mv = alpaca_mv if alpaca_mv is not None else 0.0

            lp = ledger_pos_mtm.get(sym)
            ledger_qty_1e8 = int(lp["qty_1e8"]) if lp else 0
            ledger_qty = _from_1e8(ledger_qty_1e8)
            ledger_cb = _from_1e8(int(lp["cost_basis_1e8"])) if lp else 0.0
            ledger_mtm = _from_1e8(int(lp["mtm_1e8"])) if lp else 0.0

            if alpaca_eq is not None and alpaca_eq > 0.0:
                cur_w_pct = (alpaca_mv / alpaca_eq) * 100.0
            elif ledger_eq is not None and ledger_eq > 0.0:
                cur_w_pct = (ledger_mtm / ledger_eq) * 100.0
            else:
                cur_w_pct = 0.0

            if sig_out is not None:
                if is_cash:
                    tgt_w = float(sig_out["cash_weight"])
                    z_val = None
                    s_val = None
                    ex21 = ex63 = ex252 = None
                    dist_flip = None
                else:
                    tgt_w = float(sig_out["risky_weights"].get(sym, 0.0))
                    z_val = float(sig_out["scores_z"].get(sym, 0.0))
                    s_val = float(sig_out["signals_s"].get(sym, 0.0))
                    ex_dict = sig_out["excess_returns"].get(sym, {})
                    ex21 = ex_dict.get(21)
                    ex63 = ex_dict.get(63)
                    ex252 = ex_dict.get(252)
                    dist_flip = sig_out["distance_to_flip_pct"].get(sym)
            else:
                if is_cash:
                    tgt_w = max(0.0, 1.0 - sum(persisted_targets.values())) if persisted_targets else 0.0
                else:
                    tgt_w = float(persisted_targets.get(sym, 0.0))
                z_val = s_val = ex21 = ex63 = ex252 = dist_flip = None

            yz_series = yz_full_map.get(sym)
            yz_latest = yz_series[-1] if (yz_series and yz_series[-1] is not None) else None
            if not is_cash and sig_out is not None and sym in sig_out["yz_vol_ann"]:
                yz_latest = float(sig_out["yz_vol_ann"][sym])

            w_max_pct = 100.0 if is_cash else (W_MAX_IBIT * 100.0 if sym == "IBIT" else W_MAX_CORE * 100.0)

            pillars.append(
                {
                    "symbol": sym,
                    "role": role,
                    "data_source": pillar_sources_by_sym.get(sym, "ERROR"),
                    "last_date": last_date,
                    "last_price": last_price,
                    "prev_close": prev_close,
                    "alpaca_qty": alpaca_qty,
                    "alpaca_market_value": alpaca_mv,
                    "ledger_qty": ledger_qty,
                    "ledger_qty_1e8": ledger_qty_1e8,
                    "ledger_cost_basis": ledger_cb,
                    "ledger_mtm": ledger_mtm,
                    "qty_diff": alpaca_qty - ledger_qty,
                    "current_weight_pct": cur_w_pct,
                    "target_weight_pct": tgt_w * 100.0,
                    "w_max_pct": w_max_pct,
                    "yz_63d_ann": yz_latest,
                    "tsmom_score": z_val,
                    "signal_s": s_val,
                    "excess_21d": ex21,
                    "excess_63d": ex63,
                    "excess_252d": ex252,
                    "gap_last_pct": gap_last_pct,
                    "gap_alert": gap_alert,
                    "distance_to_flip_pct": dist_flip,
                }
            )

        # Sanitized Alpaca orders
        alpaca_orders: list[dict[str, Any]] = []
        for o in (alpaca_snap.get("orders") or [])[:20]:
            if not isinstance(o, dict):
                continue
            alpaca_orders.append(
                {
                    "id": o.get("id"),
                    "client_order_id": o.get("client_order_id"),
                    "symbol": o.get("symbol"),
                    "side": o.get("side"),
                    "type": o.get("type"),
                    "time_in_force": o.get("time_in_force"),
                    "status": o.get("status"),
                    "qty": _safe_float(o.get("qty")),
                    "filled_qty": _safe_float(o.get("filled_qty")),
                    "filled_avg_price": _safe_float(o.get("filled_avg_price")),
                    "limit_price": _safe_float(o.get("limit_price")),
                    "submitted_at": o.get("submitted_at"),
                    "filled_at": o.get("filled_at"),
                }
            )

        journal_recent = list(reversed(journal_info["entries"][-50:]))

        # Burn-in 30 days tracking
        first_paper_str = (
            parse_iso_date_field(persisted.get("first_paper_run_date"))
            if persisted is not None
            else None
        )
        if first_paper_str is not None:
            elapsed_days = max(0, (today_ny - date.fromisoformat(first_paper_str)).days)
        else:
            elapsed_days = 0

        binary_sha, binary_path = self._find_binary_info()
        clock_block = self._build_clock_block(alpaca_snap, today_ny, now_utc=now_utc_dt)
        equity_curve = self._build_equity_curve(
            persisted, ledger_summary, account_block, series_map, today_ny_iso
        )

        unique_sources = set(pillar_sources_by_sym.values())
        if len(unique_sources) == 1:
            agg_source = next(iter(unique_sources))
        elif unique_sources:
            agg_source = "MIXED"
        else:
            agg_source = "ERROR"
        valid_last_dates = [
            d for d in pillar_last_dates.values() if isinstance(d, str) and d
        ]
        if all(sym in series_map for sym in all_tickers) and common_dates:
            last_bar_date: str | None = common_dates[-1]
        elif valid_last_dates:
            last_bar_date = max(valid_last_dates)
        else:
            last_bar_date = None
        cooldown_hosts = self._active_yahoo_cooldown_hosts()
        market_data_block = {
            "source": agg_source,
            "last_bar_date": last_bar_date,
            "yahoo_cooldown_hosts": cooldown_hosts,
            "sources_by_symbol": pillar_sources_by_sym,
            "last_date_by_symbol": pillar_last_dates,
        }

        payload = {
            "meta": {
                "universe": universe,
                "binary_sha256": binary_sha,
                "binary_path": binary_path,
                "timer_status": self._get_timer_status(),
                "drain_mode": drain_lock_path.exists(),
                "live_armed": live_armed_path.exists(),
                "readonly": True,
                "generated_at_utc": now_utc_iso,
                "burn_in": {
                    "first_paper_run_date": first_paper_str,
                    "elapsed_days": elapsed_days,
                    "required_days": REQUIRED_BURN_IN_DAYS,
                    "ready_for_live": elapsed_days >= REQUIRED_BURN_IN_DAYS,
                },
            },
            "market_data": market_data_block,
            "clock": clock_block,
            "account": account_block,
            "ledger": ledger_summary,
            "pillars": pillars,
            "orders": {
                "alpaca_orders": alpaca_orders,
                "journal_entries": journal_recent,
            },
            "equity_curve": equity_curve,
        }
        return sanitize_value(payload, secrets)

    def build_series(self, symbol: str, limit: int = 260) -> tuple[int, dict[str, Any]]:
        """Build /api/series payload for an approved ETF symbol."""
        env_cfg, secrets = self._load_env_and_secrets()
        sym = symbol.strip().upper()
        if sym in FORBIDDEN_PTP_TICKERS:
            return 400, {
                "error": f"Forbidden PTP (IRS Sec. 1446(f)) ticker blocked: {sym}",
                "readonly": True,
            }
        if sym not in ALL_ALLOWED_TICKERS:
            return 400, {
                "error": f"Unsupported ticker '{sym}'. Allowed: {sorted(ALL_ALLOWED_TICKERS)}",
                "readonly": True,
            }

        clamped_limit = max(1, min(2000, int(limit)))
        universe = self._active_universe(env_cfg)
        if sym in ("SPY", "GLD", "BIL"):
            cash_symbol = "BIL"
        elif sym in ("VOO", "GLDM", "SGOV"):
            cash_symbol = "SGOV"
        else:
            cash_symbol = UNIVERSES[universe]["cash"]

        cache_dir = self._resolve_path(env_cfg, "VORTEX_CACHE_DIR", "data_cache")
        if not self.no_network:
            active_tickers = (*UNIVERSES[universe]["risky"], UNIVERSES[universe]["cash"])
            batch_syms = (
                active_tickers
                if sym in active_tickers
                else ((sym, cash_symbol) if sym != cash_symbol else (sym,))
            )
            self._fetch_alpaca_sip_batch(batch_syms, env_cfg, secrets)
        series, err = self._load_market_series(sym, cache_dir, secrets)
        if series is None or not series.get("bars"):
            return 200, sanitize_value(
                {
                    "symbol": sym,
                    "cash_symbol": cash_symbol,
                    "universe": universe,
                    "limit": clamped_limit,
                    "total_bars": 0,
                    "data_granularity": "1d",
                    "source": "ERROR",
                    "last_date": None,
                    "bars": [],
                    "dividends": {},
                    "splits": {},
                    "error": err or f"No bars available for {sym}",
                },
                secrets,
            )

        bars = series["bars"]
        dividends = series["dividends"]
        splits = series["splits"]
        ptr = compute_causal_total_return(bars, dividends, splits, DEFAULT_WHT)
        yz_series = compute_yang_zhang_series(
            bars, dividends, splits, DEFAULT_WHT, YZ_WINDOW, YZ_FLOOR
        )

        # Compute daily TSMOM score & signal_s aligned against cash_symbol (for risky ETFs)
        tsmom_by_date: dict[str, tuple[float, float]] = {}
        if sym != cash_symbol:
            cash_series, _ = self._load_market_series(cash_symbol, cache_dir, secrets)
            if cash_series is not None and cash_series.get("bars"):
                c_bars = cash_series["bars"]
                c_ptr = compute_causal_total_return(
                    c_bars, cash_series["dividends"], cash_series["splits"], DEFAULT_WHT
                )
                sym_idx_by_d = {b["date"]: i for i, b in enumerate(bars)}
                c_idx_by_d = {b["date"]: i for i, b in enumerate(c_bars)}
                common_dates = sorted(set(sym_idx_by_d.keys()) & set(c_idx_by_d.keys()))
                if len(common_dates) >= max(STRATEGY_HORIZONS) + 1:
                    aligned_sym_ptr = [ptr[sym_idx_by_d[d]] for d in common_dates]
                    aligned_c_ptr = [c_ptr[c_idx_by_d[d]] for d in common_dates]
                    aligned_yz = [yz_series[sym_idx_by_d[d]] for d in common_dates]
                    max_h = max(STRATEGY_HORIZONS)
                    horizon_denoms = [
                        (h, hw, math.sqrt(float(h) / float(ANNUAL_TRADING_DAYS)))
                        for h, hw in zip(STRATEGY_HORIZONS, STRATEGY_HORIZON_WEIGHTS)
                    ]
                    for idx in range(max_h, len(common_dates)):
                        yz_i = aligned_yz[idx]
                        if yz_i is None or yz_i <= 0.0:
                            continue
                        p_now = aligned_sym_ptr[idx]
                        c_now = aligned_c_ptr[idx]
                        z_i = 0.0
                        for h, hw, sqrt_h_yr in horizon_denoms:
                            r_i = p_now / aligned_sym_ptr[idx - h] - 1.0
                            r_c = c_now / aligned_c_ptr[idx - h] - 1.0
                            z_i += hw * (r_i - r_c) / (yz_i * sqrt_h_yr)
                        s_i = max(0.0, math.tanh(z_i / PHI))
                        tsmom_by_date[common_dates[idx]] = (z_i, s_i)

        total_bars = len(bars)
        start_idx = max(0, total_bars - clamped_limit)
        out_bars: list[dict[str, Any]] = []
        for i in range(start_idx, total_bars):
            b = bars[i]
            d = b["date"]
            zs = tsmom_by_date.get(d)
            out_bars.append(
                {
                    "date": d,
                    "open": b["open"],
                    "high": b["high"],
                    "low": b["low"],
                    "close": b["close"],
                    "volume": b["volume"],
                    "p_tr": ptr[i],
                    "yz_63d": yz_series[i],
                    "tsmom_score": zs[0] if zs is not None else None,
                    "signal_s": zs[1] if zs is not None else None,
                }
            )

        first_slice_date = out_bars[0]["date"] if out_bars else ""
        sliced_divs = {d: amt for d, amt in dividends.items() if d >= first_slice_date}
        sliced_splits = {
            d: [sp[0], sp[1]] for d, sp in splits.items() if d >= first_slice_date
        }

        payload = {
            "symbol": sym,
            "cash_symbol": cash_symbol,
            "universe": universe,
            "limit": clamped_limit,
            "total_bars": total_bars,
            "data_granularity": "1d",
            "source": str(series.get("source") or "DISK_CACHE"),
            "last_date": bars[-1]["date"],
            "bars": out_bars,
            "dividends": sliced_divs,
            "splits": sliced_splits,
        }
        return 200, sanitize_value(payload, secrets)

    def build_audit_text(self) -> str:
        """Render the 6-section plain-text institutional audit report."""
        _env_cfg, secrets = self._load_env_and_secrets()
        st = self.build_state()
        meta = st["meta"]
        mkt = st["market_data"]
        burn = meta["burn_in"]
        clk = st["clock"]
        acct = st["account"]
        ld = st["ledger"]
        pillars = st["pillars"]
        alpaca_orders = st["orders"]["alpaca_orders"]
        journal_entries = st["orders"]["journal_entries"]
        cooldown_hosts = mkt.get("yahoo_cooldown_hosts") or []
        cooldown_str = ",".join(cooldown_hosts) if cooldown_hosts else "NONE"

        def _fmt_usd(v: float | None) -> str:
            return f"${v:,.2f}" if v is not None else "N/A"

        def _fmt_pct(v: float | None, signed: bool = False) -> str:
            if v is None:
                return "N/A"
            return f"{v:+.2f}%" if signed else f"{v:.2f}%"

        def _fmt_num(v: float | None, dp: int = 4) -> str:
            return f"{v:.{dp}f}" if v is not None else "N/A"

        lines: list[str] = [
            "========================================================================",
            "VORTEX-MACRO-M2B // AUDITORIA INSTITUCIONAL READ-ONLY",
            f"Generated UTC : {meta['generated_at_utc']}",
            "========================================================================",
            "",
            "1/6 IDENTIDAD, BINARIO & SHA256",
            "------------------------------------------------------------------------",
            f"Universe       : {meta['universe']}",
            f"Read-Only Mode : {meta['readonly']}",
            f"Binary Path    : {meta['binary_path']}",
            f"Binary SHA-256 : {meta['binary_sha256']}",
            f"Systemd Timer  : {meta['timer_status']}",
            f"DRAIN_MODE     : {'ACTIVE (BLOCKED)' if meta['drain_mode'] else 'OFF'}",
            f"LIVE_ARMED     : {'ARMED' if meta['live_armed'] else 'DISARMED'}",
            "",
            "2/6 RELOJ NYSE & BURN-IN 30 DIAS",
            "------------------------------------------------------------------------",
            f"Clock Source   : {clk['source']}",
            f"NYSE Is Open   : {clk['is_open']}",
            f"Timestamp UTC  : {clk['timestamp_utc']}",
            f"Next Open UTC  : {clk['next_open_utc'] or 'N/A'} ({clk['countdown_label']})",
            f"Next Close UTC : {clk['next_close_utc'] or 'N/A'}",
            f"Next 1st NYSE  : {clk['next_first_trading_day']}",
            f"Burn-In Start  : {burn['first_paper_run_date'] or 'NOT_STARTED'}",
            f"Burn-In Days   : {burn['elapsed_days']} / {burn['required_days']} "
            f"({'READY_FOR_LIVE' if burn['ready_for_live'] else 'PAPER_BURN_IN'})",
            "",
            "3/6 RECONCILIACION ALPACA VS LEDGER i128 (Drift=0)",
            "------------------------------------------------------------------------",
            f"Alpaca Mode    : {acct['mode']} | Status={acct['status']} | Host={acct['endpoint_host'] or 'N/A'}",
            f"Alpaca Equity  : {_fmt_usd(acct['equity'])} | Cash={_fmt_usd(acct['cash'])} | "
            f"NMBP={_fmt_usd(acct['non_marginable_buying_power'])} | Cash_0x={_fmt_usd(acct['cash_0x_buying_power'])}",
            f"Alpaca Flags   : PDT={acct['pattern_day_trader']} | TradingBlocked={acct['trading_blocked']} | AccountBlocked={acct['account_blocked']}",
            f"Alpaca Error   : {acct['error'] or 'NONE'}",
            f"Ledger Present : {ld['present']} | Schema={ld['schema_version'] or 'N/A'} | SCALE={ld['scale_1e8']}",
            f"Ledger Equity  : {_fmt_usd(ld['equity_mtm'])} | CashSettled={_fmt_usd(ld['cash_settled'])} | "
            f"CashUnsettled={_fmt_usd(ld['cash_unsettled'])} | DivRecv={_fmt_usd(ld['div_receivable_net'])}",
            f"Ledger PnL     : Realized={_fmt_usd(ld['realized_pnl'])} | CumDivNet={_fmt_usd(ld['cum_div_net'])} | CumFees={_fmt_usd(ld['cum_fees'])}",
            f"Ledger Drift   : Drift_1e8={ld['drift_1e8']} | MaxAbsDrift_1e8={ld['max_abs_drift_1e8']} | "
            f"LastRebal={ld['last_rebalance_month'] or 'NONE'} | LastExec={ld['last_exec_date'] or 'NONE'}",
            "",
            "4/6 MATRIZ 5 PILARES A1_4P_TSMOM_RP",
            "------------------------------------------------------------------------",
            f"Data Source    : {mkt['source']} | LastBar={mkt['last_bar_date'] or 'N/A'} | Cooldown429={cooldown_str}",
            "SYM   ROLE  PRICE      ALPC_QTY   LDGR_QTY   CUR%   TGT%   YZ63%  TSMOM_Z  SIG_S   FLIP%    GAP%    ALERT",
        ]

        for p in pillars:
            yz_pct = p["yz_63d_ann"] * 100.0 if p["yz_63d_ann"] is not None else None
            lines.append(
                f"{p['symbol']:<5} {p['role']:<5} "
                f"{(_fmt_usd(p['last_price'])):<10} "
                f"{p['alpaca_qty']:<10.4f} {p['ledger_qty']:<10.4f} "
                f"{p['current_weight_pct']:5.1f}% {p['target_weight_pct']:5.1f}% "
                f"{(_fmt_pct(yz_pct)):>6} "
                f"{(_fmt_num(p['tsmom_score'], 3)):>8} "
                f"{(_fmt_num(p['signal_s'], 3)):>7} "
                f"{(_fmt_pct(p['distance_to_flip_pct'], True)):>8} "
                f"{(_fmt_pct(p['gap_last_pct'], True)):>7} "
                f"{p['gap_alert']}"
            )

        lines.extend(
            [
                "",
                "5/6 INTEGRIDAD JOURNAL FNV-1A",
                "------------------------------------------------------------------------",
                f"Journal Entries : {ld['journal_entries']}",
                f"Checksum Status : {'OK (ALL VALID)' if ld['journal_checksum_ok'] else 'CORRUPT DETECTED'}",
                f"Corrupt Lines   : {ld['journal_corrupt_lines']}",
            ]
        )
        if ld["journal_errors"]:
            for err in ld["journal_errors"][:10]:
                lines.append(f"  ERROR: {err}")

        lines.extend(
            [
                "",
                "6/6 ULTIMAS ORDENES (ALPACA + JOURNAL)",
                "------------------------------------------------------------------------",
                f"Alpaca Orders ({len(alpaca_orders)}):",
            ]
        )
        if not alpaca_orders:
            lines.append("  (none)")
        else:
            for o in alpaca_orders[:20]:
                lines.append(
                    f"  {o.get('submitted_at') or 'N/A'} | {o.get('symbol') or '?':<5} | "
                    f"{str(o.get('side') or '?').upper():<4} | {o.get('type') or '?':<6} | "
                    f"qty={o.get('qty')} filled={o.get('filled_qty')} avg={o.get('filled_avg_price')} | "
                    f"status={o.get('status')} | cid={o.get('client_order_id') or '-'}"
                )

        lines.append(f"Journal Entries (latest {min(len(journal_entries), 15)} of {ld['journal_entries']}):")
        if not journal_entries:
            lines.append("  (none)")
        else:
            for j in journal_entries[:15]:
                chk = "OK" if j.get("checksum_ok") else "CORRUPT"
                lines.append(
                    f"  {j.get('date') or 'N/A'} | {j.get('mode') or '?':<7} | "
                    f"{j.get('event') or '?':<24} | drift={j.get('drift_1e8')} | "
                    f"fnv1a={j.get('checksum_fnv1a64') or '?'} [{chk}]"
                )

        lines.append("========================================================================")
        raw_report = "\n".join(lines) + "\n"
        return redact_secrets(raw_report, secrets)


ReadOnlyObservatoryService = ObservatoryService


# ---------------------------------------------------------------------------
# Self-Contained Institutional Dark HTML5 Dashboard (Zero External CDNs)
# ---------------------------------------------------------------------------

DASHBOARD_HTML: str = r"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VORTEX-MACRO-M2B // Read-Only Observatory</title>
<style>
:root {
  --bg: #0b1220;
  --surface: #111a2e;
  --surface-2: #0f172a;
  --border: #1e293b;
  --text: #e2e8f0;
  --muted: #94a3b8;
  --green: #22c55e;
  --red: #ef4444;
  --cyan: #38bdf8;
  --yellow: #facc15;
  --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
  --sans: system-ui, -apple-system, "Segoe UI", Roboto, Ubuntu, Cantarell, sans-serif;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: var(--sans);
  font-size: 13px;
  line-height: 1.45;
}
.wrap {
  max-width: 1480px;
  margin: 0 auto;
  padding: 14px 18px 36px;
}
header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px 16px;
  margin-bottom: 14px;
}
.brand {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.brand h1 {
  margin: 0;
  font-size: 16px;
  letter-spacing: 0.04em;
  font-family: var(--mono);
  color: var(--cyan);
}
.badges {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}
.badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 8px;
  border-radius: 999px;
  font-family: var(--mono);
  font-size: 11px;
  font-weight: 600;
  border: 1px solid var(--border);
  background: var(--surface-2);
  color: var(--text);
}
.badge.ok { border-color: rgba(34,197,94,0.45); color: var(--green); background: rgba(34,197,94,0.10); }
.badge.warn { border-color: rgba(250,204,21,0.45); color: var(--yellow); background: rgba(250,204,21,0.10); }
.badge.crit { border-color: rgba(239,68,68,0.55); color: var(--red); background: rgba(239,68,68,0.12); }
.badge.info { border-color: rgba(56,189,248,0.45); color: var(--cyan); background: rgba(56,189,248,0.10); }
.actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
button {
  background: var(--surface-2);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 6px 12px;
  font-family: var(--mono);
  font-size: 12px;
  cursor: pointer;
  transition: border-color 0.15s, background 0.15s;
}
button:hover { border-color: var(--cyan); background: #16223b; }
button.primary {
  background: rgba(56,189,248,0.16);
  border-color: rgba(56,189,248,0.55);
  color: var(--cyan);
  font-weight: 600;
}
button.active {
  background: rgba(56,189,248,0.22);
  border-color: var(--cyan);
  color: #ffffff;
}
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 14px;
}
@media (max-width: 1280px) { .kpi-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
@media (max-width: 720px) { .kpi-grid { grid-template-columns: repeat(1, minmax(0, 1fr)); } }
.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px 14px;
}
.kpi-title {
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--muted);
  margin-bottom: 6px;
  font-family: var(--mono);
}
.kpi-main {
  font-size: 20px;
  font-weight: 700;
  font-family: var(--mono);
  margin-bottom: 4px;
}
.kpi-sub {
  font-size: 11px;
  color: var(--muted);
  font-family: var(--mono);
  word-break: break-all;
}
.progress-bar {
  height: 7px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 999px;
  overflow: hidden;
  margin: 6px 0;
}
.progress-fill {
  height: 100%;
  background: linear-gradient(90deg, var(--cyan), var(--green));
  width: 0%;
  transition: width 0.3s ease;
}
.chart-header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}
.tab-group { display: flex; gap: 6px; flex-wrap: wrap; }
.canvas-wrap {
  position: relative;
  width: 100%;
}
canvas {
  display: block;
  width: 100%;
  background: #0a101d;
  border: 1px solid var(--border);
  border-radius: 8px;
}
.tooltip {
  position: absolute;
  pointer-events: none;
  display: none;
  background: rgba(11, 18, 32, 0.95);
  border: 1px solid var(--cyan);
  border-radius: 6px;
  padding: 7px 10px;
  font-family: var(--mono);
  font-size: 11px;
  color: var(--text);
  z-index: 10;
  white-space: nowrap;
}
.two-col {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
  margin: 14px 0;
}
@media (max-width: 960px) { .two-col { grid-template-columns: 1fr; } }
.section-title {
  margin: 0 0 10px;
  font-size: 13px;
  font-family: var(--mono);
  color: var(--cyan);
  text-transform: uppercase;
  letter-spacing: 0.05em;
}
.table-wrap { overflow-x: auto; }
table {
  width: 100%;
  border-collapse: collapse;
  font-family: var(--mono);
  font-size: 12px;
}
th, td {
  padding: 7px 8px;
  border-bottom: 1px solid var(--border);
  text-align: right;
  white-space: nowrap;
}
th {
  color: var(--muted);
  font-size: 11px;
  text-transform: uppercase;
  background: var(--surface-2);
}
th:first-child, td:first-child, th:nth-child(2), td:nth-child(2) { text-align: left; }
tr:hover td { background: rgba(56,189,248,0.05); }
.pos { color: var(--green); }
.neg { color: var(--red); }
.warn-txt { color: var(--yellow); }
.cyan-txt { color: var(--cyan); }
.muted-txt { color: var(--muted); }
.pill {
  display: inline-block;
  padding: 2px 6px;
  border-radius: 4px;
  font-size: 11px;
  font-weight: 700;
}
.pill.ok { background: rgba(34,197,94,0.16); color: var(--green); }
.pill.warn { background: rgba(250,204,21,0.18); color: var(--yellow); }
.pill.crit { background: rgba(239,68,68,0.22); color: var(--red); }
.pill.info { background: rgba(56,189,248,0.16); color: var(--cyan); }
pre.audit-box {
  margin: 0;
  padding: 12px;
  background: #080e1a;
  border: 1px solid var(--border);
  border-radius: 8px;
  font-family: var(--mono);
  font-size: 11.5px;
  color: #cbd5e1;
  overflow-x: auto;
  max-height: 440px;
}
#toast {
  position: fixed;
  bottom: 18px;
  right: 18px;
  background: var(--surface);
  border: 1px solid var(--green);
  color: var(--green);
  font-family: var(--mono);
  font-size: 12px;
  padding: 9px 14px;
  border-radius: 8px;
  box-shadow: 0 8px 24px rgba(0,0,0,0.45);
  opacity: 0;
  transform: translateY(8px);
  transition: opacity 0.2s, transform 0.2s;
  pointer-events: none;
  z-index: 99;
}
#toast.show { opacity: 1; transform: translateY(0); }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <h1>VORTEX-MACRO-M2B</h1>
      <div class="badges" id="headerBadges">
        <span class="badge info">READ-ONLY</span>
        <span class="badge" id="bUniverse">UNIVERSE: --</span>
        <span class="badge" id="bMode">MODE: --</span>
        <span class="badge" id="bTimer">TIMER: --</span>
        <span class="badge" id="bDrain">DRAIN: --</span>
        <span class="badge" id="bLive">LIVE: --</span>
        <span class="badge" id="bDrift">DRIFT: --</span>
        <span class="badge" id="bFnv">FNV-1a: --</span>
      </div>
    </div>
    <div class="actions">
      <button class="primary" id="btnCopyAudit" type="button">&#128203; Copiar Auditor&iacute;a</button>
      <button id="btnRefresh" type="button">&#8635; Actualizar (<span id="refreshTick">30</span>s)</button>
    </div>
  </header>

  <section class="kpi-grid">
    <div class="card">
      <div class="kpi-title">Account Cash 0x &amp; Equity</div>
      <div class="kpi-main" id="kEquity">--</div>
      <div class="kpi-sub" id="kCashSub">Cash: -- | 0x BP: --</div>
    </div>
    <div class="card">
      <div class="kpi-title">Ledger i128 &amp; Drift=0</div>
      <div class="kpi-main" id="kLedgerEq">--</div>
      <div class="kpi-sub" id="kLedgerSub">Drift_1e8: -- | Settled: --</div>
    </div>
    <div class="card">
      <div class="kpi-title">NYSE Clock &amp; Next 1st TD</div>
      <div class="kpi-main" id="kClockMain">--</div>
      <div class="kpi-sub" id="kClockSub">Next 1st NYSE: --</div>
    </div>
    <div class="card">
      <div class="kpi-title">30-Day Paper Burn-In</div>
      <div class="kpi-main" id="kBurnMain">0 / 30d</div>
      <div class="progress-bar"><div class="progress-fill" id="kBurnBar"></div></div>
      <div class="kpi-sub" id="kBurnSub">Start: NOT_STARTED</div>
    </div>
    <div class="card">
      <div class="kpi-title">Binary SHA-256 &amp; Journal</div>
      <div class="kpi-main" id="kJournalMain">--</div>
      <div class="kpi-sub" id="kShaSub">SHA256: --</div>
    </div>
    <div class="card">
      <div class="kpi-title">IBIT Gap Guard (&gt;5% / &gt;10%)</div>
      <div class="kpi-main" id="kIbitGap">--</div>
      <div class="kpi-sub" id="kIbitSub">Alert: -- | Last Date: --</div>
    </div>
  </section>

  <section class="card" style="margin-bottom: 14px;">
    <div class="chart-header">
      <div class="tab-group" id="symbolTabs"></div>
      <div class="tab-group" id="limitTabs">
        <button type="button" data-limit="63">63d</button>
        <button type="button" data-limit="120">120d</button>
        <button type="button" data-limit="260" class="active">260d</button>
      </div>
    </div>
    <div class="canvas-wrap">
      <canvas id="marketCanvas" height="360"></canvas>
      <div class="tooltip" id="chartTooltip"></div>
    </div>
  </section>

  <section class="two-col">
    <div class="card">
      <h2 class="section-title">Equity Curve (Ledger / Alpaca)</h2>
      <canvas id="equityCanvas" height="210"></canvas>
    </div>
    <div class="card">
      <h2 class="section-title">Allocation: Current vs Target &amp; Cap (%)</h2>
      <canvas id="allocCanvas" height="210"></canvas>
    </div>
  </section>

  <section class="card" style="margin-bottom: 14px;">
    <div class="chart-header">
      <h2 class="section-title" style="margin-bottom: 0;">Matriz 5 Pilares &mdash; A1_4P_TSMOM_RP (Causal Daily)</h2>
      <span class="badge info" id="pillarsDataMeta">Data Source: -- | LastBar=-- | Cooldown429=NONE</span>
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Pillar</th>
            <th>Role</th>
            <th>Last Price</th>
            <th>Alpaca Qty</th>
            <th>Ledger Qty</th>
            <th>Qty Diff</th>
            <th>Cur %</th>
            <th>Tgt % (Cap)</th>
            <th>YZ 63d</th>
            <th>Ex 21/63/252d</th>
            <th>TSMOM z / S</th>
            <th>Dist Flip</th>
            <th>Last Gap</th>
          </tr>
        </thead>
        <tbody id="pillarsBody"></tbody>
      </table>
    </div>
  </section>

  <section class="card">
    <div class="chart-header">
      <div class="tab-group" id="bottomTabs">
        <button type="button" data-tab="orders" class="active">&Uacute;ltimas 20 &Oacute;rdenes Alpaca</button>
        <button type="button" data-tab="journal">Journal audit_ledger.jsonl (FNV-1a)</button>
        <button type="button" data-tab="audit">Live Audit Preview (1/6..6/6)</button>
      </div>
      <span class="muted-txt" style="font-family:var(--mono);font-size:11px;" id="genTime">--</span>
    </div>

    <div id="tabOrders" class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Submitted</th>
            <th>Symbol</th>
            <th>Side</th>
            <th>Type / TIF</th>
            <th>Status</th>
            <th>Qty</th>
            <th>Filled</th>
            <th>Avg Px</th>
            <th>Limit Px</th>
            <th>Client Order ID</th>
          </tr>
        </thead>
        <tbody id="ordersBody"></tbody>
      </table>
    </div>

    <div id="tabJournal" class="table-wrap" style="display:none;">
      <table>
        <thead>
          <tr>
            <th>Date</th>
            <th>Event</th>
            <th>Mode</th>
            <th>Run ID</th>
            <th>Drift_1e8</th>
            <th>FNV-1a</th>
            <th>Status</th>
          </tr>
        </thead>
        <tbody id="journalBody"></tbody>
      </table>
    </div>

    <div id="tabAudit" style="display:none;">
      <pre class="audit-box" id="auditPreview">Cargando auditor&iacute;a...</pre>
    </div>
  </section>
</div>
<div id="toast"></div>

<script>
(function() {
  "use strict";

  const state = {
    data: null,
    series: null,
    selectedSymbol: null,
    selectedLimit: 260,
    activeBottomTab: "orders",
    refreshCounter: 30,
    nextOpenEpochMs: null,
    marketOpen: null,
    chartMeta: null
  };

  function $(id) { return document.getElementById(id); }

  function showToast(msg, isError) {
    const t = $("toast");
    t.textContent = msg;
    t.style.borderColor = isError ? "#ef4444" : "#22c55e";
    t.style.color = isError ? "#ef4444" : "#22c55e";
    t.classList.add("show");
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(function() { t.classList.remove("show"); }, 2600);
  }

  function fmtUsd(v) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "N/A";
    return "$" + Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtPct(v, signed) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "N/A";
    const n = Number(v);
    return (signed && n >= 0 ? "+" : "") + n.toFixed(2) + "%";
  }

  function fmtNum(v, dp) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "N/A";
    return Number(v).toFixed(dp);
  }

  function setBadge(id, text, cls) {
    const el = $(id);
    el.textContent = text;
    el.className = "badge" + (cls ? " " + cls : "");
  }

  function escHtml(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function setupCanvas(canvas, cssHeight) {
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.parentElement.getBoundingClientRect();
    const w = Math.max(260, Math.floor(rect.width));
    const h = cssHeight;
    canvas.width = Math.floor(w * dpr);
    canvas.height = Math.floor(h * dpr);
    canvas.style.height = h + "px";
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return { ctx: ctx, w: w, h: h };
  }

  function renderHeaderAndKpis(d) {
    const m = d.meta;
    const acct = d.account;
    const ld = d.ledger;
    const clk = d.clock;
    const burn = m.burn_in;

    setBadge("bUniverse", "UNIVERSE: " + m.universe.toUpperCase(), "info");
    const modeCls = acct.mode === "PAPER" ? "ok" : (acct.mode === "LIVE" ? "warn" : "crit");
    setBadge("bMode", "MODE: " + acct.mode, modeCls);
    setBadge("bTimer", "TIMER: " + m.timer_status, m.timer_status === "active" ? "ok" : "warn");
    setBadge("bDrain", "DRAIN: " + (m.drain_mode ? "ACTIVE" : "OFF"), m.drain_mode ? "crit" : "ok");
    setBadge("bLive", "LIVE: " + (m.live_armed ? "ARMED" : "SAFE"), m.live_armed ? "warn" : "ok");
    setBadge("bDrift", "DRIFT: " + ld.drift_1e8, ld.drift_1e8 === 0 ? "ok" : "crit");
    setBadge("bFnv", "FNV-1a: " + (ld.journal_checksum_ok ? "OK" : "CORRUPT"), ld.journal_checksum_ok ? "ok" : "crit");

    $("kEquity").textContent = acct.equity !== null ? fmtUsd(acct.equity) : acct.mode;
    $("kEquity").className = "kpi-main " + (acct.equity !== null ? "cyan-txt" : "warn-txt");
    $("kCashSub").textContent = "Cash: " + fmtUsd(acct.cash) + " | 0x BP: " + fmtUsd(acct.cash_0x_buying_power) + " | " + (acct.endpoint_host || "no-host");

    $("kLedgerEq").textContent = ld.present ? fmtUsd(ld.equity_mtm) : "COLD START";
    $("kLedgerEq").className = "kpi-main " + (ld.drift_1e8 === 0 ? "pos" : "neg");
    $("kLedgerSub").textContent = "Drift_1e8=" + ld.drift_1e8 + " | Settled=" + fmtUsd(ld.cash_settled) + " | T+1=" + fmtUsd(ld.cash_unsettled);

    state.marketOpen = clk.is_open;
    state.nextOpenEpochMs = clk.next_open_utc ? Date.parse(clk.next_open_utc) : null;
    updateClockDisplay(clk);

    const pct = Math.min(100, Math.round((burn.elapsed_days / Math.max(1, burn.required_days)) * 100));
    $("kBurnMain").textContent = burn.elapsed_days + " / " + burn.required_days + "d";
    $("kBurnMain").className = "kpi-main " + (burn.ready_for_live ? "pos" : "cyan-txt");
    $("kBurnBar").style.width = pct + "%";
    $("kBurnSub").textContent = "Start: " + (burn.first_paper_run_date || "NOT_STARTED") + " | " + (burn.ready_for_live ? "READY" : "PAPER ONLY");

    $("kJournalMain").textContent = ld.journal_entries + " entries (" + (ld.journal_checksum_ok ? "OK" : "ERR") + ")";
    $("kJournalMain").className = "kpi-main " + (ld.journal_checksum_ok ? "pos" : "neg");
    const sha = m.binary_sha256 || "UNAVAILABLE";
    $("kShaSub").textContent = "SHA256: " + (sha.length > 20 ? sha.slice(0, 16) + "..." + sha.slice(-8) : sha);
    $("kShaSub").title = sha;

    const ibit = (d.pillars || []).find(function(p) { return p.symbol === "IBIT"; });
    if (ibit && ibit.gap_last_pct !== null) {
      $("kIbitGap").textContent = fmtPct(ibit.gap_last_pct, true);
      $("kIbitGap").className = "kpi-main " + (ibit.gap_alert === "CRITICAL" ? "neg" : (ibit.gap_alert === "WARN" ? "warn-txt" : "pos"));
      $("kIbitSub").textContent = "Guard: " + ibit.gap_alert + " | Date: " + (ibit.last_date || "N/A");
    } else {
      $("kIbitGap").textContent = "N/A";
      $("kIbitGap").className = "kpi-main muted-txt";
      $("kIbitSub").textContent = "Guard: OK | No IBIT bar";
    }

    $("genTime").textContent = "UTC: " + m.generated_at_utc;

    const mkt = d.market_data || {};
    const mktSrc = mkt.source || "N/A";
    const mktBar = mkt.last_bar_date || "N/A";
    const cdList = Array.isArray(mkt.yahoo_cooldown_hosts) ? mkt.yahoo_cooldown_hosts : [];
    const cdTxt = cdList.length ? cdList.join(",") : "NONE";
    const mktCls = mktSrc === "ERROR"
      ? "crit"
      : (cdList.length || mktSrc === "MIXED" ? "warn" : (mktSrc === "DISK_CACHE" ? "info" : "ok"));
    setBadge("pillarsDataMeta", "Data Source: " + mktSrc + " | LastBar=" + mktBar + " | Cooldown429=" + cdTxt, mktCls);
  }

  function updateClockDisplay(clk) {
    if (!clk && state.data) clk = state.data.clock;
    if (!clk) return;
    if (state.marketOpen === true) {
      $("kClockMain").textContent = "NYSE OPEN";
      $("kClockMain").className = "kpi-main pos";
    } else if (state.nextOpenEpochMs && !Number.isNaN(state.nextOpenEpochMs)) {
      const diffSec = Math.max(0, Math.floor((state.nextOpenEpochMs - Date.now()) / 1000));
      const d = Math.floor(diffSec / 86400);
      const h = Math.floor((diffSec % 86400) / 3600);
      const mi = Math.floor((diffSec % 3600) / 60);
      const s = diffSec % 60;
      const pad = function(n) { return String(n).padStart(2, "0"); };
      $("kClockMain").textContent = (d > 0 ? d + "d " : "") + pad(h) + "h " + pad(mi) + "m " + pad(s) + "s";
      $("kClockMain").className = "kpi-main warn-txt";
    } else {
      $("kClockMain").textContent = clk.countdown_label || "CLOSED";
      $("kClockMain").className = "kpi-main muted-txt";
    }
    $("kClockSub").textContent = "Next 1st NYSE: " + (clk.next_first_trading_day || "N/A") + " (" + clk.source + ")";
  }

  function renderSymbolTabs(pillars) {
    const host = $("symbolTabs");
    if (!pillars || !pillars.length) return;
    if (!state.selectedSymbol || !pillars.some(function(p) { return p.symbol === state.selectedSymbol; })) {
      state.selectedSymbol = pillars[0].symbol;
    }
    host.innerHTML = "";
    pillars.forEach(function(p) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = p.symbol + (p.role === "CASH" ? " (CASH)" : "");
      if (p.symbol === state.selectedSymbol) btn.classList.add("active");
      btn.addEventListener("click", function() {
        state.selectedSymbol = p.symbol;
        renderSymbolTabs(pillars);
        loadSeries();
      });
      host.appendChild(btn);
    });
  }

  function renderPillarsTable(pillars) {
    const tbody = $("pillarsBody");
    tbody.innerHTML = "";
    (pillars || []).forEach(function(p) {
      const tr = document.createElement("tr");
      const gapCls = p.gap_alert === "CRITICAL" ? "crit" : (p.gap_alert === "WARN" ? "warn" : "ok");
      const diffCls = Math.abs(p.qty_diff || 0) > 1e-5 ? "warn-txt" : "muted-txt";
      const exStr = p.role === "CASH"
        ? "--"
        : (fmtPct((p.excess_21d || 0) * 100, true) + " / " + fmtPct((p.excess_63d || 0) * 100, true) + " / " + fmtPct((p.excess_252d || 0) * 100, true));
      const zStr = p.tsmom_score !== null ? (fmtNum(p.tsmom_score, 3) + " / " + fmtNum(p.signal_s, 3)) : "--";
      const zCls = p.tsmom_score === null ? "muted-txt" : (p.tsmom_score > 0 ? "pos" : "neg");
      const flipStr = p.distance_to_flip_pct !== null ? fmtPct(p.distance_to_flip_pct, true) : "--";
      const flipCls = p.distance_to_flip_pct === null ? "muted-txt" : (p.distance_to_flip_pct > 0 ? "warn-txt" : "pos");

      tr.innerHTML =
        "<td style='font-weight:700;color:#38bdf8;'>" + escHtml(p.symbol) + "</td>" +
        "<td><span class='pill " + (p.role === "CASH" ? "info" : "ok") + "'>" + escHtml(p.role) + "</span></td>" +
        "<td>" + fmtUsd(p.last_price) + " <span class='muted-txt'>(" + escHtml(p.last_date || "-") + ")</span></td>" +
        "<td>" + fmtNum(p.alpaca_qty, 4) + "</td>" +
        "<td>" + fmtNum(p.ledger_qty, 4) + "</td>" +
        "<td class='" + diffCls + "'>" + fmtNum(p.qty_diff, 4) + "</td>" +
        "<td>" + fmtPct(p.current_weight_pct, false) + "</td>" +
        "<td><strong>" + fmtPct(p.target_weight_pct, false) + "</strong> <span class='muted-txt'>/" + fmtNum(p.w_max_pct, 0) + "%</span></td>" +
        "<td>" + (p.yz_63d_ann !== null ? fmtPct(p.yz_63d_ann * 100, false) : "N/A") + "</td>" +
        "<td class='muted-txt'>" + exStr + "</td>" +
        "<td class='" + zCls + "'>" + zStr + "</td>" +
        "<td class='" + flipCls + "'>" + flipStr + "</td>" +
        "<td><span class='pill " + gapCls + "'>" + fmtPct(p.gap_last_pct, true) + " " + escHtml(p.gap_alert) + "</span></td>";
      tbody.appendChild(tr);
    });
  }

  function renderOrdersAndJournal(ordersObj) {
    const ob = $("ordersBody");
    ob.innerHTML = "";
    const ao = (ordersObj && ordersObj.alpaca_orders) || [];
    if (!ao.length) {
      ob.innerHTML = "<tr><td colspan='10' style='text-align:center;' class='muted-txt'>Sin &oacute;rdenes Alpaca recientes.</td></tr>";
    } else {
      ao.forEach(function(o) {
        const tr = document.createElement("tr");
        const sideCls = String(o.side || "").toLowerCase() === "buy" ? "pos" : "neg";
        tr.innerHTML =
          "<td>" + escHtml((o.submitted_at || "N/A").replace("T", " ").slice(0, 19)) + "</td>" +
          "<td style='font-weight:700;'>" + escHtml(o.symbol) + "</td>" +
          "<td class='" + sideCls + "'>" + escHtml(String(o.side || "").toUpperCase()) + "</td>" +
          "<td>" + escHtml((o.type || "-") + " / " + (o.time_in_force || "-")) + "</td>" +
          "<td><span class='pill info'>" + escHtml(o.status) + "</span></td>" +
          "<td>" + fmtNum(o.qty, 6) + "</td>" +
          "<td>" + fmtNum(o.filled_qty, 6) + "</td>" +
          "<td>" + fmtUsd(o.filled_avg_price) + "</td>" +
          "<td>" + fmtUsd(o.limit_price) + "</td>" +
          "<td class='muted-txt'>" + escHtml(o.client_order_id || "-") + "</td>";
        ob.appendChild(tr);
      });
    }

    const jb = $("journalBody");
    jb.innerHTML = "";
    const je = (ordersObj && ordersObj.journal_entries) || [];
    if (!je.length) {
      jb.innerHTML = "<tr><td colspan='7' style='text-align:center;' class='muted-txt'>audit_ledger.jsonl vac&iacute;o o inexistente (cold start).</td></tr>";
    } else {
      je.forEach(function(e) {
        const tr = document.createElement("tr");
        const ok = !!e.checksum_ok;
        tr.innerHTML =
          "<td>" + escHtml(e.date || "N/A") + "</td>" +
          "<td>" + escHtml(e.event || "N/A") + "</td>" +
          "<td>" + escHtml(e.mode || "N/A") + "</td>" +
          "<td class='muted-txt'>" + escHtml(e.run_id || "-") + "</td>" +
          "<td class='" + (e.drift_1e8 === 0 ? "pos" : "neg") + "'>" + escHtml(e.drift_1e8) + "</td>" +
          "<td class='muted-txt'>" + escHtml(e.checksum_fnv1a64 || "-") + "</td>" +
          "<td><span class='pill " + (ok ? "ok" : "crit") + "'>" + (ok ? "FNV-1a OK" : "CORRUPT") + "</span></td>";
        jb.appendChild(tr);
      });
    }
  }

  function drawMarketChart(series) {
    const canvas = $("marketCanvas");
    const s = setupCanvas(canvas, 360);
    const ctx = s.ctx, w = s.w, h = s.h;
    ctx.clearRect(0, 0, w, h);

    const bars = (series && series.bars) || [];
    if (!bars.length) {
      ctx.fillStyle = "#94a3b8";
      ctx.font = "13px monospace";
      ctx.fillText("Sin datos diarios disponibles para " + (series ? series.symbol : ""), 20, 40);
      state.chartMeta = null;
      return;
    }

    const padL = 14, padR = 68, padT = 18, padB = 24;
    const plotW = w - padL - padR;
    const topH = Math.floor((h - padT - padB) * 0.67);
    const gapMid = 16;
    const botTop = padT + topH + gapMid;
    const botH = (h - padB) - botTop;

    // Normalize P_TR to start at bars[0].close so overlay fits price scale cleanly
    const p0 = bars[0].p_tr || bars[0].close;
    const ptrScale = p0 > 0 ? (bars[0].close / p0) : 1.0;

    let minP = Infinity, maxP = -Infinity;
    bars.forEach(function(b) {
      const pNorm = (b.p_tr || b.close) * ptrScale;
      if (b.low < minP) minP = b.low;
      if (b.high > maxP) maxP = b.high;
      if (pNorm < minP) minP = pNorm;
      if (pNorm > maxP) maxP = pNorm;
    });
    const spanP = Math.max(1e-6, maxP - minP);
    minP -= spanP * 0.05;
    maxP += spanP * 0.05;

    const yPrice = function(v) { return padT + (1 - (v - minP) / (maxP - minP)) * topH; };
    const stepX = plotW / Math.max(1, bars.length);
    const xAt = function(i) { return padL + (i + 0.5) * stepX; };

    // Grid lines top pane
    ctx.strokeStyle = "#1e293b";
    ctx.lineWidth = 1;
    ctx.font = "10px monospace";
    ctx.fillStyle = "#94a3b8";
    for (let g = 0; g <= 4; g++) {
      const y = padT + (topH * g) / 4;
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w - padR, y); ctx.stroke();
      const val = maxP - ((maxP - minP) * g) / 4;
      ctx.fillText("$" + val.toFixed(2), w - padR + 6, y + 3);
    }

    // Candlesticks
    const bodyW = Math.max(1.5, Math.min(8, stepX * 0.62));
    bars.forEach(function(b, i) {
      const x = xAt(i);
      const up = b.close >= b.open;
      ctx.strokeStyle = up ? "#22c55e" : "#ef4444";
      ctx.fillStyle = up ? "#22c55e" : "#ef4444";
      ctx.beginPath();
      ctx.moveTo(x, yPrice(b.high));
      ctx.lineTo(x, yPrice(b.low));
      ctx.stroke();
      const yO = yPrice(b.open);
      const yC = yPrice(b.close);
      const yTop = Math.min(yO, yC);
      const bh = Math.max(1, Math.abs(yC - yO));
      ctx.fillRect(x - bodyW / 2, yTop, bodyW, bh);
    });

    // P_TR overlay line
    ctx.strokeStyle = "#38bdf8";
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    bars.forEach(function(b, i) {
      const x = xAt(i);
      const y = yPrice((b.p_tr || b.close) * ptrScale);
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.stroke();

    // Dividend markers
    const divs = series.dividends || {};
    ctx.fillStyle = "#facc15";
    bars.forEach(function(b, i) {
      if (divs[b.date]) {
        const x = xAt(i);
        const y = yPrice(b.low) + 5;
        ctx.beginPath();
        ctx.arc(x, Math.min(padT + topH - 3, y), 2.6, 0, Math.PI * 2);
        ctx.fill();
      }
    });

    // Bottom pane: TSMOM z + YZ 63d
    ctx.strokeStyle = "#1e293b";
    ctx.strokeRect(padL, botTop, plotW, botH);

    let maxAbsZ = 1.0;
    let maxYz = 0.20;
    bars.forEach(function(b) {
      if (b.tsmom_score !== null && Math.abs(b.tsmom_score) > maxAbsZ) maxAbsZ = Math.abs(b.tsmom_score);
      if (b.yz_63d !== null && b.yz_63d > maxYz) maxYz = b.yz_63d;
    });
    const yZero = botTop + botH * 0.5;
    ctx.strokeStyle = "rgba(148,163,184,0.35)";
    ctx.setLineDash([4, 4]);
    ctx.beginPath(); ctx.moveTo(padL, yZero); ctx.lineTo(w - padR, yZero); ctx.stroke();
    ctx.setLineDash([]);

    // TSMOM z bars
    bars.forEach(function(b, i) {
      if (b.tsmom_score === null) return;
      const x = xAt(i);
      const yZ = yZero - (b.tsmom_score / (maxAbsZ * 1.15)) * (botH * 0.46);
      ctx.fillStyle = b.tsmom_score >= 0 ? "rgba(56,189,248,0.55)" : "rgba(239,68,68,0.45)";
      const bw = Math.max(1, stepX * 0.65);
      ctx.fillRect(x - bw / 2, Math.min(yZero, yZ), bw, Math.max(1, Math.abs(yZ - yZero)));
    });

    // YZ 63d yellow line
    ctx.strokeStyle = "#facc15";
    ctx.lineWidth = 1.4;
    ctx.beginPath();
    let started = false;
    bars.forEach(function(b, i) {
      if (b.yz_63d === null) return;
      const x = xAt(i);
      const y = botTop + botH - (b.yz_63d / (maxYz * 1.15)) * (botH - 6) - 3;
      if (!started) { ctx.moveTo(x, y); started = true; } else { ctx.lineTo(x, y); }
    });
    ctx.stroke();

    // Legend & labels
    ctx.fillStyle = "#38bdf8";
    ctx.font = "11px monospace";
    ctx.fillText(series.symbol + " OHLC + P_TR (scaled) | Divs (yellow)", padL + 4, 13);
    ctx.fillStyle = "#94a3b8";
    ctx.font = "10px monospace";
    ctx.fillText("TSMOM z (bars) & YZ 63d (yellow)", padL + 4, botTop - 4);
    ctx.fillText("+" + maxAbsZ.toFixed(1) + "z", w - padR + 6, botTop + 10);
    ctx.fillText("0.0z", w - padR + 6, yZero + 3);
    ctx.fillStyle = "#facc15";
    ctx.fillText("YZ " + (maxYz * 100).toFixed(0) + "%", w - padR + 6, botTop + botH - 3);

    // Date ticks
    ctx.fillStyle = "#94a3b8";
    const tickCount = Math.min(6, bars.length);
    for (let t = 0; t < tickCount; t++) {
      const idx = Math.floor((t * (bars.length - 1)) / Math.max(1, tickCount - 1));
      ctx.fillText(bars[idx].date, Math.max(padL, xAt(idx) - 30), h - 7);
    }

    state.chartMeta = { bars: bars, padL: padL, plotW: plotW, stepX: stepX, w: w, h: h };
  }

  function drawEquityChart(points) {
    const canvas = $("equityCanvas");
    const s = setupCanvas(canvas, 210);
    const ctx = s.ctx, w = s.w, h = s.h;
    ctx.clearRect(0, 0, w, h);

    if (!points || !points.length) {
      ctx.fillStyle = "#94a3b8";
      ctx.font = "12px monospace";
      ctx.fillText("Cold start: sin historial de equity a\u00fan.", 18, 40);
      return;
    }

    const padL = 14, padR = 68, padT = 18, padB = 24;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;
    let minE = Infinity, maxE = -Infinity;
    points.forEach(function(pt) {
      if (pt.equity < minE) minE = pt.equity;
      if (pt.equity > maxE) maxE = pt.equity;
    });
    if (maxE - minE < 1) { minE -= 50; maxE += 50; }
    const padE = (maxE - minE) * 0.1;
    minE -= padE; maxE += padE;

    const yE = function(v) { return padT + (1 - (v - minE) / (maxE - minE)) * plotH; };
    const xE = function(i) {
      return points.length === 1 ? padL + plotW * 0.5 : padL + (i / (points.length - 1)) * plotW;
    };

    ctx.strokeStyle = "#1e293b";
    ctx.font = "10px monospace";
    ctx.fillStyle = "#94a3b8";
    for (let g = 0; g <= 3; g++) {
      const y = padT + (plotH * g) / 3;
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w - padR, y); ctx.stroke();
      const val = maxE - ((maxE - minE) * g) / 3;
      ctx.fillText("$" + val.toFixed(0), w - padR + 6, y + 3);
    }

    ctx.strokeStyle = "#22c55e";
    ctx.lineWidth = 2;
    ctx.beginPath();
    points.forEach(function(pt, i) {
      const x = xE(i), y = yE(pt.equity);
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.stroke();

    ctx.fillStyle = "#22c55e";
    points.forEach(function(pt, i) {
      if (points.length <= 20 || i === points.length - 1) {
        ctx.beginPath();
        ctx.arc(xE(i), yE(pt.equity), 3.2, 0, Math.PI * 2);
        ctx.fill();
      }
    });

    ctx.fillStyle = "#94a3b8";
    ctx.fillText(points[0].date, padL, h - 6);
    if (points.length > 1) {
      ctx.fillText(points[points.length - 1].date, w - padR - 64, h - 6);
    }
    ctx.fillStyle = "#38bdf8";
    ctx.fillText("Latest: " + fmtUsd(points[points.length - 1].equity) + " (" + points[points.length - 1].source + ")", padL + 4, 13);
  }

  function drawAllocChart(pillars) {
    const canvas = $("allocCanvas");
    const s = setupCanvas(canvas, 210);
    const ctx = s.ctx, w = s.w, h = s.h;
    ctx.clearRect(0, 0, w, h);

    if (!pillars || !pillars.length) return;
    const padL = 56, padR = 52, padT = 22, padB = 14;
    const plotW = w - padL - padR;
    const rowH = (h - padT - padB) / pillars.length;

    ctx.font = "10px monospace";
    ctx.fillStyle = "#38bdf8";
    ctx.fillText("Current %", padL, 13);
    ctx.fillStyle = "#22c55e";
    ctx.fillText("Target %", padL + 74, 13);
    ctx.fillStyle = "#facc15";
    ctx.fillText("| w_max", padL + 142, 13);

    pillars.forEach(function(p, idx) {
      const y0 = padT + idx * rowH;
      const barH = Math.max(6, (rowH - 12) / 2);
      ctx.fillStyle = "#e2e8f0";
      ctx.font = "11px monospace";
      ctx.fillText(p.symbol, 10, y0 + rowH * 0.55);

      // Track background
      ctx.fillStyle = "#111a2e";
      ctx.fillRect(padL, y0 + 2, plotW, rowH - 6);

      const curW = Math.min(100, Math.max(0, p.current_weight_pct || 0)) / 100 * plotW;
      const tgtW = Math.min(100, Math.max(0, p.target_weight_pct || 0)) / 100 * plotW;
      const capX = padL + Math.min(100, Math.max(0, p.w_max_pct || 100)) / 100 * plotW;

      ctx.fillStyle = "#38bdf8";
      ctx.fillRect(padL, y0 + 4, curW, barH);
      ctx.fillStyle = "#22c55e";
      ctx.fillRect(padL, y0 + 5 + barH, tgtW, barH);

      if (p.w_max_pct < 100) {
        ctx.strokeStyle = "#facc15";
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.moveTo(capX, y0 + 2);
        ctx.lineTo(capX, y0 + rowH - 4);
        ctx.stroke();
      }

      ctx.fillStyle = "#cbd5e1";
      ctx.font = "10px monospace";
      ctx.fillText((p.target_weight_pct || 0).toFixed(1) + "%", w - padR + 6, y0 + rowH * 0.58);
    });
  }

  function setupChartTooltip() {
    const canvas = $("marketCanvas");
    const tip = $("chartTooltip");
    canvas.addEventListener("mousemove", function(ev) {
      const meta = state.chartMeta;
      if (!meta || !meta.bars.length) { tip.style.display = "none"; return; }
      const rect = canvas.getBoundingClientRect();
      const mx = ev.clientX - rect.left;
      const idx = Math.floor((mx - meta.padL) / meta.stepX);
      if (idx < 0 || idx >= meta.bars.length) { tip.style.display = "none"; return; }
      const b = meta.bars[idx];
      tip.innerHTML =
        "<strong>" + escHtml(b.date) + "</strong><br>" +
        "O: " + fmtUsd(b.open) + " H: " + fmtUsd(b.high) + "<br>" +
        "L: " + fmtUsd(b.low) + " C: " + fmtUsd(b.close) + "<br>" +
        "P_TR: " + fmtNum(b.p_tr, 4) + "<br>" +
        "YZ 63d: " + (b.yz_63d !== null ? fmtPct(b.yz_63d * 100, false) : "N/A") + "<br>" +
        "TSMOM z: " + (b.tsmom_score !== null ? fmtNum(b.tsmom_score, 3) : "N/A") +
        " | S: " + (b.signal_s !== null ? fmtNum(b.signal_s, 3) : "N/A");
      tip.style.display = "block";
      const leftPos = Math.min(rect.width - 210, Math.max(10, mx + 14));
      tip.style.left = leftPos + "px";
      tip.style.top = "14px";
    });
    canvas.addEventListener("mouseleave", function() { tip.style.display = "none"; });
  }

  async function loadSeries() {
    if (!state.selectedSymbol) return;
    try {
      const res = await fetch("/api/series?symbol=" + encodeURIComponent(state.selectedSymbol) + "&limit=" + state.selectedLimit);
      if (!res.ok) return;
      state.series = await res.json();
      drawMarketChart(state.series);
    } catch (_e) { /* keep previous chart */ }
  }

  async function loadAuditPreview() {
    try {
      const res = await fetch("/api/audit");
      if (!res.ok) return;
      const txt = await res.text();
      $("auditPreview").textContent = txt;
    } catch (_e) { /* ignore */ }
  }

  async function refreshAll() {
    state.refreshCounter = 30;
    $("refreshTick").textContent = "30";
    try {
      const res = await fetch("/api/state");
      if (!res.ok) throw new Error("HTTP " + res.status);
      const data = await res.json();
      state.data = data;
      renderHeaderAndKpis(data);
      renderSymbolTabs(data.pillars);
      renderPillarsTable(data.pillars);
      renderOrdersAndJournal(data.orders);
      drawEquityChart(data.equity_curve);
      drawAllocChart(data.pillars);
      await loadSeries();
      if (state.activeBottomTab === "audit") {
        await loadAuditPreview();
      }
    } catch (err) {
      showToast("Error actualizando estado: " + err.message, true);
    }
  }

  async function copyAuditToClipboard() {
    try {
      const res = await fetch("/api/audit");
      if (!res.ok) throw new Error("HTTP " + res.status);
      const text = await res.text();
      $("auditPreview").textContent = text;
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        showToast("Auditor\u00eda copiada al portapapeles (" + text.length + " bytes)", false);
        return;
      }
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      if (ok) {
        showToast("Auditor\u00eda copiada (HTTP loopback fallback)", false);
      } else {
        showToast("No se pudo copiar autom\u00e1ticamente; abra tab Live Audit.", true);
      }
    } catch (err) {
      showToast("Error copiando auditor\u00eda: " + err.message, true);
    }
  }

  // Event bindings
  $("btnCopyAudit").addEventListener("click", copyAuditToClipboard);
  $("btnRefresh").addEventListener("click", refreshAll);

  Array.prototype.forEach.call($("limitTabs").querySelectorAll("button"), function(btn) {
    btn.addEventListener("click", function() {
      state.selectedLimit = Number(btn.getAttribute("data-limit")) || 260;
      Array.prototype.forEach.call($("limitTabs").querySelectorAll("button"), function(b) {
        b.classList.toggle("active", b === btn);
      });
      loadSeries();
    });
  });

  Array.prototype.forEach.call($("bottomTabs").querySelectorAll("button"), function(btn) {
    btn.addEventListener("click", function() {
      const tab = btn.getAttribute("data-tab");
      state.activeBottomTab = tab;
      Array.prototype.forEach.call($("bottomTabs").querySelectorAll("button"), function(b) {
        b.classList.toggle("active", b === btn);
      });
      $("tabOrders").style.display = tab === "orders" ? "block" : "none";
      $("tabJournal").style.display = tab === "journal" ? "block" : "none";
      $("tabAudit").style.display = tab === "audit" ? "block" : "none";
      if (tab === "audit") loadAuditPreview();
    });
  });

  window.addEventListener("resize", function() {
    if (state.series) drawMarketChart(state.series);
    if (state.data) {
      drawEquityChart(state.data.equity_curve);
      drawAllocChart(state.data.pillars);
    }
  });

  setupChartTooltip();
  refreshAll();

  setInterval(function() {
    updateClockDisplay(null);
    state.refreshCounter -= 1;
    if (state.refreshCounter <= 0) {
      refreshAll();
    } else {
      $("refreshTick").textContent = String(state.refreshCounter);
    }
  }, 1000);
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Strictly Read-Only HTTP Server (Implements ONLY do_GET; non-GET -> 405)
# ---------------------------------------------------------------------------


class ThreadingObservatoryServer(ThreadingHTTPServer):
    """Loopback-only threaded HTTP server with fast socket reuse."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        service: ObservatoryService,
    ) -> None:
        self.service = service
        super().__init__(server_address, ReadOnlyObservatoryHandler)
        # Keep service port synchronized with actual bound port (important for port=0)
        self.service.port = int(self.server_address[1])


class ReadOnlyObservatoryHandler(BaseHTTPRequestHandler):
    """Structurally read-only HTTP handler: implements ONLY do_GET."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress default stderr chatter (and never log secrets or query PII)
        return

    def handle_one_request(self) -> None:
        """Accept strictly GET requests; return 405 Method Not Allowed for any other verb."""
        try:
            self.raw_requestline = self.rfile.readline(65_537)
            if len(self.raw_requestline) > 65_536:
                self.requestline = ""
                self.request_version = ""
                self.command = ""
                self.send_error(414)
                return
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                return
            if self.command != "GET":
                self._send_method_not_allowed()
                self.wfile.flush()
                return
            self.do_GET()
            self.wfile.flush()
        except (TimeoutError, ConnectionResetError, BrokenPipeError, OSError):
            self.close_connection = True

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Vortex-ReadOnly", "true")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        self._send_bytes(status, "application/json; charset=utf-8", raw, extra_headers)

    def _send_method_not_allowed(self) -> None:
        self._send_json(
            405,
            {"error": "Method Not Allowed", "readonly": True},
            extra_headers={"Allow": "GET"},
        )

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        svc: ObservatoryService = self.server.service  # type: ignore[attr-defined]

        try:
            if route == "/" or route == "/index.html":
                self._send_bytes(
                    200,
                    "text/html; charset=utf-8",
                    DASHBOARD_HTML.encode("utf-8"),
                )
                return

            if route == "/api/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "readonly": True,
                        "port": int(self.server.server_address[1]),
                    },
                )
                return

            if route == "/api/state":
                payload = svc.build_state()
                self._send_json(200, payload)
                return

            if route == "/api/series":
                sym_vals = qs.get("symbol")
                if not sym_vals or not sym_vals[0].strip():
                    self._send_json(
                        400,
                        {"error": "Missing required query parameter 'symbol'", "readonly": True},
                    )
                    return
                limit_raw = (qs.get("limit") or ["260"])[0]
                try:
                    limit_int = int(limit_raw)
                except ValueError:
                    self._send_json(
                        400,
                        {"error": f"Invalid limit parameter: {limit_raw!r}", "readonly": True},
                    )
                    return
                status, payload = svc.build_series(sym_vals[0], limit=limit_int)
                self._send_json(status, payload)
                return

            if route == "/api/audit":
                report = svc.build_audit_text()
                self._send_bytes(
                    200,
                    "text/plain; charset=utf-8",
                    report.encode("utf-8"),
                )
                return

            self._send_json(
                404,
                {"error": "Not Found", "path": route, "readonly": True},
            )
        except Exception as exc:
            _env, secrets = svc._load_env_and_secrets()
            safe_msg = redact_secrets(f"Internal observatory error: {exc}", secrets)
            self._send_json(500, {"error": safe_msg, "readonly": True})


def create_server(
    run_dir: Path | str = ".",
    port: int = 8791,
    universe: str | None = None,
    no_network: bool = False,
) -> ThreadingObservatoryServer:
    """Create a loopback-bound (127.0.0.1) read-only observatory HTTP server."""
    service = ObservatoryService(
        run_dir=Path(run_dir),
        universe_override=universe,
        no_network=no_network,
        port=port,
    )
    return ThreadingObservatoryServer(("127.0.0.1", int(port)), service)


# ---------------------------------------------------------------------------
# Ephemeral Self-Test & CLI Entrypoint
# ---------------------------------------------------------------------------


def run_self_test(
    run_dir: Path,
    universe: str | None = None,
    no_network: bool = True,
) -> int:
    """Execute end-to-end self-test on an ephemeral 127.0.0.1 port and cleanly shut down."""
    server = create_server(
        run_dir=run_dir,
        port=0,
        universe=universe,
        no_network=no_network,
    )
    actual_port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        _env_cfg, secrets = server.service._load_env_and_secrets()
        test_sym = UNIVERSES[
            server.service._active_universe(_env_cfg)
        ]["risky"][0]

        def _req(verb: str, path: str) -> tuple[int, str]:
            conn = http.client.HTTPConnection("127.0.0.1", actual_port, timeout=60)
            try:
                conn.request(verb, path)
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", errors="replace")
                return resp.status, body
            finally:
                conn.close()

        # 1. Verify all 5 GET endpoints
        st_root, body_root = _req("GET", "/")
        assert st_root == 200, f"GET / expected 200, got {st_root}"
        assert "VORTEX-MACRO-M2B" in body_root, "GET / missing dashboard title"

        st_health, body_health = _req("GET", "/api/health")
        assert st_health == 200, f"GET /api/health expected 200, got {st_health}"
        health_json = json.loads(body_health)
        assert health_json.get("ok") is True, f"health ok!=True: {health_json}"
        assert health_json.get("readonly") is True, f"health readonly!=True: {health_json}"
        assert health_json.get("port") == actual_port, f"health port mismatch: {health_json}"

        st_state, body_state = _req("GET", "/api/state")
        assert st_state == 200, f"GET /api/state expected 200, got {st_state}"
        state_json = json.loads(body_state)
        for key in ("meta", "market_data", "clock", "account", "ledger", "pillars", "orders", "equity_curve"):
            assert key in state_json, f"/api/state missing key '{key}'"

        st_series, body_series = _req("GET", f"/api/series?symbol={test_sym}&limit=120")
        assert st_series == 200, f"GET /api/series expected 200, got {st_series}"
        series_json = json.loads(body_series)
        assert series_json.get("symbol") == test_sym, f"series symbol mismatch: {series_json}"
        assert series_json.get("data_granularity") == "1d"

        st_audit, body_audit = _req("GET", "/api/audit")
        assert st_audit == 200, f"GET /api/audit expected 200, got {st_audit}"
        for sec_hdr in (
            "1/6 IDENTIDAD, BINARIO & SHA256",
            "2/6 RELOJ NYSE & BURN-IN 30 DIAS",
            "3/6 RECONCILIACION ALPACA VS LEDGER i128 (Drift=0)",
            "4/6 MATRIZ 5 PILARES A1_4P_TSMOM_RP",
            "5/6 INTEGRIDAD JOURNAL FNV-1A",
            "6/6 ULTIMAS ORDENES (ALPACA + JOURNAL)",
        ):
            assert sec_hdr in body_audit, f"/api/audit missing header '{sec_hdr}'"
        assert "Data Source    :" in body_audit, "/api/audit missing Data Source header"

        # 2. Verify read-only 405 enforcement
        st_post, body_post = _req("POST", "/api/state")
        assert st_post == 405, f"POST /api/state expected 405, got {st_post}"

        # 3. Verify zero secret leakage across all responses
        all_bodies = (body_root, body_health, body_state, body_series, body_audit, body_post)
        for sec in secrets:
            if len(sec) >= 4:
                for b in all_bodies:
                    assert sec not in b, "Secret leaked in observatory HTTP response!"

        print(
            f"SELF-TEST PASS | port=127.0.0.1:{actual_port} | "
            f"universe={state_json['meta']['universe']} | "
            f"pillars={len(state_json['pillars'])} | "
            f"POST=405 | secrets_checked={len(secrets)}"
        )
        return 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)


def main(argv: list[str] | None = None) -> int:
    default_port = int(os.environ.get("VORTEX_WEB_PORT", "8791"))
    default_run_dir = os.environ.get("VORTEX_RUN_DIR", ".")

    parser = argparse.ArgumentParser(
        description="VORTEX-MACRO-M2B Read-Only Institutional Web Observatory (127.0.0.1)"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help=f"Loopback TCP port to bind on 127.0.0.1 (default: {default_port})",
    )
    parser.add_argument(
        "--run-dir",
        type=Path,
        default=Path(default_run_dir),
        help=f"Runtime directory containing .env, state/, data_cache/, bin/ (default: {default_run_dir})",
    )
    parser.add_argument(
        "--universe",
        type=str,
        default=None,
        help="Optional universe override ('low-ter' or 'classic')",
    )
    parser.add_argument(
        "--no-network",
        action="store_true",
        help="Disable outbound Alpaca and Yahoo Finance GET requests (offline/cache mode)",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run built-in ephemeral HTTP self-test and exit 0 on pass",
    )

    args = parser.parse_args(argv)
    if args.self_test:
        return run_self_test(
            run_dir=args.run_dir,
            universe=args.universe,
            no_network=args.no_network,
        )

    server = create_server(
        run_dir=args.run_dir,
        port=args.port,
        universe=args.universe,
        no_network=args.no_network,
    )
    bound_port = int(server.server_address[1])
    print(
        f"VORTEX-MACRO-M2B Read-Only Observatory listening on http://127.0.0.1:{bound_port} "
        f"(run_dir={server.service.run_dir})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
