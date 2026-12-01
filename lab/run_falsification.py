"""Phase 1A quantitative falsification runner and statistical audit suite.

Evaluates 6 pre-registered strategies (A1..A4, B1..B2) and 3 benchmarks
(BM_60_40, BM_PERMPORT, BM_BIL_ONLY) across 6 retail friction profiles and
2 execution modes (CLOSE_M vs NEXT_OPEN), enforcing exact SCALE_1E8 Drift == 0
across 100% of runs.

Computes pure-stdlib Participation Ratio (N_eff via Jacobi eigenvalues),
Deflated Sharpe Ratio (Bailey & Lopez de Prado 2014), studentized circular
block bootstrap Sharpe tests (Ledoit & Wolf 2008), A4 low-TER delta, OOS 2024+
live IBIT audit, and +-20% parameter plateau sensitivity.
"""

from __future__ import annotations

from bisect import bisect_left
from datetime import date
import json
import math
from pathlib import Path
import random
import sys
import time
from typing import Callable

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from lab.backtest_engine import (
    ANNUAL_TRADING_DAYS,
    FRICTION_PROFILES,
    FrictionProfile,
    SCALE_1E8,
    YZ_FLOOR,
    YZ_WINDOW,
    precompute_ticker_cache,
    run_backtest,
)
from lab.fetch_market_data import load_all_market_data

__all__ = [
    "make_tsmom_rp_weights",
    "make_dual_invvol_weights",
    "make_faber_sma200_weights",
    "make_static_weights",
    "jacobi_eigenvalues_symmetric",
    "compute_participation_ratio",
    "norm_cdf",
    "norm_ppf",
    "compute_dsr",
    "compute_ledoit_wolf_pvalue",
    "compute_performance_metrics",
    "run_full_falsification",
]

_EULER_MASCHERONI = 0.5772156649015328606
_ROUTE_A_RISKY = ("SPY", "TLT", "GLD", "IBIT_STITCH")
_ROUTE_A4_RISKY = ("VOO", "TLT", "GLDM", "IBIT_STITCH")
_ROUTE_B_RISKY = ("SPY", "TLT", "GLD", "PDBC", "EFA", "USDU")
_ROUTE_A_WMAX = {"SPY": 0.35, "TLT": 0.35, "GLD": 0.35, "IBIT_STITCH": 0.20}
_ROUTE_A4_WMAX = {"VOO": 0.35, "TLT": 0.35, "GLDM": 0.35, "IBIT_STITCH": 0.20}
_ROUTE_B_WMAX = {t: 0.35 for t in _ROUTE_B_RISKY}


# ---------------------------------------------------------------------------
# Strategy weight constructors (strictly causal via ctx)
# ---------------------------------------------------------------------------


def _normalize_wmax(
    risky_tickers: tuple[str, ...],
    w_max_map: dict[str, float] | float,
) -> dict[str, float]:
    if isinstance(w_max_map, (int, float)):
        return {t: float(w_max_map) for t in risky_tickers}
    return {t: float(w_max_map[t]) for t in risky_tickers}


def make_tsmom_rp_weights(
    risky_tickers: tuple[str, ...] | list[str],
    cash_ticker: str | None,
    sigma_tgt: float,
    w_max_map: dict[str, float] | float,
    phi: float = 1.0,
    horizons: tuple[int, ...] = (21, 63, 252),
    horizon_weights: tuple[float, ...] = (0.25, 0.35, 0.40),
) -> Callable[[dict], dict[str, float]]:
    """Multi-horizon TSMOM volatility-scaled risk-parity allocator."""
    risky = tuple(risky_tickers)
    wmax = _normalize_wmax(risky, w_max_map)
    n_risky = len(risky)
    sqrt_n = math.sqrt(n_risky) if n_risky > 0 else 1.0
    h_pairs = tuple(
        (int(h), float(hw), math.sqrt(int(h) / ANNUAL_TRADING_DAYS))
        for h, hw in zip(horizons, horizon_weights)
    )

    def _weights(ctx: dict) -> dict[str, float]:
        w: dict[str, float] = {}
        get_ret = ctx["get_return"]
        get_yz = ctx["get_yz"]
        for t in risky:
            yz_i = get_yz(t)
            z_i = 0.0
            for h, hw, sqrt_h_yr in h_pairs:
                r_i = get_ret(t, h)
                r_c = get_ret(cash_ticker, h) if cash_ticker is not None else 0.0
                z_i += hw * (r_i - r_c) / (yz_i * sqrt_h_yr)
            s_i = max(0.0, math.tanh(z_i / phi))
            w_raw = s_i * (sigma_tgt / sqrt_n) / yz_i
            w[t] = min(w_raw, wmax[t])
        total = sum(w.values())
        if total > 1.0:
            w = {t: val / total for t, val in w.items()}
        return w

    return _weights


def make_dual_invvol_weights(
    risky_tickers: tuple[str, ...] | list[str],
    cash_ticker: str | None,
    w_max_map: dict[str, float] | float,
    top_k: int | None = None,
    horizons: tuple[int, ...] = (21, 63, 126, 252),
) -> Callable[[dict], dict[str, float]]:
    """Dual Momentum (composite excess return > 0) + inverse Yang-Zhang vol."""
    risky = tuple(risky_tickers)
    wmax = _normalize_wmax(risky, w_max_map)
    h_tuple = tuple(int(h) for h in horizons)
    n_h = len(h_tuple)

    def _weights(ctx: dict) -> dict[str, float]:
        get_ret = ctx["get_return"]
        get_yz = ctx["get_yz"]
        scores: dict[str, float] = {}
        for t in risky:
            acc = 0.0
            for h in h_tuple:
                r_i = get_ret(t, h)
                r_c = get_ret(cash_ticker, h) if cash_ticker is not None else 0.0
                acc += r_i - r_c
            scores[t] = acc / n_h

        active = [t for t in risky if scores[t] > 0.0]
        if top_k is not None and len(active) > top_k:
            active.sort(key=lambda t: (-scores[t], t))
            active = active[:top_k]

        w = {t: 0.0 for t in risky}
        if active:
            inv_vol = {t: 1.0 / get_yz(t) for t in active}
            sum_u = sum(inv_vol.values())
            for t in active:
                w[t] = min(inv_vol[t] / sum_u, wmax[t])
        return w

    return _weights


def make_faber_sma200_weights(
    risky_tickers: tuple[str, ...] | list[str],
    cash_ticker: str | None,
    w_max_map: dict[str, float] | float,
    sma_window: int = 200,
    mom_horizon: int = 252,
) -> Callable[[dict], dict[str, float]]:
    """Faber SMA(200) + 252d excess-over-cash filter with inverse Yang-Zhang vol."""
    risky = tuple(risky_tickers)
    wmax = _normalize_wmax(risky, w_max_map)

    def _weights(ctx: dict) -> dict[str, float]:
        get_ptr = ctx["get_ptr"]
        get_sma = ctx["get_sma"]
        get_ret = ctx["get_return"]
        get_yz = ctx["get_yz"]

        active: list[str] = []
        for t in risky:
            ptr_now = get_ptr(t, 0)
            sma_val = get_sma(t, sma_window)
            r_i = get_ret(t, mom_horizon)
            r_c = get_ret(cash_ticker, mom_horizon) if cash_ticker is not None else 0.0
            if ptr_now > sma_val and r_i > r_c:
                active.append(t)

        w = {t: 0.0 for t in risky}
        if active:
            inv_vol = {t: 1.0 / get_yz(t) for t in active}
            sum_u = sum(inv_vol.values())
            for t in active:
                w[t] = min(inv_vol[t] / sum_u, wmax[t])
        return w

    return _weights


def make_static_weights(weights_map: dict[str, float]) -> Callable[[dict], dict[str, float]]:
    """Fixed-weight benchmark allocator."""
    fixed = {str(k): float(v) for k, v in weights_map.items()}

    def _weights(_ctx: dict) -> dict[str, float]:
        return dict(fixed)

    return _weights


# ---------------------------------------------------------------------------
# Pure-stdlib quantitative & statistical functions
# ---------------------------------------------------------------------------


def jacobi_eigenvalues_symmetric(
    matrix: list[list[float]],
    tol: float = 1e-12,
    max_iter: int = 1000,
) -> list[float]:
    """Compute eigenvalues of a real symmetric matrix via Jacobi rotations."""
    n = len(matrix)
    if n == 0:
        return []
    if n == 1:
        return [float(matrix[0][0])]

    a = [[float(matrix[i][j]) for j in range(n)] for i in range(n)]
    for _ in range(max_iter):
        max_val = 0.0
        p = 0
        q = 1
        for i in range(n):
            row_i = a[i]
            for j in range(i + 1, n):
                val = abs(row_i[j])
                if val > max_val:
                    max_val = val
                    p = i
                    q = j
        if max_val < tol:
            break

        apq = a[p][q]
        app = a[p][p]
        aqq = a[q][q]
        tau = (aqq - app) / (2.0 * apq)
        if tau >= 0.0:
            t = 1.0 / (tau + math.sqrt(1.0 + tau * tau))
        else:
            t = -1.0 / (-tau + math.sqrt(1.0 + tau * tau))
        c = 1.0 / math.sqrt(1.0 + t * t)
        s = t * c

        a[p][p] = app - t * apq
        a[q][q] = aqq + t * apq
        a[p][q] = 0.0
        a[q][p] = 0.0

        for r in range(n):
            if r != p and r != q:
                arp = a[r][p]
                arq = a[r][q]
                a[r][p] = c * arp - s * arq
                a[p][r] = a[r][p]
                a[r][q] = s * arp + c * arq
                a[q][r] = a[r][q]

    return sorted([a[i][i] for i in range(n)], reverse=True)


