"""Independent adversarial QA invariant tests for VORTEX-MACRO-M2B Phase 1A.

Every test suite derives expected values independently from closed-form
mathematics (never copying simulator code as expected outputs) and validates:
  1. TestCausalTotalReturn: closed-form split/WHT total return & zero look-ahead
     adversarial future-perturbation invariance across indicators and backtests.
  2. TestYangZhangAnalytical: closed-form Yang-Zhang (2000) variance components,
     ex-date dividend + split discontinuity immunity, and volatility floor.
  3. TestScale1E8AccountingInvariants: exact 1e8 integer accounting drift == 0,
     bounded rounding residual, dividend receivable/pay lifecycle, WHT/QII/fee
     differentials, forward & reverse splits, consolidated cash-sweep ordering,
     and 1e-8 dollar corruption negative test.
  4. TestAntiPTPBarrier: strict IRC Sec. 1446(f) PTP prohibition barrier.
  5. TestStatisticalPrimitives: Jacobi eigensolver, Participation Ratio N_eff,
     normal CDF/PPF accuracy, Deflated Sharpe Ratio, and Ledoit-Wolf p-value.
  6. TestGoldenVectorsAndRepoHygiene: golden vector exact recomputation and
     repository-wide UTF-8 (no BOM) + pure LF line-ending hygiene.
"""

from __future__ import annotations

import copy
import datetime as dt
import inspect
import json
import math
import pathlib
import random
import sys
import unittest
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# Lazy module imports so hygiene tests can also run independently
# ---------------------------------------------------------------------------

def _import_fetch() -> Any:
    import lab.fetch_market_data as mod
    return mod


def _import_engine() -> Any:
    import lab.backtest_engine as mod
    return mod


def _import_falsification() -> Any:
    import lab.run_falsification as mod
    return mod


# ---------------------------------------------------------------------------
# Minimal container/signature inspection helpers (never weaken assertions)
# ---------------------------------------------------------------------------

def _get_field(obj: Any, *names: str) -> Any:
    """Read the first matching key (dict) or attribute (object/dataclass)."""
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        raise KeyError(f"None of {names!r} found in dict keys {sorted(obj.keys())!r}")
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    raise AttributeError(f"None of {names!r} found on {type(obj).__name__}")


def _has_field(obj: Any, *names: str) -> bool:
    if isinstance(obj, dict):
        return any(name in obj for name in names)
    return any(hasattr(obj, name) for name in names)


def _extract_snapshots(result: Any) -> list[Any]:
    return list(
        _get_field(
            result,
            "snapshots",
            "daily_snapshots",
            "daily",
            "equity_curve",
            "history",
        )
    )


def _extract_orders(result: Any) -> list[Any]:
    if _has_field(result, "orders"):
        return list(_get_field(result, "orders"))
    ledger = _get_field(result, "ledger")
    return list(ledger.orders)


def _extract_ledger(result: Any) -> Any:
    return _get_field(result, "ledger")


def _order_signature(order: Any) -> tuple[Any, ...]:
    """Canonical exact tuple for bit-for-bit order equality assertions."""
    date = _get_field(order, "date", "exec_date", "trade_date")
    ticker = _get_field(order, "ticker", "symbol")
    side = str(_get_field(order, "side", "action")).upper()
    qty = _get_field(order, "shares_1e8", "qty_1e8", "quantity_1e8")
    px = _get_field(order, "fill_price_1e8", "price_1e8", "exec_price_1e8")
    fee = _get_field(order, "fee_1e8", "commission_1e8")
    return (date, ticker, side, qty, px, fee)


def _make_weekdays(start: dt.date, count: int) -> list[str]:
    """Generate `count` consecutive Monday-Friday ISO date strings."""
    dates: list[str] = []
    cur = start
    while len(dates) < count:
        if cur.weekday() < 5:
            dates.append(cur.isoformat())
        cur += dt.timedelta(days=1)
    return dates


def _make_synthetic_ohlc_series(
    dates: list[str],
    start_price: float,
    seed: int,
    drift_daily: float = 0.0003,
    vol_daily: float = 0.011,
) -> list[dict[str, Any]]:
    """Deterministic valid OHLC bar series with realistic positive prices."""
    rng = random.Random(seed)
    bars: list[dict[str, Any]] = []
    prev_close = start_price
    for i, d in enumerate(dates):
        if i == 0:
            o = start_price
        else:
            o = prev_close * math.exp(rng.gauss(drift_daily * 0.3, vol_daily * 0.45))
        c = o * math.exp(rng.gauss(drift_daily * 0.7, vol_daily * 0.85))
        hi_pad = abs(rng.gauss(0.004, 0.003)) + 0.001
        lo_pad = abs(rng.gauss(0.004, 0.003)) + 0.001
        h = max(o, c) * math.exp(hi_pad)
        low = min(o, c) * math.exp(-lo_pad)
        bars.append(
            {
                "date": d,
                "open": o,
                "high": h,
                "low": low,
                "close": c,
                "volume": 1_000_000 + i * 100,
            }
        )
        prev_close = c
    return bars


def _build_strategy_weight_fn(
    factory: Any,
    risky_tickers: list[str],
    cash_ticker: str,
) -> Any:
    """Invoke a strategy weight-function factory respecting its declared parameters."""
    sig = inspect.signature(factory)
    kwargs: dict[str, Any] = {}
    for name, param in sig.parameters.items():
        if name in ("risky_tickers", "tickers", "assets", "pillars"):
            kwargs[name] = list(risky_tickers)
        elif name in ("cash_ticker", "cash_etf", "defensive_ticker"):
            kwargs[name] = cash_ticker
        elif name == "sigma_tgt":
            kwargs[name] = 0.10
        elif name == "w_max_map":
            kwargs[name] = 0.35
        elif param.default is inspect.Parameter.empty:
            raise TypeError(
                f"Cannot infer required argument {name!r} for {factory.__name__}{sig}"
            )
    return factory(**kwargs)


def _call_snapshot(ledger: Any, date_str: str, close_prices: dict[str, float]) -> Any:
    """Call ledger.snapshot using float or 1e8 prices according to signature."""
    eng = _import_engine()
    sig = inspect.signature(ledger.snapshot)
    params = list(sig.parameters.values())
    if len(params) >= 2 and "1e8" in params[1].name:
        px_map: dict[str, Any] = {t: eng.to_1e8(p) for t, p in close_prices.items()}
    else:
        px_map = dict(close_prices)
    return ledger.snapshot(date_str, px_map)


def _construct_ledger(e0_1e8: int) -> Any:
    """Construct PortfolioLedger cleanly whether e0_1e8 is positional or keyword."""
    eng = _import_engine()
    return eng.PortfolioLedger(e0_1e8)


def _call_run_backtest(
    eng: Any,
    *,
    series_map: dict[str, dict[str, Any]],
    risky_tickers: list[str],
    cash_ticker: str | None,
    weight_fn: Any,
    profile: Any,
    execution_mode: str = "NEXT_OPEN",
    deadband: float = 0.04,
    start_date: str | None = None,
    end_date: str | None = None,
    warmup_bars: int = 252,
    yz_window: int = 63,
    div_pay_lag_days: int = 4,
    precomputed: Any = None,
) -> dict[str, Any]:
    """Call lab.backtest_engine.run_backtest using its exact public signature."""
    return eng.run_backtest(
        series_map=series_map,
        risky_tickers=risky_tickers,
        cash_ticker=cash_ticker,
        weight_fn=weight_fn,
        profile=profile,
        execution_mode=execution_mode,
        deadband=deadband,
        start_date=start_date,
        end_date=end_date,
        warmup_bars=warmup_bars,
        yz_window=yz_window,
        div_pay_lag_days=div_pay_lag_days,
        precomputed=precomputed,
    )


# ---------------------------------------------------------------------------
# 1. TestCausalTotalReturn (Closed-Form & Zero Look-Ahead)
# ---------------------------------------------------------------------------

