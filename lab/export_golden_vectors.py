"""Deterministic golden vector exporter for cross-language (Python/Rust) parity.

Generates tests/golden_vectors_v1.json containing exact inputs and outputs for:
1. Suite 1: Causal Total Return (P_TR) with 2:1 split + $2.00 div @ 15% WHT +
   causal look-ahead invariance proof.
2. Suite 2: Yang-Zhang 63-day volatility estimator (synthetic analytical,
   floor-clamped ultra-low-vol, and fixed real SPY & TLT 64-bar NYSE windows).
3. Suite 3: Exact SCALE_1E8 PortfolioLedger & 4-step consolidated rebalancer
   over a 3-month synthetic scenario (initial buy + BIL sweep, SPY ex/pay div
   @ 15% WHT, TLT 2:1 split, deficit BIL sell rebalance, T+1 settlement, and
   surplus BIL buy rebalance) with hard Drift_1e8 == 0 at every event day.

Uses only Python 3.12 standard library.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, timedelta
import json
import math
from pathlib import Path
import sys

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from lab.backtest_engine import (
    FRICTION_PROFILES,
    PortfolioLedger,
    SCALE_1E8,
    YZ_FLOOR,
    YZ_WINDOW,
    compute_causal_total_return,
    compute_yang_zhang_components,
    rebalance_consolidated,
    to_1e8,
)
from lab.fetch_market_data import fetch_ticker_raw, parse_unadjusted_series

__all__ = [
    "build_suite_1_causal_total_return",
    "build_suite_2_yang_zhang",
    "build_suite_3_rebalance_ledger",
    "export_golden_vectors",
]


def _next_weekdays(start_iso: str, count: int) -> list[str]:
    out: list[str] = []
    cur = date.fromisoformat(start_iso)
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def build_suite_1_causal_total_return() -> dict:
    """Build 6-day synthetic raw OHLC causal total-return golden vector."""
    dates = _next_weekdays("2024-01-02", 6)
    bars = [
        {"date": dates[0], "open": 100.0, "high": 102.0, "low": 99.0, "close": 100.0, "volume": 100000},
        {"date": dates[1], "open": 101.0, "high": 105.0, "low": 100.5, "close": 104.0, "volume": 110000},
        # Day 3 (idx=2): 2:1 split -> raw price halves from ~104 to ~53
        {"date": dates[2], "open": 52.0, "high": 54.0, "low": 51.5, "close": 53.0, "volume": 220000},
        {"date": dates[3], "open": 53.5, "high": 55.0, "low": 52.8, "close": 54.0, "volume": 180000},
        # Day 5 (idx=4): $2.00 raw cash dividend @ 15% WHT (d_net = $1.70)
        {"date": dates[4], "open": 52.2, "high": 53.6, "low": 51.9, "close": 53.0, "volume": 190000},
        {"date": dates[5], "open": 53.1, "high": 54.4, "low": 52.7, "close": 54.2, "volume": 175000},
    ]
    splits = {dates[2]: [2, 1]}
    dividends = {dates[4]: 2.0}
    wht_rate = 0.15

    splits_tuple = {k: (v[0], v[1]) for k, v in splits.items()}
    ptr = compute_causal_total_return(bars, dividends, splits_tuple, wht_rate)

    steps: list[dict] = []
    for t, bar in enumerate(bars):
        dt = bar["date"]
        sp = splits_tuple.get(dt)
        kappa = (sp[0] / sp[1]) if sp is not None else 1.0
        d_raw = dividends.get(dt, 0.0)
        d_net = (1.0 - wht_rate) * d_raw
        if t == 0:
            c_prev_ex = None
            r_tr = None
        else:
            prev_c = bars[t - 1]["close"]
            d_pre = kappa * d_raw
            c_prev_ex = (prev_c - (1.0 - wht_rate) * d_pre) / kappa
            r_tr = (kappa * (bar["close"] + d_net)) / prev_c
        steps.append(
            {
                "idx": t,
                "date": dt,
                "close_raw": bar["close"],
                "kappa": kappa,
                "d_raw": d_raw,
                "d_net": d_net,
                "c_prev_ex": c_prev_ex,
                "r_tr": r_tr,
                "p_tr": ptr[t],
            }
        )

    # Causal invariance proof: mutate day 6 (idx=5) close, add future div & split
    mutated_bars = [dict(b) for b in bars]
    mutated_bars[5]["close"] = bars[5]["close"] * 1.5
    mutated_divs = dict(dividends)
    mutated_divs[dates[5]] = 3.5
    mutated_splits = dict(splits_tuple)
    mutated_splits[dates[5]] = (3, 1)
    ptr_mutated = compute_causal_total_return(
        mutated_bars, mutated_divs, mutated_splits, wht_rate
    )
    prefix_diffs = [abs(ptr[i] - ptr_mutated[i]) for i in range(5)]
    max_prefix_diff = max(prefix_diffs)
    assert max_prefix_diff == 0.0, f"Causal invariance violated: {max_prefix_diff}"
    assert ptr_mutated[5] != ptr[5], "Tail mutation must change index 5"

    return {
        "description": "6-day raw OHLC series with 2:1 split on day 3 (idx=2) and $2.00 div @ 15% WHT on day 5 (idx=4)",
        "wht_rate": wht_rate,
        "split_date": dates[2],
        "dividend_date": dates[4],
        "bars": bars,
        "dividends": dividends,
        "splits": splits,
        "steps": steps,
        "p_tr_series": ptr,
        "causal_invariance_proof": {
            "mutated_idx": 5,
            "mutated_date": dates[5],
            "mutated_close": mutated_bars[5]["close"],
            "mutated_div": 3.5,
            "mutated_split": [3, 1],
            "prefix_equal_through_idx": 4,
            "max_prefix_abs_diff": max_prefix_diff,
            "p_tr_mutated": ptr_mutated,
        },
    }


def _extract_real_window(
    ticker: str,
    cache_dir: Path,
    start_date: str = "2024-01-02",
    end_date: str = "2024-04-03",
    wht_rate: float = 0.15,
) -> dict:
    raw = fetch_ticker_raw(ticker, cache_dir=cache_dir, refresh=False)
    series = parse_unadjusted_series(raw, ticker)
    win_bars = [
        b for b in series["bars"] if start_date <= b["date"] <= end_date
    ]
    if len(win_bars) != 64:
        # Fallback: take exact 64 bars starting from first bar >= start_date
        after = [b for b in series["bars"] if b["date"] >= start_date]
        win_bars = after[:64]
    assert len(win_bars) == 64, (
        f"{ticker}: expected 64 bars for real YZ window, got {len(win_bars)}"
    )
    w_dates = {b["date"] for b in win_bars}
    win_divs = {
        d: amt for d, amt in series["dividends"].items() if d in w_dates
    }
    win_splits_t = {
        d: sp for d, sp in series["splits"].items() if d in w_dates
    }
    yz = compute_yang_zhang_components(
        win_bars,
        win_divs,
        win_splits_t,
        wht_rate=wht_rate,
        end_idx=63,
        window=YZ_WINDOW,
        vol_floor=YZ_FLOOR,
    )
    return {
        "ticker": ticker,
        "start_date": win_bars[0]["date"],
        "end_date": win_bars[-1]["date"],
        "n_bars": len(win_bars),
        "window": YZ_WINDOW,
        "vol_floor": YZ_FLOOR,
        "wht_rate": wht_rate,
        "bars": win_bars,
        "dividends": dict(sorted(win_divs.items())),
        "splits": {k: list(v) for k, v in sorted(win_splits_t.items())},
        "expected": yz,
    }


def build_suite_2_yang_zhang(cache_dir: Path) -> dict:
    """Build analytical, floor-clamped, and real SPY/TLT Yang-Zhang golden vectors."""
    # 2a. Deterministic analytical 64-bar series with mid-window dividend & 2:1 split
    syn_dates = _next_weekdays("2024-01-02", 64)
    syn_bars: list[dict] = []
    syn_divs: dict[str, float] = {syn_dates[20]: 1.25}
    syn_splits_t: dict[str, tuple[int, int]] = {syn_dates[40]: (2, 1)}
    wht_rate = 0.15

    prev_close = 100.0
    for idx, dt in enumerate(syn_dates):
        if idx == 0:
            o = 100.0
            c = 100.5
            h = 101.4
            lo = 99.3
        else:
            sp = syn_splits_t.get(dt)
            kappa = (sp[0] / sp[1]) if sp is not None else 1.0
            div_amt = syn_divs.get(dt, 0.0)
            c_ex = (prev_close - (1.0 - wht_rate) * kappa * div_amt) / kappa

            gap = 0.0045 * math.sin(0.37 * idx) + 0.0012 * math.cos(0.19 * idx)
            intraday = 0.0065 * math.cos(0.29 * idx) - 0.0015 * math.sin(0.53 * idx)
            up_wick = 0.0040 + 0.0025 * abs(math.sin(0.41 * idx))
            dn_wick = 0.0038 + 0.0022 * abs(math.cos(0.31 * idx))

            o = round(c_ex * math.exp(gap), 6)
            c = round(o * math.exp(intraday), 6)
            h = round(max(o, c) * math.exp(up_wick), 6)
            lo = round(min(o, c) * math.exp(-dn_wick), 6)
        syn_bars.append(
            {
                "date": dt,
                "open": o,
                "high": h,
                "low": lo,
                "close": c,
                "volume": 100_000 + 1_000 * idx,
            }
        )
        prev_close = c

    syn_expected = compute_yang_zhang_components(
        syn_bars,
        syn_divs,
        syn_splits_t,
        wht_rate=wht_rate,
        end_idx=63,
        window=YZ_WINDOW,
        vol_floor=YZ_FLOOR,
    )

    # 2b. Ultra-low-vol 64-bar series confirming exact 0.05 floor clamping
    low_bars: list[dict] = []
    prev_c = 100.0
    for idx, dt in enumerate(syn_dates):
        o = round(prev_c * (1.0 + 0.00005 * math.sin(idx)), 6)
        c = round(o * (1.0 + 0.00006 * math.cos(idx)), 6)
        h = round(max(o, c) * 1.00010, 6)
        lo = round(min(o, c) * 0.99990, 6)
        low_bars.append(
            {
                "date": dt,
                "open": o,
                "high": h,
                "low": lo,
                "close": c,
                "volume": 50_000,
            }
        )
        prev_c = c

    low_expected = compute_yang_zhang_components(
        low_bars,
        {},
        {},
        wht_rate=wht_rate,
        end_idx=63,
        window=YZ_WINDOW,
        vol_floor=YZ_FLOOR,
    )
    assert low_expected["sigma_yz_annual_raw"] < YZ_FLOOR
    assert low_expected["sigma_yz_annual"] == YZ_FLOOR

    real_spy = _extract_real_window("SPY", cache_dir=cache_dir)
    real_tlt = _extract_real_window("TLT", cache_dir=cache_dir)

    return {
        "synthetic_analytical": {
            "window": YZ_WINDOW,
            "vol_floor": YZ_FLOOR,
            "wht_rate": wht_rate,
            "bars": syn_bars,
            "dividends": syn_divs,
            "splits": {k: list(v) for k, v in syn_splits_t.items()},
            "expected": syn_expected,
        },
        "synthetic_floor_clamped": {
            "window": YZ_WINDOW,
            "vol_floor": YZ_FLOOR,
            "wht_rate": wht_rate,
            "bars": low_bars,
            "dividends": {},
            "splits": {},
            "expected": low_expected,
        },
        "real_spy_window": real_spy,
        "real_tlt_window": real_tlt,
    }


def build_suite_3_rebalance_ledger() -> dict:
    """Build deterministic 3-month SCALE_1E8 ledger & consolidated rebalancer vector."""
    profile = FRICTION_PROFILES["ALPACA_WHT15_2K"]
    e0_1e8 = to_1e8(profile.initial_capital_usd)
    deadband = 0.04
    cash_ticker = "BIL"
    ledger = PortfolioLedger(initial_capital_1e8=e0_1e8)

    events_out: list[dict] = []

    def _record_event(
        step_id: str,
        event_type: str,
        date_str: str,
        prices_usd: dict[str, float],
        emitted_orders: list,
        extra: dict | None = None,
    ) -> None:
        prices_1e8 = {t: to_1e8(p) for t, p in sorted(prices_usd.items())}
        snap = ledger.snapshot(date_str, prices_1e8)
        assert snap["drift_1e8"] == 0
        cash_sweep_orders = sum(1 for o in emitted_orders if o.ticker == cash_ticker)
        assert cash_sweep_orders <= 1
        entry = {
            "step_id": step_id,
            "event_type": event_type,
            "date": date_str,
            "prices_usd": prices_usd,
            "prices_1e8": prices_1e8,
            "cash_sweep_orders": cash_sweep_orders,
            "orders": [asdict(o) for o in emitted_orders],
            "snapshot": snap,
        }
        if extra:
            entry.update(extra)
        events_out.append(entry)

    # Event 1: Rebalance 1 (Initial deployment: BUY SPY, BUY TLT, 1x BUY BIL)
    p1 = {"SPY": 480.00, "TLT": 96.00, "BIL": 91.50}
    w1 = {"SPY": 0.35, "TLT": 0.35}
    ord1 = rebalance_consolidated(
        ledger=ledger,
        date_str="2024-01-31",
        settle_date="2024-02-01",
        target_weights=w1,
        prices_1e8={t: to_1e8(p) for t, p in p1.items()},
        profile=profile,
        cash_ticker=cash_ticker,
        deadband=deadband,
    )
    assert any(o.phase == "CASH_SWEEP_BUY" for o in ord1)
    _record_event(
        "E1_REBALANCE_1",
        "REBALANCE",
        "2024-01-31",
        p1,
        ord1,
        {"settle_date": "2024-02-01", "target_weights": w1},
    )

    # Event 2: Mid-month SPY dividend ex_date ($1.50 raw @ 15% WHT, pay 2024-02-20)
    p2 = {"SPY": 490.00, "TLT": 96.00, "BIL": 91.60}
    net_div_1e8 = ledger.accrue_dividend(
        ticker="SPY",
        ex_date="2024-02-15",
        pay_date="2024-02-20",
        div_amount=1.50,
        wht_bps=profile.wht_bps_for("SPY"),
    )
    assert net_div_1e8 > 0
    _record_event(
        "E2_SPY_DIV_EXDATE",
        "DIVIDEND_EX_DATE",
        "2024-02-15",
        p2,
        [],
        {
            "ticker": "SPY",
            "raw_div_usd": 1.50,
            "wht_bps": profile.wht_bps_for("SPY"),
            "pay_date": "2024-02-20",
            "net_div_accrued_1e8": net_div_1e8,
        },
    )

    # Event 3: Mid-month 2:1 split on TLT
    p3 = {"SPY": 492.00, "TLT": 48.00, "BIL": 91.62}
    ledger.apply_split("TLT", 2, 1)
    _record_event(
        "E3_TLT_SPLIT_2FOR1",
        "SPLIT",
        "2024-02-16",
        p3,
        [],
        {"ticker": "TLT", "split_ratio": [2, 1]},
    )

    # Event 4: SPY dividend pay_date -> moves from DivReceivable_net to Cash_settled
    p4 = {"SPY": 495.00, "TLT": 48.50, "BIL": 91.65}
    paid_1e8 = ledger.pay_dividends("2024-02-20")
    assert paid_1e8 == net_div_1e8
    assert ledger.div_receivable_net_1e8 == 0
    _record_event(
        "E4_SPY_DIV_PAYDATE",
        "DIVIDEND_PAY_DATE",
        "2024-02-20",
        p4,
        [],
        {"div_paid_1e8": paid_1e8},
    )

    # Event 5: Rebalance 2 (SELL TLT -> 1x SELL BIL deficit funding -> BUY SPY)
    p5 = {"SPY": 500.00, "TLT": 49.00, "BIL": 91.70}
    w5 = {"SPY": 0.70, "TLT": 0.10}
    ord5 = rebalance_consolidated(
        ledger=ledger,
        date_str="2024-02-29",
        settle_date="2024-03-01",
        target_weights=w5,
        prices_1e8={t: to_1e8(p) for t, p in p5.items()},
        profile=profile,
        cash_ticker=cash_ticker,
        deadband=deadband,
    )
    assert any(o.phase == "SELL_RISKY" and o.ticker == "TLT" for o in ord5)
    assert any(o.phase == "CASH_SWEEP_SELL" and o.ticker == "BIL" for o in ord5)
    assert any(o.phase == "BUY_RISKY" and o.ticker == "SPY" for o in ord5)
    _record_event(
        "E5_REBALANCE_2_DEFICIT",
        "REBALANCE",
        "2024-02-29",
        p5,
        ord5,
        {"settle_date": "2024-03-01", "target_weights": w5},
    )

    # Event 6: T+1 Cash settlement on 2024-03-01
    p6 = {"SPY": 502.00, "TLT": 49.10, "BIL": 91.72}
    settled_1e8 = ledger.settle_cash("2024-03-01")
    assert ledger.cash_unsettled_1e8 == 0
    _record_event(
        "E6_CASH_SETTLEMENT",
        "CASH_SETTLEMENT",
        "2024-03-01",
        p6,
        [],
        {"cash_settled_now_1e8": settled_1e8},
    )

    # Event 7: Rebalance 3 (SELL SPY -> BUY TLT -> 1x BUY BIL surplus sweep)
    p7 = {"SPY": 515.00, "TLT": 48.00, "BIL": 91.85}
    w7 = {"SPY": 0.25, "TLT": 0.40}
    ord7 = rebalance_consolidated(
        ledger=ledger,
        date_str="2024-03-28",
        settle_date="2024-04-01",
        target_weights=w7,
        prices_1e8={t: to_1e8(p) for t, p in p7.items()},
        profile=profile,
        cash_ticker=cash_ticker,
        deadband=deadband,
    )
    assert any(o.phase == "SELL_RISKY" and o.ticker == "SPY" for o in ord7)
    assert any(o.phase == "BUY_RISKY" and o.ticker == "TLT" for o in ord7)
    assert any(o.phase == "CASH_SWEEP_BUY" and o.ticker == "BIL" for o in ord7)
    _record_event(
        "E7_REBALANCE_3_SURPLUS",
        "REBALANCE",
        "2024-03-28",
        p7,
        ord7,
        {"settle_date": "2024-04-01", "target_weights": w7},
    )

    return {
        "description": "3-month exact SCALE_1E8 ledger & consolidated rebalancer parity scenario",
        "initial_capital_1e8": e0_1e8,
        "profile": asdict(profile),
        "cash_ticker": cash_ticker,
        "deadband": deadband,
        "max_abs_drift_1e8": ledger.max_abs_drift_1e8,
        "events": events_out,
    }


def export_golden_vectors(
    output_path: Path | str | None = None,
    cache_dir: Path | str | None = None,
) -> dict:
    """Build and write tests/golden_vectors_v1.json."""
    root = Path(__file__).resolve().parent.parent
    c_dir = Path(cache_dir) if cache_dir is not None else root / "data_cache"
    out_path = (
        Path(output_path)
        if output_path is not None
        else root / "tests" / "golden_vectors_v1.json"
    )

    payload = {
        "schema_version": "1.0.0",
        "scale_1e8": SCALE_1E8,
        "suite_1_causal_total_return": build_suite_1_causal_total_return(),
        "suite_2_yang_zhang": build_suite_2_yang_zhang(c_dir),
        "suite_3_rebalance_ledger_scale_1e8": build_suite_3_rebalance_ledger(),
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return payload


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    out_path = root / "tests" / "golden_vectors_v1.json"
    payload = export_golden_vectors(output_path=out_path)
    s3 = payload["suite_3_rebalance_ledger_scale_1e8"]
    print(
        f"Exported {out_path} | schema={payload['schema_version']} | "
        f"suite3_events={len(s3['events'])} | max_drift_1e8={s3['max_abs_drift_1e8']}"
    )


if __name__ == "__main__":
    main()
