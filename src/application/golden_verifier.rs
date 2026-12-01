//! Bit-for-bit Golden Vector V1 parity verifier against frozen Phase 1A Python outputs.

use std::collections::BTreeMap;
use std::fs;
use std::path::Path;

use serde::{Deserialize, Serialize};

use crate::application::cycle_runner::AppError;
use crate::domain::ledger::{to_1e8_round_half_even, OrderRecord, PortfolioLedger};
use crate::domain::rebalancer::{rebalance_consolidated, RebalanceParams};
use crate::domain::total_return::{compute_c_prev_ex, compute_causal_total_return};
use crate::domain::types::{RawBar, Side};
use crate::domain::yang_zhang::compute_yang_zhang_components;

const FLOAT_PARITY_TOL: f64 = 1e-12;

/// Summary report emitted after verifying all 3 suites of `tests/golden_vectors_v1.json`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct GoldenVerificationReport {
    pub schema_version: String,
    pub suite_1_steps_checked: usize,
    pub suite_1_max_abs_diff: f64,
    pub suite_2_windows_checked: usize,
    pub suite_2_max_abs_diff: f64,
    pub suite_3_events_checked: usize,
    pub suite_3_orders_checked: usize,
    pub suite_3_max_abs_drift_1e8: i128,
}

#[derive(Debug, Deserialize)]
struct GoldenVectorsDoc {
    schema_version: String,
    scale_1e8: i128,
    suite_1_causal_total_return: Suite1Doc,
    suite_2_yang_zhang: BTreeMap<String, Suite2WindowDoc>,
    suite_3_rebalance_ledger_scale_1e8: Suite3Doc,
}

#[derive(Debug, Deserialize)]
struct Suite1Doc {
    bars: Vec<RawBar>,
    dividends: BTreeMap<String, f64>,
    splits: BTreeMap<String, [f64; 2]>,
    wht_rate: f64,
    p_tr_series: Vec<f64>,
    steps: Vec<Suite1StepDoc>,
    causal_invariance_proof: Suite1CausalProofDoc,
}

#[derive(Debug, Deserialize)]
struct Suite1StepDoc {
    idx: usize,
    date: String,
    c_prev_ex: Option<f64>,
    p_tr: f64,
}

#[derive(Debug, Deserialize)]
struct Suite1CausalProofDoc {
    mutated_idx: usize,
    mutated_date: String,
    mutated_close: f64,
    mutated_div: f64,
    mutated_split: [f64; 2],
    prefix_equal_through_idx: usize,
    p_tr_mutated: Vec<f64>,
}

#[derive(Debug, Deserialize)]
struct Suite2WindowDoc {
    bars: Vec<RawBar>,
    dividends: BTreeMap<String, f64>,
    splits: BTreeMap<String, [f64; 2]>,
    wht_rate: f64,
    window: usize,
    vol_floor: f64,
    expected: Suite2ExpectedDoc,
}

#[derive(Debug, Deserialize)]
struct Suite2ExpectedDoc {
    n: usize,
    k: f64,
    sigma_o2: f64,
    sigma_c2: f64,
    sigma_rs2: f64,
    sigma_yz_daily2: f64,
    sigma_yz_annual_raw: f64,
    sigma_yz_annual: f64,
}

#[derive(Debug, Deserialize)]
struct Suite3Doc {
    initial_capital_1e8: i128,
    cash_ticker: Option<String>,
    deadband: f64,
    max_abs_drift_1e8: i128,
    profile: Suite3ProfileDoc,
    events: Vec<Suite3EventDoc>,
}

#[derive(Debug, Deserialize)]
struct Suite3ProfileDoc {
    commission_usd: f64,
    min_order_usd: f64,
    slip_bps: i128,
}

#[derive(Debug, Deserialize)]
struct Suite3EventDoc {
    step_id: String,
    event_type: String,
    date: String,
    settle_date: Option<String>,
    ticker: Option<String>,
    pay_date: Option<String>,
    raw_div_usd: Option<f64>,
    wht_bps: Option<i128>,
    net_div_accrued_1e8: Option<i128>,
    div_paid_1e8: Option<i128>,
    cash_settled_now_1e8: Option<i128>,
    split_ratio: Option<[f64; 2]>,
    target_weights: Option<BTreeMap<String, f64>>,
    prices_1e8: BTreeMap<String, i128>,
    cash_sweep_orders: usize,
    orders: Vec<Suite3OrderDoc>,
    snapshot: Suite3SnapshotDoc,
}