class TestCausalTotalReturn(unittest.TestCase):
    """Independent closed-form verification of causal total return & zero look-ahead."""

    def test_hand_derived_6day_split_and_dividends_wht15_and_wht30(self) -> None:
        """Verify 6-day raw series with 2:1 split and $2.00 dividend @ 15% and 30% WHT.

        Closed-form derivation:
          t=0 (2020-01-02): C_0 = 100.0 -> P_TR[0] = 100.0
          t=1 (2020-01-03): C_1 = 105.0 -> R_1 = 105/100 = 1.05 -> P_TR[1] = 105.0
          t=2 (2020-01-06): 2:1 split (2.0, 1.0), C_2 = 55.0
              R_2 = (2.0 * 55.0) / 105.0 = 110/105 -> P_TR[2] = 110.0
          t=3 (2020-01-07): C_3 = 50.0 -> R_3 = 50/55 -> P_TR[3] = 100.0
          t=4 (2020-01-08): D_4 = $2.00 gross, C_4 = 48.0:
              @ 15% WHT: D_net = 1.70 -> R_4 = (48.0 + 1.70)/50.0 = 0.994 -> P_TR[4] = 99.4
              @ 30% WHT: D_net = 1.40 -> R_4 = (48.0 + 1.40)/50.0 = 0.988 -> P_TR[4] = 98.8
          t=5 (2020-01-09): C_5 = 50.4 (exact +5% over 48.0):
              @ 15% WHT: P_TR[5] = 99.4 * 1.05 = 104.37
              @ 30% WHT: P_TR[5] = 98.8 * 1.05 = 103.74
        """
        eng = _import_engine()
        dates = [
            "2020-01-02",
            "2020-01-03",
            "2020-01-06",
            "2020-01-07",
            "2020-01-08",
            "2020-01-09",
        ]
        closes = [100.0, 105.0, 55.0, 50.0, 48.0, 50.4]
        bars = [
            {
                "date": d,
                "open": c,
                "high": c * 1.01,
                "low": c * 0.99,
                "close": c,
                "volume": 100_000,
            }
            for d, c in zip(dates, closes)
        ]
        splits = {"2020-01-06": (2.0, 1.0)}
        dividends = {"2020-01-08": 2.00}

        expected_wht15 = [100.0, 105.0, 110.0, 100.0, 99.4, 104.37]
        expected_wht30 = [100.0, 105.0, 110.0, 100.0, 98.8, 103.74]

        actual_wht15 = eng.compute_causal_total_return(bars, dividends, splits, 0.15)
        actual_wht30 = eng.compute_causal_total_return(bars, dividends, splits, 0.30)

        self.assertEqual(len(actual_wht15), 6)
        self.assertEqual(len(actual_wht30), 6)
        for i in range(6):
            self.assertAlmostEqual(
                actual_wht15[i],
                expected_wht15[i],
                delta=1e-12,
                msg=f"WHT 15% mismatch at t={i}",
            )
            self.assertAlmostEqual(
                actual_wht30[i],
                expected_wht30[i],
                delta=1e-12,
                msg=f"WHT 30% mismatch at t={i}",
            )
        # Higher WHT must strictly reduce post-dividend total return
        self.assertGreater(actual_wht15[4], actual_wht30[4])
        self.assertGreater(actual_wht15[5], actual_wht30[5])

    def test_reverse_split_1_for_2_bil_no_spurious_jump(self) -> None:
        """Verify 1:2 reverse split (1.0, 2.0) like BIL 2017-11-30 produces zero jump."""
        eng = _import_engine()
        bars = [
            {"date": "2017-11-28", "open": 45.74, "high": 45.75, "low": 45.73, "close": 45.74, "volume": 500_000},
            {"date": "2017-11-29", "open": 45.74, "high": 45.75, "low": 45.73, "close": 45.74, "volume": 500_000},
            {"date": "2017-11-30", "open": 91.48, "high": 91.49, "low": 91.47, "close": 91.48, "volume": 500_000},
            {"date": "2017-12-01", "open": 91.48, "high": 92.00, "low": 91.45, "close": 91.9374, "volume": 500_000},
        ]
        splits = {"2017-11-30": (1.0, 2.0)}
        dividends: dict[str, float] = {}

        p_tr = eng.compute_causal_total_return(bars, dividends, splits, 0.15)
        expected = [45.74, 45.74, 45.74, 45.74 * (91.9374 / 91.48)]
        self.assertEqual(len(p_tr), 4)
        for i in range(4):
            self.assertAlmostEqual(p_tr[i], expected[i], delta=1e-12)
        # Return across reverse-split boundary must be identically 0.0
        self.assertAlmostEqual(p_tr[2] / p_tr[1] - 1.0, 0.0, delta=1e-15)

    def test_adversarial_zero_lookahead_series_and_full_backtests(self) -> None:
        """Radically mutate ALL prices, dividends, and splits strictly AFTER T_cut.

        Verifies bit-for-bit equality (1e-15 floats, exact == integers & orders):
          (a) 300-day series P_TR[0..200] and YZ[0..200] (T_cut = index 200)
          (b) Full run_backtest across TSMOM, Dual Momentum, and Faber SMA200
              in BOTH CLOSE_M and NEXT_OPEN execution modes!
        """
        eng = _import_engine()
        fal = _import_falsification()

        # Part (a): 300-day indicator series invariance at T_cut = 200
        dates_300 = _make_weekdays(dt.date(2019, 1, 2), 300)
        t_cut_300 = 200
        base_bars = _make_synthetic_ohlc_series(dates_300, start_price=100.0, seed=101)
        base_divs = {dates_300[60]: 1.25, dates_300[150]: 1.30, dates_300[240]: 1.35}
        base_splits = {dates_300[100]: (2.0, 1.0)}

        mut_bars = copy.deepcopy(base_bars)
        mut_divs = dict(base_divs)
        mut_splits = dict(base_splits)
        for i in range(t_cut_300 + 1, 300):
            factor = 10.0 if (i % 2 == 0) else 0.1
            for k in ("open", "high", "low", "close"):
                mut_bars[i][k] *= factor
        mut_divs[dates_300[t_cut_300 + 1]] = 25.0
        mut_divs[dates_300[t_cut_300 + 15]] = 40.0
        mut_splits[dates_300[t_cut_300 + 2]] = (5.0, 1.0)
        mut_splits[dates_300[t_cut_300 + 20]] = (1.0, 4.0)

        ptr_base = eng.compute_causal_total_return(base_bars, base_divs, base_splits, 0.15)
        ptr_mut = eng.compute_causal_total_return(mut_bars, mut_divs, mut_splits, 0.15)
        yz_base = eng.compute_yang_zhang_series(base_bars, base_divs, base_splits, 0.15, window=63)
        yz_mut = eng.compute_yang_zhang_series(mut_bars, mut_divs, mut_splits, 0.15, window=63)

        for i in range(t_cut_300 + 1):
            self.assertAlmostEqual(
                ptr_base[i],
                ptr_mut[i],
                delta=1e-15,
                msg=f"P_TR look-ahead leak at idx={i}",
            )
            if yz_base[i] is None:
                self.assertIsNone(yz_mut[i], msg=f"YZ warmup leak at idx={i}")
            else:
                self.assertIsNotNone(yz_mut[i])
                self.assertAlmostEqual(
                    yz_base[i],
                    yz_mut[i],
                    delta=1e-15,
                    msg=f"YZ look-ahead leak at idx={i}",
                )
        # Sanity check: post-T_cut MUST actually diverge so mutation is non-trivial
        self.assertNotAlmostEqual(ptr_base[-1], ptr_mut[-1], delta=1e-3)

        # Part (b): Full run_backtest across 3 strategies x 2 exec modes
        # Use 420 trading days so 252-day TSMOM & 200-day Faber have full warmup
        # AND execute multiple live rebalances strictly BEFORE T_cut!
        dates_420 = _make_weekdays(dt.date(2018, 1, 2), 420)
        start_idx = 260
        # Choose T_cut as a month-end after ~4 live months (hardest adversarial boundary!)
        t_cut_idx = 350
        for idx in range(345, 375):
            if dates_420[idx][:7] != dates_420[idx + 1][:7]:
                t_cut_idx = idx
                break
        t_cut_date = dates_420[t_cut_idx]
        start_date = dates_420[start_idx]
        end_date = dates_420[-1]

        risky_tickers = ["SPY", "TLT", "GLD", "IBIT"]
        cash_ticker = "BIL"
        specs = [
            ("SPY", 270.0, 201, 0.0006, 0.011),
            ("TLT", 120.0, 202, 0.0003, 0.008),
            ("GLD", 125.0, 203, 0.0005, 0.009),
            ("IBIT", 40.0, 204, 0.0009, 0.028),
            ("BIL", 91.50, 205, 0.00008, 0.0005),
        ]

        base_series: dict[str, dict[str, Any]] = {}
        mut_series: dict[str, dict[str, Any]] = {}
        for ticker, px0, seed, drift, vol in specs:
            bars = _make_synthetic_ohlc_series(
                dates_420, start_price=px0, seed=seed, drift_daily=drift, vol_daily=vol
            )
            divs = {dates_420[290]: round(px0 * 0.005, 4)}
            splits: dict[str, tuple[float, float]] = {}
            base_series[ticker] = {
                "ticker": ticker,
                "bars": bars,
                "dividends": divs,
                "splits": splits,
            }

            m_bars = copy.deepcopy(bars)
            m_divs = dict(divs)
            m_splits = dict(splits)
            for j in range(t_cut_idx + 1, len(dates_420)):
                mult = 10.0 if (j % 2 == 0) else 0.1
                for fld in ("open", "high", "low", "close"):
                    m_bars[j][fld] *= mult
            m_divs[dates_420[t_cut_idx + 1]] = px0 * 0.25
            m_splits[dates_420[t_cut_idx + 2]] = (4.0, 1.0)
            mut_series[ticker] = {
                "ticker": ticker,
                "bars": m_bars,
                "dividends": m_divs,
                "splits": m_splits,
            }

        profile = eng.FRICTION_PROFILES["ALPACA_WHT15_2K"]
        strategies = [
            ("TSMOM_RP", fal.make_tsmom_rp_weights),
            ("DUAL_INVVOL", fal.make_dual_invvol_weights),
            ("FABER_SMA200", fal.make_faber_sma200_weights),
        ]

        for strat_name, factory in strategies:
            for exec_mode in ("CLOSE_M", "NEXT_OPEN"):
                wfn_base = _build_strategy_weight_fn(factory, risky_tickers, cash_ticker)
                wfn_mut = _build_strategy_weight_fn(factory, risky_tickers, cash_ticker)

                res_base = _call_run_backtest(
                    eng,
                    series_map=base_series,
                    risky_tickers=risky_tickers,
                    cash_ticker=cash_ticker,
                    weight_fn=wfn_base,
                    profile=profile,
                    execution_mode=exec_mode,
                    start_date=start_date,
                    end_date=end_date,
                    warmup_bars=252,
                )
                res_mut = _call_run_backtest(
                    eng,
                    series_map=mut_series,
                    risky_tickers=risky_tickers,
                    cash_ticker=cash_ticker,
                    weight_fn=wfn_mut,
                    profile=profile,
                    execution_mode=exec_mode,
                    start_date=start_date,
                    end_date=end_date,
                    warmup_bars=252,
                )

                snaps_base = [
                    s for s in _extract_snapshots(res_base)
                    if _get_field(s, "date") <= t_cut_date
                ]
                snaps_mut = [
                    s for s in _extract_snapshots(res_mut)
                    if _get_field(s, "date") <= t_cut_date
                ]
                self.assertGreater(len(snaps_base), 60)
                self.assertEqual(len(snaps_base), len(snaps_mut))

                for sb, sm in zip(snaps_base, snaps_mut):
                    self.assertEqual(_get_field(sb, "date"), _get_field(sm, "date"))
                    self.assertEqual(
                        _get_field(sb, "equity_mtm_1e8", "equity_1e8"),
                        _get_field(sm, "equity_mtm_1e8", "equity_1e8"),
                        msg=f"Look-ahead equity leak in {strat_name}/{exec_mode} on {_get_field(sb, 'date')}",
                    )
                    self.assertEqual(
                        _get_field(sb, "cash_settled_1e8"),
                        _get_field(sm, "cash_settled_1e8"),
                    )

                orders_base = [
                    _order_signature(o)
                    for o in _extract_orders(res_base)
                    if _get_field(o, "date", "exec_date", "trade_date") <= t_cut_date
                ]
                orders_mut = [
                    _order_signature(o)
                    for o in _extract_orders(res_mut)
                    if _get_field(o, "date", "exec_date", "trade_date") <= t_cut_date
                ]
                # Ensure the test actually exercises non-empty pre-cutoff trading!
                self.assertGreater(
                    len(orders_base),
                    0,
                    msg=f"Zero orders before T_cut for {strat_name}/{exec_mode} (vacuous test!)",
                )
                self.assertEqual(
                    orders_base,
                    orders_mut,
                    msg=f"Look-ahead order leak in {strat_name}/{exec_mode}",
                )