def compute_participation_ratio(returns_by_asset: dict[str, list[float]]) -> dict:
    """Compute correlation matrix, eigenvalues, and Participation Ratio N_eff."""
    tickers = sorted(returns_by_asset.keys())
    k = len(tickers)
    if k == 0:
        return {"n_eff": 0.0, "eigenvalues": [], "corr_matrix": [], "tickers": []}
    if k == 1:
        return {
            "n_eff": 1.0,
            "eigenvalues": [1.0],
            "corr_matrix": [[1.0]],
            "tickers": tickers,
        }

    series_list = [returns_by_asset[t] for t in tickers]
    n = len(series_list[0])
    if n < 2:
        raise ValueError(f"Need at least 2 observations for correlation, got {n}")
    for s in series_list:
        if len(s) != n:
            raise ValueError("All asset return series must have equal length")

    means = [sum(s) / n for s in series_list]
    centered = [[x - m for x in s] for s, m in zip(series_list, means)]
    stds = [math.sqrt(sum(d * d for d in c) / (n - 1)) for c in centered]

    corr = [[0.0] * k for _ in range(k)]
    for i in range(k):
        corr[i][i] = 1.0
        for j in range(i + 1, k):
            if stds[i] > 0.0 and stds[j] > 0.0:
                cov_ij = (
                    sum(a * b for a, b in zip(centered[i], centered[j])) / (n - 1)
                )
                r_ij = cov_ij / (stds[i] * stds[j])
                r_ij = max(-1.0, min(1.0, r_ij))
            else:
                r_ij = 0.0
            corr[i][j] = r_ij
            corr[j][i] = r_ij

    eigs = [max(0.0, ev) for ev in jacobi_eigenvalues_symmetric(corr)]
    sum_l = sum(eigs)
    sum_l2 = sum(ev * ev for ev in eigs)
    n_eff = (sum_l * sum_l) / sum_l2 if sum_l2 > 0.0 else 0.0

    return {
        "n_eff": n_eff,
        "eigenvalues": eigs,
        "corr_matrix": corr,
        "tickers": tickers,
    }


