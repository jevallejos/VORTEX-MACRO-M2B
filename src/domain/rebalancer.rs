//! Consolidated 4-step monthly rebalancer with at most 1 cash-sweep order per cycle.

use std::collections::{BTreeMap, BTreeSet};

use serde::{Deserialize, Serialize};

use crate::domain::ledger::{
    compute_exec_price_1e8, to_1e8_round_half_even, OrderRecord, PortfolioLedger,
};
use crate::domain::ptp_guard::validate_no_ptp;
use crate::domain::types::{DomainError, Side, StrategyConfig, SCALE_1E8};

/// Rebalancer execution friction and deadband parameters in exact integer units.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct RebalanceParams {
    pub slip_bps: i128,
    pub commission_1e8: i128,
    pub min_order_1e8: i128,
    pub deadband: f64,
    pub cash_reserve_bps: i128,
}

impl RebalanceParams {
    /// Derives exact `RebalanceParams` from `StrategyConfig`.
    pub fn from_strategy_config(cfg: &StrategyConfig) -> Result<Self, DomainError> {
        Ok(Self {
            slip_bps: cfg.slip_bps,
            commission_1e8: to_1e8_round_half_even(cfg.commission_usd)?,
            min_order_1e8: to_1e8_round_half_even(cfg.min_order_usd)?,
            deadband: cfg.deadband,
            cash_reserve_bps: cfg.cash_reserve_bps,
        })
    }
}

/// Deterministic planned order emitted by `plan_rebalance_orders`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PlannedOrder {
    pub ticker: String,
    pub side: Side,
    pub qty_1e8: i128,
    pub raw_price_1e8: i128,
    pub exec_price_1e8: i128,
    pub phase: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PillarAction {
    Exit,
    Sell,
    Buy,
    Hold,
}

fn require_price_1e8(
    prices_1e8: &BTreeMap<String, i128>,
    ticker: &str,
) -> Result<i128, DomainError> {
    let p = prices_1e8
        .get(ticker)
        .copied()
        .ok_or_else(|| DomainError::InvalidPrice {
            symbol: ticker.to_string(),
            detail: format!("missing price_1e8 for {ticker}"),
        })?;
    if p <= 0 {
        return Err(DomainError::InvalidPrice {
            symbol: ticker.to_string(),
            detail: format!("non-positive price_1e8={p} for {ticker}"),
        });
    }
    Ok(p)
}