# ---------------------------------------------------------------------------
# 2. TestYangZhangAnalytical
# ---------------------------------------------------------------------------

class TestYangZhangAnalytical(unittest.TestCase):
    """Independent closed-form analytical tests for Yang-Zhang (2000) volatility."""

    @staticmethod
    def _build_exact_yz_bars(
        n: int,
        a: float,
        b: float,
        u_mag: float,
        d_mag: float,
        c0: float = 100.0,
        div_events: dict[int, float] | None = None,
        split_events: dict[int, tuple[float, float]] | None = None,
        wht_rate: float = 0.15,
    ) -> tuple[list[dict[str, Any]], dict[str, float], dict[str, tuple[float, float]]]:
        """Build (n+1) OHLC bars with exact known log returns (o_t, c_t, u_t, d_t).

        For t = 1..n:
          s_t = +1 if t is odd else -1
          o_t = s_t * a
          c_t = s_t * b
          u_t = +u_mag
          d_t = -d_mag
        If div_events[t] (post-split dividend fraction of post-split close) and/or
        split_events[t] = (num, den) are given, adjusts the ex-date reference price:
          C_prev_ex = (C_prev - (1 - wht) * kappa * d_post) / kappa
                    = C_prev / kappa - (1 - wht) * d_post.
        """
        dates = _make_weekdays(dt.date(2020, 1, 2), n + 1)
        bars: list[dict[str, Any]] = [
            {
                "date": dates[0],
                "open": c0,
                "high": c0,
                "low": c0,
                "close": c0,
                "volume": 100_000,
            }
        ]
        dividends: dict[str, float] = {}
        splits: dict[str, tuple[float, float]] = {}
        div_events = div_events or {}
        split_events = split_events or {}
        prev_c = c0
        for t in range(1, n + 1):
            d_str = dates[t]
            kappa = 1.0
            if t in split_events:
                sp = split_events[t]
                splits[d_str] = sp
                kappa = sp[0] / sp[1]
            post_split_prev = prev_c / kappa
            div_amt = 0.0
            if t in div_events and div_events[t] > 0.0:
                div_amt = div_events[t] * post_split_prev
                dividends[d_str] = div_amt
            c_prev_ref = post_split_prev - (1.0 - wht_rate) * div_amt

            sign = 1.0 if (t % 2 == 1) else -1.0
            o_t = sign * a
            c_t = sign * b
            open_px = c_prev_ref * math.exp(o_t)
            close_px = open_px * math.exp(c_t)
            high_px = open_px * math.exp(u_mag)
            low_px = open_px * math.exp(-d_mag)
            bars.append(
                {
                    "date": d_str,
                    "open": open_px,
                    "high": high_px,
                    "low": low_px,
                    "close": close_px,
                    "volume": 100_000,
                }
            )
            prev_c = close_px
        return bars, dividends, splits

    def test_closed_form_symmetric_and_asymmetric_components(self) -> None:
        """Compare compute_yang_zhang_components against independent closed-form math.

        For odd n = 63 with alternating s_t in {+1, -1} (32 ones, 31 minus-ones):
          mean(s_t) = 1/n
          sum((s_t - mean)^2) / (n - 1) = (n - 1/n) / (n - 1) = (n + 1) / n = 64/63
          => sigma_o2 = (64/63) * a^2  (exact)
          => sigma_c2 = (64/63) * b^2  (exact)
          => sigma_rs2 = u^2 + d^2 + (d - u) * (b / 63)  (exact; = 2*m^2 when u=d=m)
          => k = 0.34 / (1.34 + (n + 1)/(n - 1))
        """
        eng = _import_engine()
        n = 63
        a = 0.010
        b = 0.015

        cases = [
            ("symmetric_range", 0.025, 0.025),
            ("asymmetric_range", 0.025, 0.020),
        ]
        for label, u_mag, d_mag in cases:
            bars, divs, splits = self._build_exact_yz_bars(
                n=n, a=a, b=b, u_mag=u_mag, d_mag=d_mag
            )
            comp = eng.compute_yang_zhang_components(
                bars, divs, splits, wht_rate=0.15, end_idx=n, window=n, vol_floor=0.05
            )

            expected_k = 0.34 / (1.34 + (n + 1.0) / (n - 1.0))
            expected_sigma_o2 = ((n + 1.0) / n) * (a ** 2)
            expected_sigma_c2 = ((n + 1.0) / n) * (b ** 2)
            expected_sigma_rs2 = (u_mag ** 2) + (d_mag ** 2) + (d_mag - u_mag) * (b / n)
            expected_daily2 = (
                expected_sigma_o2
                + expected_k * expected_sigma_c2
                + (1.0 - expected_k) * expected_sigma_rs2
            )
            expected_ann_raw = math.sqrt(252.0 * expected_daily2)
            expected_ann = max(0.05, expected_ann_raw)

            self.assertEqual(comp["n"], n, msg=label)
            self.assertAlmostEqual(comp["k"], expected_k, delta=1e-12, msg=label)
            self.assertAlmostEqual(comp["sigma_o2"], expected_sigma_o2, delta=1e-12, msg=label)
            self.assertAlmostEqual(comp["sigma_c2"], expected_sigma_c2, delta=1e-12, msg=label)
            self.assertAlmostEqual(comp["sigma_rs2"], expected_sigma_rs2, delta=1e-12, msg=label)
            self.assertAlmostEqual(
                comp["sigma_yz_daily2"], expected_daily2, delta=1e-12, msg=label
            )
            self.assertAlmostEqual(
                comp["sigma_yz_annual_raw"], expected_ann_raw, delta=1e-12, msg=label
            )
            self.assertAlmostEqual(
                comp["sigma_yz_annual"], expected_ann, delta=1e-12, msg=label
            )

    def test_ex_date_dividend_and_split_no_spurious_vol_spike(self) -> None:
        """Inject 5% dividend drop AND 2:1 split (same-day and separate-day): YZ vol must not spike."""
        eng = _import_engine()
        n = 63
        a, b, m = 0.008, 0.010, 0.018

        base_bars, _, _ = self._build_exact_yz_bars(n=n, a=a, b=b, u_mag=m, d_mag=m)
        base_comp = eng.compute_yang_zhang_components(
            base_bars, {}, {}, wht_rate=0.15, end_idx=n, window=n, vol_floor=0.05
        )

        # Case 1: Both 5% dividend AND 2:1 forward split on day 40
        # Case 2: Separate-day 5% dividend on day 30 AND 2:1 forward split on day 40
        scenarios = [
            ("same_day_40", {40: 0.05}, {40: (2.0, 1.0)}),
            ("separate_days_30_40", {30: 0.05}, {40: (2.0, 1.0)}),
        ]
        for label, div_ev, split_ev in scenarios:
            event_bars, event_divs, event_splits = self._build_exact_yz_bars(
                n=n,
                a=a,
                b=b,
                u_mag=m,
                d_mag=m,
                div_events=div_ev,
                split_events=split_ev,
                wht_rate=0.15,
            )
            adjusted_comp = eng.compute_yang_zhang_components(
                event_bars,
                event_divs,
                event_splits,
                wht_rate=0.15,
                end_idx=n,
                window=n,
                vol_floor=0.05,
            )
            self.assertAlmostEqual(
                adjusted_comp["sigma_o2"], base_comp["sigma_o2"], delta=1e-12, msg=label
            )
            self.assertAlmostEqual(
                adjusted_comp["sigma_yz_annual"],
                base_comp["sigma_yz_annual"],
                delta=1e-12,
                msg=label,
            )

            # Negative control: omitting dividend & split adjustments causes massive vol spike
            unadjusted_comp = eng.compute_yang_zhang_components(
                event_bars, {}, {}, wht_rate=0.15, end_idx=n, window=n, vol_floor=0.05
            )
            self.assertGreater(
                unadjusted_comp["sigma_yz_annual"],
                2.5 * base_comp["sigma_yz_annual"],
                msg=label,
            )

    def test_volatility_floor_clamping_and_series_warmup(self) -> None:
        """Verify vol_floor=0.05 clamping on near-flat & flat series plus series warmup."""
        eng = _import_engine()
        n = 63
        # Near-flat series: raw annualized vol ~ 0.005 << 0.05
        near_flat_bars, _, _ = self._build_exact_yz_bars(
            n=n + 5, a=0.0001, b=0.0001, u_mag=0.0002, d_mag=0.0002
        )
        comp = eng.compute_yang_zhang_components(
            near_flat_bars, {}, {}, wht_rate=0.15, end_idx=n, window=n, vol_floor=0.05
        )
        self.assertLess(comp["sigma_yz_annual_raw"], 0.05)
        self.assertEqual(comp["sigma_yz_annual"], 0.05)

        # Completely flat series: raw annualized vol == 0.0, clamped == 0.05
        flat_bars, _, _ = self._build_exact_yz_bars(
            n=n, a=0.0, b=0.0, u_mag=0.0, d_mag=0.0
        )
        flat_comp = eng.compute_yang_zhang_components(
            flat_bars, {}, {}, wht_rate=0.15, end_idx=n, window=n, vol_floor=0.05
        )
        self.assertAlmostEqual(flat_comp["sigma_yz_annual_raw"], 0.0, delta=1e-15)
        self.assertEqual(flat_comp["sigma_yz_annual"], 0.05)

        # Verify compute_yang_zhang_series warmup None entries & post-warmup exactness
        series = eng.compute_yang_zhang_series(
            near_flat_bars, {}, {}, wht_rate=0.15, window=n, vol_floor=0.05
        )
        self.assertEqual(len(series), len(near_flat_bars))
        for i in range(n):
            self.assertIsNone(series[i], msg=f"Expected None during warmup at idx={i}")
        for i in range(n, len(near_flat_bars)):
            self.assertEqual(series[i], 0.05)


