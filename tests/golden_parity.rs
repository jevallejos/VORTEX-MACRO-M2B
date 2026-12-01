//! Phase 1B Golden Parity Integration Tests (`tests/golden_parity.rs`).
//!
//! Independently verifies exact Python Phase 1A <-> Rust Phase 1B parity across:
//! 1. Suite 1: Causal Total Return (`P_TR`, `r_tr`, `c_prev_ex`) + tail-mutation invariance proof.
//! 2. Suite 2: Yang-Zhang 63-day volatility across all 4 frozen windows (analytical, floor, SPY, TLT).
//! 3. Suite 3: Exact `SCALE_1E8` integer `PortfolioLedger` + 4-step consolidated rebalancer (7 events).
//! 4. End-to-end `verify_golden_vectors_file` entrypoint.
//! 5. Closed-form `TSMOM-RP` strategy signal parity (caps, normalization, cash residual, negative z).
//! 6. Pure-`std` SHA-256 (NIST FIPS 180-4) and FNV-1a 64-bit hash test vectors.

use std::collections::BTreeMap;
use std::error::Error;
use std::fs;
use std::path::{Path, PathBuf};

use serde::Deserialize;

use vortex_macro_m2b::adapters::hash_std::{fnv1a64, fnv1a64_hex, sha256_bytes, sha256_hex};
use vortex_macro_m2b::application::golden_verifier::verify_golden_vectors_file;
use vortex_macro_m2b::domain::ledger::{to_1e8_round_half_even, PortfolioLedger};
use vortex_macro_m2b::domain::rebalancer::{rebalance_consolidated, RebalanceParams};
use vortex_macro_m2b::domain::strategy::compute_tsmom_rp_signals;
use vortex_macro_m2b::domain::total_return::{compute_c_prev_ex, compute_causal_total_return};
use vortex_macro_m2b::domain::types::{
    RawBar, Side, StrategyConfig, UniverseProfile, ANNUAL_TRADING_DAYS, SCALE_1E8,
};
use vortex_macro_m2b::domain::yang_zhang::compute_yang_zhang_components;

const FLOAT_TOL: f64 = 1e-12;

fn golden_vectors_path() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests")
        .join("golden_vectors_v1.json")
}

fn load_golden_vectors() -> Result<GoldenVectorsFile, Box<dyn Error>> {
    let raw = fs::read_to_string(golden_vectors_path())?;
    let parsed: GoldenVectorsFile = serde_json::from_str(&raw)?;
    assert_eq!(parsed.schema_version, "1.0.0");
    assert_eq!(parsed.scale_1e8, SCALE_1E8);
    Ok(parsed)
}

fn assert_close(actual: f64, expected: f64, label: &str) {
    let diff = (actual - expected).abs();
    assert!(
        diff < FLOAT_TOL,
        "{label}: actual={actual:.16e}, expected={expected:.16e}, diff={diff:.16e} >= {FLOAT_TOL:.1e}"
    );
}

#[derive(Debug, Deserialize)]
struct GoldenVectorsFile {
    schema_version: String,
    scale_1e8: i128,
    suite_1_causal_total_return: Suite1Vector,
    suite_2_yang_zhang: BTreeMap<String, Suite2Window>,
    suite_3_rebalance_ledger_scale_1e8: Suite3Vector,
}

#[derive(Debug, Deserialize)]
struct Suite1Step {
    idx: usize,
    date: String,
    close_raw: f64,
    kappa: f64,
    d_raw: f64,
    d_net: f64,
    c_prev_ex: Option<f64>,
    r_tr: Option<f64>,
    p_tr: f64,
}

#[derive(Debug, Deserialize)]
struct CausalInvarianceProof {
    mutated_idx: usize,
    mutated_date: String,
    mutated_close: f64,
    mutated_div: f64,
    mutated_split: [f64; 2],
    prefix_equal_through_idx: usize,
    max_prefix_abs_diff: f64,
    p_tr_mutated: Vec<f64>,
}

#[derive(Debug, Deserialize)]
struct Suite1Vector {
    wht_rate: f64,
    bars: Vec<RawBar>,
    dividends: BTreeMap<String, f64>,
    splits: BTreeMap<String, [f64; 2]>,
    steps: Vec<Suite1Step>,
    p_tr_series: Vec<f64>,
    causal_invariance_proof: CausalInvarianceProof,
}

