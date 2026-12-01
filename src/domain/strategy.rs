//! Multi-horizon TSMOM Volatility-Scaled Risk-Parity (`A1_4P_TSMOM_RP`) allocator.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::domain::ptp_guard::{validate_no_ptp, validate_universe_no_ptp};
use crate::domain::types::{DomainError, StrategyConfig, ANNUAL_TRADING_DAYS};

/// Deterministic causal signal evaluation output at a month-end close.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SignalOutput {
    pub risky_weights: BTreeMap<String, f64>,
    pub cash_weight: f64,
    pub scores_z: BTreeMap<String, f64>,
    pub signals_s: BTreeMap<String, f64>,
    pub yz_vol_ann: BTreeMap<String, f64>,
}

/// Computes strictly causal TSMOM-RP target weights matching `lab/run_falsification.py::make_tsmom_rp_weights`.
///
/// Exact formula:
/// - `sqrt_n = sqrt(risky_tickers.len())` (or `1.0` if empty)
/// - For each risky ticker `i`:
///   - `z_i = sum_h hw * (r_i(h) - r_cash(h)) / (yz_i * sqrt(h / 252.0))`
///   - `s_i = max(0.0, tanh(z_i / phi))`
///   - `w_raw = s_i * (sigma_tgt / sqrt_n) / yz_i`
///   - `w[i] = min(w_raw, config.w_max_for(i))`
/// - If `sum(w) > 1.0`, scale each `w[i] /= total`.
/// - `cash_weight = max(0.0, 1.0 - sum(w))`.
pub fn compute_tsmom_rp_signals(
    risky_tickers: &[&str],
    cash_ticker: Option<&str>,
    ptr_by_ticker: &BTreeMap<String, Vec<f64>>,
    yz_by_ticker: &BTreeMap<String, f64>,
    eval_idx: usize,
    config: &StrategyConfig,
) -> Result<SignalOutput, DomainError> {
    validate_universe_no_ptp(risky_tickers)?;
    if let Some(ct) = cash_ticker {
        validate_no_ptp(ct)?;
    }

    if !config.phi.is_finite() || config.phi <= 0.0 {
        return Err(DomainError::InvalidInput {
            detail: format!("phi must be finite and > 0, got {}", config.phi),
        });
    }
    if !config.sigma_tgt.is_finite() || config.sigma_tgt < 0.0 {
        return Err(DomainError::InvalidInput {
            detail: format!("sigma_tgt must be finite and >= 0, got {}", config.sigma_tgt),
        });
    }

    let mut max_h = 0usize;
    for (&h, &hw) in config.horizons.iter().zip(config.horizon_weights.iter()) {
        if h == 0 {
            return Err(DomainError::InvalidInput {
                detail: "momentum horizon must be > 0".to_string(),
            });
        }
        if !hw.is_finite() {
            return Err(DomainError::InvalidInput {
                detail: format!("horizon weight must be finite, got {hw}"),
            });
        }
        if h > max_h {
            max_h = h;
        }
    }

    if eval_idx < max_h {
        return Err(DomainError::InsufficientHistory {
            symbol: "SIGNAL".to_string(),
            have: eval_idx + 1,
            need: max_h + 1,
        });
    }

    let cash_ptr = match cash_ticker {
        Some(ct) => {
            let series = ptr_by_ticker
                .get(ct)
                .ok_or_else(|| DomainError::InsufficientHistory {
                    symbol: ct.to_string(),
                    have: 0,
                    need: eval_idx + 1,
                })?;
            if series.len() <= eval_idx {
                return Err(DomainError::InsufficientHistory {
                    symbol: ct.to_string(),
                    have: series.len(),
                    need: eval_idx + 1,
                });
            }
            Some((ct, series))
        }
        None => None,
    };

    let sqrt_n = if risky_tickers.is_empty() {
        1.0
    } else {
        (risky_tickers.len() as f64).sqrt()
    };

    let mut risky_weights = BTreeMap::new();
    let mut scores_z = BTreeMap::new();
    let mut signals_s = BTreeMap::new();
    let mut yz_vol_ann = BTreeMap::new();

    for &ticker in risky_tickers {
        let ptr_i = ptr_by_ticker
            .get(ticker)
            .ok_or_else(|| DomainError::InsufficientHistory {
                symbol: ticker.to_string(),
                have: 0,
                need: eval_idx + 1,
            })?;
        if ptr_i.len() <= eval_idx {
            return Err(DomainError::InsufficientHistory {
                symbol: ticker.to_string(),
                have: ptr_i.len(),
                need: eval_idx + 1,
            });
        }

        let yz_i = yz_by_ticker
            .get(ticker)
            .copied()
            .ok_or_else(|| DomainError::InvalidInput {
                detail: format!("missing Yang-Zhang volatility for {ticker}"),
            })?;
        if !yz_i.is_finite() || yz_i <= 0.0 {
            return Err(DomainError::InvalidInput {
                detail: format!("invalid Yang-Zhang volatility for {ticker}: {yz_i}"),
            });
        }

        let ptr_now = ptr_i[eval_idx];
        if !ptr_now.is_finite() || ptr_now <= 0.0 {
            return Err(DomainError::InvalidPrice {
                symbol: ticker.to_string(),
                detail: format!("invalid P_TR at eval_idx={eval_idx}: {ptr_now}"),
            });
        }

        let mut z_i = 0.0_f64;
        for (&h, &hw) in config.horizons.iter().zip(config.horizon_weights.iter()) {
            let past_idx = eval_idx - h;
            let ptr_past = ptr_i[past_idx];
            if !ptr_past.is_finite() || ptr_past <= 0.0 {
                return Err(DomainError::InvalidPrice {
                    symbol: ticker.to_string(),
                    detail: format!("invalid P_TR at past_idx={past_idx}: {ptr_past}"),
                });
            }
            let r_i = ptr_now / ptr_past - 1.0;

            let r_c = match cash_ptr {
                Some((ct, c_series)) => {
                    let c_now = c_series[eval_idx];
                    let c_past = c_series[past_idx];
                    if !c_now.is_finite()
                        || c_now <= 0.0
                        || !c_past.is_finite()
                        || c_past <= 0.0
                    {
                        return Err(DomainError::InvalidPrice {
                            symbol: ct.to_string(),
                            detail: format!(
                                "invalid cash P_TR at eval_idx={eval_idx} / past_idx={past_idx}"
                            ),
                        });
                    }
                    c_now / c_past - 1.0
                }
                None => 0.0,
            };

            let sqrt_h_yr = ((h as f64) / ANNUAL_TRADING_DAYS).sqrt();
            z_i += hw * (r_i - r_c) / (yz_i * sqrt_h_yr);
        }

        let s_i = (z_i / config.phi).tanh().max(0.0);
        let w_raw = s_i * (config.sigma_tgt / sqrt_n) / yz_i;
        let w_capped = w_raw.min(config.w_max_for(ticker));

        scores_z.insert(ticker.to_string(), z_i);
        signals_s.insert(ticker.to_string(), s_i);
        yz_vol_ann.insert(ticker.to_string(), yz_i);
        risky_weights.insert(ticker.to_string(), w_capped);
    }

    let total: f64 = risky_weights.values().sum();
    if total > 1.0 {
        for val in risky_weights.values_mut() {
            *val /= total;
        }
    }

    let final_sum: f64 = risky_weights.values().sum();
    let cash_weight = (1.0 - final_sum).max(0.0);

    Ok(SignalOutput {
        risky_weights,
        cash_weight,
        scores_z,
        signals_s,
        yz_vol_ann,
    })
}