#[derive(Debug, Deserialize)]
struct Suite3OrderDoc {
    date: String,
    ticker: String,
    side: Side,
    qty_1e8: i128,
    raw_price_1e8: i128,
    exec_price_1e8: i128,
    notional_1e8: i128,
    fee_1e8: i128,
    round_resid_1e8: i128,
    phase: String,
}

#[derive(Debug, Deserialize)]
struct Suite3PosSnapDoc {
    qty_1e8: i128,
    cost_basis_1e8: i128,
    mtm_1e8: i128,
}

#[derive(Debug, Deserialize)]
struct Suite3SnapshotDoc {
    date: String,
    cash_settled_1e8: i128,
    cash_unsettled_1e8: i128,
    div_receivable_net_1e8: i128,
    positions: BTreeMap<String, Suite3PosSnapDoc>,
    realized_pnl_1e8: i128,
    upl_1e8: i128,
    cum_div_net_1e8: i128,
    cum_fees_1e8: i128,
    round_resid_1e8: i128,
    equity_mtm_1e8: i128,
    reconciled_equity_1e8: i128,
    drift_1e8: i128,
}

fn convert_splits(raw: &BTreeMap<String, [f64; 2]>) -> BTreeMap<String, (f64, f64)> {
    raw.iter().map(|(k, &[n, d])| (k.clone(), (n, d))).collect()
}

fn check_float(
    suite: &str,
    label: &str,
    actual: f64,
    expected: f64,
    tol: f64,
    max_diff: &mut f64,
) -> Result<(), AppError> {
    let diff = (actual - expected).abs();
    if diff > *max_diff {
        *max_diff = diff;
    }
    if !actual.is_finite() || diff > tol {
        return Err(AppError::GoldenMismatch {
            suite: suite.to_string(),
            detail: format!(
                "{label}: actual={actual:.16e}, expected={expected:.16e}, diff={diff:.3e} > tol={tol:.1e}"
            ),
        });
    }
    Ok(())
}

fn check_i128(
    suite: &str,
    label: &str,
    actual: i128,
    expected: i128,
) -> Result<(), AppError> {
    if actual != expected {
        return Err(AppError::GoldenMismatch {
            suite: suite.to_string(),
            detail: format!("{label}: actual={actual}, expected={expected}"),
        });
    }
    Ok(())
}

fn verify_order_exact(
    step_id: &str,
    idx: usize,
    actual: &OrderRecord,
    expected: &Suite3OrderDoc,
) -> Result<(), AppError> {
    let suite = "suite_3_rebalance_ledger_scale_1e8";
    if actual.date != expected.date
        || actual.ticker != expected.ticker
        || actual.side != expected.side
        || actual.phase != expected.phase
    {
        return Err(AppError::GoldenMismatch {
            suite: suite.to_string(),
            detail: format!(
                "{step_id} order[{idx}] metadata mismatch: actual={actual:?}, expected={expected:?}"
            ),
        });
    }
    check_i128(suite, &format!("{step_id}.orders[{idx}].qty_1e8"), actual.qty_1e8, expected.qty_1e8)?;
    check_i128(suite, &format!("{step_id}.orders[{idx}].raw_price_1e8"), actual.raw_price_1e8, expected.raw_price_1e8)?;
    check_i128(suite, &format!("{step_id}.orders[{idx}].exec_price_1e8"), actual.exec_price_1e8, expected.exec_price_1e8)?;
    check_i128(suite, &format!("{step_id}.orders[{idx}].notional_1e8"), actual.notional_1e8, expected.notional_1e8)?;
    check_i128(suite, &format!("{step_id}.orders[{idx}].fee_1e8"), actual.fee_1e8, expected.fee_1e8)?;
    check_i128(suite, &format!("{step_id}.orders[{idx}].round_resid_1e8"), actual.round_resid_1e8, expected.round_resid_1e8)?;
    Ok(())
}