#[derive(Debug, Deserialize)]
struct Suite2Expected {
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
struct Suite2Window {
    window: usize,
    vol_floor: f64,
    wht_rate: f64,
    bars: Vec<RawBar>,
    dividends: BTreeMap<String, f64>,
    splits: BTreeMap<String, [f64; 2]>,
    expected: Suite2Expected,
}

#[derive(Debug, Deserialize)]
struct Suite3Profile {
    commission_usd: f64,
    slip_bps: i128,
    min_order_usd: f64,
}

#[derive(Debug, Deserialize)]
struct JsonOrderRecord {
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
struct JsonPositionSnapshot {
    qty_1e8: i128,
    cost_basis_1e8: i128,
    mtm_1e8: i128,
}

#[derive(Debug, Deserialize)]
struct JsonLedgerSnapshot {
    date: String,
    cash_settled_1e8: i128,
    cash_unsettled_1e8: i128,
    div_receivable_net_1e8: i128,
    positions: BTreeMap<String, JsonPositionSnapshot>,
    realized_pnl_1e8: i128,
    upl_1e8: i128,
    cum_div_net_1e8: i128,
    cum_fees_1e8: i128,
    round_resid_1e8: i128,
    equity_mtm_1e8: i128,
    reconciled_equity_1e8: i128,
    drift_1e8: i128,
}

#[derive(Debug, Deserialize)]
struct Suite3Event {
    step_id: String,
    event_type: String,
    date: String,
    prices_1e8: BTreeMap<String, i128>,
    cash_sweep_orders: usize,
    orders: Vec<JsonOrderRecord>,
    snapshot: JsonLedgerSnapshot,
    #[serde(default)]
    settle_date: Option<String>,
    #[serde(default)]
    target_weights: Option<BTreeMap<String, f64>>,
    #[serde(default)]
    ticker: Option<String>,
    #[serde(default)]
    pay_date: Option<String>,
    #[serde(default)]
    raw_div_usd: Option<f64>,
    #[serde(default)]
    wht_bps: Option<i128>,
    #[serde(default)]
    net_div_accrued_1e8: Option<i128>,
    #[serde(default)]
    split_ratio: Option<[f64; 2]>,
    #[serde(default)]
    div_paid_1e8: Option<i128>,
    #[serde(default)]
    cash_settled_now_1e8: Option<i128>,
}

#[derive(Debug, Deserialize)]
struct Suite3Vector {
    initial_capital_1e8: i128,
    cash_ticker: String,
    deadband: f64,
    max_abs_drift_1e8: i128,
    profile: Suite3Profile,
    events: Vec<Suite3Event>,
}

fn convert_splits(raw: &BTreeMap<String, [f64; 2]>) -> BTreeMap<String, (f64, f64)> {
    raw.iter()
        .map(|(date, &[num, den])| (date.clone(), (num, den)))
        .collect()
}

#[test]
fn golden_suite_1_causal_total_return_exact_parity() -> Result<(), Box<dyn Error>> {
    let gv = load_golden_vectors()?;
    let s1 = &gv.suite_1_causal_total_return;
    let splits = convert_splits(&s1.splits);

    let p_tr = compute_causal_total_return(&s1.bars, &s1.dividends, &splits, s1.wht_rate)?;
    assert_eq!(p_tr.len(), s1.p_tr_series.len());
    assert_eq!(p_tr.len(), s1.steps.len());

    for (i, (&got_p, &exp_p)) in p_tr.iter().zip(s1.p_tr_series.iter()).enumerate() {
        assert_close(got_p, exp_p, &format!("suite_1.p_tr_series[{i}]"));
    }

    for step in &s1.steps {
        let i = step.idx;
        assert_eq!(s1.bars[i].date, step.date);
        assert_close(s1.bars[i].close, step.close_raw, &format!("step[{i}].close_raw"));
        assert_close(
            (1.0 - s1.wht_rate) * step.d_raw,
            step.d_net,
            &format!("step[{i}].d_net"),
        );
        assert_close(p_tr[i], step.p_tr, &format!("step[{i}].p_tr"));

        let split_opt = splits.get(&step.date).copied();
        let expected_kappa = split_opt.map_or(1.0, |(n, d)| n / d);
        assert_close(expected_kappa, step.kappa, &format!("step[{i}].kappa"));

        if i == 0 {
            assert!(step.c_prev_ex.is_none(), "step[0].c_prev_ex must be None");
            assert!(step.r_tr.is_none(), "step[0].r_tr must be None");
        } else {
            let exp_c_prev_ex = step
                .c_prev_ex
                .ok_or_else(|| format!("missing c_prev_ex at step {i}"))?;
            let exp_r_tr = step
                .r_tr
                .ok_or_else(|| format!("missing r_tr at step {i}"))?;

            let got_c_prev_ex =
                compute_c_prev_ex(s1.bars[i - 1].close, step.d_raw, split_opt, s1.wht_rate)?;
            let got_r_tr = p_tr[i] / p_tr[i - 1];

            assert_close(got_c_prev_ex, exp_c_prev_ex, &format!("step[{i}].c_prev_ex"));
            assert_close(got_r_tr, exp_r_tr, &format!("step[{i}].r_tr"));
        }
    }

    // Replay adversarial tail-mutation causal invariance proof (idx = 5)
    let proof = &s1.causal_invariance_proof;
    assert_eq!(proof.prefix_equal_through_idx, 4);
    assert_eq!(proof.max_prefix_abs_diff.to_bits(), 0.0_f64.to_bits());

    let mut mut_bars = s1.bars.clone();
    mut_bars[proof.mutated_idx].close = proof.mutated_close;
    let mut mut_divs = s1.dividends.clone();
    mut_divs.insert(proof.mutated_date.clone(), proof.mutated_div);
    let mut mut_splits = splits;
    mut_splits.insert(
        proof.mutated_date.clone(),
        (proof.mutated_split[0], proof.mutated_split[1]),
    );

    let p_tr_mut = compute_causal_total_return(&mut_bars, &mut_divs, &mut_splits, s1.wht_rate)?;
    assert_eq!(p_tr_mut.len(), proof.p_tr_mutated.len());
    for (i, (&got_m, &exp_m)) in p_tr_mut.iter().zip(proof.p_tr_mutated.iter()).enumerate() {
        assert_close(got_m, exp_m, &format!("suite_1.p_tr_mutated[{i}]"));
    }

    // Strict bit-for-bit prefix invariance for indices 0..=4
    for i in 0..=proof.prefix_equal_through_idx {
        assert_eq!(
            p_tr[i].to_bits(),
            p_tr_mut[i].to_bits(),
            "Causal look-ahead leak at prefix idx={i}: base={} vs mutated={}",
            p_tr[i],
            p_tr_mut[i]
        );
    }
    assert!(
        (p_tr[proof.mutated_idx] - p_tr_mut[proof.mutated_idx]).abs() > 1.0,
        "Tail mutation must materially alter index {}",
        proof.mutated_idx
    );

    Ok(())
}

#[test]
fn golden_suite_2_yang_zhang_all_4_windows_exact_parity() -> Result<(), Box<dyn Error>> {
    let gv = load_golden_vectors()?;
    let s2 = &gv.suite_2_yang_zhang;

    let required_windows = [
        "synthetic_analytical",
        "synthetic_floor_clamped",
        "real_spy_window",
        "real_tlt_window",
    ];
    assert_eq!(s2.len(), required_windows.len());

    for win_name in required_windows {
        let case = s2
            .get(win_name)
            .ok_or_else(|| format!("missing Suite 2 window: {win_name}"))?;
        let splits = convert_splits(&case.splits);

        let got = compute_yang_zhang_components(
            &case.bars,
            &case.dividends,
            &splits,
            case.wht_rate,
            case.bars.len() - 1,
            case.window,
            case.vol_floor,
        )?;

        let exp = &case.expected;
        assert_eq!(got.n, exp.n, "suite_2.{win_name}.n");
        assert_close(got.k, exp.k, &format!("suite_2.{win_name}.k"));
        assert_close(
            got.sigma_o2,
            exp.sigma_o2,
            &format!("suite_2.{win_name}.sigma_o2"),
        );
        assert_close(
            got.sigma_c2,
            exp.sigma_c2,
            &format!("suite_2.{win_name}.sigma_c2"),
        );
        assert_close(
            got.sigma_rs2,
            exp.sigma_rs2,
            &format!("suite_2.{win_name}.sigma_rs2"),
        );
        assert_close(
            got.sigma_yz_daily2,
            exp.sigma_yz_daily2,
            &format!("suite_2.{win_name}.sigma_yz_daily2"),
        );
        assert_close(
            got.sigma_yz_annual_raw,
            exp.sigma_yz_annual_raw,
            &format!("suite_2.{win_name}.sigma_yz_annual_raw"),
        );
        assert_close(
            got.sigma_yz_annual,
            exp.sigma_yz_annual,
            &format!("suite_2.{win_name}.sigma_yz_annual"),
        );

        if win_name == "synthetic_floor_clamped" {
            assert!(
                got.sigma_yz_annual_raw < 0.05,
                "floor-clamped raw vol must be < 0.05, got {}",
                got.sigma_yz_annual_raw
            );
            assert_eq!(
                got.sigma_yz_annual.to_bits(),
                0.05_f64.to_bits(),
                "floor-clamped annualized vol must equal exact 0.05"
            );
        }
    }

    Ok(())
}

#[test]
fn golden_suite_3_rebalance_ledger_scale_1e8_bit_for_bit_parity() -> Result<(), Box<dyn Error>> {
    let gv = load_golden_vectors()?;
    let s3 = &gv.suite_3_rebalance_ledger_scale_1e8;

    assert_eq!(s3.events.len(), 7, "Suite 3 must contain exactly 7 events");
    assert_eq!(s3.max_abs_drift_1e8, 0);

    let params = RebalanceParams {
        slip_bps: s3.profile.slip_bps,
        commission_1e8: to_1e8_round_half_even(s3.profile.commission_usd)?,
        min_order_1e8: to_1e8_round_half_even(s3.profile.min_order_usd)?,
        deadband: s3.deadband,
        cash_reserve_bps: 30,
    };
    let mut ledger = PortfolioLedger::new(s3.initial_capital_1e8)?;

    for ev in &s3.events {
        let emitted = match ev.event_type.as_str() {
            "REBALANCE" => {
                let settle_date = ev
                    .settle_date
                    .as_deref()
                    .ok_or_else(|| format!("{}: missing settle_date", ev.step_id))?;
                let target_weights = ev
                    .target_weights
                    .as_ref()
                    .ok_or_else(|| format!("{}: missing target_weights", ev.step_id))?;

                rebalance_consolidated(
                    &mut ledger,
                    &ev.date,
                    settle_date,
                    target_weights,
                    &ev.prices_1e8,
                    Some(s3.cash_ticker.as_str()),
                    &params,
                )?
            }
            "DIVIDEND_EX_DATE" => {
                let ticker = ev
                    .ticker
                    .as_deref()
                    .ok_or_else(|| format!("{}: missing ticker", ev.step_id))?;
                let pay_date = ev
                    .pay_date
                    .as_deref()
                    .ok_or_else(|| format!("{}: missing pay_date", ev.step_id))?;
                let raw_div_usd = ev
                    .raw_div_usd
                    .ok_or_else(|| format!("{}: missing raw_div_usd", ev.step_id))?;
                let wht_bps = ev
                    .wht_bps
                    .ok_or_else(|| format!("{}: missing wht_bps", ev.step_id))?;
                let exp_accrued = ev
                    .net_div_accrued_1e8
                    .ok_or_else(|| format!("{}: missing net_div_accrued_1e8", ev.step_id))?;

                let got_accrued = ledger.apply_dividend_ex_date(
                    ticker,
                    &ev.date,
                    pay_date,
                    raw_div_usd,
                    wht_bps,
                )?;
                assert_eq!(
                    got_accrued, exp_accrued,
                    "{}: net_div_accrued_1e8 mismatch",
                    ev.step_id
                );
                Vec::new()
            }
            "SPLIT" => {
                let ticker = ev
                    .ticker
                    .as_deref()
                    .ok_or_else(|| format!("{}: missing ticker", ev.step_id))?;
                let [num, den] = ev
                    .split_ratio
                    .ok_or_else(|| format!("{}: missing split_ratio", ev.step_id))?;
                ledger.apply_split(ticker, num, den)?;
                Vec::new()
            }
            "DIVIDEND_PAY_DATE" => {
                let exp_paid = ev
                    .div_paid_1e8
                    .ok_or_else(|| format!("{}: missing div_paid_1e8", ev.step_id))?;
                let got_paid = ledger.apply_dividend_pay_date(&ev.date)?;
                assert_eq!(got_paid, exp_paid, "{}: div_paid_1e8 mismatch", ev.step_id);
                Vec::new()
            }
            "CASH_SETTLEMENT" => {
                let exp_settled = ev
                    .cash_settled_now_1e8
                    .ok_or_else(|| format!("{}: missing cash_settled_now_1e8", ev.step_id))?;
                let got_settled = ledger.settle_cash(&ev.date)?;
                assert_eq!(
                    got_settled, exp_settled,
                    "{}: cash_settled_now_1e8 mismatch",
                    ev.step_id
                );
                Vec::new()
            }
            other => {
                return Err(format!("unknown Suite 3 event_type: {other}").into());
            }
        };

        let cash_sweep_count = emitted
            .iter()
            .filter(|order| order.ticker == s3.cash_ticker)
            .count();
        assert!(
            cash_sweep_count <= 1,
            "{}: cash_sweep_orders={cash_sweep_count} > 1",
            ev.step_id
        );
        assert_eq!(
            cash_sweep_count, ev.cash_sweep_orders,
            "{}: cash_sweep_orders mismatch",
            ev.step_id
        );

        assert_eq!(
            emitted.len(),
            ev.orders.len(),
            "{}: emitted order count mismatch",
            ev.step_id
        );
        for (idx, (got_o, exp_o)) in emitted.iter().zip(ev.orders.iter()).enumerate() {
            assert_eq!(got_o.date, exp_o.date, "{} order[{idx}].date", ev.step_id);
            assert_eq!(
                got_o.ticker, exp_o.ticker,
                "{} order[{idx}].ticker",
                ev.step_id
            );
            assert_eq!(got_o.side, exp_o.side, "{} order[{idx}].side", ev.step_id);
            assert_eq!(
                got_o.qty_1e8, exp_o.qty_1e8,
                "{} order[{idx}].qty_1e8",
                ev.step_id
            );
            assert_eq!(
                got_o.raw_price_1e8, exp_o.raw_price_1e8,
                "{} order[{idx}].raw_price_1e8",
                ev.step_id
            );
            assert_eq!(
                got_o.exec_price_1e8, exp_o.exec_price_1e8,
                "{} order[{idx}].exec_price_1e8",
                ev.step_id
            );
            assert_eq!(
                got_o.notional_1e8, exp_o.notional_1e8,
                "{} order[{idx}].notional_1e8",
                ev.step_id
            );
            assert_eq!(
                got_o.fee_1e8, exp_o.fee_1e8,
                "{} order[{idx}].fee_1e8",
                ev.step_id
            );
            assert_eq!(
                got_o.round_resid_1e8, exp_o.round_resid_1e8,
                "{} order[{idx}].round_resid_1e8",
                ev.step_id
            );
            assert_eq!(
                got_o.phase, exp_o.phase,
                "{} order[{idx}].phase",
                ev.step_id
            );
        }

        let _ = ledger.assert_zero_drift(&ev.date, &ev.prices_1e8)?;
        let snap = ledger.snapshot(&ev.date, &ev.prices_1e8)?;
        let exp = &ev.snapshot;

        assert_eq!(snap.date, exp.date, "{}: snap.date", ev.step_id);
        assert_eq!(
            snap.cash_settled_1e8, exp.cash_settled_1e8,
            "{}: snap.cash_settled_1e8",
            ev.step_id
        );
        assert_eq!(
            snap.cash_unsettled_1e8, exp.cash_unsettled_1e8,
            "{}: snap.cash_unsettled_1e8",
            ev.step_id
        );
        assert_eq!(
            snap.div_receivable_net_1e8, exp.div_receivable_net_1e8,
            "{}: snap.div_receivable_net_1e8",
            ev.step_id
        );
        assert_eq!(
            snap.positions.len(),
            exp.positions.len(),
            "{}: snap.positions.len()",
            ev.step_id
        );
        for (sym, exp_pos) in &exp.positions {
            let got_pos = snap
                .positions
                .get(sym)
                .ok_or_else(|| format!("{}: missing position {sym}", ev.step_id))?;
            assert_eq!(
                got_pos.qty_1e8, exp_pos.qty_1e8,
                "{}: positions[{sym}].qty_1e8",
                ev.step_id
            );
            assert_eq!(
                got_pos.cost_basis_1e8, exp_pos.cost_basis_1e8,
                "{}: positions[{sym}].cost_basis_1e8",
                ev.step_id
            );
            assert_eq!(
                got_pos.mtm_1e8, exp_pos.mtm_1e8,
                "{}: positions[{sym}].mtm_1e8",
                ev.step_id
            );
        }
        assert_eq!(
            snap.realized_pnl_1e8, exp.realized_pnl_1e8,
            "{}: snap.realized_pnl_1e8",
            ev.step_id
        );
        assert_eq!(snap.upl_1e8, exp.upl_1e8, "{}: snap.upl_1e8", ev.step_id);
        assert_eq!(
            snap.cum_div_net_1e8, exp.cum_div_net_1e8,
            "{}: snap.cum_div_net_1e8",
            ev.step_id
        );
        assert_eq!(
            snap.cum_fees_1e8, exp.cum_fees_1e8,
            "{}: snap.cum_fees_1e8",
            ev.step_id
        );
        assert_eq!(
            snap.round_resid_1e8, exp.round_resid_1e8,
            "{}: snap.round_resid_1e8",
            ev.step_id
        );
        assert_eq!(
            snap.equity_mtm_1e8, exp.equity_mtm_1e8,
            "{}: snap.equity_mtm_1e8",
            ev.step_id
        );
        assert_eq!(
            snap.reconciled_equity_1e8, exp.reconciled_equity_1e8,
            "{}: snap.reconciled_equity_1e8",
            ev.step_id
        );
        assert_eq!(snap.drift_1e8, 0, "{}: snap.drift_1e8 must be 0", ev.step_id);
        assert_eq!(
            snap.drift_1e8, exp.drift_1e8,
            "{}: snap.drift_1e8 mismatch",
            ev.step_id
        );
    }

    assert_eq!(ledger.max_abs_drift_1e8, 0);
    Ok(())
}

#[test]
fn golden_verifier_entrypoint_passes() -> Result<(), Box<dyn Error>> {
    let report = verify_golden_vectors_file(&golden_vectors_path())?;
    assert_eq!(report.schema_version, "1.0.0");
    assert_eq!(report.suite_1_steps_checked, 6);
    assert!(
        report.suite_1_max_abs_diff < FLOAT_TOL,
        "suite_1_max_abs_diff={} >= {FLOAT_TOL}",
        report.suite_1_max_abs_diff
    );
    assert_eq!(report.suite_2_windows_checked, 4);
    assert!(
        report.suite_2_max_abs_diff < FLOAT_TOL,
        "suite_2_max_abs_diff={} >= {FLOAT_TOL}",
        report.suite_2_max_abs_diff
    );
    assert_eq!(report.suite_3_events_checked, 7);
    assert_eq!(report.suite_3_orders_checked, 9);
    assert_eq!(report.suite_3_max_abs_drift_1e8, 0);
    Ok(())
}

fn hand_tsmom_z(returns_i: (f64, f64, f64), returns_c: (f64, f64, f64), yz_i: f64) -> f64 {
    let h1 = (21.0_f64 / ANNUAL_TRADING_DAYS).sqrt();
    let h2 = (63.0_f64 / ANNUAL_TRADING_DAYS).sqrt();
    let h3 = (252.0_f64 / ANNUAL_TRADING_DAYS).sqrt();
    0.25 * (returns_i.0 - returns_c.0) / (yz_i * h1)
        + 0.35 * (returns_i.1 - returns_c.1) / (yz_i * h2)
        + 0.40 * (returns_i.2 - returns_c.2) / (yz_i * h3)
}

/// Builds a 253-point `P_TR` vector (`eval_idx = 252`) with exact horizon returns `(r21, r63, r252)`.
fn make_ptr_with_exact_returns(r: (f64, f64, f64)) -> Vec<f64> {
    let mut ptr = vec![100.0_f64; 253];
    ptr[252] = 100.0;
    ptr[252 - 21] = 100.0 / (1.0 + r.0);
    ptr[252 - 63] = 100.0 / (1.0 + r.1);
    ptr[0] = 100.0 / (1.0 + r.2);
    ptr
}

#[test]
fn tsmom_rp_strategy_closed_form_parity() -> Result<(), Box<dyn Error>> {
    let cfg = StrategyConfig::default();
    let risky = UniverseProfile::LowTer.risky_tickers();
    let cash = UniverseProfile::LowTer.cash_ticker();
    let eval_idx = 252usize;
    let sigma_tgt = 0.14_f64;
    let phi = 1.0_f64;
    let sqrt_n = 4.0_f64.sqrt();

    // Case A: Uncapped interior pillar (GLDM), negative momentum pillar (TLT -> 0.0),
    // core-capped pillar (VOO -> 0.35), IBIT-capped pillar (IBIT -> 0.20),
    // and strictly positive residual cash_weight.
    let cash_rets = (0.004, 0.012, 0.048);
    let voo_r = (0.08, 0.16, 0.35);
    let tlt_r = (-0.03, -0.06, -0.10);
    let gldm_r = (0.015, 0.030, 0.080);
    let ibit_r = (0.20, 0.45, 1.10);

    let mut ptr_a: BTreeMap<String, Vec<f64>> = BTreeMap::new();
    ptr_a.insert("VOO".to_owned(), make_ptr_with_exact_returns(voo_r));
    ptr_a.insert("TLT".to_owned(), make_ptr_with_exact_returns(tlt_r));
    ptr_a.insert("GLDM".to_owned(), make_ptr_with_exact_returns(gldm_r));
    ptr_a.insert("IBIT".to_owned(), make_ptr_with_exact_returns(ibit_r));
    ptr_a.insert("SGOV".to_owned(), make_ptr_with_exact_returns(cash_rets));

    let mut yz_a: BTreeMap<String, f64> = BTreeMap::new();
    yz_a.insert("VOO".to_owned(), 0.12);
    yz_a.insert("TLT".to_owned(), 0.14);
    yz_a.insert("GLDM".to_owned(), 0.18);
    yz_a.insert("IBIT".to_owned(), 0.30);

    let out_a = compute_tsmom_rp_signals(&risky, Some(cash), &ptr_a, &yz_a, eval_idx, &cfg)?;

    let z_voo = hand_tsmom_z(voo_r, cash_rets, 0.12);
    let s_voo = (z_voo / phi).tanh().max(0.0);
    let exp_w_voo = (s_voo * (sigma_tgt / sqrt_n) / 0.12).min(0.35);
    assert_close(exp_w_voo, 0.35, "expected VOO cap sanity");

    let z_tlt = hand_tsmom_z(tlt_r, cash_rets, 0.14);
    assert!(z_tlt < 0.0, "TLT momentum z must be negative");
    let exp_w_tlt = 0.0;

    let z_gldm = hand_tsmom_z(gldm_r, cash_rets, 0.18);
    let s_gldm = (z_gldm / phi).tanh().max(0.0);
    let exp_w_gldm = (s_gldm * (sigma_tgt / sqrt_n) / 0.18).min(0.35);
    assert!(exp_w_gldm > 0.0 && exp_w_gldm < 0.35, "GLDM must be uncapped interior");

    let z_ibit = hand_tsmom_z(ibit_r, cash_rets, 0.30);
    let s_ibit = (z_ibit / phi).tanh().max(0.0);
    let exp_w_ibit = (s_ibit * (sigma_tgt / sqrt_n) / 0.30).min(0.20);
    assert_close(exp_w_ibit, 0.20, "expected IBIT cap sanity");

    let exp_cash_a = 1.0 - (exp_w_voo + exp_w_tlt + exp_w_gldm + exp_w_ibit);
    assert!(exp_cash_a > 0.0);

    assert_close(
        *out_a.scores_z.get("VOO").ok_or("missing z VOO")?,
        z_voo,
        "case_a.z.VOO",
    );
    assert_close(
        *out_a.scores_z.get("TLT").ok_or("missing z TLT")?,
        z_tlt,
        "case_a.z.TLT",
    );
    assert_close(
        *out_a.scores_z.get("GLDM").ok_or("missing z GLDM")?,
        z_gldm,
        "case_a.z.GLDM",
    );
    assert_close(
        *out_a.scores_z.get("IBIT").ok_or("missing z IBIT")?,
        z_ibit,
        "case_a.z.IBIT",
    );
    assert_eq!(
        out_a.signals_s.get("TLT").ok_or("missing s TLT")?.to_bits(),
        0.0_f64.to_bits(),
        "case_a.s.TLT must be exact 0.0"
    );

    assert_close(
        *out_a.risky_weights.get("VOO").ok_or("missing w VOO")?,
        exp_w_voo,
        "case_a.w.VOO",
    );
    assert_eq!(
        out_a
            .risky_weights
            .get("TLT")
            .ok_or("missing w TLT")?
            .to_bits(),
        0.0_f64.to_bits(),
        "case_a.w.TLT negative momentum must map to exact 0.0 weight"
    );
    assert_close(
        *out_a.risky_weights.get("GLDM").ok_or("missing w GLDM")?,
        exp_w_gldm,
        "case_a.w.GLDM",
    );
    assert_close(
        *out_a.risky_weights.get("IBIT").ok_or("missing w IBIT")?,
        exp_w_ibit,
        "case_a.w.IBIT",
    );
    assert_close(out_a.cash_weight, exp_cash_a, "case_a.cash_weight");

    // Case B: Sum of capped weights exceeds 1.0 (0.35 + 0.35 + 0.35 + 0.20 = 1.25) -> normalize
    let mut ptr_b: BTreeMap<String, Vec<f64>> = BTreeMap::new();
    for (sym, r) in [
        ("VOO", (0.12, 0.25, 0.50)),
        ("TLT", (0.12, 0.25, 0.50)),
        ("GLDM", (0.12, 0.25, 0.50)),
        ("IBIT", (0.25, 0.60, 1.50)),
        ("SGOV", (0.002, 0.006, 0.025)),
    ] {
        ptr_b.insert(sym.to_owned(), make_ptr_with_exact_returns(r));
    }
    let mut yz_b: BTreeMap<String, f64> = BTreeMap::new();
    yz_b.insert("VOO".to_owned(), 0.10);
    yz_b.insert("TLT".to_owned(), 0.10);
    yz_b.insert("GLDM".to_owned(), 0.10);
    yz_b.insert("IBIT".to_owned(), 0.20);

    let out_b = compute_tsmom_rp_signals(&risky, Some(cash), &ptr_b, &yz_b, eval_idx, &cfg)?;
    assert_close(
        *out_b.risky_weights.get("VOO").ok_or("missing VOO")?,
        0.35 / 1.25,
        "case_b.VOO",
    );
    assert_close(
        *out_b.risky_weights.get("TLT").ok_or("missing TLT")?,
        0.35 / 1.25,
        "case_b.TLT",
    );
    assert_close(
        *out_b.risky_weights.get("GLDM").ok_or("missing GLDM")?,
        0.35 / 1.25,
        "case_b.GLDM",
    );
    assert_close(
        *out_b.risky_weights.get("IBIT").ok_or("missing IBIT")?,
        0.20 / 1.25,
        "case_b.IBIT",
    );
    assert_close(out_b.cash_weight, 0.0, "case_b.cash_weight");

    Ok(())
}

#[test]
fn std_hash_vectors_nist_and_fnv1a64() {
    // NIST FIPS 180-4 SHA-256 test vectors
    assert_eq!(
        sha256_hex(b""),
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    );
    assert_eq!(
        sha256_hex(b"abc"),
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    );
    assert_eq!(
        sha256_hex(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
        "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
    );
    let abc_bytes = sha256_bytes(b"abc");
    assert_eq!(abc_bytes[0], 0xba);
    assert_eq!(abc_bytes[1], 0x78);
    assert_eq!(abc_bytes[31], 0xad);

    // Canonical FNV-1a 64-bit vectors
    assert_eq!(fnv1a64(b""), 0xcbf2_9ce4_8422_2325_u64);
    assert_eq!(fnv1a64_hex(b""), "cbf29ce484222325");
    assert_eq!(fnv1a64(b"a"), 0xaf63_dc4c_8601_ec8c_u64);
    assert_eq!(fnv1a64_hex(b"a"), "af63dc4c8601ec8c");
    assert_eq!(fnv1a64(b"foobar"), 0x8594_4171_f739_67e8_u64);
    assert_eq!(fnv1a64_hex(b"foobar"), "85944171f73967e8");
}