# ---------------------------------------------------------------------------
# 3. TestScale1E8AccountingInvariants
# ---------------------------------------------------------------------------

class TestScale1E8AccountingInvariants(unittest.TestCase):
    """Exact SCALE_1E8 ledger accounting, corporate actions, frictions, and sequencing."""

    @staticmethod
    def _build_lifecycle_fixture(
        cash_ticker: str = "BIL",
    ) -> dict[str, Any]:
        """Build a 7-month controlled multi-asset market with dividends & splits.

        Timeline (152 weekdays, 2021-01-04 through ~2021-08-03):
          - Month 1 end (Rebal 1): initial deploy AAA=0.60, BBB=0.20, cash=0.20
          - Month 2 mid: AAA ex-date $2.00 dividend (pay_lag=4), then cash ETF ex-date $0.50 dividend
          - Month 2 end (Rebal 2): partial sell AAA=0.30, buy BBB=0.40, buy cash=0.30
          - Month 3 mid: AAA 2:1 forward split AND cash ETF 1:2 reverse split (45.74 -> 91.48)
          - Month 3 end (Rebal 3): full close AAA=0.00, buy BBB=0.50, buy cash=0.50
          - Month 4 end (Rebal 4): re-enter AAA=0.50, sell BBB=0.40, sell cash=0.10
          - Month 5 end (Rebal 5): partial sell AAA=0.25, partial sell BBB=0.25, buy cash=0.50
          - Month 6 end (Rebal 6): buy AAA=0.45, buy BBB=0.45, sell cash=0.10
        """
        dates = _make_weekdays(dt.date(2021, 1, 4), 152)

        # Locate month-end indices cleanly
        month_ends: list[int] = [
            i for i in range(len(dates) - 1) if dates[i][:7] != dates[i + 1][:7]
        ]
        # Ensure we have at least 6 month-ends
        assert len(month_ends) >= 6

        # Corporate action dates strictly mid-month (far from month-end rebalances)
        # Month 2 (between month_ends[0] and month_ends[1]):
        div_aaa_idx = month_ends[0] + 6      # ex-date AAA ($2.00); pay_date = +4
        div_cash_idx = month_ends[0] + 13    # ex-date BIL/SGOV ($0.50); pay_date = +4
        # Month 3 (between month_ends[1] and month_ends[2]):
        split_aaa_idx = month_ends[1] + 6    # 2:1 forward split on AAA
        split_cash_idx = month_ends[1] + 11  # 1:2 reverse split on BIL/SGOV

        def _make_bars_with_events(
            start_px: float,
            daily_mult: float,
            div_idx: int | None,
            div_amt: float,
            split_idx: int | None,
            split_ratio: tuple[float, float] | None,
        ) -> tuple[list[dict[str, Any]], dict[str, float], dict[str, tuple[float, float]]]:
            bars: list[dict[str, Any]] = []
            divs: dict[str, float] = {}
            splits: dict[str, tuple[float, float]] = {}
            px = start_px
            for i, d in enumerate(dates):
                if i > 0:
                    if div_idx is not None and i == div_idx:
                        divs[d] = div_amt
                        px = px - div_amt
                    elif split_idx is not None and i == split_idx and split_ratio is not None:
                        splits[d] = split_ratio
                        kappa = split_ratio[0] / split_ratio[1]
                        px = px / kappa
                    else:
                        px = px * daily_mult
                bars.append(
                    {
                        "date": d,
                        "open": px,
                        "high": px * 1.004,
                        "low": px * 0.996,
                        "close": px,
                        "volume": 1_000_000,
                    }
                )
            return bars, divs, splits

        aaa_bars, aaa_divs, aaa_splits = _make_bars_with_events(
            start_px=100.0,
            daily_mult=1.0012,
            div_idx=div_aaa_idx,
            div_amt=2.00,
            split_idx=split_aaa_idx,
            split_ratio=(2.0, 1.0),
        )
        bbb_bars, bbb_divs, bbb_splits = _make_bars_with_events(
            start_px=80.0,
            daily_mult=1.0006,
            div_idx=None,
            div_amt=0.0,
            split_idx=None,
            split_ratio=None,
        )
        cash_bars, cash_divs, cash_splits = _make_bars_with_events(
            start_px=45.74,
            daily_mult=1.0,  # constant before/after split so reverse split is 45.74 -> 91.48 cleanly
            div_idx=div_cash_idx,
            div_amt=0.50,
            split_idx=split_cash_idx,
            split_ratio=(1.0, 2.0),
        )

        # Ensure clean 45.74 pre-split price right before reverse split for exact check
        # (shift cash_bars post-div_cash_idx+2 back to 45.74 gradually? Not needed;
        # raw close drops 45.74 -> 45.24 on ex-date, then doubles 45.24 -> 90.48 on 1:2 split!)

        series_by_ticker = {
            "AAA": {"ticker": "AAA", "bars": aaa_bars, "dividends": aaa_divs, "splits": aaa_splits},
            "BBB": {"ticker": "BBB", "bars": bbb_bars, "dividends": bbb_divs, "splits": bbb_splits},
            cash_ticker: {
                "ticker": cash_ticker,
                "bars": cash_bars,
                "dividends": cash_divs,
                "splits": cash_splits,
            },
        }

        # Month-by-month scripted weights keyed by signal year-month
        schedule = {
            dates[month_ends[0]][:7]: {"AAA": 0.60, "BBB": 0.20, cash_ticker: 0.20},
            dates[month_ends[1]][:7]: {"AAA": 0.30, "BBB": 0.40, cash_ticker: 0.30},
            dates[month_ends[2]][:7]: {"AAA": 0.00, "BBB": 0.50, cash_ticker: 0.50},
            dates[month_ends[3]][:7]: {"AAA": 0.50, "BBB": 0.40, cash_ticker: 0.10},
            dates[month_ends[4]][:7]: {"AAA": 0.25, "BBB": 0.25, cash_ticker: 0.50},
            dates[month_ends[5]][:7]: {"AAA": 0.45, "BBB": 0.45, cash_ticker: 0.10},
        }
        ordered_weights = list(schedule.values())

        def make_scripted_weight_fn() -> Any:
            call_count = {"n": 0}

            def _wfn(*args: Any, **kwargs: Any) -> dict[str, float]:
                sig_date = None
                for a in args:
                    if isinstance(a, dict) and "date" in a:
                        sig_date = a["date"]
                        break
                    if isinstance(a, str) and len(a) == 10 and a[4] == "-":
                        sig_date = a
                        break
                if sig_date is None and "date" in kwargs:
                    sig_date = kwargs["date"]
                if sig_date is not None and sig_date[:7] in schedule:
                    return dict(schedule[sig_date[:7]])
                idx = min(call_count["n"], len(ordered_weights) - 1)
                call_count["n"] += 1
                return dict(ordered_weights[idx])

            return _wfn

        return {
            "dates": dates,
            "month_ends": month_ends,
            "div_aaa_idx": div_aaa_idx,
            "div_cash_idx": div_cash_idx,
            "split_aaa_idx": split_aaa_idx,
            "split_cash_idx": split_cash_idx,
            "series_by_ticker": series_by_ticker,
            "make_weight_fn": make_scripted_weight_fn,
            "cash_ticker": cash_ticker,
        }

    def _assert_daily_and_sweep_invariants(
        self,
        result: Any,
        cash_ticker: str,
        div_aaa_idx: int,
        div_cash_idx: int,
        split_aaa_idx: int,
        split_cash_idx: int,
        dates: list[str],
        div_pay_lag: int,
    ) -> dict[str, Any]:
        """Assert every daily accounting, dividend, split, and cash-sweep invariant."""
        snaps = _extract_snapshots(result)
        orders = _extract_orders(result)
        ledger = _extract_ledger(result)

        self.assertEqual(ledger.max_abs_drift_1e8, 0)
        self.assertLessEqual(abs(ledger.round_resid_1e8), len(orders))
        self.assertGreater(len(orders), 6)

        snap_by_date: dict[str, Any] = {}
        for s in snaps:
            d = _get_field(s, "date")
            snap_by_date[d] = s
            drift = _get_field(s, "drift_1e8")
            cash_s = _get_field(s, "cash_settled_1e8")
            cash_u = _get_field(s, "cash_unsettled_1e8")
            self.assertEqual(drift, 0, msg=f"Non-zero accounting drift on {d}: {drift}")
            self.assertGreaterEqual(cash_s, 0, msg=f"Negative settled cash on {d}: {cash_s}")
            self.assertGreaterEqual(cash_u, 0, msg=f"Negative unsettled cash on {d}: {cash_u}")
            if _has_field(s, "round_resid_1e8"):
                orders_so_far = sum(
                    1
                    for o in orders
                    if _get_field(o, "date", "exec_date", "trade_date") <= d
                )
                self.assertLessEqual(
                    abs(_get_field(s, "round_resid_1e8")),
                    orders_so_far,
                    msg=f"round_resid_1e8 exceeded order count on {d}",
                )

        # Dividend receivable lifecycle check for both AAA and cash_ticker
        div_payouts: dict[str, int] = {}
        for label, ex_idx in (("AAA", div_aaa_idx), (cash_ticker, div_cash_idx)):
            pay_target_date = (
                dt.date.fromisoformat(dates[ex_idx]) + dt.timedelta(days=div_pay_lag)
            ).isoformat()
            pay_idx = next(
                idx for idx in range(ex_idx + 1, len(dates)) if dates[idx] >= pay_target_date
            )
            ex_snap = snap_by_date[dates[ex_idx]]
            accrued = _get_field(
                ex_snap,
                "div_receivable_net_1e8",
                "div_receivables_1e8",
                "div_receivable_1e8",
            )
            self.assertGreater(
                accrued,
                0,
                msg=f"Expected DivReceivable_net > 0 on {label} ex-date {dates[ex_idx]}",
            )
            # Strictly positive and constant on every day in [ex_date, pay_date)
            for k in range(ex_idx, pay_idx):
                rec_k = _get_field(
                    snap_by_date[dates[k]],
                    "div_receivable_net_1e8",
                    "div_receivables_1e8",
                    "div_receivable_1e8",
                )
                self.assertEqual(
                    rec_k,
                    accrued,
                    msg=f"DivReceivable_net altered before pay_date on {dates[k]}",
                )
            # On pay_date: DivReceivable_net == 0 and Cash_settled jumps by exact accrued
            rec_pay = _get_field(
                snap_by_date[dates[pay_idx]],
                "div_receivable_net_1e8",
                "div_receivables_1e8",
                "div_receivable_1e8",
            )
            self.assertEqual(
                rec_pay,
                0,
                msg=f"DivReceivable_net did not clear to 0 on {label} pay_date {dates[pay_idx]}",
            )
            cash_before = _get_field(snap_by_date[dates[pay_idx - 1]], "cash_settled_1e8")
            cash_on_pay = _get_field(snap_by_date[dates[pay_idx]], "cash_settled_1e8")
            self.assertEqual(
                cash_on_pay - cash_before,
                accrued,
                msg=f"Cash_settled jump on {label} pay_date != exact net_div_1e8",
            )
            div_payouts[label] = accrued

        # Forward 2:1 split on AAA and reverse 1:2 split on cash_ticker must leave equity smooth (zero jump)
        for label, sp_idx in (("AAA_2to1", split_aaa_idx), (f"{cash_ticker}_1to2", split_cash_idx)):
            eq_prev = _get_field(snap_by_date[dates[sp_idx - 1]], "equity_mtm_1e8", "equity_1e8")
            eq_curr = _get_field(snap_by_date[dates[sp_idx]], "equity_mtm_1e8", "equity_1e8")
            # Other holdings move <= 0.12% on a normal day; a broken split would jump >= 10%
            rel_diff = abs(eq_curr - eq_prev) / max(eq_prev, 1)
            self.assertLess(
                rel_diff,
                0.005,
                msg=f"Spurious equity jump across {label} split on {dates[sp_idx]}: {rel_diff:.4%}",
            )

        # Consolidated cash sweep & order sequencing invariant per rebalance date
        orders_by_date: dict[str, list[Any]] = {}
        for o in orders:
            od = _get_field(o, "date", "exec_date", "trade_date")
            orders_by_date.setdefault(od, []).append(o)

        max_cash_orders = 0
        for od, day_orders in orders_by_date.items():
            cash_orders = [
                o for o in day_orders if _get_field(o, "ticker", "symbol") == cash_ticker
            ]
            max_cash_orders = max(max_cash_orders, len(cash_orders))
            self.assertLessEqual(
                len(cash_orders),
                1,
                msg=f"Multiple {cash_ticker} orders on {od}: {len(cash_orders)}",
            )

            has_cash_sell = any(
                str(_get_field(o, "side", "action")).upper() == "SELL"
                for o in cash_orders
            )
            stages: list[int] = []
            for o in day_orders:
                is_cash = _get_field(o, "ticker", "symbol") == cash_ticker
                side = str(_get_field(o, "side", "action")).upper()
                if has_cash_sell:
                    # Legal sequence: SELL pillars (0) -> SELL cash_etf (1) -> BUY pillars (2)
                    if side == "SELL" and not is_cash:
                        stages.append(0)
                    elif side == "SELL" and is_cash:
                        stages.append(1)
                    elif side == "BUY" and not is_cash:
                        stages.append(2)
                    else:
                        self.fail(f"Illegal BUY {cash_ticker} alongside SELL {cash_ticker} on {od}")
                else:
                    # Legal sequence: SELL pillars (0) -> BUY pillars (1) -> BUY cash_etf (2)
                    if side == "SELL" and not is_cash:
                        stages.append(0)
                    elif side == "BUY" and not is_cash:
                        stages.append(1)
                    elif side == "BUY" and is_cash:
                        stages.append(2)
                    else:
                        self.fail(f"Unexpected order sequence on {od}")
            self.assertEqual(
                stages,
                sorted(stages),
                msg=f"Illegal rebalance order sequencing on {od}: stages={stages}",
            )

        self.assertLessEqual(max_cash_orders, 1)
        return {"div_payouts": div_payouts, "ledger": ledger, "orders": orders}

    def test_multimonth_lifecycle_wht_splits_fees_cash_sweep_invariants(self) -> None:
        """Full lifecycle test across Alpaca (15%/30% WHT) and IBKR (15% WHT & 0% QII)."""
        eng = _import_engine()
        div_pay_lag = 4

        # Run across BIL with all 4 distinct friction/tax profiles
        fx = self._build_lifecycle_fixture(cash_ticker="BIL")
        dates = fx["dates"]
        profile_names = [
            "ALPACA_WHT15_2K",
            "ALPACA_WHT30_2K",
            "IBKR_WHT15_2K",
            "IBKR_QII_2K",
        ]
        outcomes: dict[str, dict[str, Any]] = {}
        for pname in profile_names:
            profile = eng.FRICTION_PROFILES[pname]
            res = _call_run_backtest(
                eng,
                series_map=fx["series_by_ticker"],
                risky_tickers=["AAA", "BBB"],
                cash_ticker="BIL",
                weight_fn=fx["make_weight_fn"](),
                profile=profile,
                execution_mode="NEXT_OPEN",
                deadband=0.04,
                start_date=dates[0],
                end_date=dates[-1],
                warmup_bars=0,
                yz_window=63,
                div_pay_lag_days=div_pay_lag,
            )
            outcomes[pname] = self._assert_daily_and_sweep_invariants(
                result=res,
                cash_ticker="BIL",
                div_aaa_idx=fx["div_aaa_idx"],
                div_cash_idx=fx["div_cash_idx"],
                split_aaa_idx=fx["split_aaa_idx"],
                split_cash_idx=fx["split_cash_idx"],
                dates=dates,
                div_pay_lag=div_pay_lag,
            )

        # 1) Verify WHT 15% vs 30% exact ratio on AAA dividend (identical pre-div shares)
        aaa_div_15 = outcomes["ALPACA_WHT15_2K"]["div_payouts"]["AAA"]
        aaa_div_30 = outcomes["ALPACA_WHT30_2K"]["div_payouts"]["AAA"]
        self.assertGreater(aaa_div_15, aaa_div_30)
        self.assertAlmostEqual(aaa_div_15 / aaa_div_30, 0.85 / 0.70, delta=1e-6)

        # 2) Verify IBKR QII 0% WHT on BIL vs IBKR 15% WHT on BIL (identical pre-div shares)
        bil_div_qii = outcomes["IBKR_QII_2K"]["div_payouts"]["BIL"]
        bil_div_15 = outcomes["IBKR_WHT15_2K"]["div_payouts"]["BIL"]
        self.assertGreater(bil_div_qii, bil_div_15)
        self.assertAlmostEqual(bil_div_qii / bil_div_15, 1.00 / 0.85, delta=1e-6)
        # Meanwhile equity ETF AAA still gets 15% WHT under IBKR_QII_2K (identical to IBKR_WHT15_2K)
        self.assertEqual(
            outcomes["IBKR_QII_2K"]["div_payouts"]["AAA"],
            outcomes["IBKR_WHT15_2K"]["div_payouts"]["AAA"],
        )

        # 3) Verify commission structure: Alpaca $0.00 vs IBKR $0.35 per order
        alpaca_ledger = outcomes["ALPACA_WHT15_2K"]["ledger"]
        ibkr_ledger = outcomes["IBKR_WHT15_2K"]["ledger"]
        self.assertEqual(alpaca_ledger.cum_fees_1e8, 0)
        self.assertEqual(
            ibkr_ledger.cum_fees_1e8,
            35_000_000 * len(ibkr_ledger.orders),
        )

        # 4) Also verify SGOV as cash_ticker under IBKR_QII_2K (QII exemption applies to SGOV too)
        fx_sgov = self._build_lifecycle_fixture(cash_ticker="SGOV")
        res_sgov_qii = _call_run_backtest(
            eng,
            series_map=fx_sgov["series_by_ticker"],
            risky_tickers=["AAA", "BBB"],
            cash_ticker="SGOV",
            weight_fn=fx_sgov["make_weight_fn"](),
            profile=eng.FRICTION_PROFILES["IBKR_QII_2K"],
            execution_mode="NEXT_OPEN",
            deadband=0.04,
            start_date=fx_sgov["dates"][0],
            end_date=fx_sgov["dates"][-1],
            warmup_bars=0,
            yz_window=63,
            div_pay_lag_days=div_pay_lag,
        )
        out_sgov = self._assert_daily_and_sweep_invariants(
            result=res_sgov_qii,
            cash_ticker="SGOV",
            div_aaa_idx=fx_sgov["div_aaa_idx"],
            div_cash_idx=fx_sgov["div_cash_idx"],
            split_aaa_idx=fx_sgov["split_aaa_idx"],
            split_cash_idx=fx_sgov["split_cash_idx"],
            dates=fx_sgov["dates"],
            div_pay_lag=div_pay_lag,
        )
        self.assertEqual(out_sgov["div_payouts"]["SGOV"], bil_div_qii)

    def test_negative_accounting_drift_1e8_raises(self) -> None:
        """Corrupting ledger.cash_settled_1e8 by +1 or -1 (1e-8 USD) must raise AccountingDriftError."""
        eng = _import_engine()

        # (a) Direct empty-position ledger corruption test (+1 and -1 unit of 1e-8 USD)
        ledger = _construct_ledger(2_000 * eng.SCALE_1E8)
        clean_snap = _call_snapshot(ledger, "2021-01-04", {})
        self.assertEqual(_get_field(clean_snap, "drift_1e8"), 0)

        ledger.cash_settled_1e8 += 1
        with self.assertRaises(eng.AccountingDriftError):
            _call_snapshot(ledger, "2021-01-04", {})

        ledger.cash_settled_1e8 -= 2  # now -1 below true cash
        with self.assertRaises(eng.AccountingDriftError):
            _call_snapshot(ledger, "2021-01-04", {})

        # (b) Post-backtest live ledger (with open positions!) corruption test
        fx = self._build_lifecycle_fixture(cash_ticker="BIL")
        dates = fx["dates"]
        res = _call_run_backtest(
            eng,
            series_map=fx["series_by_ticker"],
            risky_tickers=["AAA", "BBB"],
            cash_ticker="BIL",
            weight_fn=fx["make_weight_fn"](),
            profile=eng.FRICTION_PROFILES["ALPACA_WHT15_2K"],
            execution_mode="NEXT_OPEN",
            start_date=dates[0],
            end_date=dates[-1],
            warmup_bars=0,
        )
        live_ledger = _extract_ledger(res)
        last_prices = {
            t: fx["series_by_ticker"][t]["bars"][-1]["close"]
            for t in ("AAA", "BBB", "BIL")
        }
        snap_ok = _call_snapshot(live_ledger, dates[-1], last_prices)
        self.assertEqual(_get_field(snap_ok, "drift_1e8"), 0)

        live_ledger.cash_settled_1e8 += 1
        with self.assertRaises(eng.AccountingDriftError):
            _call_snapshot(live_ledger, dates[-1], last_prices)


