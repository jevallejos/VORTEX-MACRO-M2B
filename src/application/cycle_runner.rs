//! End-to-end monthly execution cycle orchestrator (Dry-Run, Paper, and Live).

use std::collections::{BTreeMap, BTreeSet};
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use thiserror::Error;

use crate::application::safety_lock::{
    verify_live_safety_lock, LiveLockContext, RunMode, SafetyLockError, PAPER_ALPACA_BASE_URL,
};
use crate::domain::date::IsoDate;
use crate::domain::gap_guard::{
    clamp_buy_limit_qty_1e8, evaluate_open_gap_and_collar, format_fractional_qty_6dp,
    format_limit_price_2dp, GapDecision, QuoteSnapshot,
};
use crate::domain::ledger::{to_1e8_round_half_even, PortfolioLedger};
use crate::domain::ptp_guard::validate_universe_no_ptp;
use crate::domain::rebalancer::{plan_rebalance_orders, PlannedOrder, RebalanceParams};
use crate::domain::strategy::compute_tsmom_rp_signals;
use crate::domain::total_return::compute_causal_total_return;
use crate::domain::types::{
    DomainError, OrderType, Side, StrategyConfig, UniverseProfile, SCALE_1E8,
};
use crate::domain::yang_zhang::compute_yang_zhang_components;
use crate::ports::{
    AuditLedgerEntry, BrokerOrder, BrokerPort, LimitOrderRequest, MarketDataPort, MarketSeries,
    NotifierPort, PersistedState, PortError, StateStorePort, TradingCalendarDay,
};

/// Top-level application orchestration error.
#[derive(Debug, Error)]
pub enum AppError {
    #[error(transparent)]
    Domain(#[from] DomainError),

    #[error(transparent)]
    Port(#[from] PortError),

    #[error(transparent)]
    SafetyLock(#[from] SafetyLockError),

    #[error("golden vector parity mismatch in {suite}: {detail}")]
    GoldenMismatch { suite: String, detail: String },

    #[error("broker precondition failed: {detail}")]
    BrokerPrecondition { detail: String },

    #[error(
        "UNTRACKED_BROKER_POSITIONS: broker holds {count} open position(s) ({symbols:?}) without persisted state"
    )]
    UntrackedBrokerPositions { count: usize, symbols: Vec<String> },

    #[error("execution halted for manual review on {symbol}: {reason}")]
    HaltedForManualReview { symbol: String, reason: String },

    #[error("I/O error in {context}: {message}")]
    Io { context: String, message: String },
}

/// Runtime options passed into `run_cycle`.
#[derive(Debug, Clone)]
pub struct CycleOptions {
    pub mode: RunMode,
    pub universe: UniverseProfile,
    pub config: StrategyConfig,
    pub today_ny: IsoDate,
    pub force_cycle_for_paper_test: bool,
    pub confirm_live_capital: bool,
    pub env_allow_live_trading: Option<String>,
    pub live_unlock_file_present: bool,
    pub alpaca_base_url: String,
    pub initial_capital_usd: f64,
    pub poll_max_attempts: usize,
    pub poll_interval_ms: u64,
}

impl Default for CycleOptions {
    fn default() -> Self {
        Self {
            mode: RunMode::DryRun,
            universe: UniverseProfile::LowTer,
            config: StrategyConfig::default(),
            today_ny: IsoDate {
                year: 2026,
                month: 4,
                day: 1,
            },
            force_cycle_for_paper_test: false,
            confirm_live_capital: false,
            env_allow_live_trading: None,
            live_unlock_file_present: false,
            alpaca_base_url: PAPER_ALPACA_BASE_URL.to_string(),
            initial_capital_usd: 2_000.0,
            poll_max_attempts: 5,
            poll_interval_ms: 500,
        }
    }
}

/// Deterministic outcome emitted by `run_cycle`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CycleOutcome {
    pub executed: bool,
    pub skipped_reason: Option<String>,
    pub signal_date: Option<String>,
    pub exec_date: String,
    pub target_weights: BTreeMap<String, f64>,
    pub cash_weight: f64,
    pub planned_orders: Vec<PlannedOrder>,
    pub submitted_orders: Vec<BrokerOrder>,
    pub halted_symbols: Vec<String>,
    pub drift_1e8: i128,
}

