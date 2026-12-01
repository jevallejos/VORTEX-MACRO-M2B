"""Market data ingestion, causal split un-adjustment, and IBIT stitching.

Uses only Python 3.12 standard library. Fetches daily (1d) bars, dividends, and
splits from Yahoo Finance v8 chart API using explicit period1=0&period2=now
(never range=max, which silently downgrades to 1mo bars). Reconstructs true raw
unadjusted OHLCV and dividend histories so backtests process splits and
dividends strictly causally without look-ahead bias.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import time
from typing import Iterable
import urllib.error
import urllib.parse
import urllib.request

SCALE_1E8 = 100_000_000

ROUTE_A_TICKERS: tuple[str, ...] = (
    "SPY",
    "VOO",
    "TLT",
    "GLD",
    "GLDM",
    "IBIT",
    "BTC-USD",
    "BIL",
    "SGOV",
)
ROUTE_B_EXTRA_TICKERS: tuple[str, ...] = ("PDBC", "EFA", "USDU")
ALL_RAW_TICKERS: tuple[str, ...] = ROUTE_A_TICKERS + ROUTE_B_EXTRA_TICKERS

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

IBIT_TER_ANNUAL: float = 0.0025

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_YAHOO_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
_NY_FIXED_TZ = timezone(timedelta(hours=-5))


class PTPViolationError(ValueError):
    """Raised when a forbidden PTP (IRS Section 1446(f)) ticker is requested."""


def validate_no_ptp(tickers: Iterable[str | None] | str) -> None:
    """Validate that no ticker belongs to FORBIDDEN_PTP_TICKERS."""
    if isinstance(tickers, str):
        items: list[str | None] = [tickers]
    else:
        items = list(tickers)
    violators = sorted(
        {
            t.upper().strip()
            for t in items
            if t is not None and t.upper().strip() in FORBIDDEN_PTP_TICKERS
        }
    )
    if violators:
        raise PTPViolationError(
            f"Forbidden PTP (IRS Sec. 1446(f)) ticker(s) blocked: {', '.join(violators)}"
        )


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _ts_to_date_str(ts: int | float, ticker: str) -> str:
    """Convert Unix timestamp to calendar date without external tzdata.

    BTC-USD trades 24/7 on UTC dates. US ETFs map NYSE timestamps (13:30-21:00
    UTC) identically to their New York calendar date using fixed UTC-5.
    """
    tz = timezone.utc if ticker.upper().strip() == "BTC-USD" else _NY_FIXED_TZ
    return datetime.fromtimestamp(int(ts), tz=tz).strftime("%Y-%m-%d")


def _extract_chart_result(raw_json: dict, ticker: str) -> dict:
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


def fetch_ticker_raw(
    ticker: str,
    cache_dir: Path | str | None = None,
    refresh: bool = False,
    timeout: int = 20,
) -> dict:
    """Fetch raw Yahoo Finance v8 daily JSON for a single ticker with disk cache."""
    validate_no_ptp([ticker])
    cache_path_dir = (
        Path(cache_dir) if cache_dir is not None else _repo_root() / "data_cache"
    )
    cache_path_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_path_dir / f"{ticker}.json"

    if not refresh and cache_file.exists():
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
        _extract_chart_result(raw, ticker)
        return raw

    period2 = int(time.time())
    encoded_ticker = urllib.parse.quote(ticker, safe="-")
    last_err: Exception | None = None

    for attempt in range(3):
        host = _YAHOO_HOSTS[attempt % len(_YAHOO_HOSTS)]
        url = (
            f"https://{host}/v8/finance/chart/{encoded_ticker}"
            f"?period1=0&period2={period2}&interval=1d&events=div,split"
        )
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": _USER_AGENT,
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8")
            raw = json.loads(body)
            _extract_chart_result(raw, ticker)
            cache_file.write_text(
                json.dumps(raw, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            return raw
        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
            ValueError,
        ) as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))

    raise RuntimeError(f"Failed to fetch Yahoo Finance data for {ticker}: {last_err}")


def _clean_split_ratio_val(val: float | int) -> int | float:
    fval = float(val)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"Invalid split ratio component: {val!r}")
    if fval.is_integer():
        return int(fval)
    return fval


def parse_unadjusted_series(raw_json: dict, ticker: str) -> dict:
    """Parse Yahoo Finance chart JSON into true raw unadjusted bars, divs, splits.

    Yahoo Finance retroactively adjusts historical quote OHLCV and dividends for
    all subsequent stock splits. To recover true raw historical prices and cash
    dividends (enabling causal forward split/dividend processing without
    look-ahead), every bar and dividend strictly prior to each split_date is
    multiplied by kappa = numerator / denominator (and volume divided by kappa).
    """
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
    bars_by_date: dict[str, dict] = {}

    n_rows = len(timestamps)
    for i in range(n_rows):
        ts = timestamps[i]
        o = opens[i] if i < len(opens) else None
        h = highs[i] if i < len(highs) else None
        lo = lows[i] if i < len(lows) else None
        c = closes[i] if i < len(closes) else None
        v = volumes[i] if i < len(volumes) else 0

        if (
            ts is None
            or o is None
            or h is None
            or lo is None
            or c is None
        ):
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
        # Keep the last valid bar if Yahoo emits duplicate timestamps for a date.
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
    for _key, item in raw_divs.items():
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
    for _key, item in raw_splits.items():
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

    # Reverse Yahoo Finance retroactive split adjustment on bars and dividends
    # strictly prior to each split_date.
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

        # Hard invariant check on clean bars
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


def _percentile(sorted_vals: list[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_vals[0]
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _summarize_gap_values(vals: list[float]) -> dict:
    n = len(vals)
    if n == 0:
        return {
            "count": 0,
            "mean": None,
            "std": None,
            "median": None,
            "p5": None,
            "p95": None,
            "p99": None,
            "min": None,
            "max": None,
            "pct_abs_gt_3pct": None,
            "pct_abs_gt_5pct": None,
            "pct_abs_gt_10pct": None,
        }
    s = sorted(vals)
    mean = sum(s) / n
    std = (
        math.sqrt(sum((x - mean) ** 2 for x in s) / (n - 1))
        if n > 1
        else 0.0
    )
    return {
        "count": n,
        "mean": mean,
        "std": std,
        "median": _percentile(s, 0.50),
        "p5": _percentile(s, 0.05),
        "p95": _percentile(s, 0.95),
        "p99": _percentile(s, 0.99),
        "min": s[0],
        "max": s[-1],
        "pct_abs_gt_3pct": sum(1 for x in s if abs(x) > 0.03) / n,
        "pct_abs_gt_5pct": sum(1 for x in s if abs(x) > 0.05) / n,
        "pct_abs_gt_10pct": sum(1 for x in s if abs(x) > 0.10) / n,
    }


def _audit_gap_slice(bars: list[dict]) -> dict:
    wknd_c2o: list[float] = []
    wknd_c2c: list[float] = []
    wkday_overnight: list[float] = []

    for i in range(1, len(bars)):
        prev = bars[i - 1]
        curr = bars[i]
        prev_dt = date.fromisoformat(prev["date"])
        curr_dt = date.fromisoformat(curr["date"])
        delta_days = (curr_dt - prev_dt).days

        c2o = curr["open"] / prev["close"] - 1.0
        c2c = curr["close"] / prev["close"] - 1.0

        crosses_weekend = (
            delta_days >= 3 or curr_dt.weekday() < prev_dt.weekday()
        )
        if crosses_weekend:
            wknd_c2o.append(c2o)
            wknd_c2c.append(c2c)
        elif delta_days == 1:
            wkday_overnight.append(c2o)

    return {
        "weekend_close_to_open": _summarize_gap_values(wknd_c2o),
        "weekend_close_to_close": _summarize_gap_values(wknd_c2c),
        "weekday_overnight": _summarize_gap_values(wkday_overnight),
    }


def compute_weekend_gap_audit(
    stitch_bars: list[dict],
    ibit_first_date: str,
) -> dict:
    """Audit weekend and overnight gaps for real IBIT, pre-IBIT stitch, and full."""
    real_bars = [b for b in stitch_bars if b["date"] >= ibit_first_date]
    pre_bars = [b for b in stitch_bars if b["date"] < ibit_first_date]
    return {
        "ibit_first_date": ibit_first_date,
        "IBIT_REAL": _audit_gap_slice(real_bars),
        "IBIT_STITCH_PRE_IBIT": _audit_gap_slice(pre_bars),
        "IBIT_STITCH_FULL": _audit_gap_slice(stitch_bars),
    }


def build_ibit_stitch(
    btc_series: dict,
    ibit_series: dict,
    nyse_dates: list[str],
    ter_annual: float = IBIT_TER_ANNUAL,
) -> tuple[dict, dict]:
    """Build causal BTC-USD -> IBIT stitched NYSE series with 0.25%/yr TER drag.

    For NYSE trading dates strictly prior to IBIT launch, scales BTC-USD OHLC by
    the launch-day basket ratio K = IBIT_open(launch) / BTC_open(launch) and
    applies a forward causal TER drag of (1 - ter_annual)^((t - launch)/365.25)
    so price decays by exactly ter_annual per year as time advances toward launch.
    For NYSE dates >= IBIT launch, uses real IBIT OHLCV directly.
    """
    if not ibit_series.get("bars"):
        raise ValueError("IBIT series has no bars")
    if not btc_series.get("bars"):
        raise ValueError("BTC-USD series has no bars")

    ibit_bars = ibit_series["bars"]
    ibit_first_bar = ibit_bars[0]
    ibit_first_date = ibit_first_bar["date"]
    launch_dt = date.fromisoformat(ibit_first_date)

    btc_by_date = {b["date"]: b for b in btc_series["bars"]}
    ibit_by_date = {b["date"]: b for b in ibit_bars}

    if ibit_first_date in btc_by_date:
        btc_anchor = float(btc_by_date[ibit_first_date]["open"])
    else:
        prior_btc = [b for b in btc_series["bars"] if b["date"] < ibit_first_date]
        if not prior_btc:
            raise ValueError(
                f"No BTC-USD bar on or before IBIT launch date {ibit_first_date}"
            )
        btc_anchor = float(prior_btc[-1]["close"])

    anchor_k = float(ibit_first_bar["open"]) / btc_anchor

    stitched_bars: list[dict] = []
    ohlc_clamped_count = 0

    for d in nyse_dates:
        if d < ibit_first_date:
            btc_bar = btc_by_date.get(d)
            if btc_bar is None:
                continue
            bar_dt = date.fromisoformat(d)
            years_rel = (bar_dt - launch_dt).days / 365.25
            ter_factor = (1.0 - ter_annual) ** years_rel
            scale = anchor_k * ter_factor

            o = float(btc_bar["open"]) * scale
            h = float(btc_bar["high"]) * scale
            lo = float(btc_bar["low"]) * scale
            c = float(btc_bar["close"]) * scale
            ch = max(h, o, c)
            cl = min(lo, o, c)
            if ch != h or cl != lo:
                ohlc_clamped_count += 1
            stitched_bars.append(
                {
                    "date": d,
                    "open": o,
                    "high": ch,
                    "low": cl,
                    "close": c,
                    "volume": int(btc_bar["volume"]),
                }
            )
        else:
            ibit_bar = ibit_by_date.get(d)
            if ibit_bar is None:
                continue
            stitched_bars.append(dict(ibit_bar))

    stitched_divs = {
        d: amt
        for d, amt in ibit_series.get("dividends", {}).items()
        if d >= ibit_first_date
    }
    stitched_splits = {
        d: sp
        for d, sp in ibit_series.get("splits", {}).items()
        if d >= ibit_first_date
    }

    stitch_series = {
        "ticker": "IBIT_STITCH",
        "bars": stitched_bars,
        "dividends": dict(sorted(stitched_divs.items())),
        "splits": dict(sorted(stitched_splits.items())),
        "raw_invalid_count": 0,
        "ohlc_clamped_count": ohlc_clamped_count,
        "ibit_first_date": ibit_first_date,
        "anchor_scale_k": anchor_k,
        "ter_annual": ter_annual,
    }
    weekend_gap_audit = compute_weekend_gap_audit(stitched_bars, ibit_first_date)
    return stitch_series, weekend_gap_audit


def _compute_common_window(
    series_map: dict[str, dict],
    tickers: Iterable[str],
    nyse_dates: list[str],
    warmup_bars: int = 252,
) -> dict:
    date_sets = [
        {b["date"] for b in series_map[t]["bars"]}
        for t in tickers
    ]
    common_set = set(nyse_dates)
    for ds in date_sets:
        common_set &= ds
    common = sorted(common_set)
    if not common:
        return {
            "tickers": list(tickers),
            "n_common_bars": 0,
            "raw_start_date": None,
            "raw_end_date": None,
            "warmup_bars": warmup_bars,
            "backtest_start_date": None,
            "backtest_end_date": None,
            "n_backtest_bars": 0,
        }

    bt_start_idx: int | None = None
    if len(common) > warmup_bars + 1:
        for i in range(warmup_bars, len(common) - 1):
            if common[i][:7] != common[i + 1][:7]:
                bt_start_idx = i
                break
        if bt_start_idx is None:
            bt_start_idx = warmup_bars

    return {
        "tickers": list(tickers),
        "n_common_bars": len(common),
        "raw_start_date": common[0],
        "raw_end_date": common[-1],
        "warmup_bars": warmup_bars,
        "warmup_end_date": common[warmup_bars] if len(common) > warmup_bars else None,
        "backtest_start_date": common[bt_start_idx] if bt_start_idx is not None else None,
        "backtest_end_date": common[-1] if bt_start_idx is not None else None,
        "n_backtest_bars": (len(common) - bt_start_idx) if bt_start_idx is not None else 0,
    }


def load_all_market_data(
    cache_dir: Path | str | None = None,
    results_dir: Path | str | None = None,
    refresh: bool = False,
    write_audit: bool = True,
) -> tuple[dict[str, dict], list[str], dict]:
    """Load, un-adjust, stitch, and audit all Phase 1A market data series."""
    validate_no_ptp(ALL_RAW_TICKERS)

    root = _repo_root()
    c_dir = Path(cache_dir) if cache_dir is not None else root / "data_cache"
    r_dir = Path(results_dir) if results_dir is not None else root / "results"
    c_dir.mkdir(parents=True, exist_ok=True)

    raw_payloads: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = {
            executor.submit(fetch_ticker_raw, ticker, c_dir, refresh): ticker
            for ticker in ALL_RAW_TICKERS
        }
        for fut in as_completed(futures):
            ticker = futures[fut]
            raw_payloads[ticker] = fut.result()

    series_map: dict[str, dict] = {}
    for ticker in ALL_RAW_TICKERS:
        series_map[ticker] = parse_unadjusted_series(raw_payloads[ticker], ticker)

    nyse_dates = [b["date"] for b in series_map["SPY"]["bars"]]
    stitch_series, weekend_gap_audit = build_ibit_stitch(
        series_map["BTC-USD"],
        series_map["IBIT"],
        nyse_dates,
        ter_annual=IBIT_TER_ANNUAL,
    )
    series_map["IBIT_STITCH"] = stitch_series

    ticker_audits: dict[str, dict] = {}
    for ticker in list(ALL_RAW_TICKERS) + ["IBIT_STITCH"]:
        s = series_map[ticker]
        bars = s["bars"]
        min_d = bars[0]["date"]
        max_d = bars[-1]["date"]
        bar_dates = {b["date"] for b in bars}
        nyse_span = [d for d in nyse_dates if min_d <= d <= max_d]
        n_missing = sum(1 for d in nyse_span if d not in bar_dates)
        clean_invalid = sum(
            1
            for b in bars
            if not (
                math.isfinite(b["open"])
                and math.isfinite(b["high"])
                and math.isfinite(b["low"])
                and math.isfinite(b["close"])
                and b["low"] > 0.0
            )
        )
        assert clean_invalid == 0, f"{ticker}: found {clean_invalid} invalid clean bars"
        ticker_audits[ticker] = {
            "min_date": min_d,
            "max_date": max_d,
            "n_bars": len(bars),
            "n_nyse_missing": n_missing,
            "n_dividends": len(s["dividends"]),
            "n_splits": len(s["splits"]),
            "splits": {k: list(v) for k, v in s["splits"].items()},
            "raw_invalid_count": s["raw_invalid_count"],
            "clean_invalid_count": clean_invalid,
            "ohlc_clamped_count": s["ohlc_clamped_count"],
        }

    ibit_first_date = stitch_series["ibit_first_date"]
    oos_dates = [
        d
        for d in nyse_dates
        if d >= ibit_first_date and d <= series_map["IBIT"]["bars"][-1]["date"]
    ]

    common_windows = {
        "route_a": _compute_common_window(
            series_map, ["SPY", "TLT", "GLD", "IBIT_STITCH", "BIL"], nyse_dates
        ),
        "route_b": _compute_common_window(
            series_map,
            ["SPY", "TLT", "GLD", "PDBC", "EFA", "USDU", "BIL"],
            nyse_dates,
        ),
        "route_a_b_shared": _compute_common_window(
            series_map,
            ["SPY", "TLT", "GLD", "IBIT_STITCH", "PDBC", "EFA", "USDU", "BIL"],
            nyse_dates,
        ),
        "a4_sgov": _compute_common_window(
            series_map,
            ["VOO", "TLT", "GLDM", "IBIT_STITCH", "SGOV", "SPY", "GLD", "BIL"],
            nyse_dates,
        ),
        "oos_2024": {
            "start_date": "2024-01-01",
            "ibit_live_start_date": ibit_first_date,
            "end_date": oos_dates[-1] if oos_dates else None,
            "n_ibit_live_bars": len(oos_dates),
        },
    }

    audit = {
        "schema_version": "1.0.0",
        "nyse_calendar": {
            "source": "SPY",
            "min_date": nyse_dates[0],
            "max_date": nyse_dates[-1],
            "n_dates": len(nyse_dates),
        },
        "ibit_stitch_meta": {
            "ibit_first_date": ibit_first_date,
            "anchor_scale_k": stitch_series["anchor_scale_k"],
            "ter_annual": IBIT_TER_ANNUAL,
        },
        "tickers": ticker_audits,
        "weekend_gap_audit": weekend_gap_audit,
        "common_windows": common_windows,
    }

    if write_audit:
        r_dir.mkdir(parents=True, exist_ok=True)
        audit_path = r_dir / "data_audit.json"
        audit_path.write_text(
            json.dumps(audit, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    return series_map, nyse_dates, audit


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch, un-adjust, stitch, and audit VORTEX-MACRO-M2B market data."
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Bypass disk cache and re-download all tickers from Yahoo Finance.",
    )
    args = parser.parse_args()

    t0 = time.perf_counter()
    _series, nyse_dates, audit = load_all_market_data(refresh=args.refresh, write_audit=True)
    elapsed = time.perf_counter() - t0

    print(
        f"Loaded {len(audit['tickers'])} series on {len(nyse_dates)} NYSE dates "
        f"in {elapsed:.2f}s."
    )
    for ticker, info in audit["tickers"].items():
        print(
            f"  {ticker:11s} {info['min_date']}..{info['max_date']} "
            f"bars={info['n_bars']:4d} miss={info['n_nyse_missing']:2d} "
            f"divs={info['n_dividends']:3d} splits={info['n_splits']} "
            f"raw_inv={info['raw_invalid_count']}"
        )
    win_a = audit["common_windows"]["route_a"]
    win_b = audit["common_windows"]["route_b"]
    win_s = audit["common_windows"]["a4_sgov"]
    print(
        f"Windows: Ruta A={win_a['backtest_start_date']}..{win_a['backtest_end_date']} | "
        f"Ruta B={win_b['backtest_start_date']}..{win_b['backtest_end_date']} | "
        f"A4 SGOV={win_s['backtest_start_date']}..{win_s['backtest_end_date']}"
    )


if __name__ == "__main__":
    main()