# ---------------------------------------------------------------------------
# 4. TestAntiPTPBarrier
# ---------------------------------------------------------------------------

class TestAntiPTPBarrier(unittest.TestCase):
    """IRC Sec. 1446(f) Anti-PTP structural defense barrier tests."""

    def test_forbidden_ptp_tickers_raise(self) -> None:
        fetch = _import_fetch()
        eng = _import_engine()

        self.assertTrue({"DBC", "UUP", "USO"}.issubset(set(fetch.FORBIDDEN_PTP_TICKERS)))
        forbidden_cases = [
            ["SPY", "DBC"],
            ["UUP"],
            ["uup"],
            ["USO"],
        ]
        for tickers in forbidden_cases:
            with self.assertRaises(fetch.PTPViolationError, msg=f"fetch allowed {tickers}"):
                fetch.validate_no_ptp(tickers)
            with self.assertRaises(eng.PTPViolationError, msg=f"engine allowed {tickers}"):
                eng.validate_no_ptp(tickers)

    def test_run_backtest_rejects_ptp_in_risky_or_cash(self) -> None:
        eng = _import_engine()
        dates = _make_weekdays(dt.date(2021, 1, 4), 10)
        bars = _make_synthetic_ohlc_series(dates, start_price=100.0, seed=7)
        profile = eng.FRICTION_PROFILES["ALPACA_WHT15_2K"]

        def _dummy_wfn(*args: Any, **kwargs: Any) -> dict[str, float]:
            return {}

        bad_configs = [
            (["SPY", "DBC"], "BIL"),
            (["SPY", "UUP"], "BIL"),
            (["SPY", "TLT"], "DBC"),
            (["SPY", "TLT"], "UUP"),
        ]
        for risky, cash in bad_configs:
            series = {
                t: {"ticker": t, "bars": bars, "dividends": {}, "splits": {}}
                for t in list(risky) + [cash]
            }
            with self.assertRaises(
                eng.PTPViolationError,
                msg=f"run_backtest failed to reject risky={risky}, cash={cash}",
            ):
                _call_run_backtest(
                    eng,
                    series_map=series,
                    risky_tickers=risky,
                    cash_ticker=cash,
                    weight_fn=_dummy_wfn,
                    profile=profile,
                    start_date=dates[0],
                    end_date=dates[-1],
                    warmup_bars=0,
                )

    def test_allowed_non_ptp_universe_passes(self) -> None:
        fetch = _import_fetch()
        eng = _import_engine()
        allowed = [
            "SPY", "VOO", "TLT", "GLD", "GLDM", "IBIT",
            "BIL", "SGOV", "PDBC", "EFA", "USDU",
        ]
        fetch.validate_no_ptp(allowed)
        eng.validate_no_ptp(allowed)