/// Builds a deterministic, idempotent, Alpaca-compliant (`<= 48` chars) `client_order_id`.
#[must_use]
pub fn build_client_order_id(year_month: &str, step: &str, symbol: &str) -> String {
    let ym_clean: String = year_month
        .trim()
        .chars()
        .filter(char::is_ascii_alphanumeric)
        .collect();
    let step_clean: String = step
        .trim()
        .to_ascii_uppercase()
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() || c == '_' { c } else { '_' })
        .collect();
    let sym_clean: String = symbol
        .trim()
        .to_ascii_uppercase()
        .chars()
        .filter(char::is_ascii_alphanumeric)
        .collect();
    format!("VORTEX-{ym_clean}-{step_clean}-{sym_clean}")
}

/// Returns `true` if `today` is the earliest NYSE trading session in `today`'s calendar month.
#[must_use]
pub fn is_first_trading_day_of_month(today: IsoDate, calendar: &[TradingCalendarDay]) -> bool {
    let ym = today.year_month();
    let today_str = today.format();
    let earliest = calendar
        .iter()
        .map(|d| d.date.as_str())
        .filter(|d| d.starts_with(ym.as_str()))
        .min();
    earliest == Some(today_str.as_str())
}

fn current_unix_secs() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| i64::try_from(d.as_secs()).unwrap_or(0))
}

fn make_audit_entry(
    run_id: &str,
    mode: RunMode,
    event: &str,
    date: &str,
    drift_1e8: i128,
    details: serde_json::Value,
) -> AuditLedgerEntry {
    let mut entry = AuditLedgerEntry {
        timestamp_unix: current_unix_secs(),
        run_id: run_id.to_string(),
        mode: mode.as_str().to_string(),
        event: event.to_string(),
        date: date.to_string(),
        drift_1e8,
        details,
        checksum_fnv1a64: String::new(),
    };
    entry.checksum_fnv1a64 = entry.compute_checksum_hex();
    entry
}

fn is_terminal_order_status(status: &str) -> bool {
    matches!(
        status.trim().to_ascii_lowercase().as_str(),
        "filled" | "canceled" | "cancelled" | "expired" | "rejected" | "done_for_day"
    )
}

fn is_canceled_or_rejected_status(status: &str) -> bool {
    matches!(
        status.trim().to_ascii_lowercase().as_str(),
        "canceled" | "cancelled" | "expired" | "rejected"
    )
}

fn bootstrap_ledger_from_broker(
    broker: &dyn BrokerPort,
    today_str: &str,
    prices_1e8: &BTreeMap<String, i128>,
) -> Result<PortfolioLedger, AppError> {
    let acct = broker.get_account()?;
    let positions = broker.list_positions()?;
    if !positions.is_empty() {
        let symbols: Vec<String> = positions.iter().map(|p| p.symbol.clone()).collect();
        return Err(AppError::UntrackedBrokerPositions {
            count: positions.len(),
            symbols,
        });
    }
    let cash_1e8 = acct.cash_1e8()?;
    if cash_1e8 <= 0 {
        return Err(AppError::BrokerPrecondition {
            detail: format!("non-positive broker cash balance: {}", acct.cash_usd),
        });
    }
    let mut ledger = PortfolioLedger::new(cash_1e8)?;
    let _ = ledger.assert_zero_drift(today_str, prices_1e8)?;
    Ok(ledger)
}

fn find_next_trading_day(
    today: IsoDate,
    calendar: &[TradingCalendarDay],
) -> Result<String, DomainError> {
    let today_str = today.format();
    let next = calendar
        .iter()
        .map(|d| d.date.as_str())
        .filter(|&d| d > today_str.as_str())
        .min();
    match next {
        Some(d) => Ok(d.to_string()),
        None => Ok(today.add_days(1)?.format()),
    }
}