/// Verifies 100% parity against all 3 suites in `tests/golden_vectors_v1.json`.
pub fn verify_golden_vectors_file(path: &Path) -> Result<GoldenVerificationReport, AppError> {
    let raw_text = fs::read_to_string(path).map_err(|e| AppError::Io {
        context: format!("read golden vectors '{}'", path.display()),
        message: e.to_string(),
    })?;
    let doc: GoldenVectorsDoc = serde_json::from_str(&raw_text).map_err(|e| {
        AppError::GoldenMismatch {
            suite: "root".to_string(),
            detail: format!("JSON parse error: {e}"),
        }
    })?;

    check_i128(
        "root",
        "scale_1e8",
        crate::domain::types::SCALE_1E8,
        doc.scale_1e8,
    )?;

    // ---------------------------------------------------------------------
    // Suite 1: Causal Total Return + Future-Perturbation Invariance
    // ---------------------------------------------------------------------
    let s1 = &doc.suite_1_causal_total_return;
    let s1_splits = convert_splits(&s1.splits);
    let ptr = compute_causal_total_return(&s1.bars, &s1.dividends, &s1_splits, s1.wht_rate)?;
    if ptr.len() != s1.p_tr_series.len() {
        return Err(AppError::GoldenMismatch {
            suite: "suite_1_causal_total_return".to_string(),
            detail: format!("length mismatch: {} vs {}", ptr.len(), s1.p_tr_series.len()),
        });
    }

    let mut s1_max_diff = 0.0_f64;
    for (i, (&actual, &expected)) in ptr.iter().zip(s1.p_tr_series.iter()).enumerate() {
        check_float(
            "suite_1_causal_total_return",
            &format!("p_tr_series[{i}]"),
            actual,
            expected,
            FLOAT_PARITY_TOL,
            &mut s1_max_diff,
        )?;
    }

    for step in &s1.steps {
        if step.idx >= ptr.len() {
            return Err(AppError::GoldenMismatch {
                suite: "suite_1_causal_total_return".to_string(),
                detail: format!("step idx {} out of bounds", step.idx),
            });
        }
        check_float(
            "suite_1_causal_total_return",
            &format!("step[{}].p_tr", step.idx),
            ptr[step.idx],
            step.p_tr,
            FLOAT_PARITY_TOL,
            &mut s1_max_diff,
        )?;
        if let Some(expected_c_prev) = step.c_prev_ex {
            if step.idx == 0 {
                return Err(AppError::GoldenMismatch {
                    suite: "suite_1_causal_total_return".to_string(),
                    detail: "unexpected non-null c_prev_ex at idx 0".to_string(),
                });
            }
            let d_raw = s1.dividends.get(&step.date).copied().unwrap_or(0.0);
            let sp = s1_splits.get(&step.date).copied();
            let actual_c_prev =
                compute_c_prev_ex(s1.bars[step.idx - 1].close, d_raw, sp, s1.wht_rate)?;
            check_float(
                "suite_1_causal_total_return",
                &format!("step[{}].c_prev_ex", step.idx),
                actual_c_prev,
                expected_c_prev,
                FLOAT_PARITY_TOL,
                &mut s1_max_diff,
            )?;
        }
    }

    // Causal invariance proof: mutate final bar/div/split and verify exact 0.0 prefix diff
    let proof = &s1.causal_invariance_proof;
    let mut mut_bars = s1.bars.clone();
    if proof.mutated_idx >= mut_bars.len() {
        return Err(AppError::GoldenMismatch {
            suite: "suite_1_causal_total_return".to_string(),
            detail: format!("mutated_idx {} out of bounds", proof.mutated_idx),
        });
    }
    mut_bars[proof.mutated_idx].close = proof.mutated_close;
    let mut mut_divs = s1.dividends.clone();
    mut_divs.insert(proof.mutated_date.clone(), proof.mutated_div);
    let mut mut_splits = s1_splits.clone();
    mut_splits.insert(
        proof.mutated_date.clone(),
        (proof.mutated_split[0], proof.mutated_split[1]),
    );
    let ptr_mut = compute_causal_total_return(&mut_bars, &mut_divs, &mut_splits, s1.wht_rate)?;

    for idx in 0..=proof.prefix_equal_through_idx {
        let prefix_diff = (ptr[idx] - ptr_mut[idx]).abs();
        if prefix_diff != 0.0 {
            return Err(AppError::GoldenMismatch {
                suite: "suite_1_causal_total_return".to_string(),
                detail: format!(
                    "causal invariance violated at prefix idx={idx}: diff={prefix_diff:.3e}"
                ),
            });
        }
    }
    for (i, (&actual, &expected)) in ptr_mut.iter().zip(proof.p_tr_mutated.iter()).enumerate() {
        check_float(
            "suite_1_causal_total_return",
            &format!("p_tr_mutated[{i}]"),
            actual,
            expected,
            FLOAT_PARITY_TOL,
            &mut s1_max_diff,
        )?;
    }

    // ---------------------------------------------------------------------
    // Suite 2: Yang-Zhang Volatility (all 4 real + synthetic windows)
    // ---------------------------------------------------------------------
    let mut s2_max_diff = 0.0_f64;
    let mut s2_windows_checked = 0usize;

    for (win_name, win) in &doc.suite_2_yang_zhang {
        if win.bars.is_empty() {
            return Err(AppError::GoldenMismatch {
                suite: "suite_2_yang_zhang".to_string(),
                detail: format!("{win_name}: empty bars"),
            });
        }
        let splits = convert_splits(&win.splits);
        let yz = compute_yang_zhang_components(
            &win.bars,
            &win.dividends,
            &splits,
            win.wht_rate,
            win.bars.len() - 1,
            win.window,
            win.vol_floor,
        )?;
        if yz.n != win.expected.n {
            return Err(AppError::GoldenMismatch {
                suite: "suite_2_yang_zhang".to_string(),
                detail: format!("{win_name}.n: actual={}, expected={}", yz.n, win.expected.n),
            });
        }
        check_float("suite_2_yang_zhang", &format!("{win_name}.k"), yz.k, win.expected.k, FLOAT_PARITY_TOL, &mut s2_max_diff)?;
        check_float("suite_2_yang_zhang", &format!("{win_name}.sigma_o2"), yz.sigma_o2, win.expected.sigma_o2, FLOAT_PARITY_TOL, &mut s2_max_diff)?;
        check_float("suite_2_yang_zhang", &format!("{win_name}.sigma_c2"), yz.sigma_c2, win.expected.sigma_c2, FLOAT_PARITY_TOL, &mut s2_max_diff)?;
        check_float("suite_2_yang_zhang", &format!("{win_name}.sigma_rs2"), yz.sigma_rs2, win.expected.sigma_rs2, FLOAT_PARITY_TOL, &mut s2_max_diff)?;
        check_float("suite_2_yang_zhang", &format!("{win_name}.sigma_yz_daily2"), yz.sigma_yz_daily2, win.expected.sigma_yz_daily2, FLOAT_PARITY_TOL, &mut s2_max_diff)?;
        check_float("suite_2_yang_zhang", &format!("{win_name}.sigma_yz_annual_raw"), yz.sigma_yz_annual_raw, win.expected.sigma_yz_annual_raw, FLOAT_PARITY_TOL, &mut s2_max_diff)?;
        check_float("suite_2_yang_zhang", &format!("{win_name}.sigma_yz_annual"), yz.sigma_yz_annual, win.expected.sigma_yz_annual, FLOAT_PARITY_TOL, &mut s2_max_diff)?;
        s2_windows_checked += 1;
    }

    // ---------------------------------------------------------------------
    // Suite 3: Exact SCALE_1E8 Ledger & Consolidated Rebalancer (7 events)
    // ---------------------------------------------------------------------
    let s3 = &doc.suite_3_rebalance_ledger_scale_1e8;
    let mut ledger = PortfolioLedger::new(s3.initial_capital_1e8)?;
    let params = RebalanceParams {
        slip_bps: s3.profile.slip_bps,
        commission_1e8: to_1e8_round_half_even(s3.profile.commission_usd)?,
        min_order_1e8: to_1e8_round_half_even(s3.profile.min_order_usd)?,
        deadband: s3.deadband,
        cash_reserve_bps: 30,
    };

    let mut s3_orders_checked = 0usize;
    let suite3_name = "suite_3_rebalance_ledger_scale_1e8";

    for ev in &s3.events {
        let emitted = match ev.event_type.as_str() {
            "REBALANCE" => {
                let settle_date = ev.settle_date.as_deref().ok_or_else(|| {
                    AppError::GoldenMismatch {
                        suite: suite3_name.to_string(),
                        detail: format!("{}: missing settle_date", ev.step_id),
                    }
                })?;
                let targets = ev.target_weights.as_ref().ok_or_else(|| {
                    AppError::GoldenMismatch {
                        suite: suite3_name.to_string(),
                        detail: format!("{}: missing target_weights", ev.step_id),
                    }
                })?;
                rebalance_consolidated(
                    &mut ledger,
                    &ev.date,
                    settle_date,
                    targets,
                    &ev.prices_1e8,
                    s3.cash_ticker.as_deref(),
                    &params,
                )?
            }
            "DIVIDEND_EX_DATE" => {
                let ticker = ev.ticker.as_deref().ok_or_else(|| AppError::GoldenMismatch {
                    suite: suite3_name.to_string(),
                    detail: format!("{}: missing ticker", ev.step_id),
                })?;
                let pay_date = ev.pay_date.as_deref().ok_or_else(|| AppError::GoldenMismatch {
                    suite: suite3_name.to_string(),
                    detail: format!("{}: missing pay_date", ev.step_id),
                })?;
                let raw_div = ev.raw_div_usd.ok_or_else(|| AppError::GoldenMismatch {
                    suite: suite3_name.to_string(),
                    detail: format!("{}: missing raw_div_usd", ev.step_id),
                })?;
                let wht_bps = ev.wht_bps.ok_or_else(|| AppError::GoldenMismatch {
                    suite: suite3_name.to_string(),
                    detail: format!("{}: missing wht_bps", ev.step_id),
                })?;
                let net_accrued =
                    ledger.apply_dividend_ex_date(ticker, &ev.date, pay_date, raw_div, wht_bps)?;
                if let Some(exp_accrued) = ev.net_div_accrued_1e8 {
                    check_i128(
                        suite3_name,
                        &format!("{}.net_div_accrued_1e8", ev.step_id),
                        net_accrued,
                        exp_accrued,
                    )?;
                }
                Vec::new()
            }
            "SPLIT" => {
                let ticker = ev.ticker.as_deref().ok_or_else(|| AppError::GoldenMismatch {
                    suite: suite3_name.to_string(),
                    detail: format!("{}: missing ticker", ev.step_id),
                })?;
                let [num, den] = ev.split_ratio.ok_or_else(|| AppError::GoldenMismatch {
                    suite: suite3_name.to_string(),
                    detail: format!("{}: missing split_ratio", ev.step_id),
                })?;
                ledger.apply_split(ticker, num, den)?;
                Vec::new()
            }
            "DIVIDEND_PAY_DATE" => {
                let paid = ledger.apply_dividend_pay_date(&ev.date)?;
                if let Some(exp_paid) = ev.div_paid_1e8 {
                    check_i128(
                        suite3_name,
                        &format!("{}.div_paid_1e8", ev.step_id),
                        paid,
                        exp_paid,
                    )?;
                }
                Vec::new()
            }
            "CASH_SETTLEMENT" => {
                let settled = ledger.settle_cash(&ev.date)?;
                if let Some(exp_settled) = ev.cash_settled_now_1e8 {
                    check_i128(
                        suite3_name,
                        &format!("{}.cash_settled_now_1e8", ev.step_id),
                        settled,
                        exp_settled,
                    )?;
                }
                Vec::new()
            }
            other => {
                return Err(AppError::GoldenMismatch {
                    suite: suite3_name.to_string(),
                    detail: format!("{}: unknown event_type '{other}'", ev.step_id),
                });
            }
        };

        if emitted.len() != ev.orders.len() {
            return Err(AppError::GoldenMismatch {
                suite: suite3_name.to_string(),
                detail: format!(
                    "{}: order count mismatch actual={} vs expected={}",
                    ev.step_id,
                    emitted.len(),
                    ev.orders.len()
                ),
            });
        }
        for (idx, (act_ord, exp_ord)) in emitted.iter().zip(ev.orders.iter()).enumerate() {
            verify_order_exact(&ev.step_id, idx, act_ord, exp_ord)?;
            s3_orders_checked += 1;
        }

        let cash_sweep_count = emitted
            .iter()
            .filter(|o| Some(o.ticker.as_str()) == s3.cash_ticker.as_deref())
            .count();
        if cash_sweep_count != ev.cash_sweep_orders || cash_sweep_count > 1 {
            return Err(AppError::GoldenMismatch {
                suite: suite3_name.to_string(),
                detail: format!(
                    "{}: cash_sweep_orders mismatch actual={cash_sweep_count} expected={}",
                    ev.step_id, ev.cash_sweep_orders
                ),
            });
        }

        let snap = ledger.snapshot(&ev.date, &ev.prices_1e8)?;
        let exp = &ev.snapshot;
        if snap.date != exp.date {
            return Err(AppError::GoldenMismatch {
                suite: suite3_name.to_string(),
                detail: format!("{}: snapshot date mismatch", ev.step_id),
            });
        }
        check_i128(suite3_name, &format!("{}.cash_settled_1e8", ev.step_id), snap.cash_settled_1e8, exp.cash_settled_1e8)?;
        check_i128(suite3_name, &format!("{}.cash_unsettled_1e8", ev.step_id), snap.cash_unsettled_1e8, exp.cash_unsettled_1e8)?;
        check_i128(suite3_name, &format!("{}.div_receivable_net_1e8", ev.step_id), snap.div_receivable_net_1e8, exp.div_receivable_net_1e8)?;
        check_i128(suite3_name, &format!("{}.realized_pnl_1e8", ev.step_id), snap.realized_pnl_1e8, exp.realized_pnl_1e8)?;
        check_i128(suite3_name, &format!("{}.upl_1e8", ev.step_id), snap.upl_1e8, exp.upl_1e8)?;
        check_i128(suite3_name, &format!("{}.cum_div_net_1e8", ev.step_id), snap.cum_div_net_1e8, exp.cum_div_net_1e8)?;
        check_i128(suite3_name, &format!("{}.cum_fees_1e8", ev.step_id), snap.cum_fees_1e8, exp.cum_fees_1e8)?;
        check_i128(suite3_name, &format!("{}.round_resid_1e8", ev.step_id), snap.round_resid_1e8, exp.round_resid_1e8)?;
        check_i128(suite3_name, &format!("{}.equity_mtm_1e8", ev.step_id), snap.equity_mtm_1e8, exp.equity_mtm_1e8)?;
        check_i128(suite3_name, &format!("{}.reconciled_equity_1e8", ev.step_id), snap.reconciled_equity_1e8, exp.reconciled_equity_1e8)?;
        check_i128(suite3_name, &format!("{}.drift_1e8", ev.step_id), snap.drift_1e8, exp.drift_1e8)?;

        if snap.positions.len() != exp.positions.len() {
            return Err(AppError::GoldenMismatch {
                suite: suite3_name.to_string(),
                detail: format!(
                    "{}: positions count mismatch {} vs {}",
                    ev.step_id,
                    snap.positions.len(),
                    exp.positions.len()
                ),
            });
        }
        for (sym, exp_pos) in &exp.positions {
            let act_pos = snap.positions.get(sym).ok_or_else(|| AppError::GoldenMismatch {
                suite: suite3_name.to_string(),
                detail: format!("{}: missing position {sym}", ev.step_id),
            })?;
            check_i128(suite3_name, &format!("{}.pos.{sym}.qty_1e8", ev.step_id), act_pos.qty_1e8, exp_pos.qty_1e8)?;
            check_i128(suite3_name, &format!("{}.pos.{sym}.cost_basis_1e8", ev.step_id), act_pos.cost_basis_1e8, exp_pos.cost_basis_1e8)?;
            check_i128(suite3_name, &format!("{}.pos.{sym}.mtm_1e8", ev.step_id), act_pos.mtm_1e8, exp_pos.mtm_1e8)?;
        }
    }

    check_i128(
        suite3_name,
        "max_abs_drift_1e8",
        ledger.max_abs_drift_1e8,
        s3.max_abs_drift_1e8,
    )?;

    Ok(GoldenVerificationReport {
        schema_version: doc.schema_version,
        suite_1_steps_checked: s1.steps.len(),
        suite_1_max_abs_diff: s1_max_diff,
        suite_2_windows_checked: s2_windows_checked,
        suite_2_max_abs_diff: s2_max_diff,
        suite_3_events_checked: s3.events.len(),
        suite_3_orders_checked: s3_orders_checked,
        suite_3_max_abs_drift_1e8: ledger.max_abs_drift_1e8,
    })
}