# ---------------------------------------------------------------------------
# 5. TestStatisticalPrimitives
# ---------------------------------------------------------------------------

class TestStatisticalPrimitives(unittest.TestCase):
    """Independent analytical verification of statistical primitives in run_falsification."""

    @staticmethod
    def _walsh_orthogonal_vectors_16() -> list[list[float]]:
        """Five exact zero-mean mutually orthogonal Walsh-Hadamard vectors of length 16.

        For every pair i != j:
          sum(u_i) == 0,  dot(u_i, u_j) == 0,  dot(u_i, u_i) == 16.
        Allows exact algebraic construction of any target correlation matrix
        (Identity, Rank-1, Block-Diagonal, Equicorrelated rho=0.5) with zero
        Monte Carlo noise.
        """
        u0 = [1.0 if i < 8 else -1.0 for i in range(16)]
        u1 = [1.0 if (i % 8) < 4 else -1.0 for i in range(16)]
        u2 = [1.0 if (i % 4) < 2 else -1.0 for i in range(16)]
        u3 = [1.0 if (i % 2) == 0 else -1.0 for i in range(16)]
        u4 = [u0[i] * u1[i] for i in range(16)]
        return [u0, u1, u2, u3, u4]

    def test_jacobi_eigenvalues_closed_form(self) -> None:
        """Verify Jacobi eigensolver on tridiagonal 3x3 and equicorrelated 4x4 matrices."""
        fal = _import_falsification()

        # Tridiagonal A = [[2,1,0],[1,2,1],[0,1,2]] -> exact eigenvalues 2-sqrt(2), 2, 2+sqrt(2)
        tridiag = [
            [2.0, 1.0, 0.0],
            [1.0, 2.0, 1.0],
            [0.0, 1.0, 2.0],
        ]
        eigs = sorted(fal.jacobi_eigenvalues_symmetric(tridiag))
        expected = [2.0 - math.sqrt(2.0), 2.0, 2.0 + math.sqrt(2.0)]
        self.assertEqual(len(eigs), 3)
        for got, exp in zip(eigs, expected):
            self.assertAlmostEqual(got, exp, delta=1e-10)

        # Equicorrelated 4x4 with rho=0.5 -> exact eigenvalues 0.5, 0.5, 0.5, 2.5
        equi = [
            [1.0 if i == j else 0.5 for j in range(4)]
            for i in range(4)
        ]
        eigs_eq = sorted(fal.jacobi_eigenvalues_symmetric(equi))
        for got, exp in zip(eigs_eq, [0.5, 0.5, 0.5, 2.5]):
            self.assertAlmostEqual(got, exp, delta=1e-10)

    def test_participation_ratio_closed_form(self) -> None:
        """Verify N_eff on Identity (4.0), Rank-1 (1.0), Block-Diagonal (2.0), and rho=0.5 (16/7)."""
        fal = _import_falsification()
        u0, u1, u2, u3, u4 = self._walsh_orthogonal_vectors_16()

        # 1) Identity correlation matrix (K=4 uncorrelated) -> N_eff == 4.0
        res_id = fal.compute_participation_ratio(
            {"A": u1, "B": u2, "C": u3, "D": u4}
        )
        self.assertAlmostEqual(res_id["n_eff"], 4.0, delta=1e-12)
        for i in range(4):
            for j in range(4):
                self.assertAlmostEqual(
                    res_id["corr_matrix"][i][j], 1.0 if i == j else 0.0, delta=1e-12
                )

        # 2) Rank-1 all-ones correlation matrix (K=4 perfectly correlated) -> N_eff == 1.0
        res_r1 = fal.compute_participation_ratio(
            {"A": u1, "B": u1, "C": u1, "D": u1}
        )
        self.assertAlmostEqual(res_r1["n_eff"], 1.0, delta=1e-12)
        for i in range(4):
            for j in range(4):
                self.assertAlmostEqual(res_r1["corr_matrix"][i][j], 1.0, delta=1e-12)

        # 3) Block-diagonal two perfectly correlated pairs -> N_eff == 2.0
        res_blk = fal.compute_participation_ratio(
            {"A": u1, "B": u1, "C": u2, "D": u2}
        )
        self.assertAlmostEqual(res_blk["n_eff"], 2.0, delta=1e-12)

        # 4) Equicorrelated rho=0.5: r_k = u0 + u_k -> Corr(r_i, r_j) = 0.5 -> N_eff == 16/7
        res_eq = fal.compute_participation_ratio(
            {
                "A": [u0[i] + u1[i] for i in range(16)],
                "B": [u0[i] + u2[i] for i in range(16)],
                "C": [u0[i] + u3[i] for i in range(16)],
                "D": [u0[i] + u4[i] for i in range(16)],
            }
        )
        self.assertAlmostEqual(res_eq["n_eff"], 16.0 / 7.0, delta=1e-12)

    def test_norm_cdf_and_norm_ppf_accuracy(self) -> None:
        """Verify norm_cdf(norm_ppf(p)) == p to < 1e-7 and exact math.erfc identity."""
        fal = _import_falsification()

        probs = [0.001, 0.01, 0.05, 0.25, 0.5, 0.75, 0.95, 0.99, 0.999]
        for p in probs:
            z = fal.norm_ppf(p)
            p_back = fal.norm_cdf(z)
            self.assertAlmostEqual(p_back, p, delta=1e-7, msg=f"Round-trip failed for p={p}")
            # Antisymmetry: Phi^{-1}(1 - p) == -Phi^{-1}(p)
            self.assertAlmostEqual(fal.norm_ppf(1.0 - p), -z, delta=1e-7)

        self.assertAlmostEqual(fal.norm_cdf(0.0), 0.5, delta=1e-12)
        self.assertAlmostEqual(fal.norm_ppf(0.5), 0.0, delta=1e-12)
        self.assertAlmostEqual(fal.norm_ppf(0.975), 1.959963984540054, delta=1e-6)

        for z in (-3.5, -1.96, -1.0, 0.0, 1.0, 1.96, 3.5):
            exact_phi = 0.5 * math.erfc(-z / math.sqrt(2.0))
            self.assertAlmostEqual(fal.norm_cdf(z), exact_phi, delta=1e-12)

    def test_compute_dsr_monotonicity_and_bounds(self) -> None:
        """Verify DSR in [0, 1], increases with Sharpe, decreases with M, and matches closed form."""
        fal = _import_falsification()

        def _make_monthly_returns(sr_monthly: float, n: int = 60, sd: float = 0.04) -> list[float]:
            # Symmetric alternating +/- delta around mu gives exact skew = 0, kurtosis_raw = 1
            # Sample std = delta * sqrt(n / (n - 1)), so choose delta to hit exact sr_monthly
            delta = sd * math.sqrt((n - 1.0) / n)
            mu = sr_monthly * sd
            return [mu + (delta if i % 2 == 0 else -delta) for i in range(n)]

        trial_srs = [0.05, 0.12, 0.20, 0.28, 0.36, 0.45]

        # 1) Higher Sharpe strictly yields higher DSR (for fixed M=6)
        r_low = _make_monthly_returns(0.10)
        r_mid = _make_monthly_returns(0.28)
        r_high = _make_monthly_returns(0.50)

        out_low = fal.compute_dsr(r_low, trial_srs, n_trials=6)
        out_mid = fal.compute_dsr(r_mid, trial_srs, n_trials=6)
        out_high = fal.compute_dsr(r_high, trial_srs, n_trials=6)

        for out in (out_low, out_mid, out_high):
            self.assertGreaterEqual(out["dsr"], 0.0)
            self.assertLessEqual(out["dsr"], 1.0)
        self.assertLess(out_low["dsr"], out_mid["dsr"])
        self.assertLess(out_mid["dsr"], out_high["dsr"])

        # 2) Independent closed-form verification on r_mid @ n_trials=1 (sr0_star == 0):
        #    Since skew=0 and kurtosis_raw=1, inner = 1.0 => se_sr = 1/sqrt(n - 1)
        #    => DSR = Phi(sr_monthly * sqrt(n - 1))
        out_m1 = fal.compute_dsr(r_mid, trial_srs, n_trials=1)
        expected_dsr_m1 = 0.5 * math.erfc(-(0.28 * math.sqrt(59.0)) / math.sqrt(2.0))
        self.assertAlmostEqual(out_m1["dsr"], expected_dsr_m1, delta=1e-12)

        # 3) Increasing multiple-testing trials M strictly deflates DSR
        out_m2 = fal.compute_dsr(r_mid, trial_srs, n_trials=2)
        out_m12 = fal.compute_dsr(r_mid, trial_srs, n_trials=12)
        out_m100 = fal.compute_dsr(r_mid, trial_srs, n_trials=100)

        for out in (out_m2, out_m12, out_m100):
            self.assertGreaterEqual(out["dsr"], 0.0)
            self.assertLessEqual(out["dsr"], 1.0)
        self.assertGreater(out_m2["dsr"], out_m12["dsr"])
        self.assertGreater(out_m12["dsr"], out_m100["dsr"])

    def test_compute_ledoit_wolf_pvalue(self) -> None:
        """Verify identical series (delta==0, p>0.5), strong alpha (p<0.05), and seed determinism."""
        fal = _import_falsification()

        rng_b = random.Random(42)
        r_base = [rng_b.gauss(0.002, 0.035) for _ in range(120)]

        # 1) Identical return series -> delta == 0 and p_value > 0.5
        out_eq = fal.compute_ledoit_wolf_pvalue(
            r_base, list(r_base), block_size=6, n_boot=500, seed=777
        )
        self.assertAlmostEqual(out_eq["delta_sr_monthly"], 0.0, delta=1e-12)
        self.assertAlmostEqual(out_eq["delta_sr_annual"], 0.0, delta=1e-12)
        self.assertGreater(out_eq["p_value_two_sided"], 0.5)
        self.assertGreaterEqual(out_eq["p_value_one_sided"], 0.5)

        # 2) Clearly superior series with strong positive alpha -> delta > 0 and p_value < 0.05
        rng_alpha = random.Random(99)
        r_alpha = [x + 0.025 + rng_alpha.gauss(0.0, 0.010) for x in r_base]
        out_sup = fal.compute_ledoit_wolf_pvalue(
            r_alpha, r_base, block_size=6, n_boot=500, seed=12345
        )
        self.assertGreater(out_sup["delta_sr_monthly"], 0.0)
        self.assertGreater(out_sup["delta_sr_annual"], 0.0)
        self.assertLess(out_sup["p_value_two_sided"], 0.05)
        self.assertLess(out_sup["p_value_one_sided"], 0.05)

        # 3) Exact determinism across repeated calls with identical seed
        out_rep = fal.compute_ledoit_wolf_pvalue(
            r_alpha, r_base, block_size=6, n_boot=500, seed=12345
        )
        self.assertEqual(out_sup, out_rep)