/// Runs a complete deterministic monthly evaluation and (in Paper/Live modes) execution cycle.
pub fn run_cycle(
    options: &CycleOptions,
    broker: Option<&dyn BrokerPort>,
    market_data: &dyn MarketDataPort,
    state_store: &dyn StateStorePort,
    notifier: &dyn NotifierPort,
) -> Result<CycleOutcome, AppError> {
    let all_tickers = options.universe.all_tickers();
    let risky_tickers = options.universe.risky_tickers();
    let cash_ticker = options.universe.cash_ticker();

    // 1. Hard Anti-PTP barrier
    validate_universe_no_ptp(&all_tickers)?;

    // 2. Load persisted state & enforce multi-layer safety lock (including 30d --paper burn-in)
    let persisted = state_store.load_state()?;
    let existing_first_paper = persisted.as_ref().and_then(|st| st.first_paper_run_date);

    let drain_active = state_store.drain_lock_exists()?;
    let lock_ctx = LiveLockContext {
        mode: options.mode,
        confirm_live_capital_flag: options.confirm_live_capital,
        env_allow_live_trading: options.env_allow_live_trading.clone(),
        live_unlock_file_present: options.live_unlock_file_present,
        drain_mode_active: drain_active,
        alpaca_base_url: options.alpaca_base_url.clone(),
        first_paper_run_date: existing_first_paper,
        today_ny: options.today_ny,
    };
    verify_live_safety_lock(&lock_ctx)?;

    let today_str = options.today_ny.format();
    let ym = options.today_ny.year_month();
    let run_id = format!("CYCLE-{ym}-{}", options.mode.as_str());

    // 3. Real NYSE clock guard (/v2/clock), calendar, monthly idempotency, account & asset preconditions
    let mut calendar: Vec<TradingCalendarDay> = Vec::new();
    let active_broker = if options.mode == RunMode::DryRun {
        None
    } else {
        let b = broker.ok_or_else(|| AppError::BrokerPrecondition {
            detail: format!("mode {} requires a configured BrokerPort", options.mode.as_str()),
        })?;

        // Real NYSE session guard via GET /v2/clock (resolves winter EST 13:31 UTC = 08:31 EST cleanly)
        let clock = b.get_clock()?;
        if !clock.is_open {
            return Ok(CycleOutcome {
                executed: false,
                skipped_reason: Some("MARKET_CLOSED_PRE_OR_POST_SESSION".to_string()),
                signal_date: None,
                exec_date: today_str,
                target_weights: BTreeMap::new(),
                cash_weight: 0.0,
                planned_orders: Vec::new(),
                submitted_orders: Vec::new(),
                halted_symbols: Vec::new(),
                drift_1e8: 0,
            });
        }

        let month_start = format!("{ym}-01");
        let month_end = options.today_ny.add_days(35)?.format();
        calendar = b.get_calendar(&month_start, &month_end)?;

        let allow_force = options.mode == RunMode::Paper && options.force_cycle_for_paper_test;
        if !allow_force && !is_first_trading_day_of_month(options.today_ny, &calendar) {
            return Ok(CycleOutcome {
                executed: false,
                skipped_reason: Some(format!(
                    "{today_str} is not the first NYSE trading day of {ym}"
                )),
                signal_date: None,
                exec_date: today_str,
                target_weights: BTreeMap::new(),
                cash_weight: 0.0,
                planned_orders: Vec::new(),
                submitted_orders: Vec::new(),
                halted_symbols: Vec::new(),
                drift_1e8: 0,
            });
        }

        if !allow_force {
            if let Some(ref st) = persisted {
                if st.last_rebalance_month.as_deref() == Some(ym.as_str()) {
                    return Ok(CycleOutcome {
                        executed: false,
                        skipped_reason: Some(format!(
                            "monthly cycle {ym} already completed (idempotent skip)"
                        )),
                        signal_date: st.last_signal_date.clone(),
                        exec_date: today_str,
                        target_weights: st.last_target_weights.clone(),
                        cash_weight: (1.0
                            - st.last_target_weights.values().copied().sum::<f64>())
                        .max(0.0),
                        planned_orders: Vec::new(),
                        submitted_orders: Vec::new(),
                        halted_symbols: Vec::new(),
                        drift_1e8: 0,
                    });
                }
            }
        }

        let acct = b.get_account()?;
        if acct.trading_blocked
            || acct.account_blocked
            || !acct.status.trim().eq_ignore_ascii_case("ACTIVE")
        {
            return Err(AppError::BrokerPrecondition {
                detail: format!(
                    "broker account not tradable: status={}, trading_blocked={}, account_blocked={}",
                    acct.status, acct.trading_blocked, acct.account_blocked
                ),
            });
        }

        // Cold-start fail-closed guard: never overwrite untracked broker positions when state.json is absent
        if persisted.is_none() {
            let existing_positions = b.list_positions()?;
            if !existing_positions.is_empty() {
                let symbols: Vec<String> = existing_positions
                    .iter()
                    .map(|p| p.symbol.clone())
                    .collect();
                return Err(AppError::UntrackedBrokerPositions {
                    count: existing_positions.len(),
                    symbols,
                });
            }
        }

        for sym in all_tickers {
            let asset = b.get_asset(sym)?;
            if !asset.tradable || !asset.fractionable {
                return Err(AppError::BrokerPrecondition {
                    detail: format!(
                        "asset {sym} failed precondition: tradable={}, fractionable={}",
                        asset.tradable, asset.fractionable
                    ),
                });
            }
        }
        Some(b)
    };

    // 4. Fetch raw market series and compute strictly causal prior-month-end signals
    let mut series_map: BTreeMap<String, MarketSeries> = BTreeMap::new();
    for sym in all_tickers {
        let s = market_data.fetch_daily_series(sym)?;
        series_map.insert(sym.to_string(), s);
    }

    // Intersect dates across all 5 universe tickers strictly prior to current month `ym`
    let mut common_dates_opt: Option<BTreeSet<String>> = None;
    for sym in all_tickers {
        let Some(s) = series_map.get(sym) else {
            return Err(DomainError::InsufficientHistory {
                symbol: sym.to_string(),
                have: 0,
                need: 253,
            }
            .into());
        };
        let ds: BTreeSet<String> = s
            .bars
            .iter()
            .filter(|b| b.date.get(..7).is_some_and(|prefix| prefix < ym.as_str()))
            .map(|b| b.date.clone())
            .collect();
        common_dates_opt = Some(match common_dates_opt {
            None => ds,
            Some(prev) => prev.intersection(&ds).cloned().collect(),
        });
    }

    let common_dates: Vec<String> = common_dates_opt.unwrap_or_default().into_iter().collect();
    let max_h = options
        .config
        .horizons
        .iter()
        .copied()
        .max()
        .unwrap_or(252);
    let min_needed = max_h.max(options.config.yz_window) + 1;
    if common_dates.len() < min_needed {
        return Err(DomainError::InsufficientHistory {
            symbol: options.universe.as_str().to_string(),
            have: common_dates.len(),
            need: min_needed,
        }
        .into());
    }

    let eval_idx = common_dates.len() - 1;
    let signal_date = common_dates[eval_idx].clone();

    let mut ptr_aligned: BTreeMap<String, Vec<f64>> = BTreeMap::new();
    let mut yz_map: BTreeMap<String, f64> = BTreeMap::new();
    let mut prev_close_map: BTreeMap<String, f64> = BTreeMap::new();

    for sym in all_tickers {
        let Some(s) = series_map.get(sym) else {
            return Err(DomainError::InsufficientHistory {
                symbol: sym.to_string(),
                have: 0,
                need: min_needed,
            }
            .into());
        };

        // Strictly causal truncation: exclude any bar with date > signal_date
        let cutoff_len = s
            .bars
            .partition_point(|b| b.date.as_str() <= signal_date.as_str());
        if cutoff_len == 0 {
            return Err(DomainError::InsufficientHistory {
                symbol: sym.to_string(),
                have: 0,
                need: min_needed,
            }
            .into());
        }
        let causal_bars = &s.bars[..cutoff_len];
        let wht = options.config.wht_rate_for(sym);
        let ptr_full = compute_causal_total_return(causal_bars, &s.dividends, &s.splits, wht)?;

        let mut idx_by_date: BTreeMap<&str, usize> = BTreeMap::new();
        for (i, b) in causal_bars.iter().enumerate() {
            idx_by_date.insert(b.date.as_str(), i);
        }

        let mut aligned_vals = Vec::with_capacity(common_dates.len());
        for d in &common_dates {
            let pos = idx_by_date.get(d.as_str()).copied().ok_or_else(|| {
                DomainError::InsufficientHistory {
                    symbol: sym.to_string(),
                    have: aligned_vals.len(),
                    need: common_dates.len(),
                }
            })?;
            aligned_vals.push(ptr_full[pos]);
        }
        ptr_aligned.insert(sym.to_string(), aligned_vals);

        // Most recent raw close prior to today (used by open-gap guard)
        let latest_prior_close = s
            .bars
            .iter()
            .rev()
            .find(|b| b.date.as_str() < today_str.as_str())
            .map_or(causal_bars[cutoff_len - 1].close, |b| b.close);
        prev_close_map.insert(sym.to_string(), latest_prior_close);

        if risky_tickers.contains(&sym) {
            let yz = compute_yang_zhang_components(
                causal_bars,
                &s.dividends,
                &s.splits,
                wht,
                cutoff_len - 1,
                options.config.yz_window,
                options.config.yz_floor,
            )?;
            yz_map.insert(sym.to_string(), yz.sigma_yz_annual);
        }
    }

    let signals = compute_tsmom_rp_signals(
        &risky_tickers,
        Some(cash_ticker),
        &ptr_aligned,
        &yz_map,
        eval_idx,
        &options.config,
    )?;

    // 5. Gather reference prices & live quotes (when broker is active)
    let mut prices_1e8: BTreeMap<String, i128> = BTreeMap::new();
    let mut quotes_map: BTreeMap<String, QuoteSnapshot> = BTreeMap::new();

    if let Some(b) = active_broker {
        for sym in all_tickers {
            let quote = b.get_latest_quote(sym)?;
            let ref_px = if quote.bid > 0.0 && quote.ask >= quote.bid {
                0.5 * (quote.bid + quote.ask)
            } else {
                quote.last_trade
            };
            prices_1e8.insert(sym.to_string(), to_1e8_round_half_even(ref_px)?);
            quotes_map.insert(sym.to_string(), quote);
        }
    } else {
        for sym in all_tickers {
            let close_px = prev_close_map.get(sym).copied().ok_or_else(|| {
                DomainError::InvalidPrice {
                    symbol: sym.to_string(),
                    detail: "missing prior close price".to_string(),
                }
            })?;
            prices_1e8.insert(sym.to_string(), to_1e8_round_half_even(close_px)?);
        }
    }

    // 6. Initialize or restore PortfolioLedger with exact Drift == 0
    let mut ledger = match persisted.as_ref() {
        Some(st) => {
            let mut l = st.ledger.clone();
            let _ = l.settle_cash(&today_str)?;
            let _ = l.apply_dividend_pay_date(&today_str)?;
            l
        }
        None => match active_broker {
            Some(b) => bootstrap_ledger_from_broker(b, &today_str, &prices_1e8)?,
            None => PortfolioLedger::new(to_1e8_round_half_even(options.initial_capital_usd)?)?,
        },
    };
    let _ = ledger.assert_zero_drift(&today_str, &prices_1e8)?;

    let settle_date = find_next_trading_day(options.today_ny, &calendar)?;
    let reb_params = RebalanceParams::from_strategy_config(&options.config)?;

    let planned_orders = plan_rebalance_orders(
        &ledger,
        &today_str,
        &settle_date,
        &signals.risky_weights,
        &prices_1e8,
        Some(cash_ticker),
        &reb_params,
    )?;

    if options.mode == RunMode::DryRun {
        return Ok(CycleOutcome {
            executed: false,
            skipped_reason: Some("dry-run".to_string()),
            signal_date: Some(signal_date),
            exec_date: today_str,
            target_weights: signals.risky_weights,
            cash_weight: signals.cash_weight,
            planned_orders,
            submitted_orders: Vec::new(),
            halted_symbols: Vec::new(),
            drift_1e8: 0,
        });
    }

    // 7. Execute planned 4-step orders against broker with Gap Guard, Limit Day collar, & idempotency
    let b = active_broker.ok_or_else(|| AppError::BrokerPrecondition {
        detail: "broker unavailable during execution phase".to_string(),
    })?;

    // Sync corporate activities (best-effort audit trail)
    let activities_after = persisted
        .as_ref()
        .and_then(|st| st.last_exec_date.clone())
        .unwrap_or_else(|| signal_date.clone());
    let _activities = b.list_activities(&activities_after)?;

    let mut submitted_orders: Vec<BrokerOrder> = Vec::new();
    let mut submitted_cids: Vec<String> = persisted
        .as_ref()
        .map_or_else(Vec::new, |st| st.submitted_client_order_ids.clone());
    let fee_1e8 = reb_params.commission_1e8;
    let mut unfilled_buy_hold_1e8: i128 = 0;

    for planned in &planned_orders {
        let quote = quotes_map.get(&planned.ticker).ok_or_else(|| {
            AppError::BrokerPrecondition {
                detail: format!("missing live quote for {}", planned.ticker),
            }
        })?;
        let prev_close = prev_close_map.get(&planned.ticker).copied().ok_or_else(|| {
            DomainError::InvalidPrice {
                symbol: planned.ticker.clone(),
                detail: "missing prior close for gap guard".to_string(),
            }
        })?;
        let open_ref = if quote.last_trade > 0.0 {
            quote.last_trade
        } else {
            0.5 * (quote.bid + quote.ask)
        };

        let decision = evaluate_open_gap_and_collar(
            &planned.ticker,
            planned.side,
            prev_close,
            open_ref,
            quote,
            &options.config,
        )?;

        let limit_price_1e8 = match decision {
            GapDecision::Allow {
                limit_price_1e8, ..
            } => limit_price_1e8,
            GapDecision::HaltForManualReview { symbol, reason, .. } => {
                let _ = notifier.notify("CRITICAL", &format!("HALT {symbol}: {reason}"));
                let audit = make_audit_entry(
                    &run_id,
                    options.mode,
                    "GAP_HALT",
                    &today_str,
                    0,
                    serde_json::json!({ "symbol": symbol, "reason": reason }),
                );
                state_store.append_audit_entry(&audit)?;
                return Err(AppError::HaltedForManualReview { symbol, reason });
            }
            GapDecision::RejectStaleOrWideQuote { symbol, reason, .. } => {
                let _ = notifier.notify("WARN", &format!("QUOTE_REJECT {symbol}: {reason}"));
                return Err(AppError::BrokerPrecondition {
                    detail: format!("{symbol}: {reason}"),
                });
            }
        };

        let client_order_id = build_client_order_id(&ym, &planned.phase, &planned.ticker);

        let (mut broker_order, submitted_qty_1e8) = match b.get_order_by_client_id(&client_order_id)? {
            Some(existing) => {
                let req_qty_1e8 = to_1e8_round_half_even(existing.qty_requested)?;
                (existing, req_qty_1e8)
            }
            None => {
                let order_qty_1e8 = match planned.side {
                    Side::Buy => {
                        let live_acct = b.get_account()?;
                        let broker_bp_1e8 = live_acct.cash_0x_buying_power_1e8()?;
                        let ledger_avail_1e8 = ledger
                            .total_cash_1e8()
                            .saturating_sub(fee_1e8)
                            .saturating_sub(unfilled_buy_hold_1e8)
                            .max(0);
                        let available_cash_1e8 = broker_bp_1e8.min(ledger_avail_1e8);
                        let clamped = clamp_buy_limit_qty_1e8(
                            planned.qty_1e8,
                            limit_price_1e8,
                            available_cash_1e8,
                        )?;
                        let clamped_notional_1e8 = clamped
                            .checked_mul(limit_price_1e8)
                            .ok_or_else(|| DomainError::ArithmeticOverflow {
                                context: format!("clamped buy notional for {}", planned.ticker),
                            })?
                            / SCALE_1E8;
                        if clamped <= 0 || clamped_notional_1e8 < reb_params.min_order_1e8 {
                            continue;
                        }
                        clamped
                    }
                    Side::Sell => planned.qty_1e8,
                };
                let qty_str = format_fractional_qty_6dp(order_qty_1e8)?;
                let limit_price_str = format_limit_price_2dp(limit_price_1e8)?;
                let req = LimitOrderRequest {
                    symbol: planned.ticker.clone(),
                    side: planned.side,
                    qty_str,
                    order_type: OrderType::LimitDay,
                    time_in_force: "day".to_string(),
                    limit_price_str,
                    client_order_id: client_order_id.clone(),
                };
                (b.submit_limit_order(&req)?, order_qty_1e8)
            }
        };

        if !submitted_cids.contains(&client_order_id) {
            submitted_cids.push(client_order_id.clone());
        }

        // Poll order until terminal or poll budget exhausted
        for _ in 0..options.poll_max_attempts {
            if is_terminal_order_status(&broker_order.status) {
                break;
            }
            if options.poll_interval_ms > 0 {
                thread::sleep(Duration::from_millis(options.poll_interval_ms));
            }
            broker_order = b.get_order(&broker_order.id)?;
        }

        let mut reconciled_filled_1e8: i128 = 0;
        if broker_order.filled_qty > 0.0 {
            if let Some(fill_px) = broker_order.filled_avg_price {
                let filled_qty_1e8 = to_1e8_round_half_even(broker_order.filled_qty)?;
                let fill_px_1e8 = to_1e8_round_half_even(fill_px)?;
                if filled_qty_1e8 > 0 && fill_px_1e8 > 0 {
                    reconciled_filled_1e8 = filled_qty_1e8;
                    match planned.side {
                        Side::Sell => {
                            let held = ledger
                                .positions
                                .get(&planned.ticker)
                                .map_or(0, |p| p.qty_1e8);
                            let safe_qty = filled_qty_1e8.min(held);
                            if safe_qty > 0 {
                                let _ = ledger.apply_sell(
                                    &today_str,
                                    &settle_date,
                                    &planned.ticker,
                                    safe_qty,
                                    fill_px_1e8,
                                    0,
                                    fee_1e8,
                                    &planned.phase,
                                )?;
                            }
                        }
                        Side::Buy => {
                            let _ = ledger.apply_buy(
                                &today_str,
                                &planned.ticker,
                                filled_qty_1e8,
                                fill_px_1e8,
                                0,
                                fee_1e8,
                                &planned.phase,
                            )?;
                        }
                    }
                    prices_1e8.insert(planned.ticker.clone(), fill_px_1e8);
                    let _ = ledger.assert_zero_drift(&today_str, &prices_1e8)?;
                }
            }
        }

        if planned.side == Side::Buy && !is_canceled_or_rejected_status(&broker_order.status) {
            let remaining_1e8 = submitted_qty_1e8.saturating_sub(reconciled_filled_1e8);
            if remaining_1e8 > 0 {
                let hold_1e8 = remaining_1e8
                    .checked_mul(limit_price_1e8)
                    .and_then(|v| v.checked_add(SCALE_1E8 - 1))
                    .ok_or_else(|| DomainError::ArithmeticOverflow {
                        context: format!("unfilled buy hold for {}", planned.ticker),
                    })?
                    / SCALE_1E8;
                unfilled_buy_hold_1e8 = unfilled_buy_hold_1e8.saturating_add(hold_1e8);
            }
        }

        submitted_orders.push(broker_order);
    }

    let _ = ledger.assert_zero_drift(&today_str, &prices_1e8)?;

    // 8. Atomic state persistence + append-only FNV-1a audit log + operator notification
    let first_paper_run_date = match (options.mode, existing_first_paper) {
        (RunMode::Paper, None) => Some(options.today_ny),
        (_, existing) => existing,
    };
    let new_state = PersistedState {
        schema_version: "1.0.0".to_string(),
        universe: options.universe,
        last_rebalance_month: Some(ym.clone()),
        last_signal_date: Some(signal_date.clone()),
        last_exec_date: Some(today_str.clone()),
        first_paper_run_date,
        ledger: ledger.clone(),
        submitted_client_order_ids: submitted_cids,
        last_target_weights: signals.risky_weights.clone(),
    };
    state_store.save_state_atomic(&new_state)?;

    let audit_entry = make_audit_entry(
        &run_id,
        options.mode,
        "CYCLE_COMPLETE",
        &today_str,
        0,
        serde_json::json!({
            "universe": options.universe.as_str(),
            "signal_date": signal_date,
            "n_planned": planned_orders.len(),
            "n_submitted": submitted_orders.len(),
            "target_weights": signals.risky_weights,
            "cash_weight": signals.cash_weight,
        }),
    );
    state_store.append_audit_entry(&audit_entry)?;

    let _ = notifier.notify(
        "INFO",
        &format!(
            "VORTEX-MACRO-M2B {} cycle {} complete | universe={} | orders={} | Drift=0",
            options.mode.as_str(),
            ym,
            options.universe.as_str(),
            submitted_orders.len()
        ),
    );

    Ok(CycleOutcome {
        executed: true,
        skipped_reason: None,
        signal_date: Some(signal_date),
        exec_date: today_str,
        target_weights: signals.risky_weights,
        cash_weight: signals.cash_weight,
        planned_orders,
        submitted_orders,
        halted_symbols: Vec::new(),
        drift_1e8: 0,
    })
}