def norm_cdf(x: float) -> float:
    """Standard normal cumulative distribution function Phi(x)."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def norm_ppf(p: float) -> float:
    """Standard normal quantile function Phi^{-1}(p) (Acklam + Halley polish)."""
    if not (0.0 < p < 1.0):
        raise ValueError(f"Probability p must be strictly in (0, 1), got {p}")

    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )

    p_low = 0.02425
    p_high = 1.0 - p_low

    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        x = (
            ((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]
        ) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    elif p <= p_high:
        q = p - 0.5
        r = q * q
        x = (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5])
            * q
            / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        )
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        x = -(
            ((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]
        ) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)

    # Single Halley refinement to full IEEE-754 precision
    err = norm_cdf(x) - p
    pdf = math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)
    if pdf > 0.0:
        u = err / pdf
        x -= u / (1.0 + 0.5 * x * u)
    return x


def compute_dsr(
    monthly_excess_returns: list[float],
    trial_monthly_sharpes: list[float],
    n_trials: int = 6,
) -> dict:
    """Compute Deflated Sharpe Ratio per Bailey & Lopez de Prado (2014)."""
    n = len(monthly_excess_returns)
    if n < 3:
        raise ValueError(f"Need at least 3 monthly returns for DSR, got {n}")

    mu = sum(monthly_excess_returns) / n
    diffs = [x - mu for x in monthly_excess_returns]
    m2_pop = sum(d * d for d in diffs) / n
    var_sample = sum(d * d for d in diffs) / (n - 1)
    sd_sample = math.sqrt(var_sample) if var_sample > 0.0 else 0.0
    sd_pop = math.sqrt(m2_pop) if m2_pop > 0.0 else 0.0

    sr_monthly = (mu / sd_sample) if sd_sample > 0.0 else 0.0
    if sd_pop > 0.0:
        skew = (sum((d / sd_pop) ** 3 for d in diffs)) / n
        kurtosis_raw = (sum((d / sd_pop) ** 4 for d in diffs)) / n
    else:
        skew = 0.0
        kurtosis_raw = 3.0

    m = max(1, int(n_trials))
    if m <= 1 or len(trial_monthly_sharpes) <= 1:
        sr0_star = 0.0
    else:
        t_mean = sum(trial_monthly_sharpes) / len(trial_monthly_sharpes)
        v_sr = sum((s - t_mean) ** 2 for s in trial_monthly_sharpes) / (
            len(trial_monthly_sharpes) - 1
        )
        z_max = (1.0 - _EULER_MASCHERONI) * norm_ppf(
            1.0 - 1.0 / m
        ) + _EULER_MASCHERONI * norm_ppf(1.0 - 1.0 / (m * math.e))
        sr0_star = math.sqrt(max(0.0, v_sr)) * z_max

    inner = 1.0 - skew * sr_monthly + ((kurtosis_raw - 1.0) / 4.0) * (sr_monthly ** 2)
    se_sr = math.sqrt(max(1e-18, inner) / (n - 1))
    dsr = norm_cdf((sr_monthly - sr0_star) / se_sr)

    return {
        "dsr": dsr,
        "sr_monthly": sr_monthly,
        "sr0_star": sr0_star,
        "se_sr": se_sr,
        "skew": skew,
        "kurtosis_raw": kurtosis_raw,
        "n_months": n,
        "n_trials": m,
    }


def compute_ledoit_wolf_pvalue(
    r1: list[float],
    r2: list[float],
    block_size: int = 6,
    n_boot: int = 2000,
    seed: int = 20260401,
) -> dict:
    """Studentized circular block bootstrap Sharpe test (Ledoit & Wolf 2008)."""
    n = len(r1)
    if len(r2) != n:
        raise ValueError(f"Series length mismatch: len(r1)={n}, len(r2)={len(r2)}")
    if n < 6:
        raise ValueError(f"Need at least 6 observations for Ledoit-Wolf test, got {n}")

    r1_f = [float(x) for x in r1]
    r2_f = [float(x) for x in r2]
    r1_sq = [x * x for x in r1_f]
    r2_sq = [x * x for x in r2_f]

    mu1 = sum(r1_f) / n
    mu2 = sum(r2_f) / n
    g1 = sum(r1_sq) / n
    g2 = sum(r2_sq) / n
    v1 = g1 - mu1 * mu1
    v2 = g2 - mu2 * mu2

    b = min(max(1, int(block_size)), n)

    if v1 <= 1e-18 or v2 <= 1e-18:
        return {
            "delta_sr_monthly": 0.0,
            "delta_sr_annual": 0.0,
            "se_hac": 0.0,
            "t_stat": 0.0,
            "p_value_two_sided": 1.0,
            "p_value_one_sided": 0.5,
            "n_months": n,
            "block_size": b,
            "n_boot": n_boot,
        }

    sr1 = mu1 / math.sqrt(v1)
    sr2 = mu2 / math.sqrt(v2)
    delta_hat = sr1 - sr2

    v1_15 = v1 ** 1.5
    v2_15 = v2 ** 1.5
    gr0 = g1 / v1_15
    gr1 = -g2 / v2_15
    gr2 = -0.5 * mu1 / v1_15
    gr3 = 0.5 * mu2 / v2_15

    y = [
        gr0 * (r1_f[t] - mu1)
        + gr1 * (r2_f[t] - mu2)
        + gr2 * (r1_sq[t] - g1)
        + gr3 * (r2_sq[t] - g2)
        for t in range(n)
    ]

    lag_max = min(b, n - 1)
    psi_hat = sum(yt * yt for yt in y) / n
    for lag in range(1, lag_max + 1):
        w_lag = 1.0 - lag / (lag_max + 1.0)
        cov_lag = sum(y[t] * y[t - lag] for t in range(lag, n)) / n
        psi_hat += 2.0 * w_lag * cov_lag

    if psi_hat <= 1e-18:
        return {
            "delta_sr_monthly": delta_hat,
            "delta_sr_annual": delta_hat * math.sqrt(12.0),
            "se_hac": 0.0,
            "t_stat": 0.0,
            "p_value_two_sided": 1.0,
            "p_value_one_sided": 0.5,
            "n_months": n,
            "block_size": b,
            "n_boot": n_boot,
        }

    se_hac = math.sqrt(psi_hat / n)
    t_stat = delta_hat / se_hac
    abs_t_stat = abs(t_stat)

    # Precompute circular block sums of length b for O(n_blocks) exact LW Eq. 6
    n_blocks = max(1, n // b)
    t_star = n_blocks * b
    inv_t_star = 1.0 / t_star

    blk_s1 = [0.0] * n
    blk_s2 = [0.0] * n
    blk_sq1 = [0.0] * n
    blk_sq2 = [0.0] * n
    for s in range(n):
        a1 = a2 = q1 = q2 = 0.0
        for off in range(b):
            idx = (s + off) % n
            a1 += r1_f[idx]
            a2 += r2_f[idx]
            q1 += r1_sq[idx]
            q2 += r2_sq[idx]
        blk_s1[s] = a1
        blk_s2[s] = a2
        blk_sq1[s] = q1
        blk_sq2[s] = q2

    rng = random.Random(seed)
    randrange = rng.randrange
    sqrt = math.sqrt

    count_two = 0
    count_one = 0

    for _ in range(n_boot):
        starts = [randrange(n) for _ in range(n_blocks)]
        tot_s1 = 0.0
        tot_s2 = 0.0
        tot_sq1 = 0.0
        tot_sq2 = 0.0
        for s in starts:
            tot_s1 += blk_s1[s]
            tot_s2 += blk_s2[s]
            tot_sq1 += blk_sq1[s]
            tot_sq2 += blk_sq2[s]

        mu1_s = tot_s1 * inv_t_star
        mu2_s = tot_s2 * inv_t_star
        g1_s = tot_sq1 * inv_t_star
        g2_s = tot_sq2 * inv_t_star
        v1_s = g1_s - mu1_s * mu1_s
        v2_s = g2_s - mu2_s * mu2_s
        if v1_s <= 1e-18 or v2_s <= 1e-18:
            continue

        s1_sd = sqrt(v1_s)
        s2_sd = sqrt(v2_s)
        delta_s = (mu1_s / s1_sd) - (mu2_s / s2_sd)

        v1_s15 = v1_s * s1_sd
        v2_s15 = v2_s * s2_sd
        gs0 = g1_s / v1_s15
        gs1 = -g2_s / v2_s15
        gs2 = -0.5 * mu1_s / v1_s15
        gs3 = 0.5 * mu2_s / v2_s15

        b_mu1 = b * mu1_s
        b_mu2 = b * mu2_s
        b_g1 = b * g1_s
        b_g2 = b * g2_s

        zeta_sq_sum = 0.0
        for s in starts:
            z = (
                gs0 * (blk_s1[s] - b_mu1)
                + gs1 * (blk_s2[s] - b_mu2)
                + gs2 * (blk_sq1[s] - b_g1)
                + gs3 * (blk_sq2[s] - b_g2)
            )
            zeta_sq_sum += z * z

        psi_s = zeta_sq_sum * inv_t_star
        if psi_s <= 1e-18:
            continue

        se_s = sqrt(psi_s * inv_t_star)
        t_boot = (delta_s - delta_hat) / se_s
        if abs(t_boot) >= abs_t_stat:
            count_two += 1
        if t_boot >= t_stat:
            count_one += 1

    return {
        "delta_sr_monthly": delta_hat,
        "delta_sr_annual": delta_hat * math.sqrt(12.0),
        "se_hac": se_hac,
        "t_stat": t_stat,
        "p_value_two_sided": (1 + count_two) / (n_boot + 1),
        "p_value_one_sided": (1 + count_one) / (n_boot + 1),
        "n_months": n,
        "block_size": b,
        "n_boot": n_boot,
    }


# ---------------------------------------------------------------------------
# Performance metrics & subperiod auditing
# ---------------------------------------------------------------------------


def _sample_std(vals: list[float]) -> float:
    n = len(vals)
    if n < 2:
        return 0.0
    m = sum(vals) / n
    acc = 0.0
    for x in vals:
        d = x - m
        acc += d * d
    return math.sqrt(acc / (n - 1))


def _max_drawdown(eq: list[float]) -> float:
    if not eq:
        return 0.0
    peak = eq[0]
    mdd = 0.0
    for val in eq:
        if val > peak:
            peak = val
        if peak > 0.0:
            dd = val / peak - 1.0
            if dd < mdd:
                mdd = dd
    return mdd


def _extract_monthly_returns(
    dates: list[str],
    eq: list[float],
    bil_eq: list[float],
) -> tuple[list[str], list[float], list[float]]:
    """Extract month-end returns (dropping a tiny partial trailing month < 15d)."""
    if len(dates) < 2:
        return [], [], []

    month_last_idx: list[int] = []
    month_counts: list[int] = []
    cur_ym = dates[0][:7]
    cur_count = 0
    for idx, d in enumerate(dates):
        ym = d[:7]
        if ym != cur_ym:
            month_last_idx.append(idx - 1)
            month_counts.append(cur_count)
            cur_ym = ym
            cur_count = 1
        else:
            cur_count += 1
    month_last_idx.append(len(dates) - 1)
    month_counts.append(cur_count)

    # Drop trailing partial month if it has fewer than 15 trading days
    if len(month_last_idx) > 2 and month_counts[-1] < 15:
        month_last_idx.pop()

    m_dates: list[str] = []
    m_rets: list[float] = []
    m_ex_rets: list[float] = []
    for k in range(1, len(month_last_idx)):
        i0 = month_last_idx[k - 1]
        i1 = month_last_idx[k]
        r_p = eq[i1] / eq[i0] - 1.0
        r_b = bil_eq[i1] / bil_eq[i0] - 1.0
        m_dates.append(dates[i1])
        m_rets.append(r_p)
        m_ex_rets.append(r_p - r_b)
    return m_dates, m_rets, m_ex_rets


def compute_performance_metrics(
    bt_result: dict,
    bil_result: dict,
    bm6040_result: dict | None,
    universe_daily_returns: dict[str, list[float]] | None,
    precomputed_n_eff: float | None = None,
    bm6040_metrics: dict | None = None,
) -> dict:
    """Compute complete Phase 1A performance, risk, friction, and OOS metrics."""
    assert bt_result["max_abs_drift_1e8"] == 0, (
        f"Non-zero accounting drift detected: {bt_result['max_abs_drift_1e8']}"
    )

    dates = bt_result["daily_dates"]
    inv_scale = 1.0 / SCALE_1E8
    eq = [e * inv_scale for e in bt_result["daily_equity_1e8"]]
    if bil_result["daily_dates"] == dates:
        bil_eq = [e * inv_scale for e in bil_result["daily_equity_1e8"]]
    else:
        bil_by_date = {
            d: e * inv_scale
            for d, e in zip(bil_result["daily_dates"], bil_result["daily_equity_1e8"])
        }
        bil_eq = [bil_by_date[d] for d in dates]

    n_days = len(dates)
    years = (
        (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days / 365.25
        if n_days >= 2
        else 0.0
    )

    daily_rets = [eq[i] / eq[i - 1] - 1.0 for i in range(1, n_days)]
    bil_daily_rets = [bil_eq[i] / bil_eq[i - 1] - 1.0 for i in range(1, n_days)]
    ex_daily = [a - b for a, b in zip(daily_rets, bil_daily_rets)]

    cagr = (eq[-1] / eq[0]) ** (1.0 / years) - 1.0 if years > 0.0 and eq[0] > 0.0 else 0.0
    vol = _sample_std(daily_rets) * math.sqrt(ANNUAL_TRADING_DAYS)

    ex_mean = sum(ex_daily) / len(ex_daily) if ex_daily else 0.0
    ex_std = _sample_std(ex_daily)
    sharpe = (ex_mean / ex_std) * math.sqrt(ANNUAL_TRADING_DAYS) if ex_std > 0.0 else 0.0

    downside_sq = 0.0
    for x in ex_daily:
        if x < 0.0:
            downside_sq += x * x
    downside_dev = math.sqrt(downside_sq / len(ex_daily)) if ex_daily else 0.0
    sortino = (
        (ex_mean / downside_dev) * math.sqrt(ANNUAL_TRADING_DAYS)
        if downside_dev > 0.0
        else 0.0
    )

    max_dd = _max_drawdown(eq)
    calmar = (cagr / abs(max_dd)) if abs(max_dd) > 1e-12 else 0.0

    _m_dates, _m_rets, m_ex_rets = _extract_monthly_returns(dates, eq, bil_eq)
    m_ex_std = _sample_std(m_ex_rets)
    sharpe_monthly = (
        (sum(m_ex_rets) / len(m_ex_rets)) / m_ex_std
        if m_ex_rets and m_ex_std > 0.0
        else 0.0
    )
    sharpe_monthly_ann = sharpe_monthly * math.sqrt(12.0)

    if precomputed_n_eff is not None:
        n_eff = precomputed_n_eff
    elif universe_daily_returns:
        pr = compute_participation_ratio(universe_daily_returns)
        n_eff = pr["n_eff"]
    else:
        n_eff = 0.0

    orders = bt_result["orders"]
    n_orders = len(orders)
    orders_per_year = (n_orders / years) if years > 0.0 else 0.0
    mean_eq = sum(eq) / len(eq) if eq else 1.0
    total_notional_1e8 = 0
    for o in orders:
        total_notional_1e8 += o.notional_1e8
    total_notional_usd = total_notional_1e8 * inv_scale
    turnover_1way = (
        total_notional_usd / (2.0 * mean_eq * years)
        if years > 0.0 and mean_eq > 0.0
        else 0.0
    )

    # 2022 bear-market stress return
    lo_2022 = bisect_left(dates, "2022-01-01")
    hi_2022 = bisect_left(dates, "2023-01-01")
    if lo_2022 < hi_2022:
        anchor_2022 = lo_2022 - 1 if lo_2022 > 0 else lo_2022
        ret_2022: float | None = eq[hi_2022 - 1] / eq[anchor_2022] - 1.0
    else:
        ret_2022 = None

    # Out-of-sample 2024+ (live IBIT era)
    lo_2024 = bisect_left(dates, "2024-01-01")
    if n_days - lo_2024 >= 2:
        anchor_2024 = lo_2024 - 1 if lo_2024 > 0 else lo_2024
        oos_eq = eq[anchor_2024:]
        oos_bil = bil_eq[anchor_2024:]
        oos_dates = dates[anchor_2024:]
        oos_years = (
            date.fromisoformat(oos_dates[-1]) - date.fromisoformat(oos_dates[0])
        ).days / 365.25
        ret_oos_2024: float | None = oos_eq[-1] / oos_eq[0] - 1.0
        oos_2024_cagr: float | None = (
            (oos_eq[-1] / oos_eq[0]) ** (1.0 / oos_years) - 1.0
            if oos_years > 0.0
            else 0.0
        )
        oos_ex = [
            (oos_eq[k] / oos_eq[k - 1] - 1.0) - (oos_bil[k] / oos_bil[k - 1] - 1.0)
            for k in range(1, len(oos_eq))
        ]
        oos_ex_std = _sample_std(oos_ex)
        oos_2024_sharpe: float | None = (
            (sum(oos_ex) / len(oos_ex)) / oos_ex_std * math.sqrt(ANNUAL_TRADING_DAYS)
            if oos_ex and oos_ex_std > 0.0
            else 0.0
        )
        oos_2024_maxdd: float | None = _max_drawdown(oos_eq)
    else:
        ret_oos_2024 = None
        oos_2024_cagr = None
        oos_2024_sharpe = None
        oos_2024_maxdd = None

    delta_cagr_vs_6040: float | None = None
    delta_sharpe_vs_6040: float | None = None
    if bm6040_result is not None and bm6040_result is not bt_result:
        if bm6040_metrics is not None and bm6040_result["daily_dates"] == dates:
            delta_cagr_vs_6040 = cagr - bm6040_metrics["cagr"]
            delta_sharpe_vs_6040 = sharpe - bm6040_metrics["sharpe"]
        else:
            bm_eq: list[float] | None = None
            if bm6040_result["daily_dates"] == dates:
                bm_eq = [e * inv_scale for e in bm6040_result["daily_equity_1e8"]]
            else:
                bm_by_date = {
                    d: e * inv_scale
                    for d, e in zip(
                        bm6040_result["daily_dates"], bm6040_result["daily_equity_1e8"]
                    )
                }
                if dates[0] in bm_by_date and dates[-1] in bm_by_date:
                    bm_eq = [bm_by_date[d] for d in dates]
            if bm_eq is not None:
                bm_cagr = (
                    (bm_eq[-1] / bm_eq[0]) ** (1.0 / years) - 1.0 if years > 0.0 else 0.0
                )
                bm_ex = [
                    (bm_eq[k] / bm_eq[k - 1] - 1.0) - bil_daily_rets[k - 1]
                    for k in range(1, n_days)
                ]
                bm_ex_std = _sample_std(bm_ex)
                bm_sharpe = (
                    (sum(bm_ex) / len(bm_ex)) / bm_ex_std * math.sqrt(ANNUAL_TRADING_DAYS)
                    if bm_ex and bm_ex_std > 0.0
                    else 0.0
                )
                delta_cagr_vs_6040 = cagr - bm_cagr
                delta_sharpe_vs_6040 = sharpe - bm_sharpe

    final_snap = bt_result["final_snapshot"]
    return {
        "start_date": bt_result["start_date"],
        "end_date": bt_result["end_date"],
        "n_days": n_days,
        "years": years,
        "cagr": cagr,
        "vol": vol,
        "sharpe": sharpe,
        "sharpe_monthly": sharpe_monthly,
        "sharpe_monthly_ann": sharpe_monthly_ann,
        "sortino": sortino,
        "max_dd": max_dd,
        "calmar": calmar,
        "n_eff": n_eff,
        "n_orders": n_orders,
        "orders_per_year": orders_per_year,
        "turnover_1way": turnover_1way,
        "ret_2022": ret_2022,
        "ret_oos_2024": ret_oos_2024,
        "oos_2024_cagr": oos_2024_cagr,
        "oos_2024_sharpe": oos_2024_sharpe,
        "oos_2024_maxdd": oos_2024_maxdd,
        "delta_cagr_vs_6040": delta_cagr_vs_6040,
        "delta_sharpe_vs_6040": delta_sharpe_vs_6040,
        "drift_max_1e8": bt_result["max_abs_drift_1e8"],
        "round_resid_1e8": final_snap["round_resid_1e8"],
        "total_fees_usd": final_snap["cum_fees_1e8"] / SCALE_1E8,
        "cum_div_net_usd": final_snap["cum_div_net_1e8"] / SCALE_1E8,
        "initial_equity_usd": eq[0],
        "final_equity_usd": final_snap["equity_mtm_1e8"] / SCALE_1E8,
    }


# ---------------------------------------------------------------------------
# Full Phase 1A falsification orchestrator
# ---------------------------------------------------------------------------


def _build_universe_daily_returns(
    cache_for_profile: dict[str, dict],
    tickers: tuple[str, ...],
    dates: list[str],
) -> dict[str, list[float]]:
    if not tickers or len(dates) < 2:
        return {}
    out: dict[str, list[float]] = {}
    for t in tickers:
        tc = cache_for_profile[t]
        d2i = tc["date_to_idx"]
        ptr = tc["ptr"]
        vals = [ptr[d2i[d]] for d in dates]
        out[t] = [vals[i] / vals[i - 1] - 1.0 for i in range(1, len(vals))]
    return out


def _get_window_start_after_warmup(
    series_map: dict[str, dict],
    tickers: tuple[str, ...] | list[str],
    warmup_bars: int,
) -> tuple[str, str]:
    common = set(b["date"] for b in series_map[tickers[0]]["bars"])
    for t in tickers[1:]:
        common &= {b["date"] for b in series_map[t]["bars"]}
    dates = sorted(common)
    if len(dates) <= warmup_bars + 1:
        raise ValueError(f"Insufficient dates ({len(dates)}) for warmup={warmup_bars}")
    start_idx = warmup_bars
    for i in range(warmup_bars, len(dates) - 1):
        if dates[i][:7] != dates[i + 1][:7]:
            start_idx = i
            break
    return dates[start_idx], dates[-1]


def _make_model_weight_fn(
    model_name: str,
    risky_tickers: tuple[str, ...],
    cash_ticker: str | None,
    w_max_map: dict[str, float],
    overrides: dict | None = None,
) -> Callable[[dict], dict[str, float]]:
    ov = overrides or {}
    if model_name in ("A1_4P_TSMOM_RP", "B2_6P_NOCRYPTO_TSMOM"):
        default_sigma = 0.14 if model_name == "A1_4P_TSMOM_RP" else 0.12
        return make_tsmom_rp_weights(
            risky_tickers=risky_tickers,
            cash_ticker=cash_ticker,
            sigma_tgt=ov.get("sigma_tgt", default_sigma),
            w_max_map=ov.get("w_max_map", w_max_map),
            phi=ov.get("phi", 1.0),
            horizons=ov.get("horizons", (21, 63, 252)),
            horizon_weights=ov.get("horizon_weights", (0.25, 0.35, 0.40)),
        )
    if model_name in ("A2_4P_DUAL_INVVOL", "B1_6P_NOCRYPTO_DUAL"):
        default_topk = 4 if model_name == "B1_6P_NOCRYPTO_DUAL" else None
        return make_dual_invvol_weights(
            risky_tickers=risky_tickers,
            cash_ticker=cash_ticker,
            w_max_map=ov.get("w_max_map", w_max_map),
            top_k=ov.get("top_k", default_topk),
            horizons=ov.get("horizons", (21, 63, 126, 252)),
        )
    if model_name == "A3_4P_FABER_SMA200":
        return make_faber_sma200_weights(
            risky_tickers=risky_tickers,
            cash_ticker=cash_ticker,
            w_max_map=ov.get("w_max_map", w_max_map),
            sma_window=ov.get("sma_window", 200),
            mom_horizon=ov.get("mom_horizon", 252),
        )
    raise ValueError(f"Unknown strategy model: {model_name!r}")


def _run_plateau_sensitivity(
    winner_name: str,
    winner_risky: tuple[str, ...],
    winner_cash: str,
    winner_wmax: dict[str, float],
    series_map: dict[str, dict],
    ref_profile: FrictionProfile,
    ref_pcache: dict[str, dict],
    aligned_cache: dict | None = None,
) -> dict:
    """Run +-20% independent parameter perturbations on the winning strategy."""
    plateau_start, plateau_end = _get_window_start_after_warmup(
        series_map, list(winner_risky) + [winner_cash], warmup_bars=310
    )
    ref_cache = {t: ref_pcache[t] for t in list(winner_risky) + [winner_cash]}

    bil_bt = run_backtest(
        series_map=series_map,
        risky_tickers=(),
        cash_ticker=winner_cash,
        weight_fn=make_static_weights({}),
        profile=ref_profile,
        execution_mode="NEXT_OPEN",
        deadband=0.0,
        start_date=plateau_start,
        end_date=plateau_end,
        warmup_bars=310,
        precomputed=ref_cache,
        record_snapshots=False,
        aligned_cache=aligned_cache,
    )
    bm6040_bt = run_backtest(
        series_map=series_map,
        risky_tickers=("SPY", "TLT"),
        cash_ticker=None,
        weight_fn=make_static_weights({"SPY": 0.60, "TLT": 0.40}),
        profile=ref_profile,
        execution_mode="NEXT_OPEN",
        deadband=0.0,
        start_date=plateau_start,
        end_date=plateau_end,
        warmup_bars=310,
        precomputed={t: ref_pcache[t] for t in ("SPY", "TLT")},
        record_snapshots=False,
        aligned_cache=aligned_cache,
    )
    univ_rets = _build_universe_daily_returns(ref_cache, winner_risky, bil_bt["daily_dates"])
    plateau_n_eff = compute_participation_ratio(univ_rets)["n_eff"] if univ_rets else 0.0
    bm6040_plateau_m = compute_performance_metrics(
        bm6040_bt, bil_bt, bm6040_bt, None, precomputed_n_eff=0.0
    )

    def _eval_case(
        label: str,
        param_group: str,
        param_value: str,
        deadband: float = 0.04,
        yz_win: int = YZ_WINDOW,
        overrides: dict | None = None,
    ) -> dict:
        if yz_win == YZ_WINDOW:
            pc = ref_cache
        else:
            pc = {
                t: precompute_ticker_cache(
                    series_map[t],
                    wht_rate=ref_profile.wht_for(t),
                    yz_window=yz_win,
                    yz_floor=YZ_FLOOR,
                    shared_price_cache=ref_cache[t],
                    yz_min_date="2015-01-01",
                    yz_month_ends_only=True,
                )
                for t in list(winner_risky) + [winner_cash]
            }
        wfn = _make_model_weight_fn(
            winner_name, winner_risky, winner_cash, winner_wmax, overrides=overrides
        )
        bt = run_backtest(
            series_map=series_map,
            risky_tickers=winner_risky,
            cash_ticker=winner_cash,
            weight_fn=wfn,
            profile=ref_profile,
            execution_mode="NEXT_OPEN",
            deadband=deadband,
            start_date=plateau_start,
            end_date=plateau_end,
            warmup_bars=310,
            yz_window=yz_win,
            precomputed=pc,
            record_snapshots=False,
            aligned_cache=aligned_cache,
        )
        m = compute_performance_metrics(
            bt,
            bil_bt,
            bm6040_bt,
            None,
            precomputed_n_eff=plateau_n_eff,
            bm6040_metrics=bm6040_plateau_m,
        )
        return {
            "label": label,
            "param_group": param_group,
            "param_value": param_value,
            "cagr": m["cagr"],
            "sharpe": m["sharpe"],
            "max_dd": m["max_dd"],
            "calmar": m["calmar"],
            "orders_per_year": m["orders_per_year"],
            "drift_max_1e8": m["drift_max_1e8"],
        }

    cases: list[dict] = []
    baseline = _eval_case("BASELINE", "baseline", "default")
    cases.append(baseline)

    # 1. Lookback horizons (+-20%)
    if winner_name in ("A1_4P_TSMOM_RP", "B2_6P_NOCRYPTO_TSMOM"):
        base_h = (21, 63, 252)
        for tag, fac in (("horizons_-20%", 0.8), ("horizons_+20%", 1.2)):
            pert_h = tuple(max(5, int(round(h * fac))) for h in base_h)
            cases.append(
                _eval_case(tag, "horizons", str(pert_h), overrides={"horizons": pert_h})
            )
    elif winner_name in ("A2_4P_DUAL_INVVOL", "B1_6P_NOCRYPTO_DUAL"):
        base_h = (21, 63, 126, 252)
        for tag, fac in (("horizons_-20%", 0.8), ("horizons_+20%", 1.2)):
            pert_h = tuple(max(5, int(round(h * fac))) for h in base_h)
            cases.append(
                _eval_case(tag, "horizons", str(pert_h), overrides={"horizons": pert_h})
            )
    elif winner_name == "A3_4P_FABER_SMA200":
        for tag, sma_w, mom_h in (
            ("lookbacks_-20%", 160, 202),
            ("lookbacks_+20%", 240, 302),
        ):
            cases.append(
                _eval_case(
                    tag,
                    "horizons",
                    f"SMA={sma_w},MOM={mom_h}",
                    overrides={"sma_window": sma_w, "mom_horizon": mom_h},
                )
            )

    # 2. Yang-Zhang window (+-20%: 50, 76)
    for tag, yz_w in (("yz_window_-20%", 50), ("yz_window_+20%", 76)):
        cases.append(_eval_case(tag, "yz_window", str(yz_w), yz_win=yz_w))

    # 3. Deadband (+-20%: 0.032, 0.048)
    for tag, db in (("deadband_-20%", 0.032), ("deadband_+20%", 0.048)):
        cases.append(_eval_case(tag, "deadband", f"{db:.3f}", deadband=db))

    # 4. W_max (+-20%)
    for tag, fac in (("w_max_-20%", 0.8), ("w_max_+20%", 1.2)):
        pert_wmax = {t: round(v * fac, 4) for t, v in winner_wmax.items()}
        desc = f"core={0.35 * fac:.2f}" + (
            f",IBIT={0.20 * fac:.2f}" if "IBIT_STITCH" in winner_wmax else ""
        )
        cases.append(
            _eval_case(tag, "w_max", desc, overrides={"w_max_map": pert_wmax})
        )

    # 5. TSMOM-specific sigma_tgt and phi (+-20%)
    if winner_name in ("A1_4P_TSMOM_RP", "B2_6P_NOCRYPTO_TSMOM"):
        base_sig = 0.14 if winner_name == "A1_4P_TSMOM_RP" else 0.12
        for tag, fac in (("sigma_tgt_-20%", 0.8), ("sigma_tgt_+20%", 1.2)):
            sval = round(base_sig * fac, 4)
            cases.append(
                _eval_case(
                    tag, "sigma_tgt", f"{sval:.4f}", overrides={"sigma_tgt": sval}
                )
            )
        for tag, pval in (("phi_-20%", 0.8), ("phi_+20%", 1.2)):
            cases.append(
                _eval_case(tag, "phi", f"{pval:.2f}", overrides={"phi": pval})
            )

    base_sr = baseline["sharpe"]
    pert_srs = [c["sharpe"] for c in cases[1:]]
    min_sr = min(pert_srs) if pert_srs else base_sr
    max_sr = max(pert_srs) if pert_srs else base_sr
    retention_min = (min_sr / base_sr) if base_sr > 0.0 else 0.0

    for c in cases:
        c["sharpe_ratio_vs_base"] = (c["sharpe"] / base_sr) if base_sr > 0.0 else 0.0

    return {
        "winner_model": winner_name,
        "profile": ref_profile.name,
        "execution_mode": "NEXT_OPEN",
        "start_date": plateau_start,
        "end_date": plateau_end,
        "baseline_sharpe": base_sr,
        "min_perturbed_sharpe": min_sr,
        "max_perturbed_sharpe": max_sr,
        "sharpe_retention_min": retention_min,
        "plateau_pass_80pct": retention_min >= 0.80,
        "cases": cases,
    }


def _fmt_pct(val: float | None, digits: int = 2) -> str:
    if val is None:
        return "N/A"
    return f"{val * 100.0:.{digits}f}%"


def _fmt_num(val: float | None, digits: int = 3) -> str:
    if val is None:
        return "N/A"
    return f"{val:.{digits}f}"


def _render_markdown_tables(summary: dict) -> str:
    lines: list[str] = []
    lines.append("# VORTEX-MACRO-M2B — Phase 1A Quantitative Falsification Tables")
    lines.append("")
    lines.append(
        f"- **Drift Audit**: `global_max_abs_drift_1e8 = {summary['accounting_audit']['global_max_abs_drift_1e8']}` "
        f"across `{summary['accounting_audit']['total_backtests_executed']}` backtest runs."
    )
    lines.append(
        f"- **Ruta A Winner**: `{summary['selection']['route_a_winner']}` | "
        f"**Ruta B Winner**: `{summary['selection']['route_b_winner']}` | "
        f"**Overall Winner**: `{summary['selection']['overall_winner']}`"
    )
    lines.append("")

    # Table 1: Reference ALPACA_WHT15_2K / NEXT_OPEN full-window summary
    lines.append("## 1. Reference Summary (`ALPACA_WHT15_2K` / `NEXT_OPEN`)")
    lines.append("")
    lines.append(
        "| Route | Model | Window | CAGR | Vol | Sharpe | Sortino | MaxDD | Calmar | N_eff | Ord/Yr | Turn1W | 2022 | OOS 2024+ | OOS Sharpe | Final ($) |"
    )
    lines.append(
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"
    )
    for route_label, key in (
        ("Ruta A", "route_a"),
        ("Ruta B", "route_b"),
        ("A4 SGOV", "a4_sgov"),
    ):
        block = summary["matrices"][key]["ALPACA_WHT15_2K"]["NEXT_OPEN"]
        for model_name, m in block.items():
            win = f"{m['start_date']}..{m['end_date']}"
            lines.append(
                f"| {route_label} | `{model_name}` | {win} | "
                f"{_fmt_pct(m['cagr'])} | {_fmt_pct(m['vol'])} | {_fmt_num(m['sharpe'])} | "
                f"{_fmt_num(m['sortino'])} | {_fmt_pct(m['max_dd'])} | {_fmt_num(m['calmar'])} | "
                f"{_fmt_num(m['n_eff'], 2)} | {_fmt_num(m['orders_per_year'], 1)} | "
                f"{_fmt_pct(m['turnover_1way'], 1)} | "
                f"{_fmt_pct(m['ret_2022'])} | {_fmt_pct(m['ret_oos_2024'])} | "
                f"{_fmt_num(m['oos_2024_sharpe'])} | ${m['final_equity_usd']:.2f} |"
            )
    lines.append("")

    # Table 2: Shared Apples-to-Apples Window (Ruta A vs Ruta B vs Benchmarks)
    lines.append("## 2. Apples-to-Apples Shared Window (`ALPACA_WHT15_2K` / `NEXT_OPEN`)")
    lines.append("")
    shared_ref = summary["shared_window_comparison"]["ALPACA_WHT15_2K"]
    lines.append(
        "| Model | Window | CAGR | Vol | Sharpe | MaxDD | Calmar | DSR (M=6) | LW p (vs 60/40, 2s) | LW p (vs 60/40, 1s) |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    lw_shared = summary["statistics"]["ledoit_wolf_shared_vs_6040"]
    dsr_map = summary["statistics"]["dsr_by_model"]
    for model_name, m in shared_ref.items():
        dsr_val = dsr_map[model_name]["dsr"] if model_name in dsr_map else None
        lw_entry = lw_shared.get(model_name)
        p2 = lw_entry["p_value_two_sided"] if lw_entry else None
        p1 = lw_entry["p_value_one_sided"] if lw_entry else None
        lines.append(
            f"| `{model_name}` | {m['start_date']}..{m['end_date']} | "
            f"{_fmt_pct(m['cagr'])} | {_fmt_pct(m['vol'])} | {_fmt_num(m['sharpe'])} | "
            f"{_fmt_pct(m['max_dd'])} | {_fmt_num(m['calmar'])} | "
            f"{_fmt_num(dsr_val)} | {_fmt_num(p2)} | {_fmt_num(p1)} |"
        )
    lines.append("")

    # Table 3: Execution Gap (CLOSE_M vs NEXT_OPEN) on ALPACA_WHT15_2K
    lines.append("## 3. Execution Gap Audit (`CLOSE_M` vs `NEXT_OPEN`, `ALPACA_WHT15_2K`)")
    lines.append("")
    lines.append("| Route | Model | CLOSE_M CAGR | NEXT_OPEN CAGR | Delta CAGR | CLOSE_M Sharpe | NEXT_OPEN Sharpe | Delta Sharpe |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
    for route_label, key in (("Ruta A", "route_a"), ("Ruta B", "route_b")):
        cm_block = summary["matrices"][key]["ALPACA_WHT15_2K"]["CLOSE_M"]
        no_block = summary["matrices"][key]["ALPACA_WHT15_2K"]["NEXT_OPEN"]
        for model_name in cm_block:
            if model_name.startswith("BM_"):
                continue
            mc = cm_block[model_name]
            mn = no_block[model_name]
            lines.append(
                f"| {route_label} | `{model_name}` | {_fmt_pct(mc['cagr'])} | {_fmt_pct(mn['cagr'])} | "
                f"{_fmt_pct(mn['cagr'] - mc['cagr'])} | {_fmt_num(mc['sharpe'])} | "
                f"{_fmt_num(mn['sharpe'])} | {_fmt_num(mn['sharpe'] - mc['sharpe'])} |"
            )
    lines.append("")

    # Table 4: 6-Profile Retail Friction Matrix (NEXT_OPEN)
    lines.append("## 4. Six-Profile Retail Friction Matrix (`NEXT_OPEN`)")
    lines.append("")
    lines.append("| Model | Profile | E0 ($) | CAGR | Sharpe | MaxDD | Fees ($) | Net Div ($) | Final ($) | Drift |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for route_key, models in (
        ("route_a", ("A1_4P_TSMOM_RP", "A2_4P_DUAL_INVVOL", "A3_4P_FABER_SMA200")),
        ("route_b", ("B1_6P_NOCRYPTO_DUAL", "B2_6P_NOCRYPTO_TSMOM")),
        ("a4_sgov", ("A4_4P_LOWTER_OPT",)),
    ):
        for model_name in models:
            for pname in FRICTION_PROFILES:
                m = summary["matrices"][route_key][pname]["NEXT_OPEN"][model_name]
                lines.append(
                    f"| `{model_name}` | `{pname}` | ${m['initial_equity_usd']:.0f} | "
                    f"{_fmt_pct(m['cagr'])} | {_fmt_num(m['sharpe'])} | {_fmt_pct(m['max_dd'])} | "
                    f"${m['total_fees_usd']:.2f} | ${m['cum_div_net_usd']:.2f} | "
                    f"${m['final_equity_usd']:.2f} | {m['drift_max_1e8']} |"
                )
    lines.append("")

    # Table 5: A4 Low-TER Delta (VOO/GLDM/SGOV vs SPY/GLD/BIL)
    lines.append("## 5. A4 Low-TER Optimization Delta (`VOO/TLT/GLDM/IBIT_STITCH + SGOV` vs `SPY/TLT/GLD/IBIT_STITCH + BIL`)")
    lines.append("")
    a4d = summary["a4_ter_comparison"]
    lines.append(
        f"- Base winning algorithm replicated: `{a4d['base_algorithm']}` over `{a4d['start_date']}..{a4d['end_date']}` (`NEXT_OPEN`)."
    )
    lines.append("")
    lines.append("| Profile | A4 CAGR | Orig CAGR | Delta CAGR | A4 Sharpe | Orig Sharpe | Delta Sharpe | Delta Final ($) |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    for pname, entry in a4d["by_profile"].items():
        lines.append(
            f"| `{pname}` | {_fmt_pct(entry['a4_cagr'])} | {_fmt_pct(entry['orig_cagr'])} | "
            f"{_fmt_pct(entry['cagr_delta'])} | {_fmt_num(entry['a4_sharpe'])} | "
            f"{_fmt_num(entry['orig_sharpe'])} | {_fmt_num(entry['sharpe_delta'])} | "
            f"${entry['final_equity_delta_usd']:+.2f} |"
        )
    lines.append("")

    # Table 6: Statistical Falsification Tests (DSR, Ledoit-Wolf, N_eff)
    lines.append("## 6. Statistical Falsification Suite (`ALPACA_WHT15_2K` / `NEXT_OPEN`)")
    lines.append("")
    lines.append("### 6a. Participation Ratio (`N_eff`)")
    lines.append("")
    lines.append("| Universe | N_eff | Eigenvalues |")
    lines.append("|---|---:|---|")
    for uname, pr in summary["statistics"]["participation_ratio"].items():
        eigs_str = ", ".join(f"{e:.3f}" for e in pr["eigenvalues"])
        lines.append(f"| `{uname}` | {pr['n_eff']:.3f} | [{eigs_str}] |")
    lines.append("")

    lines.append("### 6b. Deflated Sharpe Ratio (`M = 6` pre-registered trials)")
    lines.append("")
    lines.append("| Model | Months | Monthly SR | SR0* | SE(SR) | Skew | Kurt(raw) | DSR |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    for mname, d in summary["statistics"]["dsr_by_model"].items():
        lines.append(
            f"| `{mname}` | {d['n_months']} | {_fmt_num(d['sr_monthly'])} | "
            f"{_fmt_num(d['sr0_star'])} | {_fmt_num(d['se_sr'])} | "
            f"{_fmt_num(d['skew'])} | {_fmt_num(d['kurtosis_raw'])} | {_fmt_num(d['dsr'])} |"
        )
    lines.append("")

    lines.append("### 6c. Ledoit-Wolf (2008) Circular Block Bootstrap (`b=6`, `B=2000`)")
    lines.append("")
    lines.append("| Comparison | Months | Delta SR (ann) | SE (HAC) | t-stat | p-val (2-sided) | p-val (1-sided) |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for label, lw in summary["statistics"]["ledoit_wolf_key_pairs"].items():
        lines.append(
            f"| `{label}` | {lw['n_months']} | {_fmt_num(lw['delta_sr_annual'])} | "
            f"{_fmt_num(lw['se_hac'])} | {_fmt_num(lw['t_stat'])} | "
            f"{_fmt_num(lw['p_value_two_sided'])} | {_fmt_num(lw['p_value_one_sided'])} |"
        )
    lines.append("")

    # Table 7: +-20% Plateau Sensitivity
    plat = summary["plateau_sensitivity"]
    lines.append(
        f"## 7. Parameter Plateau Sensitivity (+-20% on `{plat['winner_model']}`, `{plat['start_date']}..{plat['end_date']}`)"
    )
    lines.append("")
    lines.append(
        f"- **Baseline Sharpe**: `{plat['baseline_sharpe']:.3f}` | "
        f"**Min Perturbed Sharpe**: `{plat['min_perturbed_sharpe']:.3f}` | "
        f"**Min Retention**: `{plat['sharpe_retention_min'] * 100.0:.1f}%` | "
        f"**Plateau >= 80%**: `{plat['plateau_pass_80pct']}`"
    )
    lines.append("")
    lines.append("| Case | Parameter | Value | CAGR | Sharpe | Ratio vs Base | MaxDD | Calmar | Ord/Yr | Drift |")
    lines.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for c in plat["cases"]:
        lines.append(
            f"| `{c['label']}` | `{c['param_group']}` | `{c['param_value']}` | "
            f"{_fmt_pct(c['cagr'])} | {_fmt_num(c['sharpe'])} | "
            f"{c['sharpe_ratio_vs_base'] * 100.0:.1f}% | {_fmt_pct(c['max_dd'])} | "
            f"{_fmt_num(c['calmar'])} | {_fmt_num(c['orders_per_year'], 1)} | {c['drift_max_1e8']} |"
        )
    lines.append("")

    return "\n".join(lines)


def run_full_falsification(
    cache_dir: Path | str | None = None,
    results_dir: Path | str | None = None,
    refresh: bool = False,
    write_outputs: bool = True,
) -> dict:
    """Execute the entire Phase 1A falsification suite and write reports."""
    t_start = time.perf_counter()
    root = Path(__file__).resolve().parent.parent
    r_dir = Path(results_dir) if results_dir is not None else root / "results"

    series_map, _nyse_dates, data_audit = load_all_market_data(
        cache_dir=cache_dir,
        results_dir=r_dir,
        refresh=refresh,
        write_audit=write_outputs,
    )

    # Precompute causal P_TR, Yang-Zhang, and SCALE_1E8 price arrays ONCE per
    # unique (ticker, effective_wht), reusing open_1e8/close_1e8 across WHT rates
    # and deduplicating zero-dividend tickers (where WHT has zero effect).
    used_tickers = (
        "SPY",
        "VOO",
        "TLT",
        "GLD",
        "GLDM",
        "IBIT_STITCH",
        "BIL",
        "SGOV",
        "PDBC",
        "EFA",
        "USDU",
    )
    price_cache_by_ticker: dict[str, dict] = {}
    ticker_wht_cache: dict[tuple[str, float], dict] = {}
    aligned_cache: dict = {}

    def _get_ticker_cache(ticker: str, wht_rate: float) -> dict:
        s = series_map[ticker]
        eff_wht = float(wht_rate) if s.get("dividends") else 0.0
        key = (ticker, eff_wht)
        cached = ticker_wht_cache.get(key)
        if cached is not None:
            return cached
        shared_p = price_cache_by_ticker.get(ticker)
        tc = precompute_ticker_cache(
            s,
            wht_rate=eff_wht,
            shared_price_cache=shared_p,
            yz_min_date="2015-01-01",
            yz_month_ends_only=True,
        )
        if shared_p is None:
            price_cache_by_ticker[ticker] = tc
        ticker_wht_cache[key] = tc
        return tc

    profile_cache_memo: dict[str, dict[str, dict]] = {}

    def _profile_cache(profile: FrictionProfile) -> dict[str, dict]:
        cached = profile_cache_memo.get(profile.name)
        if cached is not None:
            return cached
        pc = {
            t: _get_ticker_cache(t, profile.wht_for(t))
            for t in used_tickers
        }
        profile_cache_memo[profile.name] = pc
        return pc

    n_eff_cache: dict[tuple, float] = {}

    def _get_cached_n_eff(
        pcache: dict[str, dict],
        profile: FrictionProfile,
        risky: tuple[str, ...],
        dates: list[str],
    ) -> float:
        if not risky:
            return 0.0
        wht_sig = tuple(
            profile.wht_for(t) if series_map[t].get("dividends") else 0.0
            for t in risky
        )
        key = (wht_sig, risky, dates[0], dates[-1], len(dates))
        val = n_eff_cache.get(key)
        if val is not None:
            return val
        u_rets = _build_universe_daily_returns(pcache, risky, dates)
        val = compute_participation_ratio(u_rets)["n_eff"] if u_rets else 0.0
        n_eff_cache[key] = val
        return val

    win_a = data_audit["common_windows"]["route_a"]
    win_b = data_audit["common_windows"]["route_b"]
    win_ab = data_audit["common_windows"]["route_a_b_shared"]
    win_sgov = data_audit["common_windows"]["a4_sgov"]

    total_runs = 0
    global_max_drift = 0

    def _exec_bt(
        risky: tuple[str, ...],
        cash: str | None,
        wfn: Callable[[dict], dict[str, float]],
        profile: FrictionProfile,
        mode: str,
        deadband: float,
        start_d: str,
        end_d: str,
        pcache: dict[str, dict],
    ) -> dict:
        nonlocal total_runs, global_max_drift
        res = run_backtest(
            series_map=series_map,
            risky_tickers=risky,
            cash_ticker=cash,
            weight_fn=wfn,
            profile=profile,
            execution_mode=mode,
            deadband=deadband,
            start_date=start_d,
            end_date=end_d,
            warmup_bars=252,
            precomputed=pcache,
            record_snapshots=False,
            aligned_cache=aligned_cache,
        )
        total_runs += 1
        d_max = res["max_abs_drift_1e8"]
        assert d_max == 0, f"Accounting drift violation: {d_max}"
        if d_max > global_max_drift:
            global_max_drift = d_max
        return res

    # Route A models + benchmarks
    route_a_specs = [
        ("A1_4P_TSMOM_RP", _ROUTE_A_RISKY, "BIL", 0.04, _make_model_weight_fn("A1_4P_TSMOM_RP", _ROUTE_A_RISKY, "BIL", _ROUTE_A_WMAX)),
        ("A2_4P_DUAL_INVVOL", _ROUTE_A_RISKY, "BIL", 0.04, _make_model_weight_fn("A2_4P_DUAL_INVVOL", _ROUTE_A_RISKY, "BIL", _ROUTE_A_WMAX)),
        ("A3_4P_FABER_SMA200", _ROUTE_A_RISKY, "BIL", 0.04, _make_model_weight_fn("A3_4P_FABER_SMA200", _ROUTE_A_RISKY, "BIL", _ROUTE_A_WMAX)),
        ("BM_60_40", ("SPY", "TLT"), None, 0.0, make_static_weights({"SPY": 0.60, "TLT": 0.40})),
        ("BM_PERMPORT", ("SPY", "TLT", "GLD"), "BIL", 0.0, make_static_weights({"SPY": 0.25, "TLT": 0.25, "GLD": 0.25})),
        ("BM_BIL_ONLY", (), "BIL", 0.0, make_static_weights({})),
    ]

    route_b_specs = [
        ("B1_6P_NOCRYPTO_DUAL", _ROUTE_B_RISKY, "BIL", 0.04, _make_model_weight_fn("B1_6P_NOCRYPTO_DUAL", _ROUTE_B_RISKY, "BIL", _ROUTE_B_WMAX)),
        ("B2_6P_NOCRYPTO_TSMOM", _ROUTE_B_RISKY, "BIL", 0.04, _make_model_weight_fn("B2_6P_NOCRYPTO_TSMOM", _ROUTE_B_RISKY, "BIL", _ROUTE_B_WMAX)),
        ("BM_60_40", ("SPY", "TLT"), None, 0.0, make_static_weights({"SPY": 0.60, "TLT": 0.40})),
        ("BM_PERMPORT", ("SPY", "TLT", "GLD"), "BIL", 0.0, make_static_weights({"SPY": 0.25, "TLT": 0.25, "GLD": 0.25})),
        ("BM_BIL_ONLY", (), "BIL", 0.0, make_static_weights({})),
    ]

    def _run_matrix(
        specs: list[tuple],
        start_d: str,
        end_d: str,
    ) -> tuple[dict, dict]:
        metrics_matrix: dict = {}
        ref_raw_bts: dict = {}
        for pname, profile in FRICTION_PROFILES.items():
            pcache = _profile_cache(profile)
            metrics_matrix[pname] = {}
            for mode in ("CLOSE_M", "NEXT_OPEN"):
                bts: dict[str, dict] = {}
                for mname, risky, cash, db, wfn in specs:
                    bts[mname] = _exec_bt(
                        risky, cash, wfn, profile, mode, db, start_d, end_d, pcache
                    )
                bil_bt = bts["BM_BIL_ONLY"]
                bm6040_bt = bts["BM_60_40"]
                dates = bil_bt["daily_dates"]
                bm6040_m = compute_performance_metrics(
                    bm6040_bt,
                    bil_bt,
                    bm6040_bt,
                    None,
                    precomputed_n_eff=_get_cached_n_eff(
                        pcache, profile, ("SPY", "TLT"), dates
                    ),
                )
                m_out: dict[str, dict] = {}
                for mname, risky, _cash, _db, _wfn in specs:
                    if mname == "BM_60_40":
                        m_out[mname] = bm6040_m
                        continue
                    n_eff_val = _get_cached_n_eff(pcache, profile, risky, dates)
                    m_out[mname] = compute_performance_metrics(
                        bts[mname],
                        bil_bt,
                        bm6040_bt,
                        None,
                        precomputed_n_eff=n_eff_val,
                        bm6040_metrics=bm6040_m,
                    )
                metrics_matrix[pname][mode] = m_out
                if pname == "ALPACA_WHT15_2K" and mode == "NEXT_OPEN":
                    ref_raw_bts = bts
        return metrics_matrix, ref_raw_bts

    route_a_matrix, route_a_ref_bts = _run_matrix(
        route_a_specs, win_a["backtest_start_date"], win_a["backtest_end_date"]
    )
    route_b_matrix, route_b_ref_bts = _run_matrix(
        route_b_specs, win_b["backtest_start_date"], win_b["backtest_end_date"]
    )

    # Deterministic Ruta A winner selection on ALPACA_WHT15_2K / NEXT_OPEN
    a_candidates = ("A1_4P_TSMOM_RP", "A2_4P_DUAL_INVVOL", "A3_4P_FABER_SMA200")
    ref_a_metrics = route_a_matrix["ALPACA_WHT15_2K"]["NEXT_OPEN"]
    route_a_winner = max(
        a_candidates,
        key=lambda m: (ref_a_metrics[m]["sharpe"], ref_a_metrics[m]["calmar"]),
    )

    b_candidates = ("B1_6P_NOCRYPTO_DUAL", "B2_6P_NOCRYPTO_TSMOM")
    ref_b_metrics = route_b_matrix["ALPACA_WHT15_2K"]["NEXT_OPEN"]
    route_b_winner = max(
        b_candidates,
        key=lambda m: (ref_b_metrics[m]["sharpe"], ref_b_metrics[m]["calmar"]),
    )

    # Route A4 Low-TER Optimization over longest common SGOV window
    a4_specs = [
        (
            "A4_4P_LOWTER_OPT",
            _ROUTE_A4_RISKY,
            "SGOV",
            0.04,
            _make_model_weight_fn(
                route_a_winner, _ROUTE_A4_RISKY, "SGOV", _ROUTE_A4_WMAX
            ),
        ),
        (
            "A_WINNER_ORIG_SGOVWIN",
            _ROUTE_A_RISKY,
            "BIL",
            0.04,
            _make_model_weight_fn(
                route_a_winner, _ROUTE_A_RISKY, "BIL", _ROUTE_A_WMAX
            ),
        ),
        ("BM_60_40", ("SPY", "TLT"), None, 0.0, make_static_weights({"SPY": 0.60, "TLT": 0.40})),
        ("BM_BIL_ONLY", (), "BIL", 0.0, make_static_weights({})),
    ]
    a4_matrix, a4_ref_bts = _run_matrix(
        a4_specs, win_sgov["backtest_start_date"], win_sgov["backtest_end_date"]
    )

    a4_ter_by_profile: dict[str, dict] = {}
    for pname in FRICTION_PROFILES:
        m_a4 = a4_matrix[pname]["NEXT_OPEN"]["A4_4P_LOWTER_OPT"]
        m_orig = a4_matrix[pname]["NEXT_OPEN"]["A_WINNER_ORIG_SGOVWIN"]
        a4_ter_by_profile[pname] = {
            "a4_cagr": m_a4["cagr"],
            "orig_cagr": m_orig["cagr"],
            "cagr_delta": m_a4["cagr"] - m_orig["cagr"],
            "a4_sharpe": m_a4["sharpe"],
            "orig_sharpe": m_orig["sharpe"],
            "sharpe_delta": m_a4["sharpe"] - m_orig["sharpe"],
            "a4_final_equity_usd": m_a4["final_equity_usd"],
            "orig_final_equity_usd": m_orig["final_equity_usd"],
            "final_equity_delta_usd": m_a4["final_equity_usd"] - m_orig["final_equity_usd"],
            "a4_ret_oos_2024": m_a4["ret_oos_2024"],
            "orig_ret_oos_2024": m_orig["ret_oos_2024"],
            "oos_2024_ret_delta": (
                (m_a4["ret_oos_2024"] - m_orig["ret_oos_2024"])
                if m_a4["ret_oos_2024"] is not None and m_orig["ret_oos_2024"] is not None
                else None
            ),
        }

    # Apples-to-apples shared window (win_ab) across Ruta A, Ruta B, and Benchmarks
    shared_specs = [
        ("A1_4P_TSMOM_RP", _ROUTE_A_RISKY, "BIL", 0.04, _make_model_weight_fn("A1_4P_TSMOM_RP", _ROUTE_A_RISKY, "BIL", _ROUTE_A_WMAX)),
        ("A2_4P_DUAL_INVVOL", _ROUTE_A_RISKY, "BIL", 0.04, _make_model_weight_fn("A2_4P_DUAL_INVVOL", _ROUTE_A_RISKY, "BIL", _ROUTE_A_WMAX)),
        ("A3_4P_FABER_SMA200", _ROUTE_A_RISKY, "BIL", 0.04, _make_model_weight_fn("A3_4P_FABER_SMA200", _ROUTE_A_RISKY, "BIL", _ROUTE_A_WMAX)),
        ("B1_6P_NOCRYPTO_DUAL", _ROUTE_B_RISKY, "BIL", 0.04, _make_model_weight_fn("B1_6P_NOCRYPTO_DUAL", _ROUTE_B_RISKY, "BIL", _ROUTE_B_WMAX)),
        ("B2_6P_NOCRYPTO_TSMOM", _ROUTE_B_RISKY, "BIL", 0.04, _make_model_weight_fn("B2_6P_NOCRYPTO_TSMOM", _ROUTE_B_RISKY, "BIL", _ROUTE_B_WMAX)),
        ("BM_60_40", ("SPY", "TLT"), None, 0.0, make_static_weights({"SPY": 0.60, "TLT": 0.40})),
        ("BM_PERMPORT", ("SPY", "TLT", "GLD"), "BIL", 0.0, make_static_weights({"SPY": 0.25, "TLT": 0.25, "GLD": 0.25})),
        ("BM_BIL_ONLY", (), "BIL", 0.0, make_static_weights({})),
    ]
    shared_comparison: dict[str, dict] = {}
    shared_ref_bts: dict[str, dict] = {}
    for pname in ("ALPACA_WHT15_2K", "IBKR_WHT15_2K", "IBKR_QII_2K"):
        profile = FRICTION_PROFILES[pname]
        pcache = _profile_cache(profile)
        bts: dict[str, dict] = {}
        for mname, risky, cash, db, wfn in shared_specs:
            bts[mname] = _exec_bt(
                risky,
                cash,
                wfn,
                profile,
                "NEXT_OPEN",
                db,
                win_ab["backtest_start_date"],
                win_ab["backtest_end_date"],
                pcache,
            )
        bil_bt = bts["BM_BIL_ONLY"]
        bm6040_bt = bts["BM_60_40"]
        dates = bil_bt["daily_dates"]
        bm6040_shared_m = compute_performance_metrics(
            bm6040_bt,
            bil_bt,
            bm6040_bt,
            None,
            precomputed_n_eff=_get_cached_n_eff(pcache, profile, ("SPY", "TLT"), dates),
        )
        shared_out: dict[str, dict] = {}
        for mname, risky, _cash, _db, _wfn in shared_specs:
            if mname == "BM_60_40":
                shared_out[mname] = bm6040_shared_m
                continue
            shared_out[mname] = compute_performance_metrics(
                bts[mname],
                bil_bt,
                bm6040_bt,
                None,
                precomputed_n_eff=_get_cached_n_eff(pcache, profile, risky, dates),
                bm6040_metrics=bm6040_shared_m,
            )
        shared_comparison[pname] = shared_out
        if pname == "ALPACA_WHT15_2K":
            shared_ref_bts = bts

    # Overall winner on shared apples-to-apples window (ALPACA_WHT15_2K / NEXT_OPEN)
    all_full_candidates = (
        "A1_4P_TSMOM_RP",
        "A2_4P_DUAL_INVVOL",
        "A3_4P_FABER_SMA200",
        "B1_6P_NOCRYPTO_DUAL",
        "B2_6P_NOCRYPTO_TSMOM",
    )
    shared_ref_m = shared_comparison["ALPACA_WHT15_2K"]
    overall_winner = max(
        all_full_candidates,
        key=lambda m: (shared_ref_m[m]["sharpe"], shared_ref_m[m]["calmar"]),
    )

    # Monthly excess returns for DSR & Ledoit-Wolf
    def _monthly_ex(bt: dict, bil_bt: dict) -> list[float]:
        dates = bt["daily_dates"]
        eq = [e / SCALE_1E8 for e in bt["daily_equity_1e8"]]
        bil_map = {
            d: e / SCALE_1E8
            for d, e in zip(bil_bt["daily_dates"], bil_bt["daily_equity_1e8"])
        }
        bil_eq = [bil_map[d] for d in dates]
        _md, _mr, mex = _extract_monthly_returns(dates, eq, bil_eq)
        return mex

    monthly_ex_full: dict[str, list[float]] = {
        "A1_4P_TSMOM_RP": _monthly_ex(route_a_ref_bts["A1_4P_TSMOM_RP"], route_a_ref_bts["BM_BIL_ONLY"]),
        "A2_4P_DUAL_INVVOL": _monthly_ex(route_a_ref_bts["A2_4P_DUAL_INVVOL"], route_a_ref_bts["BM_BIL_ONLY"]),
        "A3_4P_FABER_SMA200": _monthly_ex(route_a_ref_bts["A3_4P_FABER_SMA200"], route_a_ref_bts["BM_BIL_ONLY"]),
        "A4_4P_LOWTER_OPT": _monthly_ex(a4_ref_bts["A4_4P_LOWTER_OPT"], a4_ref_bts["BM_BIL_ONLY"]),
        "B1_6P_NOCRYPTO_DUAL": _monthly_ex(route_b_ref_bts["B1_6P_NOCRYPTO_DUAL"], route_b_ref_bts["BM_BIL_ONLY"]),
        "B2_6P_NOCRYPTO_TSMOM": _monthly_ex(route_b_ref_bts["B2_6P_NOCRYPTO_TSMOM"], route_b_ref_bts["BM_BIL_ONLY"]),
    }

    trial_monthly_sharpes = [
        ref_a_metrics["A1_4P_TSMOM_RP"]["sharpe_monthly"],
        ref_a_metrics["A2_4P_DUAL_INVVOL"]["sharpe_monthly"],
        ref_a_metrics["A3_4P_FABER_SMA200"]["sharpe_monthly"],
        a4_matrix["ALPACA_WHT15_2K"]["NEXT_OPEN"]["A4_4P_LOWTER_OPT"]["sharpe_monthly"],
        ref_b_metrics["B1_6P_NOCRYPTO_DUAL"]["sharpe_monthly"],
        ref_b_metrics["B2_6P_NOCRYPTO_TSMOM"]["sharpe_monthly"],
    ]

    dsr_by_model = {
        mname: compute_dsr(mex, trial_monthly_sharpes, n_trials=6)
        for mname, mex in monthly_ex_full.items()
    }

    # Ledoit-Wolf tests on exact shared window + route-native windows
    shared_mex = {
        mname: _monthly_ex(shared_ref_bts[mname], shared_ref_bts["BM_BIL_ONLY"])
        for mname in (
            "A1_4P_TSMOM_RP",
            "A2_4P_DUAL_INVVOL",
            "A3_4P_FABER_SMA200",
            "B1_6P_NOCRYPTO_DUAL",
            "B2_6P_NOCRYPTO_TSMOM",
            "BM_60_40",
            "BM_PERMPORT",
        )
    }
    lw_shared_vs_6040 = {
        mname: compute_ledoit_wolf_pvalue(
            shared_mex[mname], shared_mex["BM_60_40"], block_size=6, n_boot=2000, seed=20260401
        )
        for mname in all_full_candidates
    }
    lw_shared_vs_perm = {
        mname: compute_ledoit_wolf_pvalue(
            shared_mex[mname], shared_mex["BM_PERMPORT"], block_size=6, n_boot=2000, seed=20260401
        )
        for mname in all_full_candidates
    }
    lw_a_vs_b = compute_ledoit_wolf_pvalue(
        shared_mex[route_a_winner],
        shared_mex[route_b_winner],
        block_size=6,
        n_boot=2000,
        seed=20260401,
    )
    lw_a4_vs_6040 = compute_ledoit_wolf_pvalue(
        _monthly_ex(a4_ref_bts["A4_4P_LOWTER_OPT"], a4_ref_bts["BM_BIL_ONLY"]),
        _monthly_ex(a4_ref_bts["BM_60_40"], a4_ref_bts["BM_BIL_ONLY"]),
        block_size=6,
        n_boot=2000,
        seed=20260401,
    )

    lw_key_pairs = {
        f"{m} vs BM_60_40 (shared)": lw_shared_vs_6040[m]
        for m in all_full_candidates
    }
    lw_key_pairs[f"{route_a_winner} vs BM_PERMPORT (shared)"] = lw_shared_vs_perm[
        route_a_winner
    ]
    lw_key_pairs[f"{route_b_winner} vs BM_PERMPORT (shared)"] = lw_shared_vs_perm[
        route_b_winner
    ]
    lw_key_pairs[f"{route_a_winner} vs {route_b_winner} (shared)"] = lw_a_vs_b
    lw_key_pairs["A4_4P_LOWTER_OPT vs BM_60_40 (sgov_win)"] = lw_a4_vs_6040

    # Participation Ratio N_eff for each universe
    ref_profile = FRICTION_PROFILES["ALPACA_WHT15_2K"]
    ref_pcache = _profile_cache(ref_profile)
    pr_summary = {
        "ROUTE_A_4P": compute_participation_ratio(
            _build_universe_daily_returns(
                ref_pcache, _ROUTE_A_RISKY, route_a_ref_bts["BM_BIL_ONLY"]["daily_dates"]
            )
        ),
        "ROUTE_B_6P": compute_participation_ratio(
            _build_universe_daily_returns(
                ref_pcache, _ROUTE_B_RISKY, route_b_ref_bts["BM_BIL_ONLY"]["daily_dates"]
            )
        ),
        "BM_60_40_2P": compute_participation_ratio(
            _build_universe_daily_returns(
                ref_pcache, ("SPY", "TLT"), route_a_ref_bts["BM_BIL_ONLY"]["daily_dates"]
            )
        ),
        "BM_PERMPORT_3P": compute_participation_ratio(
            _build_universe_daily_returns(
                ref_pcache, ("SPY", "TLT", "GLD"), route_a_ref_bts["BM_BIL_ONLY"]["daily_dates"]
            )
        ),
    }

    # +-20% Plateau Sensitivity on overall winner
    winner_is_a = overall_winner.startswith("A")
    plateau = _run_plateau_sensitivity(
        winner_name=overall_winner,
        winner_risky=_ROUTE_A_RISKY if winner_is_a else _ROUTE_B_RISKY,
        winner_cash="BIL",
        winner_wmax=_ROUTE_A_WMAX if winner_is_a else _ROUTE_B_WMAX,
        series_map=series_map,
        ref_profile=ref_profile,
        ref_pcache=ref_pcache,
        aligned_cache=aligned_cache,
    )
    total_runs += len(plateau["cases"]) + 2
    assert all(c["drift_max_1e8"] == 0 for c in plateau["cases"])

    elapsed_sec = time.perf_counter() - t_start

    summary = {
        "schema_version": "1.0.0",
        "elapsed_seconds": round(elapsed_sec, 3),
        "accounting_audit": {
            "global_max_abs_drift_1e8": global_max_drift,
            "total_backtests_executed": total_runs,
            "drift_zero_passed": global_max_drift == 0,
        },
        "windows": {
            "route_a": win_a,
            "route_b": win_b,
            "route_a_b_shared": win_ab,
            "a4_sgov": win_sgov,
        },
        "selection": {
            "route_a_winner": route_a_winner,
            "route_b_winner": route_b_winner,
            "overall_winner": overall_winner,
            "reference_profile": "ALPACA_WHT15_2K",
            "reference_execution_mode": "NEXT_OPEN",
        },
        "matrices": {
            "route_a": route_a_matrix,
            "route_b": route_b_matrix,
            "a4_sgov": a4_matrix,
        },
        "shared_window_comparison": shared_comparison,
        "a4_ter_comparison": {
            "base_algorithm": route_a_winner,
            "start_date": win_sgov["backtest_start_date"],
            "end_date": win_sgov["backtest_end_date"],
            "by_profile": a4_ter_by_profile,
        },
        "statistics": {
            "participation_ratio": pr_summary,
            "dsr_by_model": dsr_by_model,
            "ledoit_wolf_shared_vs_6040": lw_shared_vs_6040,
            "ledoit_wolf_shared_vs_permport": lw_shared_vs_perm,
            "ledoit_wolf_route_a_vs_route_b": lw_a_vs_b,
            "ledoit_wolf_key_pairs": lw_key_pairs,
        },
        "plateau_sensitivity": plateau,
    }

    if write_outputs:
        r_dir.mkdir(parents=True, exist_ok=True)
        summary_path = r_dir / "fase1a_summary.json"
        summary_path.write_text(
            json.dumps(summary, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        tables_md = _render_markdown_tables(summary)
        tables_path = r_dir / "fase1a_tables.md"
        tables_path.write_text(
            tables_md.rstrip("\n") + "\n",
            encoding="utf-8",
            newline="\n",
        )

    return summary


def main() -> None:
    summary = run_full_falsification(write_outputs=True)
    sel = summary["selection"]
    audit = summary["accounting_audit"]
    plat = summary["plateau_sensitivity"]
    print(
        f"Phase 1A falsification complete in {summary['elapsed_seconds']:.2f}s | "
        f"runs={audit['total_backtests_executed']} | "
        f"max_drift_1e8={audit['global_max_abs_drift_1e8']}"
    )
    print(
        f"Winners (ALPACA_WHT15_2K / NEXT_OPEN): "
        f"Ruta A={sel['route_a_winner']} | "
        f"Ruta B={sel['route_b_winner']} | "
        f"Overall={sel['overall_winner']}"
    )
    print(
        f"Plateau (+-20% on {plat['winner_model']}): "
        f"base_SR={plat['baseline_sharpe']:.3f}, "
        f"min_SR={plat['min_perturbed_sharpe']:.3f} "
        f"({plat['sharpe_retention_min'] * 100.0:.1f}% retention)"
    )


if __name__ == "__main__":
    main()
