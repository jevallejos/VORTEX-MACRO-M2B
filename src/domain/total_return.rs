//! Strictly causal after-WHT total return series (`P_TR`) and ex-dividend/split reference price.

use std::collections::BTreeMap;

use crate::domain::types::{DomainError, RawBar};

/// Computes the causal ex-dividend and split-adjusted prior close `C_{t-1}^{ex}` for bar `t`.
///
/// Exact Phase 1A parity:
/// - `kappa = num / den` if split occurs on date `t`, else `1.0`
/// - `d_pre = kappa * raw_div`
/// - `c_prev_ex = (prev_close - (1.0 - wht_rate) * d_pre) / kappa`
/// - Guard: if `c_prev_ex <= 1e-12`, fallback to `(prev_close / kappa).max(1e-12)`.
pub fn compute_c_prev_ex(
    prev_close: f64,
    raw_div: f64,
    split_ratio: Option<(f64, f64)>,
    wht_rate: f64,
) -> Result<f64, DomainError> {
    if !prev_close.is_finite() || prev_close <= 0.0 {
        return Err(DomainError::InvalidPrice {
            symbol: "BAR".to_string(),
            detail: format!("prev_close must be finite and > 0, got {prev_close}"),
        });
    }
    if !raw_div.is_finite() || raw_div < 0.0 {
        return Err(DomainError::InvalidInput {
            detail: format!("raw_div must be finite and >= 0, got {raw_div}"),
        });
    }
    if !wht_rate.is_finite() || !(0.0..=1.0).contains(&wht_rate) {
        return Err(DomainError::InvalidInput {
            detail: format!("wht_rate must be in [0, 1], got {wht_rate}"),
        });
    }

    let kappa = match split_ratio {
        Some((num, den)) => {
            if !num.is_finite() || !den.is_finite() || num <= 0.0 || den <= 0.0 {
                return Err(DomainError::InvalidInput {
                    detail: format!("invalid split ratio ({num}, {den})"),
                });
            }
            num / den
        }
        None => 1.0,
    };

    let d_pre = kappa * raw_div;
    let mut c_prev_ex = (prev_close - (1.0 - wht_rate) * d_pre) / kappa;
    if c_prev_ex <= 1e-12 {
        c_prev_ex = (prev_close / kappa).max(1e-12);
    }
    Ok(c_prev_ex)
}

/// Computes strictly causal after-WHT total return series `P_TR` from raw unadjusted bars.
///
/// Exact Phase 1A formula:
/// - `P_TR[0] = bars[0].close`
/// - For `t >= 1`:
///   - `kappa = num / den` if split on `bars[t].date`, else `1.0`
///   - `d_net = (1.0 - wht_rate) * dividends.get(bars[t].date).unwrap_or(0.0)`
///   - `r_tr = (kappa * (bars[t].close + d_net)) / bars[t - 1].close`
///   - `P_TR[t] = P_TR[t - 1] * r_tr`
///
/// Mutating any bar, dividend, or split at index `s > t` cannot alter `P_TR[0..=t]`.
pub fn compute_causal_total_return(
    bars: &[RawBar],
    dividends: &BTreeMap<String, f64>,
    splits: &BTreeMap<String, (f64, f64)>,
    wht_rate: f64,
) -> Result<Vec<f64>, DomainError> {
    if !wht_rate.is_finite() || !(0.0..=1.0).contains(&wht_rate) {
        return Err(DomainError::InvalidInput {
            detail: format!("wht_rate must be in [0, 1], got {wht_rate}"),
        });
    }
    if bars.is_empty() {
        return Ok(Vec::new());
    }

    let first_close = bars[0].close;
    if !first_close.is_finite() || first_close <= 0.0 {
        return Err(DomainError::InvalidPrice {
            symbol: bars[0].date.clone(),
            detail: format!("bar[0].close must be finite and > 0, got {first_close}"),
        });
    }

    let mut ptr = vec![0.0_f64; bars.len()];
    ptr[0] = first_close;
    let one_minus_wht = 1.0 - wht_rate;

    for t in 1..bars.len() {
        let bar = &bars[t];
        if !bar.close.is_finite() || bar.close <= 0.0 {
            return Err(DomainError::InvalidPrice {
                symbol: bar.date.clone(),
                detail: format!("bar[{t}].close must be finite and > 0, got {}", bar.close),
            });
        }
        let kappa = match splits.get(&bar.date) {
            Some(&(num, den)) => {
                if !num.is_finite() || !den.is_finite() || num <= 0.0 || den <= 0.0 {
                    return Err(DomainError::InvalidInput {
                        detail: format!("invalid split ratio ({num}, {den}) on {}", bar.date),
                    });
                }
                num / den
            }
            None => 1.0,
        };
        let d_raw = dividends.get(&bar.date).copied().unwrap_or(0.0);
        if !d_raw.is_finite() || d_raw < 0.0 {
            return Err(DomainError::InvalidInput {
                detail: format!("invalid dividend {d_raw} on {}", bar.date),
            });
        }
        let d_net = one_minus_wht * d_raw;
        let prev_close = bars[t - 1].close;
        let r_tr = (kappa * (bar.close + d_net)) / prev_close;
        ptr[t] = ptr[t - 1] * r_tr;
    }

    Ok(ptr)
}