/// Executes the 4-step consolidated monthly rebalance directly against `ledger`.
///
/// Exact 1-to-1 port of Phase 1A `lab/backtest_engine.py::rebalance_consolidated`:
/// 1. SELL reduced or fully exited risky pillars in strict alphabetical order (`BTreeSet`).
/// 2. Compute net cash deficit vs planned risky BUYs + cash reserve (`cash_reserve_bps`).
/// 3. Emit at most ONE cash sweep order (`CASH_SWEEP_SELL` before risky BUYs if deficit,
///    or `CASH_SWEEP_BUY` after risky BUYs if surplus and no cash ETF SELL occurred).
/// 4. Enforce `cash_sweep_orders <= 1`, non-negative cash, and `Drift_1e8 == 0`.
#[allow(clippy::too_many_arguments)]
pub fn rebalance_consolidated(
    ledger: &mut PortfolioLedger,
    date: &str,
    settle_date: &str,
    target_weights: &BTreeMap<String, f64>,
    prices_1e8: &BTreeMap<String, i128>,
    cash_ticker: Option<&str>,
    params: &RebalanceParams,
) -> Result<Vec<OrderRecord>, DomainError> {
    for t in target_weights.keys() {
        validate_no_ptp(t)?;
    }
    if let Some(ct) = cash_ticker {
        validate_no_ptp(ct)?;
    }
    if !params.deadband.is_finite() || params.deadband < 0.0 {
        return Err(DomainError::InvalidInput {
            detail: format!("deadband must be finite and >= 0, got {}", params.deadband),
        });
    }
    if !(0..=10_000).contains(&params.cash_reserve_bps) {
        return Err(DomainError::InvalidInput {
            detail: format!(
                "cash_reserve_bps must be in [0, 10000], got {}",
                params.cash_reserve_bps
            ),
        });
    }

    let equity_mtm_1e8 = ledger.assert_zero_drift(date, prices_1e8)?;
    let div_recv_1e8 = ledger.div_receivable_net_1e8();
    let investable_equity_1e8 =
        equity_mtm_1e8
            .checked_sub(div_recv_1e8)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "rebalance_consolidated investable_equity".to_string(),
            })?;
    if investable_equity_1e8 <= 0 {
        return Ok(Vec::new());
    }

    let fee_1e8 = params.commission_1e8;
    let min_order_1e8 = params.min_order_1e8;
    let reserve_cash_1e8 = investable_equity_1e8
        .checked_mul(params.cash_reserve_bps)
        .ok_or_else(|| DomainError::ArithmeticOverflow {
            context: "rebalance_consolidated reserve_cash".to_string(),
        })?
        / 10_000;

    let mut risky_set = BTreeSet::new();
    for t in target_weights.keys() {
        if Some(t.as_str()) != cash_ticker {
            risky_set.insert(t.clone());
        }
    }
    for (t, pos) in &ledger.positions {
        if Some(t.as_str()) != cash_ticker && pos.qty_1e8 > 0 {
            risky_set.insert(t.clone());
        }
    }

    let mut curr_val_1e8: BTreeMap<String, i128> = BTreeMap::new();
    let mut w_curr: BTreeMap<String, f64> = BTreeMap::new();
    let mut eff_w: BTreeMap<String, f64> = BTreeMap::new();
    let mut action: BTreeMap<String, PillarAction> = BTreeMap::new();

    let investable_f64 = investable_equity_1e8 as f64;

    for t in &risky_set {
        let qty = ledger.positions.get(t).map_or(0, |p| p.qty_1e8);
        let cval = if qty > 0 {
            let p = require_price_1e8(prices_1e8, t)?;
            qty.checked_mul(p)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: format!("rebalance_consolidated cval {t}"),
                })?
                / SCALE_1E8
        } else {
            0
        };
        curr_val_1e8.insert(t.clone(), cval);
        let wc = (cval as f64) / investable_f64;
        w_curr.insert(t.clone(), wc);
        let wt = target_weights.get(t).copied().unwrap_or(0.0).max(0.0);

        let (ew, act) = if wt == 0.0 && qty > 0 {
            (0.0, PillarAction::Exit)
        } else if (wt - wc).abs() < params.deadband {
            (wc, PillarAction::Hold)
        } else if wt < wc {
            (wt, PillarAction::Sell)
        } else if wt > wc {
            (wt, PillarAction::Buy)
        } else {
            (wc, PillarAction::Hold)
        };
        eff_w.insert(t.clone(), ew);
        action.insert(t.clone(), act);
    }

    // Cap newly increased pillar weights proportionally if deadband holds push sum > 1.0
    let mut non_buy_sum = 0.0_f64;
    let mut buy_sum = 0.0_f64;
    for t in &risky_set {
        let ew = eff_w.get(t).copied().unwrap_or(0.0);
        if action.get(t).copied() == Some(PillarAction::Buy) {
            buy_sum += ew;
        } else {
            non_buy_sum += ew;
        }
    }
    if non_buy_sum + buy_sum > 1.0 && buy_sum > 0.0 {
        let avail_w = (1.0 - non_buy_sum).max(0.0);
        let scale = avail_w / buy_sum;
        for t in &risky_set {
            if action.get(t).copied() == Some(PillarAction::Buy) {
                let scaled_w = eff_w.get(t).copied().unwrap_or(0.0) * scale;
                let wc = w_curr.get(t).copied().unwrap_or(0.0);
                if scaled_w <= wc {
                    eff_w.insert(t.clone(), wc);
                    action.insert(t.clone(), PillarAction::Hold);
                } else {
                    eff_w.insert(t.clone(), scaled_w);
                }
            }
        }
    }

    let mut emitted: Vec<OrderRecord> = Vec::new();
    let mut cash_sweep_orders: usize = 0;

    // Step 1: SELL reduced / exited risky pillars (strict alphabetical order via BTreeSet)
    for t in &risky_set {
        let act = action.get(t).copied().unwrap_or(PillarAction::Hold);
        match act {
            PillarAction::Exit => {
                let qty = ledger.positions.get(t).map_or(0, |p| p.qty_1e8);
                if qty > 0 {
                    let raw_p = require_price_1e8(prices_1e8, t)?;
                    let exec_p = compute_exec_price_1e8(raw_p, Side::Sell, params.slip_bps)?;
                    let gross = qty
                        .checked_mul(exec_p)
                        .ok_or_else(|| DomainError::ArithmeticOverflow {
                            context: format!("rebalance_consolidated exit gross {t}"),
                        })?
                        / SCALE_1E8;
                    let cover = gross
                        .checked_add(ledger.total_cash_1e8())
                        .ok_or_else(|| DomainError::ArithmeticOverflow {
                            context: format!("rebalance_consolidated exit cover {t}"),
                        })?;
                    if cover >= fee_1e8 {
                        emitted.push(ledger.apply_sell(
                            date,
                            settle_date,
                            t,
                            qty,
                            raw_p,
                            params.slip_bps,
                            fee_1e8,
                            "SELL_RISKY",
                        )?);
                    }
                }
            }
            PillarAction::Sell => {
                let qty = ledger.positions.get(t).map_or(0, |p| p.qty_1e8);
                if qty > 0 {
                    let ew = eff_w.get(t).copied().unwrap_or(0.0);
                    let target_val_1e8 = (ew * investable_f64).round_ties_even() as i128;
                    let cval = curr_val_1e8.get(t).copied().unwrap_or(0);
                    let sell_notional_1e8 = cval.checked_sub(target_val_1e8).ok_or_else(|| {
                        DomainError::ArithmeticOverflow {
                            context: format!("rebalance_consolidated sell_notional {t}"),
                        }
                    })?;
                    if sell_notional_1e8 >= min_order_1e8 {
                        let raw_p = require_price_1e8(prices_1e8, t)?;
                        let exec_p = compute_exec_price_1e8(raw_p, Side::Sell, params.slip_bps)?;
                        let target_qty = sell_notional_1e8
                            .checked_mul(SCALE_1E8)
                            .ok_or_else(|| DomainError::ArithmeticOverflow {
                                context: format!("rebalance_consolidated sell_qty {t}"),
                            })?
                            / exec_p;
                        let sell_qty = qty.min(target_qty);
                        let actual_gross = sell_qty
                            .checked_mul(exec_p)
                            .ok_or_else(|| DomainError::ArithmeticOverflow {
                                context: format!("rebalance_consolidated sell_gross {t}"),
                            })?
                            / SCALE_1E8;
                        if sell_qty > 0 && actual_gross >= min_order_1e8 {
                            emitted.push(ledger.apply_sell(
                                date,
                                settle_date,
                                t,
                                sell_qty,
                                raw_p,
                                params.slip_bps,
                                fee_1e8,
                                "SELL_RISKY",
                            )?);
                        }
                    }
                }
            }
            PillarAction::Buy | PillarAction::Hold => {}
        }
    }

    // Step 2: Plan risky pillar BUYs and compute net cash deficit
    let mut planned_buys: Vec<(String, i128)> = Vec::new();
    let mut planned_buys_sum = 0_i128;
    for t in &risky_set {
        if action.get(t).copied() == Some(PillarAction::Buy) {
            let ew = eff_w.get(t).copied().unwrap_or(0.0);
            let target_val_1e8 = (ew * investable_f64).round_ties_even() as i128;
            let cval = curr_val_1e8.get(t).copied().unwrap_or(0);
            let buy_notional_1e8 = target_val_1e8.checked_sub(cval).ok_or_else(|| {
                DomainError::ArithmeticOverflow {
                    context: format!("rebalance_consolidated buy_notional {t}"),
                }
            })?;
            if buy_notional_1e8 >= min_order_1e8 {
                planned_buys.push((t.clone(), buy_notional_1e8));
                planned_buys_sum =
                    planned_buys_sum
                        .checked_add(buy_notional_1e8)
                        .ok_or_else(|| DomainError::ArithmeticOverflow {
                            context: "rebalance_consolidated planned_buys_sum".to_string(),
                        })?;
            }
        }
    }

    let n_planned = i128::try_from(planned_buys.len()).map_err(|_| {
        DomainError::ArithmeticOverflow {
            context: "rebalance_consolidated n_planned".to_string(),
        }
    })?;
    let needed_for_buys_1e8 = n_planned
        .checked_mul(fee_1e8)
        .and_then(|fees| planned_buys_sum.checked_add(fees))
        .ok_or_else(|| DomainError::ArithmeticOverflow {
            context: "rebalance_consolidated needed_for_buys".to_string(),
        })?;
    let total_cash_now = ledger.total_cash_1e8();
    let cash_deficit_1e8 = needed_for_buys_1e8
        .checked_add(reserve_cash_1e8)
        .and_then(|v| v.checked_sub(total_cash_now))
        .ok_or_else(|| DomainError::ArithmeticOverflow {
            context: "rebalance_consolidated cash_deficit".to_string(),
        })?;

    // Step 3a: At most 1 cash sweep SELL if cash deficit > 0
    let mut sold_cash_etf = false;
    if let Some(ct) = cash_ticker {
        if cash_deficit_1e8 > 0 {
            let cash_qty = ledger.positions.get(ct).map_or(0, |p| p.qty_1e8);
            if cash_qty > 0 {
                let raw_p = require_price_1e8(prices_1e8, ct)?;
                let exec_p = compute_exec_price_1e8(raw_p, Side::Sell, params.slip_bps)?;
                let gross_needed = cash_deficit_1e8
                    .checked_add(fee_1e8)
                    .ok_or_else(|| DomainError::ArithmeticOverflow {
                        context: "rebalance_consolidated cash gross_needed".to_string(),
                    })?;
                let max_pos_gross = cash_qty
                    .checked_mul(exec_p)
                    .ok_or_else(|| DomainError::ArithmeticOverflow {
                        context: "rebalance_consolidated cash max_pos_gross".to_string(),
                    })?
                    / SCALE_1E8;
                if gross_needed >= min_order_1e8 || needed_for_buys_1e8 > total_cash_now {
                    let target_gross = gross_needed.max(min_order_1e8);
                    let sell_qty = if max_pos_gross <= target_gross {
                        cash_qty
                    } else {
                        let ceil_qty = target_gross
                            .checked_mul(SCALE_1E8)
                            .and_then(|v| v.checked_add(exec_p - 1))
                            .ok_or_else(|| DomainError::ArithmeticOverflow {
                                context: "rebalance_consolidated cash ceil_qty".to_string(),
                            })?
                            / exec_p;
                        cash_qty.min(ceil_qty)
                    };
                    let actual_gross = sell_qty
                        .checked_mul(exec_p)
                        .ok_or_else(|| DomainError::ArithmeticOverflow {
                            context: "rebalance_consolidated cash actual_gross".to_string(),
                        })?
                        / SCALE_1E8;
                    if sell_qty > 0
                        && actual_gross > fee_1e8
                        && (actual_gross >= min_order_1e8 || sell_qty == cash_qty)
                    {
                        emitted.push(ledger.apply_sell(
                            date,
                            settle_date,
                            ct,
                            sell_qty,
                            raw_p,
                            params.slip_bps,
                            fee_1e8,
                            "CASH_SWEEP_SELL",
                        )?);
                        cash_sweep_orders += 1;
                        sold_cash_etf = true;
                    }
                }
            }
        }
    }

    // Step 3b: Execute risky pillar BUYs (alphabetical order, scaling if cash tight)
    if !planned_buys.is_empty() {
        let avail_after_reserve = (ledger.total_cash_1e8() - reserve_cash_1e8).max(0);
        let mut active_buys = planned_buys;

        while !active_buys.is_empty() {
            let mut sum_planned = 0_i128;
            for &(_, amt) in &active_buys {
                sum_planned = sum_planned.checked_add(amt).ok_or_else(|| {
                    DomainError::ArithmeticOverflow {
                        context: "rebalance_consolidated active_buys sum".to_string(),
                    }
                })?;
            }
            let n_act = i128::try_from(active_buys.len()).map_err(|_| {
                DomainError::ArithmeticOverflow {
                    context: "rebalance_consolidated n_act".to_string(),
                }
            })?;
            let fees_total = n_act
                .checked_mul(fee_1e8)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "rebalance_consolidated fees_total".to_string(),
                })?;
            let total_needed = sum_planned
                .checked_add(fees_total)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "rebalance_consolidated total_needed".to_string(),
                })?;
            if total_needed <= avail_after_reserve {
                break;
            }
            let notional_budget = avail_after_reserve
                .checked_sub(fees_total)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "rebalance_consolidated notional_budget".to_string(),
                })?;
            if notional_budget < min_order_1e8 || sum_planned <= 0 {
                active_buys.clear();
                break;
            }

            let mut scaled_buys = Vec::with_capacity(active_buys.len());
            for (t, amt) in &active_buys {
                let scaled_amt = amt
                    .checked_mul(notional_budget)
                    .ok_or_else(|| DomainError::ArithmeticOverflow {
                        context: format!("rebalance_consolidated scale {t}"),
                    })?
                    / sum_planned;
                scaled_buys.push((t.clone(), scaled_amt));
            }
            let filtered: Vec<(String, i128)> = scaled_buys
                .iter()
                .filter(|(_, amt)| *amt >= min_order_1e8)
                .cloned()
                .collect();
            if filtered.len() == scaled_buys.len() {
                active_buys = scaled_buys;
                break;
            }
            active_buys = filtered;
        }

        for (t, target_spend_1e8) in active_buys {
            let max_spend = (ledger.total_cash_1e8() - fee_1e8).max(0);
            let spend = target_spend_1e8.min(max_spend);
            if spend < min_order_1e8 {
                continue;
            }
            let raw_p = require_price_1e8(prices_1e8, &t)?;
            let exec_p = compute_exec_price_1e8(raw_p, Side::Buy, params.slip_bps)?;
            let buy_qty = spend
                .checked_mul(SCALE_1E8)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: format!("rebalance_consolidated buy_qty {t}"),
                })?
                / exec_p;
            let actual_notional = buy_qty
                .checked_mul(exec_p)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: format!("rebalance_consolidated buy_notional {t}"),
                })?
                / SCALE_1E8;
            if buy_qty > 0 && actual_notional >= min_order_1e8 {
                emitted.push(ledger.apply_buy(
                    date,
                    &t,
                    buy_qty,
                    raw_p,
                    params.slip_bps,
                    fee_1e8,
                    "BUY_RISKY",
                )?);
            }
        }
    }

    // Step 3c: Surplus cash sweep BUY (ONLY if no cash_ticker SELL was emitted)
    if let Some(ct) = cash_ticker {
        if !sold_cash_etf {
            let surplus_for_notional = ledger
                .total_cash_1e8()
                .checked_sub(reserve_cash_1e8)
                .and_then(|v| v.checked_sub(fee_1e8))
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "rebalance_consolidated surplus".to_string(),
                })?;
            if surplus_for_notional >= min_order_1e8 {
                let raw_p = require_price_1e8(prices_1e8, ct)?;
                let exec_p = compute_exec_price_1e8(raw_p, Side::Buy, params.slip_bps)?;
                let buy_qty = surplus_for_notional
                    .checked_mul(SCALE_1E8)
                    .ok_or_else(|| DomainError::ArithmeticOverflow {
                        context: "rebalance_consolidated cash buy_qty".to_string(),
                    })?
                    / exec_p;
                let actual_notional = buy_qty
                    .checked_mul(exec_p)
                    .ok_or_else(|| DomainError::ArithmeticOverflow {
                        context: "rebalance_consolidated cash buy_notional".to_string(),
                    })?
                    / SCALE_1E8;
                if buy_qty > 0 && actual_notional >= min_order_1e8 {
                    emitted.push(ledger.apply_buy(
                        date,
                        ct,
                        buy_qty,
                        raw_p,
                        params.slip_bps,
                        fee_1e8,
                        "CASH_SWEEP_BUY",
                    )?);
                    cash_sweep_orders += 1;
                }
            }
        }
    }

    // Step 4: Hard invariants
    if cash_sweep_orders > 1 {
        return Err(DomainError::InvalidInput {
            detail: format!("cash sweep violation on {date}: {cash_sweep_orders} orders emitted"),
        });
    }
    if ledger.cash_settled_1e8 < 0 || ledger.cash_unsettled_1e8 < 0 {
        return Err(DomainError::AccountingDrift {
            date: date.to_string(),
            drift_1e8: ledger.cash_settled_1e8.min(ledger.cash_unsettled_1e8),
            equity_mtm_1e8: 0,
            reconciled_equity_1e8: 0,
        });
    }
    if !emitted.is_empty() {
        let _ = ledger.assert_zero_drift(date, prices_1e8)?;
    }
    Ok(emitted)
}

/// Non-mutating order planner: clones `ledger`, executes `rebalance_consolidated`,
/// and returns the ordered `Vec<PlannedOrder>`.
#[allow(clippy::too_many_arguments)]
pub fn plan_rebalance_orders(
    ledger: &PortfolioLedger,
    date: &str,
    settle_date: &str,
    target_weights: &BTreeMap<String, f64>,
    prices_1e8: &BTreeMap<String, i128>,
    cash_ticker: Option<&str>,
    params: &RebalanceParams,
) -> Result<Vec<PlannedOrder>, DomainError> {
    let mut sim_ledger = ledger.clone();
    let records = rebalance_consolidated(
        &mut sim_ledger,
        date,
        settle_date,
        target_weights,
        prices_1e8,
        cash_ticker,
        params,
    )?;
    Ok(records
        .into_iter()
        .map(|rec| PlannedOrder {
            ticker: rec.ticker,
            side: rec.side,
            qty_1e8: rec.qty_1e8,
            raw_price_1e8: rec.raw_price_1e8,
            exec_price_1e8: rec.exec_price_1e8,
            phase: rec.phase,
        })
        .collect())
}
