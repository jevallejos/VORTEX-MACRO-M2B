"""Deterministic causal backtest engine with exact SCALE_1E8 integer ledger.

Implements:
- Causal total return index (P_TR) with forward split & after-WHT dividend math.
- Causal ex-dividend & split-adjusted Yang-Zhang 63-day volatility estimator.
- Exact SCALE_1E8 integer PortfolioLedger with hard Drift_1e8 == 0 assertion.
- Consolidated 4-step monthly rebalancer with max 1 cash-sweep order per cycle.
- Six pre-registered retail friction profiles (Alpaca & IBKR, $1k & $2k, WHT/QII).

Uses only Python 3.12 standard library.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_EVEN
from fractions import Fraction
import math
from pathlib import Path
import sys
from typing import Callable, Iterable

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from lab.fetch_market_data import (
    PTPViolationError,
    SCALE_1E8,
    validate_no_ptp,
)

__all__ = [
    "SCALE_1E8",
    "YZ_WINDOW",
    "YZ_FLOOR",
    "ANNUAL_TRADING_DAYS",
    "RESERVE_BPS",
    "DEFAULT_DIV_PAY_LAG_DAYS",
    "AccountingDriftError",
    "PTPViolationError",
    "validate_no_ptp",
    "FrictionProfile",
    "FRICTION_PROFILES",
    "OrderRecord",
    "PositionState",
    "DividendReceivable",
    "to_1e8",
    "from_1e8",
    "compute_exec_price_1e8",
    "compute_causal_total_return",
    "compute_yang_zhang_components",
    "compute_yang_zhang_series",
    "PortfolioLedger",
    "rebalance_consolidated",
    "precompute_ticker_cache",
    "run_backtest",
]

YZ_WINDOW: int = 63
YZ_FLOOR: float = 0.05
ANNUAL_TRADING_DAYS: int = 252
RESERVE_BPS: int = 30
DEFAULT_DIV_PAY_LAG_DAYS: int = 4

_DEC_SCALE = Decimal(SCALE_1E8)
_DEC_ONE = Decimal("1")


class AccountingDriftError(RuntimeError):
    """Raised immediately if exact SCALE_1E8 ledger drift is ever non-zero."""


@dataclass(frozen=True)
class FrictionProfile:
    """Brokerage commission, slippage, dividend WHT, capital, and min order."""

    name: str
    commission_usd: float
    slip_bps: int
    default_wht: float
    initial_capital_usd: float
    min_order_usd: float
    wht_overrides: dict[str, float] = field(default_factory=dict)

    def wht_for(self, ticker: str) -> float:
        return float(self.wht_overrides.get(ticker, self.default_wht))

    def wht_bps_for(self, ticker: str) -> int:
        return int(round(self.wht_for(ticker) * 10_000))


FRICTION_PROFILES: dict[str, FrictionProfile] = {
    "ALPACA_WHT15_2K": FrictionProfile(
        name="ALPACA_WHT15_2K",
        commission_usd=0.0,
        slip_bps=5,
        default_wht=0.15,
        initial_capital_usd=2000.0,
        min_order_usd=1.0,
    ),
    "ALPACA_WHT15_1K": FrictionProfile(
        name="ALPACA_WHT15_1K",
        commission_usd=0.0,
        slip_bps=5,
        default_wht=0.15,
        initial_capital_usd=1000.0,
        min_order_usd=1.0,
    ),
    "ALPACA_WHT30_2K": FrictionProfile(
        name="ALPACA_WHT30_2K",
        commission_usd=0.0,
        slip_bps=5,
        default_wht=0.30,
        initial_capital_usd=2000.0,
        min_order_usd=1.0,
    ),
    "IBKR_WHT15_2K": FrictionProfile(
        name="IBKR_WHT15_2K",
        commission_usd=0.35,
        slip_bps=3,
        default_wht=0.15,
        initial_capital_usd=2000.0,
        min_order_usd=5.0,
    ),
    "IBKR_WHT15_1K": FrictionProfile(
        name="IBKR_WHT15_1K",
        commission_usd=0.35,
        slip_bps=3,
        default_wht=0.15,
        initial_capital_usd=1000.0,
        min_order_usd=5.0,
    ),
    "IBKR_QII_2K": FrictionProfile(
        name="IBKR_QII_2K",
        commission_usd=0.35,
        slip_bps=3,
        default_wht=0.15,
        initial_capital_usd=2000.0,
        min_order_usd=5.0,
        wht_overrides={"TLT": 0.0, "BIL": 0.0, "SGOV": 0.0},
    ),
}


@dataclass(frozen=True)
class OrderRecord:
    """Immutable audit record of an executed order in exact SCALE_1E8 units."""

    date: str
    ticker: str
    side: str
    qty_1e8: int
    raw_price_1e8: int
    exec_price_1e8: int
    notional_1e8: int
    fee_1e8: int
    round_resid_1e8: int
    phase: str


@dataclass
class PositionState:
    """Mutable share quantity and aggregate cost basis in SCALE_1E8 units."""

    qty_1e8: int = 0
    cost_basis_1e8: int = 0


@dataclass(frozen=True)
class DividendReceivable:
    """Accrued net-of-WHT dividend waiting between ex_date and pay_date."""

    ticker: str
    ex_date: str
    pay_date: str
    net_amount_1e8: int


def to_1e8(value: float | int | Decimal | str) -> int:
    """Convert numeric value deterministically to SCALE_1E8 integer."""
    if isinstance(value, bool):
        raise TypeError("Boolean cannot be converted to SCALE_1E8")
    if isinstance(value, int):
        return value * SCALE_1E8
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"Non-finite float cannot be converted to SCALE_1E8: {value!r}")
    dec = Decimal(str(value)) * _DEC_SCALE
    return int(dec.quantize(_DEC_ONE, rounding=ROUND_HALF_EVEN))


def from_1e8(value_1e8: int) -> float:
    """Convert SCALE_1E8 integer to floating-point USD/shares."""
    return value_1e8 / SCALE_1E8


def compute_exec_price_1e8(raw_price_1e8: int, side: str, slip_bps: int) -> int:
    """Apply symmetric execution slippage in basis points with half-up rounding."""
    if raw_price_1e8 <= 0:
        raise ValueError(f"raw_price_1e8 must be > 0, got {raw_price_1e8}")
    if side == "BUY":
        return (raw_price_1e8 * (10_000 + slip_bps) + 5_000) // 10_000
    if side == "SELL":
        return (raw_price_1e8 * (10_000 - slip_bps) + 5_000) // 10_000
    raise ValueError(f"Invalid order side: {side!r}")


def compute_causal_total_return(
    bars: list[dict],
    dividends: dict[str, float],
    splits: dict[str, tuple[int | float, int | float]],
    wht_rate: float,
) -> list[float]:
    """Compute strictly causal after-WHT total return series P_TR from raw bars.

    P_TR[0] = bars[0]["close"]
    For t >= 1:
      kappa = num / den if split on bars[t]["date"] else 1.0
      d_net = (1 - wht_rate) * dividends.get(bars[t]["date"], 0.0)
      r_tr  = (kappa * (bars[t]["close"] + d_net)) / bars[t - 1]["close"]
      P_TR[t] = P_TR[t - 1] * r_tr

    Mutating any bar, dividend, or split at index s > t cannot alter P_TR[0..t].
    """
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
    bars: list[dict],
    dividends: dict[str, float],
    splits: dict[str, tuple[int | float, int | float]],
    wht_rate: float,
    t: int,
) -> tuple[float, float, float, float]:
    """Compute single-day Yang-Zhang log components (o_t, c_t, u_t, dl_t)."""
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
    bars: list[dict],
    dividends: dict[str, float],
    splits: dict[str, tuple[int | float, int | float]],
    wht_rate: float,
    end_idx: int,
    window: int = YZ_WINDOW,
    vol_floor: float = YZ_FLOOR,
) -> dict:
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
    bars: list[dict],
    dividends: dict[str, float],
    splits: dict[str, tuple[int | float, int | float]],
    wht_rate: float,
    window: int = YZ_WINDOW,
    vol_floor: float = YZ_FLOOR,
    min_end_idx: int | None = None,
    month_ends_only: bool = False,
) -> list[float | None]:
    """Compute full causal Yang-Zhang annualized volatility series.

    Precomputes single-day log components once and applies numerically exact
    two-pass window variance to avoid catastrophic cancellation while remaining
    fast in pure Python stdlib.
    """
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

    # Prefix sums for exact O(1) window means and RS mean; exact centered sum of
    # squares per window guarantees machine-precision match with components fn.
    o_pref = [0.0] * (n_bars + 1)
    c_pref = [0.0] * (n_bars + 1)
    rs_pref = [0.0] * (n_bars + 1)
    for t in range(loop_start_t, n_bars):
        o_pref[t + 1] = o_pref[t] + o_arr[t]
        c_pref[t + 1] = c_pref[t] + c_arr[t]
        rs_pref[t + 1] = rs_pref[t] + rs_arr[t]

    first_end = window if min_end_idx is None else max(window, min_end_idx)
    if month_ends_only:
        end_indices = [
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


class PortfolioLedger:
    """Exact SCALE_1E8 integer double-entry portfolio ledger with Drift == 0."""

    def __init__(self, initial_capital_1e8: int) -> None:
        if not isinstance(initial_capital_1e8, int) or initial_capital_1e8 <= 0:
            raise ValueError(
                f"initial_capital_1e8 must be positive int, got {initial_capital_1e8!r}"
            )
        self.e0_1e8: int = initial_capital_1e8
        self.cash_settled_1e8: int = initial_capital_1e8
        self.cash_unsettled_1e8: int = 0
        self.unsettled_lots: list[tuple[str, int]] = []
        self.div_receivables: list[DividendReceivable] = []
        self.positions: dict[str, PositionState] = {}
        self.realized_pnl_1e8: int = 0
        self.cum_div_net_1e8: int = 0
        self.cum_fees_1e8: int = 0
        self.round_resid_1e8: int = 0
        self.orders: list[OrderRecord] = []
        self.max_abs_drift_1e8: int = 0

    @property
    def total_cash_1e8(self) -> int:
        return self.cash_settled_1e8 + self.cash_unsettled_1e8

    @property
    def div_receivable_net_1e8(self) -> int:
        return sum(r.net_amount_1e8 for r in self.div_receivables)

    def _debit_cash(self, amount_1e8: int) -> None:
        if amount_1e8 < 0:
            raise ValueError(f"Negative cash debit: {amount_1e8}")
        if amount_1e8 == 0:
            return
        avail = self.cash_settled_1e8 + self.cash_unsettled_1e8
        if amount_1e8 > avail:
            raise ValueError(
                f"Insufficient cash: need {amount_1e8}, available {avail} "
                f"(settled={self.cash_settled_1e8}, unsettled={self.cash_unsettled_1e8})"
            )
        if self.cash_settled_1e8 >= amount_1e8:
            self.cash_settled_1e8 -= amount_1e8
            return

        rem = amount_1e8 - self.cash_settled_1e8
        self.cash_settled_1e8 = 0
        new_lots: list[tuple[str, int]] = []
        for settle_dt, lot_amt in self.unsettled_lots:
            if rem <= 0:
                new_lots.append((settle_dt, lot_amt))
            elif lot_amt <= rem:
                rem -= lot_amt
            else:
                new_lots.append((settle_dt, lot_amt - rem))
                rem = 0
        assert rem == 0, f"Unsettled lot FIFO debit mismatch: rem={rem}"
        self.unsettled_lots = new_lots
        self.cash_unsettled_1e8 = sum(amt for _, amt in self.unsettled_lots)

    def settle_cash(self, current_date: str) -> int:
        """Move T+1 unsettled sale proceeds with settle_date <= current_date to settled."""
        settled_now = 0
        remaining: list[tuple[str, int]] = []
        for settle_dt, lot_amt in self.unsettled_lots:
            if settle_dt <= current_date:
                settled_now += lot_amt
            else:
                remaining.append((settle_dt, lot_amt))
        self.unsettled_lots = remaining
        self.cash_settled_1e8 += settled_now
        self.cash_unsettled_1e8 = sum(amt for _, amt in self.unsettled_lots)
        return settled_now

    def pay_dividends(self, current_date: str) -> int:
        """Pay out accrued net dividends with pay_date <= current_date to settled cash."""
        paid_now = 0
        remaining: list[DividendReceivable] = []
        for rec in self.div_receivables:
            if rec.pay_date <= current_date:
                paid_now += rec.net_amount_1e8
            else:
                remaining.append(rec)
        self.div_receivables = remaining
        self.cash_settled_1e8 += paid_now
        return paid_now

    def apply_split(self, ticker: str, num: int | float, den: int | float) -> None:
        """Apply exact forward/reverse share split without altering cost_basis_1e8."""
        pos = self.positions.get(ticker)
        if pos is None or pos.qty_1e8 <= 0:
            return
        frac = Fraction(str(num)) / Fraction(str(den))
        if frac <= 0:
            raise ValueError(f"Invalid split ratio ({num}, {den}) for {ticker}")
        pos.qty_1e8 = (pos.qty_1e8 * frac.numerator) // frac.denominator

    def accrue_dividend(
        self,
        ticker: str,
        ex_date: str,
        pay_date: str,
        div_amount: float,
        wht_bps: int,
    ) -> int:
        """Accrue net-of-WHT dividend receivable on ex_date for held shares."""
        pos = self.positions.get(ticker)
        if pos is None or pos.qty_1e8 <= 0 or div_amount <= 0.0:
            return 0
        div_per_share_1e8 = to_1e8(div_amount)
        gross_div = (pos.qty_1e8 * div_per_share_1e8) // SCALE_1E8
        wht = (gross_div * wht_bps + 9_999) // 10_000
        net_div = gross_div - wht
        if net_div > 0:
            self.div_receivables.append(
                DividendReceivable(
                    ticker=ticker,
                    ex_date=ex_date,
                    pay_date=pay_date,
                    net_amount_1e8=net_div,
                )
            )
            self.cum_div_net_1e8 += net_div
        return net_div

    def execute_buy(
        self,
        date_str: str,
        ticker: str,
        qty_1e8: int,
        raw_price_1e8: int,
        slip_bps: int,
        fee_1e8: int,
        phase: str,
    ) -> OrderRecord:
        """Execute a BUY order with conservative ceil debit and exact residual tracking."""
        if qty_1e8 <= 0:
            raise ValueError(f"BUY qty_1e8 must be > 0, got {qty_1e8}")
        exec_p = compute_exec_price_1e8(raw_price_1e8, "BUY", slip_bps)
        prod = qty_1e8 * exec_p
        notional_floor = prod // SCALE_1E8
        cash_out = (prod + SCALE_1E8 - 1) // SCALE_1E8
        resid = cash_out - notional_floor
        assert resid in (0, 1), f"BUY rounding residual must be 0 or 1, got {resid}"

        self._debit_cash(cash_out + fee_1e8)

        pos = self.positions.get(ticker)
        if pos is None:
            pos = PositionState()
            self.positions[ticker] = pos
        pos.qty_1e8 += qty_1e8
        pos.cost_basis_1e8 += notional_floor

        self.cum_fees_1e8 += fee_1e8
        self.round_resid_1e8 += resid

        rec = OrderRecord(
            date=date_str,
            ticker=ticker,
            side="BUY",
            qty_1e8=qty_1e8,
            raw_price_1e8=raw_price_1e8,
            exec_price_1e8=exec_p,
            notional_1e8=notional_floor,
            fee_1e8=fee_1e8,
            round_resid_1e8=resid,
            phase=phase,
        )
        self.orders.append(rec)
        return rec

    def execute_sell(
        self,
        date_str: str,
        settle_date: str,
        ticker: str,
        qty_1e8: int,
        raw_price_1e8: int,
        slip_bps: int,
        fee_1e8: int,
        phase: str,
    ) -> OrderRecord:
        """Execute a SELL order crediting net T+1 unsettled proceeds."""
        if qty_1e8 <= 0:
            raise ValueError(f"SELL qty_1e8 must be > 0, got {qty_1e8}")
        pos = self.positions.get(ticker)
        if pos is None or qty_1e8 > pos.qty_1e8:
            held = 0 if pos is None else pos.qty_1e8
            raise ValueError(
                f"Cannot SELL {qty_1e8} of {ticker}; held qty_1e8={held}"
            )

        exec_p = compute_exec_price_1e8(raw_price_1e8, "SELL", slip_bps)
        gross_proceeds = (qty_1e8 * exec_p) // SCALE_1E8

        if qty_1e8 == pos.qty_1e8:
            basis_removed = pos.cost_basis_1e8
            pos.qty_1e8 = 0
            pos.cost_basis_1e8 = 0
        else:
            basis_removed = (pos.cost_basis_1e8 * qty_1e8) // pos.qty_1e8
            pos.qty_1e8 -= qty_1e8
            pos.cost_basis_1e8 -= basis_removed

        self.realized_pnl_1e8 += gross_proceeds - basis_removed
        self.cum_fees_1e8 += fee_1e8

        net_p = gross_proceeds - fee_1e8
        if net_p >= 0:
            if net_p > 0:
                self.unsettled_lots.append((settle_date, net_p))
                self.cash_unsettled_1e8 += net_p
        else:
            self._debit_cash(-net_p)

        rec = OrderRecord(
            date=date_str,
            ticker=ticker,
            side="SELL",
            qty_1e8=qty_1e8,
            raw_price_1e8=raw_price_1e8,
            exec_price_1e8=exec_p,
            notional_1e8=gross_proceeds,
            fee_1e8=fee_1e8,
            round_resid_1e8=0,
            phase=phase,
        )
        self.orders.append(rec)
        return rec

    def snapshot(self, date_str: str, prices_1e8: dict[str, int]) -> dict:
        """Compute mark-to-market snapshot and enforce exact Drift_1e8 == 0."""
        pos_mtm_total = 0
        upl_1e8 = 0
        pos_summary: dict[str, dict[str, int]] = {}

        for ticker in sorted(self.positions.keys()):
            pos = self.positions[ticker]
            if pos.qty_1e8 == 0:
                if pos.cost_basis_1e8 != 0:
                    raise AccountingDriftError(
                        f"{date_str}: {ticker} has qty_1e8==0 but cost_basis_1e8={pos.cost_basis_1e8}"
                    )
                continue
            price_1e8 = prices_1e8[ticker]
            mtm_i = (pos.qty_1e8 * price_1e8) // SCALE_1E8
            pos_mtm_total += mtm_i
            upl_1e8 += mtm_i - pos.cost_basis_1e8
            pos_summary[ticker] = {
                "qty_1e8": pos.qty_1e8,
                "cost_basis_1e8": pos.cost_basis_1e8,
                "mtm_1e8": mtm_i,
            }

        div_recv_1e8 = self.div_receivable_net_1e8
        equity_mtm_1e8 = (
            self.cash_settled_1e8
            + self.cash_unsettled_1e8
            + div_recv_1e8
            + pos_mtm_total
        )
        reconciled_equity_1e8 = (
            self.e0_1e8
            + self.realized_pnl_1e8
            + upl_1e8
            + self.cum_div_net_1e8
            - self.cum_fees_1e8
            - self.round_resid_1e8
        )
        drift_1e8 = equity_mtm_1e8 - reconciled_equity_1e8
        if abs(drift_1e8) > self.max_abs_drift_1e8:
            self.max_abs_drift_1e8 = abs(drift_1e8)

        if drift_1e8 != 0:
            raise AccountingDriftError(
                f"Accounting drift detected on {date_str}: drift_1e8={drift_1e8} "
                f"(equity_mtm={equity_mtm_1e8}, reconciled={reconciled_equity_1e8})"
            )

        return {
            "date": date_str,
            "cash_settled_1e8": self.cash_settled_1e8,
            "cash_unsettled_1e8": self.cash_unsettled_1e8,
            "div_receivable_net_1e8": div_recv_1e8,
            "positions": pos_summary,
            "realized_pnl_1e8": self.realized_pnl_1e8,
            "upl_1e8": upl_1e8,
            "cum_div_net_1e8": self.cum_div_net_1e8,
            "cum_fees_1e8": self.cum_fees_1e8,
            "round_resid_1e8": self.round_resid_1e8,
            "equity_mtm_1e8": equity_mtm_1e8,
            "reconciled_equity_1e8": reconciled_equity_1e8,
            "drift_1e8": drift_1e8,
        }

    def verify_drift_and_equity(
        self,
        date_str: str,
        prices_1e8: dict[str, int],
    ) -> int:
        """Enforce exact Drift_1e8 == 0 and return equity_mtm_1e8 without dict allocation."""
        pos_mtm_total = 0
        upl_1e8 = 0
        for ticker, pos in self.positions.items():
            qty = pos.qty_1e8
            if qty == 0:
                if pos.cost_basis_1e8 != 0:
                    raise AccountingDriftError(
                        f"{date_str}: {ticker} has qty_1e8==0 but cost_basis_1e8={pos.cost_basis_1e8}"
                    )
                continue
            mtm_i = (qty * prices_1e8[ticker]) // SCALE_1E8
            pos_mtm_total += mtm_i
            upl_1e8 += mtm_i - pos.cost_basis_1e8

        div_recv_1e8 = (
            sum(r.net_amount_1e8 for r in self.div_receivables)
            if self.div_receivables
            else 0
        )
        equity_mtm_1e8 = (
            self.cash_settled_1e8
            + self.cash_unsettled_1e8
            + div_recv_1e8
            + pos_mtm_total
        )
        reconciled_equity_1e8 = (
            self.e0_1e8
            + self.realized_pnl_1e8
            + upl_1e8
            + self.cum_div_net_1e8
            - self.cum_fees_1e8
            - self.round_resid_1e8
        )
        drift_1e8 = equity_mtm_1e8 - reconciled_equity_1e8
        abs_drift = -drift_1e8 if drift_1e8 < 0 else drift_1e8
        if abs_drift > self.max_abs_drift_1e8:
            self.max_abs_drift_1e8 = abs_drift
        if drift_1e8 != 0:
            raise AccountingDriftError(
                f"Accounting drift detected on {date_str}: drift_1e8={drift_1e8} "
                f"(equity_mtm={equity_mtm_1e8}, reconciled={reconciled_equity_1e8})"
            )
        return equity_mtm_1e8

    def verify_drift_and_equity_indexed(
        self,
        date_str: str,
        close_aligned: dict[str, list[int]],
        idx: int,
    ) -> int:
        """Fast indexed exact Drift_1e8 == 0 check without per-day price dict creation."""
        pos_mtm_total = 0
        upl_1e8 = 0
        for ticker, pos in self.positions.items():
            qty = pos.qty_1e8
            if qty == 0:
                if pos.cost_basis_1e8 != 0:
                    raise AccountingDriftError(
                        f"{date_str}: {ticker} has qty_1e8==0 but cost_basis_1e8={pos.cost_basis_1e8}"
                    )
                continue
            mtm_i = (qty * close_aligned[ticker][idx]) // SCALE_1E8
            pos_mtm_total += mtm_i
            upl_1e8 += mtm_i - pos.cost_basis_1e8

        div_recv_1e8 = (
            sum(r.net_amount_1e8 for r in self.div_receivables)
            if self.div_receivables
            else 0
        )
        equity_mtm_1e8 = (
            self.cash_settled_1e8
            + self.cash_unsettled_1e8
            + div_recv_1e8
            + pos_mtm_total
        )
        reconciled_equity_1e8 = (
            self.e0_1e8
            + self.realized_pnl_1e8
            + upl_1e8
            + self.cum_div_net_1e8
            - self.cum_fees_1e8
            - self.round_resid_1e8
        )
        drift_1e8 = equity_mtm_1e8 - reconciled_equity_1e8
        abs_drift = -drift_1e8 if drift_1e8 < 0 else drift_1e8
        if abs_drift > self.max_abs_drift_1e8:
            self.max_abs_drift_1e8 = abs_drift
        if drift_1e8 != 0:
            raise AccountingDriftError(
                f"Accounting drift detected on {date_str}: drift_1e8={drift_1e8} "
                f"(equity_mtm={equity_mtm_1e8}, reconciled={reconciled_equity_1e8})"
            )
        return equity_mtm_1e8


_PROFILE_1E8_CACHE: dict[tuple[float, float], tuple[int, int]] = {}


def _profile_fee_and_min_1e8(profile: FrictionProfile) -> tuple[int, int]:
    key = (profile.commission_usd, profile.min_order_usd)
    val = _PROFILE_1E8_CACHE.get(key)
    if val is None:
        val = (to_1e8(profile.commission_usd), to_1e8(profile.min_order_usd))
        _PROFILE_1E8_CACHE[key] = val
    return val


def rebalance_consolidated(
    ledger: PortfolioLedger,
    date_str: str,
    settle_date: str,
    target_weights: dict[str, float],
    prices_1e8: dict[str, int],
    profile: FrictionProfile,
    cash_ticker: str | None,
    deadband: float,
    _skip_ptp_check: bool = False,
) -> list[OrderRecord]:
    """Execute the 4-step consolidated monthly rebalance with max 1 cash sweep.

    1. SELL reduced or fully exited risky pillars (alphabetical order; full exit
       bypasses deadband; partial changes within deadband are skipped).
    2. Compute net cash deficit vs planned risky BUYs + 0.30% cash reserve.
    3. Emit at most ONE cash sweep order (cash_ticker):
       - SELL cash_ticker before risky BUYs if cash deficit > 0.
       - Execute risky BUYs (alphabetical order, scaling down if cash tight).
       - BUY cash_ticker after risky BUYs ONLY if no cash_ticker SELL fired.
    4. Assert cash_sweep_orders <= 1, non-negative cash, and Drift_1e8 == 0.
    """
    if not _skip_ptp_check:
        validate_no_ptp(
            list(target_weights.keys()) + ([cash_ticker] if cash_ticker else [])
        )

    equity_mtm_1e8 = ledger.verify_drift_and_equity(date_str, prices_1e8)
    div_recv_1e8 = ledger.div_receivable_net_1e8
    investable_equity_1e8 = equity_mtm_1e8 - div_recv_1e8
    if investable_equity_1e8 <= 0:
        return []

    fee_1e8, min_order_1e8 = _profile_fee_and_min_1e8(profile)
    reserve_cash_1e8 = (investable_equity_1e8 * RESERVE_BPS) // 10_000

    risky_set = {t for t in target_weights.keys() if t != cash_ticker}
    for t, pos in ledger.positions.items():
        if t != cash_ticker and pos.qty_1e8 > 0:
            risky_set.add(t)
    risky_tickers = sorted(risky_set)

    curr_val_1e8: dict[str, int] = {}
    w_curr: dict[str, float] = {}
    eff_w: dict[str, float] = {}
    action: dict[str, str] = {}

    for t in risky_tickers:
        pos = ledger.positions.get(t)
        qty = pos.qty_1e8 if pos is not None else 0
        cval = (qty * prices_1e8[t]) // SCALE_1E8 if qty > 0 else 0
        curr_val_1e8[t] = cval
        wc = cval / investable_equity_1e8
        w_curr[t] = wc
        wt = max(0.0, float(target_weights.get(t, 0.0)))

        if wt == 0.0 and qty > 0:
            eff_w[t] = 0.0
            action[t] = "EXIT"
        elif abs(wt - wc) < deadband:
            eff_w[t] = wc
            action[t] = "HOLD"
        elif wt < wc:
            eff_w[t] = wt
            action[t] = "SELL"
        elif wt > wc:
            eff_w[t] = wt
            action[t] = "BUY"
        else:
            eff_w[t] = wc
            action[t] = "HOLD"

    # Cap newly increased pillar weights proportionally if deadband holds push sum > 1.0
    non_buy_sum = sum(eff_w[t] for t in risky_tickers if action[t] != "BUY")
    buy_sum = sum(eff_w[t] for t in risky_tickers if action[t] == "BUY")
    if non_buy_sum + buy_sum > 1.0 and buy_sum > 0.0:
        avail_w = max(0.0, 1.0 - non_buy_sum)
        scale = avail_w / buy_sum
        for t in risky_tickers:
            if action[t] == "BUY":
                scaled_w = eff_w[t] * scale
                if scaled_w <= w_curr[t]:
                    eff_w[t] = w_curr[t]
                    action[t] = "HOLD"
                else:
                    eff_w[t] = scaled_w

    emitted: list[OrderRecord] = []
    cash_sweep_orders = 0

    # Step 1: SELL reduced / exited risky pillars (alphabetical order)
    for t in risky_tickers:
        act = action[t]
        if act == "EXIT":
            pos = ledger.positions.get(t)
            if pos is not None and pos.qty_1e8 > 0:
                exec_p = compute_exec_price_1e8(prices_1e8[t], "SELL", profile.slip_bps)
                gross = (pos.qty_1e8 * exec_p) // SCALE_1E8
                if gross + ledger.total_cash_1e8 >= fee_1e8:
                    emitted.append(
                        ledger.execute_sell(
                            date_str=date_str,
                            settle_date=settle_date,
                            ticker=t,
                            qty_1e8=pos.qty_1e8,
                            raw_price_1e8=prices_1e8[t],
                            slip_bps=profile.slip_bps,
                            fee_1e8=fee_1e8,
                            phase="SELL_RISKY",
                        )
                    )
        elif act == "SELL":
            pos = ledger.positions.get(t)
            if pos is not None and pos.qty_1e8 > 0:
                target_val_1e8 = int(round(eff_w[t] * investable_equity_1e8))
                sell_notional_1e8 = curr_val_1e8[t] - target_val_1e8
                if sell_notional_1e8 >= min_order_1e8:
                    exec_p = compute_exec_price_1e8(
                        prices_1e8[t], "SELL", profile.slip_bps
                    )
                    sell_qty = min(pos.qty_1e8, (sell_notional_1e8 * SCALE_1E8) // exec_p)
                    if (
                        sell_qty > 0
                        and (sell_qty * exec_p) // SCALE_1E8 >= min_order_1e8
                    ):
                        emitted.append(
                            ledger.execute_sell(
                                date_str=date_str,
                                settle_date=settle_date,
                                ticker=t,
                                qty_1e8=sell_qty,
                                raw_price_1e8=prices_1e8[t],
                                slip_bps=profile.slip_bps,
                                fee_1e8=fee_1e8,
                                phase="SELL_RISKY",
                            )
                        )

    # Step 2: Plan risky pillar BUYs and compute net cash deficit
    planned_buys: list[tuple[str, int]] = []
    planned_buys_sum = 0
    for t in risky_tickers:
        if action[t] == "BUY":
            target_val_1e8 = int(round(eff_w[t] * investable_equity_1e8))
            buy_notional_1e8 = target_val_1e8 - curr_val_1e8[t]
            if buy_notional_1e8 >= min_order_1e8:
                planned_buys.append((t, buy_notional_1e8))
                planned_buys_sum += buy_notional_1e8

    needed_for_buys_1e8 = planned_buys_sum + len(planned_buys) * fee_1e8
    total_cash_now = ledger.total_cash_1e8
    cash_deficit_1e8 = (needed_for_buys_1e8 + reserve_cash_1e8) - total_cash_now

    # Step 3a: Max 1 cash sweep SELL if cash deficit > 0
    sold_cash_etf = False
    if cash_ticker is not None and cash_deficit_1e8 > 0:
        cash_pos = ledger.positions.get(cash_ticker)
        if cash_pos is not None and cash_pos.qty_1e8 > 0:
            exec_p = compute_exec_price_1e8(
                prices_1e8[cash_ticker], "SELL", profile.slip_bps
            )
            gross_needed = cash_deficit_1e8 + fee_1e8
            max_pos_gross = (cash_pos.qty_1e8 * exec_p) // SCALE_1E8
            if gross_needed >= min_order_1e8 or needed_for_buys_1e8 > total_cash_now:
                target_gross = max(gross_needed, min_order_1e8)
                if max_pos_gross <= target_gross:
                    sell_qty = cash_pos.qty_1e8
                else:
                    sell_qty = min(
                        cash_pos.qty_1e8,
                        (target_gross * SCALE_1E8 + exec_p - 1) // exec_p,
                    )
                actual_gross = (sell_qty * exec_p) // SCALE_1E8
                if sell_qty > 0 and actual_gross > fee_1e8 and (
                    actual_gross >= min_order_1e8 or sell_qty == cash_pos.qty_1e8
                ):
                    emitted.append(
                        ledger.execute_sell(
                            date_str=date_str,
                            settle_date=settle_date,
                            ticker=cash_ticker,
                            qty_1e8=sell_qty,
                            raw_price_1e8=prices_1e8[cash_ticker],
                            slip_bps=profile.slip_bps,
                            fee_1e8=fee_1e8,
                            phase="CASH_SWEEP_SELL",
                        )
                    )
                    cash_sweep_orders += 1
                    sold_cash_etf = True

    # Step 3b: Execute risky pillar BUYs (alphabetical order)
    if planned_buys:
        avail_after_reserve = max(0, ledger.total_cash_1e8 - reserve_cash_1e8)
        active_buys = list(planned_buys)

        while active_buys:
            total_needed = (
                sum(amt for _, amt in active_buys) + len(active_buys) * fee_1e8
            )
            if total_needed <= avail_after_reserve:
                break
            notional_budget = avail_after_reserve - len(active_buys) * fee_1e8
            if notional_budget < min_order_1e8:
                active_buys = []
                break
            sum_planned = sum(amt for _, amt in active_buys)
            scaled_buys = [
                (t, (amt * notional_budget) // sum_planned)
                for t, amt in active_buys
            ]
            filtered = [(t, amt) for t, amt in scaled_buys if amt >= min_order_1e8]
            if len(filtered) == len(scaled_buys):
                active_buys = scaled_buys
                break
            active_buys = filtered

        for t, target_spend_1e8 in active_buys:
            max_spend = max(0, ledger.total_cash_1e8 - fee_1e8)
            spend = min(target_spend_1e8, max_spend)
            if spend < min_order_1e8:
                continue
            exec_p = compute_exec_price_1e8(prices_1e8[t], "BUY", profile.slip_bps)
            buy_qty = (spend * SCALE_1E8) // exec_p
            if buy_qty > 0 and (buy_qty * exec_p) // SCALE_1E8 >= min_order_1e8:
                emitted.append(
                    ledger.execute_buy(
                        date_str=date_str,
                        ticker=t,
                        qty_1e8=buy_qty,
                        raw_price_1e8=prices_1e8[t],
                        slip_bps=profile.slip_bps,
                        fee_1e8=fee_1e8,
                        phase="BUY_RISKY",
                    )
                )

    # Step 3c: Surplus cash sweep BUY (ONLY if no cash_ticker SELL was emitted)
    if cash_ticker is not None and not sold_cash_etf:
        surplus_for_notional = ledger.total_cash_1e8 - reserve_cash_1e8 - fee_1e8
        if surplus_for_notional >= min_order_1e8:
            exec_p = compute_exec_price_1e8(
                prices_1e8[cash_ticker], "BUY", profile.slip_bps
            )
            buy_qty = (surplus_for_notional * SCALE_1E8) // exec_p
            if buy_qty > 0 and (buy_qty * exec_p) // SCALE_1E8 >= min_order_1e8:
                emitted.append(
                    ledger.execute_buy(
                        date_str=date_str,
                        ticker=cash_ticker,
                        qty_1e8=buy_qty,
                        raw_price_1e8=prices_1e8[cash_ticker],
                        slip_bps=profile.slip_bps,
                        fee_1e8=fee_1e8,
                        phase="CASH_SWEEP_BUY",
                    )
                )
                cash_sweep_orders += 1

    # Step 4: Hard invariants
    assert cash_sweep_orders <= 1, (
        f"Cash sweep violation on {date_str}: {cash_sweep_orders} orders emitted"
    )
    assert ledger.cash_settled_1e8 >= 0, (
        f"Negative settled cash on {date_str}: {ledger.cash_settled_1e8}"
    )
    assert ledger.cash_unsettled_1e8 >= 0, (
        f"Negative unsettled cash on {date_str}: {ledger.cash_unsettled_1e8}"
    )
    if emitted:
        ledger.verify_drift_and_equity(date_str, prices_1e8)
    return emitted


def precompute_ticker_cache(
    series: dict,
    wht_rate: float,
    yz_window: int = YZ_WINDOW,
    yz_floor: float = YZ_FLOOR,
    shared_price_cache: dict | None = None,
    yz_min_date: str | None = None,
    yz_month_ends_only: bool = False,
) -> dict:
    """Precompute causal P_TR, Yang-Zhang vol, and SCALE_1E8 OHLC arrays once."""
    bars = series["bars"]
    dividends = series.get("dividends", {})
    splits = series.get("splits", {})

    if shared_price_cache is not None:
        dates = shared_price_cache["dates"]
        date_set = shared_price_cache["date_set"]
        date_to_idx = shared_price_cache["date_to_idx"]
        open_1e8 = shared_price_cache["open_1e8"]
        close_1e8 = shared_price_cache["close_1e8"]
    else:
        dates = [b["date"] for b in bars]
        date_set = set(dates)
        date_to_idx = {d: idx for idx, d in enumerate(dates)}
        open_1e8 = [to_1e8(b["open"]) for b in bars]
        close_1e8 = [to_1e8(b["close"]) for b in bars]

    min_end_idx = bisect_left(dates, yz_min_date) if yz_min_date is not None else None
    ptr = compute_causal_total_return(bars, dividends, splits, wht_rate)
    yz = compute_yang_zhang_series(
        bars,
        dividends,
        splits,
        wht_rate,
        window=yz_window,
        vol_floor=yz_floor,
        min_end_idx=min_end_idx,
        month_ends_only=yz_month_ends_only,
    )

    return {
        "ticker": series["ticker"],
        "wht_rate": float(wht_rate),
        "yz_window": yz_window,
        "yz_floor": float(yz_floor),
        "dates": dates,
        "date_set": date_set,
        "date_to_idx": date_to_idx,
        "ptr": ptr,
        "yz": yz,
        "open_1e8": open_1e8,
        "close_1e8": close_1e8,
        "dividends": dividends,
        "splits": splits,
    }


def _add_calendar_days(date_str: str, days: int) -> str:
    return (date.fromisoformat(date_str) + timedelta(days=days)).isoformat()


def run_backtest(
    series_map: dict[str, dict],
    risky_tickers: Iterable[str],
    cash_ticker: str | None,
    weight_fn: Callable[[dict], dict[str, float]],
    profile: FrictionProfile,
    execution_mode: str = "NEXT_OPEN",
    deadband: float = 0.04,
    start_date: str | None = None,
    end_date: str | None = None,
    warmup_bars: int = 252,
    yz_window: int = YZ_WINDOW,
    yz_floor: float = YZ_FLOOR,
    div_pay_lag_days: int = DEFAULT_DIV_PAY_LAG_DAYS,
    precomputed: dict[str, dict] | None = None,
    record_snapshots: bool = True,
    aligned_cache: dict | None = None,
) -> dict:
    """Run strictly causal monthly-rebalanced backtest with Drift_1e8 == 0."""
    if execution_mode not in ("CLOSE_M", "NEXT_OPEN"):
        raise ValueError(
            f"execution_mode must be 'CLOSE_M' or 'NEXT_OPEN', got {execution_mode!r}"
        )

    risky_tuple = tuple(risky_tickers)
    all_tickers: list[str] = list(dict.fromkeys(
        list(risky_tuple) + ([cash_ticker] if cash_ticker is not None else [])
    ))
    validate_no_ptp(all_tickers)

    if not all_tickers:
        raise ValueError("Universe must include at least one risky or cash ticker")

    ticker_caches: dict[str, dict] = {}
    for t in all_tickers:
        if precomputed is not None and t in precomputed:
            ticker_caches[t] = precomputed[t]
        else:
            ticker_caches[t] = precompute_ticker_cache(
                series_map[t],
                wht_rate=profile.wht_for(t),
                yz_window=yz_window,
                yz_floor=yz_floor,
            )

    aligned_entry: dict | None = None
    aligned_key: tuple | None = None
    if aligned_cache is not None:
        aligned_key = tuple(
            (t, ticker_caches[t]["wht_rate"], ticker_caches[t]["yz_window"], ticker_caches[t]["yz_floor"])
            for t in all_tickers
        )
        aligned_entry = aligned_cache.get(aligned_key)

    if aligned_entry is not None:
        common_dates = aligned_entry["common_dates"]
        ptr_aligned = aligned_entry["ptr_aligned"]
        yz_aligned = aligned_entry["yz_aligned"]
        open_aligned = aligned_entry["open_aligned"]
        close_aligned = aligned_entry["close_aligned"]
        raw_events_list = aligned_entry["raw_events_list"]
        all_month_ends = aligned_entry["all_month_ends"]
    else:
        first_tc = ticker_caches[all_tickers[0]]
        common_set = set(first_tc.get("date_set") or first_tc["dates"])
        for t in all_tickers[1:]:
            tc_t = ticker_caches[t]
            common_set &= tc_t.get("date_set") or set(tc_t["dates"])
        common_dates = sorted(common_set)
        n_c = len(common_dates)

        ptr_aligned = {}
        yz_aligned = {}
        open_aligned = {}
        close_aligned = {}
        date_to_common_idx = {d: idx for idx, d in enumerate(common_dates)}
        raw_events_list: list[
            list[tuple[str, tuple[int | float, int | float] | None, float | None]] | None
        ] = [None] * n_c

        for t in all_tickers:
            tc = ticker_caches[t]
            d2i = tc["date_to_idx"]
            idx_map = [d2i[d] for d in common_dates]
            ptr_src = tc["ptr"]
            yz_src = tc["yz"]
            op_src = tc["open_1e8"]
            cl_src = tc["close_1e8"]
            ptr_aligned[t] = [ptr_src[k] for k in idx_map]
            yz_aligned[t] = [yz_src[k] for k in idx_map]
            open_aligned[t] = [op_src[k] for k in idx_map]
            close_aligned[t] = [cl_src[k] for k in idx_map]
            t_splits = tc["splits"]
            t_divs = tc["dividends"]
            for ed in (set(t_splits.keys()) | set(t_divs.keys())):
                c_idx = date_to_common_idx.get(ed)
                if c_idx is None:
                    continue
                sp = t_splits.get(ed)
                dv = t_divs.get(ed)
                if sp is not None or (dv is not None and dv > 0.0):
                    slot = raw_events_list[c_idx]
                    if slot is None:
                        raw_events_list[c_idx] = [(t, sp, dv)]
                    else:
                        slot.append((t, sp, dv))

        all_month_ends = [
            idx
            for idx in range(n_c - 1)
            if common_dates[idx][:7] != common_dates[idx + 1][:7]
        ]

        if aligned_cache is not None and aligned_key is not None:
            aligned_cache[aligned_key] = {
                "common_dates": common_dates,
                "ptr_aligned": ptr_aligned,
                "yz_aligned": yz_aligned,
                "open_aligned": open_aligned,
                "close_aligned": close_aligned,
                "raw_events_list": raw_events_list,
                "all_month_ends": all_month_ends,
            }

    if len(common_dates) <= warmup_bars:
        raise ValueError(
            f"Insufficient common bars ({len(common_dates)}) for warmup_bars={warmup_bars}"
        )

    wht_bps_by_ticker: dict[str, int] = {
        t: profile.wht_bps_for(t) for t in all_tickers
    }

    n_common = len(common_dates)
    if end_date is not None:
        bt_end_idx = bisect_right(common_dates, end_date) - 1
        if bt_end_idx < 0:
            raise ValueError(f"No common dates <= end_date={end_date}")
    else:
        bt_end_idx = n_common - 1

    if start_date is not None:
        bt_start_idx = bisect_left(common_dates, start_date)
        if bt_start_idx >= n_common:
            raise ValueError(f"No common dates >= start_date={start_date}")
        if bt_start_idx < warmup_bars:
            raise ValueError(
                f"start_date={start_date} (idx={bt_start_idx}) precedes warmup_bars={warmup_bars}"
            )
    else:
        bt_start_idx = warmup_bars
        for i in range(warmup_bars, bt_end_idx):
            if common_dates[i][:7] != common_dates[i + 1][:7]:
                bt_start_idx = i
                break

    if bt_start_idx > bt_end_idx:
        raise ValueError(
            f"Empty backtest window: start_idx={bt_start_idx} > end_idx={bt_end_idx}"
        )

    me_lo = bisect_left(all_month_ends, bt_start_idx)
    me_hi = bisect_right(all_month_ends, bt_end_idx)
    month_end_list = all_month_ends[me_lo:me_hi]
    me_pos = 0
    me_len = len(month_end_list)
    next_me = month_end_list[0] if me_len > 0 else -1

    ledger = PortfolioLedger(initial_capital_1e8=to_1e8(profile.initial_capital_usd))
    e0_1e8 = ledger.e0_1e8
    scale_1e8 = SCALE_1E8

    daily_dates: list[str] = common_dates[bt_start_idx : bt_end_idx + 1]
    daily_equity_1e8: list[int] = []
    append_eq = daily_equity_1e8.append
    daily_snapshots: list[dict] = []
    rebalances: list[dict] = []
    pending_target_weights: dict[str, float] | None = None
    is_close_m = execution_mode == "CLOSE_M"

    # Build reusable causal signal context outside the daily loop
    cur_idx_box = [bt_start_idx]

    def _get_ptr(ticker: str, lag: int = 0) -> float:
        if lag < 0:
            raise ValueError(f"Look-ahead violation: negative lag={lag}")
        pos = cur_idx_box[0] - lag
        if pos < 0:
            raise ValueError(
                f"Lookback underflow for {ticker}: idx={cur_idx_box[0]}, lag={lag}"
            )
        return ptr_aligned[ticker][pos]

    def _get_return(ticker: str, horizon: int) -> float:
        if horizon <= 0:
            raise ValueError(f"horizon must be > 0, got {horizon}")
        ci = cur_idx_box[0]
        pos = ci - horizon
        if pos < 0:
            raise ValueError(
                f"Lookback underflow for {ticker}: idx={ci}, horizon={horizon}"
            )
        series_ptr = ptr_aligned[ticker]
        return series_ptr[ci] / series_ptr[pos] - 1.0

    def _get_sma(ticker: str, window: int) -> float:
        if window < 1:
            raise ValueError(f"SMA window must be >= 1, got {window}")
        ci = cur_idx_box[0]
        start_pos = ci - window + 1
        if start_pos < 0:
            raise ValueError(
                f"SMA underflow for {ticker}: idx={ci}, window={window}"
            )
        series_ptr = ptr_aligned[ticker]
        return sum(series_ptr[start_pos : ci + 1]) / window

    def _get_yz(ticker: str) -> float:
        ci = cur_idx_box[0]
        val = yz_aligned[ticker][ci]
        if val is None:
            # Fallback if month-end index was omitted in sparse precompute
            tc_t = ticker_caches[ticker]
            s_t = series_map[ticker]
            bar_idx = tc_t["date_to_idx"][common_dates[ci]]
            val = compute_yang_zhang_components(
                s_t["bars"],
                s_t.get("dividends", {}),
                s_t.get("splits", {}),
                wht_rate=tc_t["wht_rate"],
                end_idx=bar_idx,
                window=tc_t["yz_window"],
                vol_floor=tc_t["yz_floor"],
            )["sigma_yz_annual"]
            yz_aligned[ticker][ci] = val
        return val

    ctx = {
        "date": "",
        "idx": bt_start_idx,
        "risky_tickers": risky_tuple,
        "cash_ticker": cash_ticker,
        "get_ptr": _get_ptr,
        "get_return": _get_return,
        "get_sma": _get_sma,
        "get_yz": _get_yz,
    }

    # Fast position-to-close-array tuple list refreshed whenever positions change
    active_pos_close: list[tuple[PositionState, list[int]]] = []

    def _refresh_active_pos() -> None:
        active_pos_close.clear()
        for t_k, p_obj in ledger.positions.items():
            if p_obj.qty_1e8 != 0 or p_obj.cost_basis_1e8 != 0:
                active_pos_close.append((p_obj, close_aligned[t_k]))

    for i in range(bt_start_idx, bt_end_idx + 1):
        d = common_dates[i]

        # Phase A: Start-of-day settlements, dividend payments, splits, and ex-div accrual
        if ledger.unsettled_lots:
            ledger.settle_cash(d)
        if ledger.div_receivables:
            ledger.pay_dividends(d)
        day_events = raw_events_list[i]
        if day_events is not None:
            pay_dt: str | None = None
            for t, sp, div_amt in day_events:
                if sp is not None:
                    ledger.apply_split(t, sp[0], sp[1])
                if div_amt is not None and div_amt > 0.0:
                    if pay_dt is None:
                        pay_dt = _add_calendar_days(d, div_pay_lag_days)
                    ledger.accrue_dividend(t, d, pay_dt, div_amt, wht_bps_by_ticker[t])

        # Phase B: Market Open execution for NEXT_OPEN mode
        if pending_target_weights is not None:
            settle_dt = (
                common_dates[i + 1]
                if i + 1 < n_common
                else _add_calendar_days(d, 1)
            )
            open_prices = {t: open_aligned[t][i] for t in all_tickers}
            emitted = rebalance_consolidated(
                ledger=ledger,
                date_str=d,
                settle_date=settle_dt,
                target_weights=pending_target_weights,
                prices_1e8=open_prices,
                profile=profile,
                cash_ticker=cash_ticker,
                deadband=deadband,
                _skip_ptp_check=True,
            )
            if emitted:
                _refresh_active_pos()
            rebalances.append(
                {
                    "exec_date": d,
                    "n_orders": len(emitted),
                    "cash_sweep_orders": sum(
                        1 for o in emitted if o.ticker == cash_ticker
                    ),
                    "target_weights": dict(pending_target_weights),
                }
            )
            pending_target_weights = None

        # Phase C: Market Close signal evaluation and optional CLOSE_M execution
        close_prices: dict[str, int] | None = None
        if i == next_me:
            me_pos += 1
            next_me = month_end_list[me_pos] if me_pos < me_len else -1
            cur_idx_box[0] = i
            ctx["date"] = d
            ctx["idx"] = i
            target_w = weight_fn(ctx)

            if is_close_m:
                settle_dt = (
                    common_dates[i + 1]
                    if i + 1 < n_common
                    else _add_calendar_days(d, 1)
                )
                close_prices = {t: close_aligned[t][i] for t in all_tickers}
                emitted = rebalance_consolidated(
                    ledger=ledger,
                    date_str=d,
                    settle_date=settle_dt,
                    target_weights=target_w,
                    prices_1e8=close_prices,
                    profile=profile,
                    cash_ticker=cash_ticker,
                    deadband=deadband,
                    _skip_ptp_check=True,
                )
                if emitted:
                    _refresh_active_pos()
                rebalances.append(
                    {
                        "exec_date": d,
                        "n_orders": len(emitted),
                        "cash_sweep_orders": sum(
                            1 for o in emitted if o.ticker == cash_ticker
                        ),
                        "target_weights": dict(target_w),
                    }
                )
            else:
                if i < bt_end_idx:
                    pending_target_weights = target_w

        if record_snapshots:
            if close_prices is None:
                close_prices = {t: close_aligned[t][i] for t in all_tickers}
            snap = ledger.snapshot(d, close_prices)
            append_eq(snap["equity_mtm_1e8"])
            daily_snapshots.append(snap)
        else:
            # Inline exact SCALE_1E8 Drift == 0 verification on every single trading day
            pos_mtm_total = 0
            upl_1e8 = 0
            for p_obj, cl_arr in active_pos_close:
                qty = p_obj.qty_1e8
                if qty != 0:
                    mtm_i = (qty * cl_arr[i]) // scale_1e8
                    pos_mtm_total += mtm_i
                    upl_1e8 += mtm_i - p_obj.cost_basis_1e8
                elif p_obj.cost_basis_1e8 != 0:
                    raise AccountingDriftError(
                        f"{d}: zero-qty position has non-zero cost_basis_1e8={p_obj.cost_basis_1e8}"
                    )
            div_recs = ledger.div_receivables
            div_recv_1e8 = (
                sum(r.net_amount_1e8 for r in div_recs) if div_recs else 0
            )
            equity_mtm_1e8 = (
                ledger.cash_settled_1e8
                + ledger.cash_unsettled_1e8
                + div_recv_1e8
                + pos_mtm_total
            )
            reconciled_equity_1e8 = (
                e0_1e8
                + ledger.realized_pnl_1e8
                + upl_1e8
                + ledger.cum_div_net_1e8
                - ledger.cum_fees_1e8
                - ledger.round_resid_1e8
            )
            drift_1e8 = equity_mtm_1e8 - reconciled_equity_1e8
            if drift_1e8 != 0:
                abs_d = -drift_1e8 if drift_1e8 < 0 else drift_1e8
                if abs_d > ledger.max_abs_drift_1e8:
                    ledger.max_abs_drift_1e8 = abs_d
                raise AccountingDriftError(
                    f"Accounting drift detected on {d}: drift_1e8={drift_1e8} "
                    f"(equity_mtm={equity_mtm_1e8}, reconciled={reconciled_equity_1e8})"
                )
            append_eq(equity_mtm_1e8)

    if record_snapshots:
        final_snapshot = daily_snapshots[-1]
    else:
        last_close_prices = {t: close_aligned[t][bt_end_idx] for t in all_tickers}
        final_snapshot = ledger.snapshot(common_dates[bt_end_idx], last_close_prices)

    return {
        "execution_mode": execution_mode,
        "profile": profile.name,
        "risky_tickers": list(risky_tuple),
        "cash_ticker": cash_ticker,
        "deadband": deadband,
        "start_date": common_dates[bt_start_idx],
        "end_date": common_dates[bt_end_idx],
        "n_days": bt_end_idx - bt_start_idx + 1,
        "daily_dates": daily_dates,
        "daily_equity_1e8": daily_equity_1e8,
        "daily_snapshots": daily_snapshots,
        "orders": ledger.orders,
        "rebalances": rebalances,
        "max_abs_drift_1e8": ledger.max_abs_drift_1e8,
        "final_snapshot": final_snapshot,
        "ledger": ledger,
    }
