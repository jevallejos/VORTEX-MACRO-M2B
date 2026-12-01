//! Causal ex-dividend & split-adjusted Yang-Zhang (2000) OHLC volatility estimator.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::domain::total_return::compute_c_prev_ex;
use crate::domain::types::{DomainError, RawBar, ANNUAL_TRADING_DAYS};

/// Exact Yang-Zhang (2000) variance decomposition and annualized volatility result.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct YangZhangComponents {
    pub n: usize,
    pub k: f64,
    pub sigma_o2: f64,
    pub sigma_c2: f64,
    pub sigma_rs2: f64,
    pub sigma_yz_daily2: f64,
    pub sigma_yz_annual_raw: f64,
    pub sigma_yz_annual: f64,
}

/// Computes exact causal Yang-Zhang volatility components ending at `end_idx`.
///
/// Exact line-for-line parity with Phase 1A `lab/backtest_engine.py::compute_yang_zhang_components`.
#[allow(clippy::too_many_arguments)]
pub fn compute_yang_zhang_components(
    bars: &[RawBar],
    dividends: &BTreeMap<String, f64>,
    splits: &BTreeMap<String, (f64, f64)>,
    wht_rate: f64,
    end_idx: usize,
    window: usize,
    vol_floor: f64,
) -> Result<YangZhangComponents, DomainError> {
    if window < 2 {
        return Err(DomainError::InvalidInput {
            detail: format!("Yang-Zhang window must be >= 2, got {window}"),
        });
    }
    if !vol_floor.is_finite() || vol_floor < 0.0 {
        return Err(DomainError::InvalidInput {
            detail: format!("vol_floor must be finite and >= 0, got {vol_floor}"),
        });
    }
    if end_idx >= bars.len() {
        return Err(DomainError::InvalidInput {
            detail: format!(
                "end_idx={end_idx} out of bounds for bars.len()={}",
                bars.len()
            ),
        });
    }
    if end_idx < window {
        return Err(DomainError::InsufficientHistory {
            symbol: "YZ".to_string(),
            have: end_idx + 1,
            need: window + 1,
        });
    }

    let mut o_list = Vec::with_capacity(window);
    let mut c_list = Vec::with_capacity(window);
    let mut u_list = Vec::with_capacity(window);
    let mut dl_list = Vec::with_capacity(window);

    let start_t = end_idx + 1 - window;
    for t in start_t..=end_idx {
        let bar = &bars[t];
        let d_t = dividends.get(&bar.date).copied().unwrap_or(0.0);
        let sp = splits.get(&bar.date).copied();
        let c_prev_ex = compute_c_prev_ex(bars[t - 1].close, d_t, sp, wht_rate)?;

        let o_p = bar.open;
        let h_p = bar.high;
        let l_p = bar.low;
        let c_p = bar.close;
        if !(o_p.is_finite()
            && h_p.is_finite()
            && l_p.is_finite()
            && c_p.is_finite()
            && o_p > 0.0
            && h_p > 0.0
            && l_p > 0.0
            && c_p > 0.0)
        {
            return Err(DomainError::InvalidPrice {
                symbol: bar.date.clone(),
                detail: format!("invalid OHLC prices at idx={t}"),
            });
        }

        o_list.push((o_p / c_prev_ex).ln());
        c_list.push((c_p / o_p).ln());
        u_list.push((h_p / o_p).ln());
        dl_list.push((l_p / o_p).ln());
    }

    let n = window;
    let n_f = n as f64;
    let nm1_f = (n - 1) as f64;

    let o_bar = o_list.iter().sum::<f64>() / n_f;
    let c_bar = c_list.iter().sum::<f64>() / n_f;

    let sigma_o2 = o_list.iter().map(|&x| (x - o_bar).powi(2)).sum::<f64>() / nm1_f;
    let sigma_c2 = c_list.iter().map(|&x| (x - c_bar).powi(2)).sum::<f64>() / nm1_f;
    let sigma_rs2 = u_list
        .iter()
        .zip(dl_list.iter())
        .zip(c_list.iter())
        .map(|((&u, &dl), &c)| u * (u - c) + dl * (dl - c))
        .sum::<f64>()
        / n_f;

    let k = 0.34 / (1.34 + (n_f + 1.0) / (n_f - 1.0));
    let daily2 = sigma_o2 + k * sigma_c2 + (1.0 - k) * sigma_rs2;
    let raw_ann = (ANNUAL_TRADING_DAYS * daily2.max(0.0)).sqrt();
    let floored_ann = vol_floor.max(raw_ann);

    Ok(YangZhangComponents {
        n,
        k,
        sigma_o2,
        sigma_c2,
        sigma_rs2,
        sigma_yz_daily2: daily2,
        sigma_yz_annual_raw: raw_ann,
        sigma_yz_annual: floored_ann,
    })
}