# ---------------------------------------------------------------------------
# 6. TestGoldenVectorsAndRepoHygiene
# ---------------------------------------------------------------------------

class TestGoldenVectorsAndRepoHygiene(unittest.TestCase):
    """Golden vector recomputation invariance and strict UTF-8 no-BOM + pure LF hygiene."""

    @staticmethod
    def _normalize_splits(raw_splits: dict[str, Any]) -> dict[str, tuple[float, float]]:
        out: dict[str, tuple[float, float]] = {}
        for k, v in raw_splits.items():
            if isinstance(v, (list, tuple)) and len(v) == 2:
                out[k] = (float(v[0]), float(v[1]))
            elif isinstance(v, dict):
                out[k] = (float(v["num"]), float(v["den"]))
            else:
                out[k] = (float(v), 1.0)
        return out

    def _assert_all_golden_1e8_ints_and_zero_drift(self, node: Any, path: str = "root") -> None:
        """Recursively assert every *_1e8 scalar/map leaf is exact int and every drift_1e8 == 0."""
        if isinstance(node, dict):
            for k, v in node.items():
                child_path = f"{path}.{k}"
                if k == "suite_3_rebalance_ledger_scale_1e8":
                    self.assertIsInstance(v, dict, msg=f"{child_path} must be a suite dict")
                    self._assert_all_golden_1e8_ints_and_zero_drift(v, child_path)
                    continue
                if k == "prices_1e8":
                    self.assertIsInstance(v, dict, msg=f"{child_path} must be a dict map")
                    for tk, px in v.items():
                        self.assertIs(
                            type(px),
                            int,
                            msg=f"Golden vector {child_path}.{tk} must be exact int, got {type(px).__name__}",
                        )
                    continue
                if k.endswith("_1e8") and v is not None:
                    self.assertIs(
                        type(v),
                        int,
                        msg=f"Golden vector {child_path} must be exact int, got {type(v).__name__}",
                    )
                    if "drift" in k:
                        self.assertEqual(
                            v, 0, msg=f"Golden vector non-zero drift at {child_path}: {v}"
                        )
                self._assert_all_golden_1e8_ints_and_zero_drift(v, child_path)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                self._assert_all_golden_1e8_ints_and_zero_drift(item, f"{path}[{idx}]")

    def test_golden_vectors_v1_exact_recomputation(self) -> None:
        """If tests/golden_vectors_v1.json exists, verify all 3 suites match recomputation."""
        gv_path = REPO_ROOT / "tests" / "golden_vectors_v1.json"
        if not gv_path.exists():
            self.skipTest("tests/golden_vectors_v1.json not present yet")

        eng = _import_engine()
        data = json.loads(gv_path.read_text(encoding="utf-8"))
        self._assert_all_golden_1e8_ints_and_zero_drift(data)

        # Verify all 3 required suites are present
        for req_key in (
            "suite_1_causal_total_return",
            "suite_2_yang_zhang",
            "suite_3_rebalance_ledger_scale_1e8",
        ):
            self.assertIn(req_key, data, msg=f"Missing required golden vector suite: {req_key}")

        # --- Suite 1: Causal Total Return + look-ahead proof ---
        s1 = data["suite_1_causal_total_return"]
        s1_bars = s1["bars"]
        s1_divs = {k: float(v) for k, v in s1["dividends"].items()}
        s1_splits = self._normalize_splits(s1["splits"])
        s1_wht = float(s1["wht_rate"])
        got_ptr = eng.compute_causal_total_return(s1_bars, s1_divs, s1_splits, s1_wht)
        exp_ptr = s1["p_tr_series"]
        self.assertEqual(len(got_ptr), len(exp_ptr))
        for i, (g, e) in enumerate(zip(got_ptr, exp_ptr)):
            self.assertAlmostEqual(g, e, delta=1e-12, msg=f"suite_1 p_tr[{i}] mismatch")

        # Also re-verify causal invariance tail mutation proof inside Suite 1
        proof = s1["causal_invariance_proof"]
        mut_idx = int(proof["mutated_idx"])
        mut_bars = copy.deepcopy(s1_bars)
        mut_bars[mut_idx]["close"] = float(proof["mutated_close"])
        mut_divs = dict(s1_divs)
        mut_divs[proof["mutated_date"]] = float(proof["mutated_div"])
        mut_splits = dict(s1_splits)
        mut_splits[proof["mutated_date"]] = (
            float(proof["mutated_split"][0]),
            float(proof["mutated_split"][1]),
        )
        got_ptr_mut = eng.compute_causal_total_return(mut_bars, mut_divs, mut_splits, s1_wht)
        for i, (g, e) in enumerate(zip(got_ptr_mut, proof["p_tr_mutated"])):
            self.assertAlmostEqual(g, e, delta=1e-12, msg=f"suite_1 mutated p_tr[{i}]")
        for i in range(int(proof["prefix_equal_through_idx"]) + 1):
            self.assertEqual(got_ptr[i], got_ptr_mut[i])

        # --- Suite 2: Yang-Zhang Volatility (all sub-cases) ---
        s2 = data["suite_2_yang_zhang"]
        self.assertGreaterEqual(len(s2), 2)
        for case_name, case_body in s2.items():
            bars = case_body["bars"]
            divs = {k: float(v) for k, v in case_body.get("dividends", {}).items()}
            splits = self._normalize_splits(case_body.get("splits", {}))
            wht = float(case_body["wht_rate"])
            window = int(case_body["window"])
            vol_floor = float(case_body["vol_floor"])
            got_yz = eng.compute_yang_zhang_components(
                bars,
                divs,
                splits,
                wht_rate=wht,
                end_idx=len(bars) - 1,
                window=window,
                vol_floor=vol_floor,
            )
            exp_yz = case_body["expected"]
            self.assertEqual(got_yz["n"], exp_yz["n"], msg=f"suite_2.{case_name}.n")
            for k in (
                "k",
                "sigma_o2",
                "sigma_c2",
                "sigma_rs2",
                "sigma_yz_daily2",
                "sigma_yz_annual_raw",
                "sigma_yz_annual",
            ):
                self.assertAlmostEqual(
                    got_yz[k], exp_yz[k], delta=1e-12, msg=f"suite_2.{case_name}.{k}"
                )

        # --- Suite 3: Exact SCALE_1E8 Ledger & Consolidated Rebalancer Replay ---
        s3 = data["suite_3_rebalance_ledger_scale_1e8"]
        prof_dict = dict(s3["profile"])
        profile = eng.FrictionProfile(**prof_dict)
        cash_ticker = s3["cash_ticker"]
        deadband = float(s3["deadband"])
        led = eng.PortfolioLedger(initial_capital_1e8=int(s3["initial_capital_1e8"]))

        self.assertGreater(len(s3["events"]), 0)
        for ev in s3["events"]:
            ev_type = ev["event_type"]
            ev_date = ev["date"]
            prices_1e8 = {t: int(v) for t, v in ev["prices_1e8"].items()}
            emitted: list[Any] = []

            if ev_type == "REBALANCE":
                emitted = eng.rebalance_consolidated(
                    ledger=led,
                    date_str=ev_date,
                    settle_date=ev["settle_date"],
                    target_weights=ev["target_weights"],
                    prices_1e8=prices_1e8,
                    profile=profile,
                    cash_ticker=cash_ticker,
                    deadband=deadband,
                )
            elif ev_type == "DIVIDEND_EX_DATE":
                net_acc = led.accrue_dividend(
                    ticker=ev["ticker"],
                    ex_date=ev_date,
                    pay_date=ev["pay_date"],
                    div_amount=float(ev["raw_div_usd"]),
                    wht_bps=int(ev["wht_bps"]),
                )
                self.assertEqual(net_acc, ev["net_div_accrued_1e8"], msg=ev["step_id"])
            elif ev_type == "SPLIT":
                ratio = ev["split_ratio"]
                led.apply_split(ev["ticker"], ratio[0], ratio[1])
            elif ev_type == "DIVIDEND_PAY_DATE":
                paid = led.pay_dividends(ev_date)
                self.assertEqual(paid, ev["div_paid_1e8"], msg=ev["step_id"])
            elif ev_type == "CASH_SETTLEMENT":
                settled = led.settle_cash(ev_date)
                self.assertEqual(settled, ev["cash_settled_now_1e8"], msg=ev["step_id"])
            else:
                self.fail(f"Unknown golden vector event_type: {ev_type!r}")

            snap = led.snapshot(ev_date, prices_1e8)
            self.assertEqual(snap["drift_1e8"], 0, msg=ev["step_id"])

            # Exact bit-for-bit equality for every emitted order
            exp_orders = ev["orders"]
            self.assertEqual(len(emitted), len(exp_orders), msg=ev["step_id"])
            for got_o, exp_o in zip(emitted, exp_orders):
                for fld in (
                    "date",
                    "ticker",
                    "side",
                    "qty_1e8",
                    "raw_price_1e8",
                    "exec_price_1e8",
                    "notional_1e8",
                    "fee_1e8",
                    "round_resid_1e8",
                    "phase",
                ):
                    self.assertEqual(
                        getattr(got_o, fld),
                        exp_o[fld],
                        msg=f"{ev['step_id']} order.{fld}",
                    )

            # Exact bit-for-bit equality for every SCALE_1E8 snapshot integer & position
            exp_snap = ev["snapshot"]
            self.assertEqual(snap, exp_snap, msg=f"{ev['step_id']} snapshot mismatch")

        self.assertEqual(led.max_abs_drift_1e8, 0)
        self.assertEqual(s3["max_abs_drift_1e8"], 0)

    def test_repo_hygiene_utf8_no_bom_pure_lf(self) -> None:
        """Every .py, .json, .md, .toml, and .gitignore file must be UTF-8 (no BOM) + pure LF."""
        excluded_dirs = {"data_cache", ".git", "__pycache__", ".venv", "venv"}
        checked_suffixes = {".py", ".json", ".md", ".toml"}
        checked_names = {".gitignore"}

        checked_files: list[pathlib.Path] = []
        violations: list[str] = []

        for path in sorted(REPO_ROOT.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(REPO_ROOT)
            if any(part in excluded_dirs for part in rel.parts):
                continue
            if path.suffix.lower() not in checked_suffixes and path.name not in checked_names:
                continue

            checked_files.append(rel)
            raw = path.read_bytes()
            if raw.startswith(b"\xef\xbb\xbf"):
                violations.append(f"{rel}: starts with UTF-8 BOM")
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                violations.append(f"{rel}: invalid UTF-8 ({exc})")
            if b"\r\n" in raw:
                violations.append(f"{rel}: contains CRLF (\\r\\n)")
            elif b"\r" in raw:
                violations.append(f"{rel}: contains bare CR (\\r)")

        self.assertGreater(len(checked_files), 0, "No repository text files found to check!")
        self.assertEqual(
            violations,
            [],
            msg="Repository encoding/newline hygiene violations:\n  " + "\n  ".join(violations),
        )


if __name__ == "__main__":
    unittest.main()
