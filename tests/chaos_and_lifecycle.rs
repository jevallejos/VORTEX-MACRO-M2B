//! Phase 1B Chaos, Safety-Lock, End-to-End Lifecycle & Static Hygiene Tests
//! (`tests/chaos_and_lifecycle.rs`).
//!
//! Validates all non-negotiable Phase 1B safety invariants:
//! 1. IBIT `-20.39%` Monday open gap halts execution; stale/wide quotes rejected; normal gap collared.
//! 2. Reg T Good-Faith Violation (T+1 unsettled proceeds) strictly blocked before settlement.
//! 3. IRC Sec. 1446(f) Anti-PTP guard blocks all 20 forbidden tickers and allows all Route A ETFs.
//! 4. Multi-layer safety lock for `--live` & `--paper` modes + Alpaca base URL cross-mode guard.
//! 5. `1e-8` USD accounting drift corruption immediately aborts with `DomainError::AccountingDrift`.
//! 6. End-to-end monthly cycle: 4-step plan, `<= 1` cash sweep, `LimitDay` + `qty` (never `notional`),
//!    month idempotency (0 duplicate orders), and IBIT `-20.39%` halt + alert + sealed audit entry.
//! 7. Secret redaction strips Alpaca keys and Telegram bot tokens from outgoing messages.
//! 8. Static hygiene: `#![forbid(unsafe_code)]`, zero `.unwrap`/`.expect`/`panic!`/`unsafe` in `src/`,
//!    and repository-wide UTF-8 (no BOM) + pure LF (`\n`, zero `\r`).

use std::collections::BTreeMap;
use std::error::Error;
use std::fs;
use std::path::{Path, PathBuf};

use vortex_macro_m2b::adapters::alpaca_history::{
    build_alpaca_bars_url, build_alpaca_corp_actions_url, compute_alpaca_history_window,
    parse_alpaca_unadjusted_series, AlpacaMarketDataAdapter, ResilientMarketDataAdapter,
};
use vortex_macro_m2b::adapters::mock_broker::{
    InMemoryStateStore, MockBroker, MockMarketData, RecordingNotifier,
};
use vortex_macro_m2b::adapters::telegram::redact_secrets;
use vortex_macro_m2b::adapters::yahoo_history::{USER_AGENT as YAHOO_USER_AGENT, YAHOO_HOSTS};
use vortex_macro_m2b::application::cycle_runner::{
    build_client_order_id, is_first_trading_day_of_month, reconcile_pending_orders, run_cycle,
    AppError, CycleOptions,
};
use vortex_macro_m2b::application::safety_lock::{
    validate_alpaca_base_url, verify_live_safety_lock, LiveLockContext, RunMode, SafetyLockError,
    LIVE_ALPACA_BASE_URL, LIVE_ENV_CONFIRM_VALUE, PAPER_ALPACA_BASE_URL,
};
use vortex_macro_m2b::domain::date::IsoDate;
use vortex_macro_m2b::domain::gap_guard::{
    evaluate_open_gap_and_collar, format_fractional_qty_6dp, format_limit_price_2dp, GapDecision,
    QuoteSnapshot,
};
use vortex_macro_m2b::domain::ledger::{to_1e8_round_half_even, PortfolioLedger};
use vortex_macro_m2b::domain::ptp_guard::{
    validate_no_ptp, validate_universe_no_ptp, FORBIDDEN_PTP_TICKERS,
};
use vortex_macro_m2b::domain::total_return::compute_causal_total_return;
use vortex_macro_m2b::domain::types::{
    DomainError, OrderType, RawBar, Side, StrategyConfig, UniverseProfile,
};
use vortex_macro_m2b::domain::yang_zhang::compute_yang_zhang_components;
use vortex_macro_m2b::ports::{
    BrokerOrder, BrokerPort, BrokerPosition, LimitOrderRequest, MarketClock, MarketDataPort,
    MarketSeries, PersistedState, PortError, StateStorePort, TradingCalendarDay,
};

#[test]
fn chaos_ibit_weekend_gap_minus_20_39_pct_halts_execution() -> Result<(), Box<dyn Error>> {
    let config = StrategyConfig::default();

    // Phase 1A empirical worst IBIT Monday open gap: -20.39% (50.00 -> 39.805)
    let crash_quote = QuoteSnapshot {
        symbol: "IBIT".to_owned(),
        bid: 39.80,
        ask: 39.81,
        last_trade: 39.805,
        quote_age_secs: 5,
    };
    let crash_decision =
        evaluate_open_gap_and_collar("IBIT", Side::Buy, 50.00, 39.805, &crash_quote, &config)?;
    match crash_decision {
        GapDecision::HaltForManualReview {
            symbol,
            gap_pct,
            threshold_pct,
            ..
        } => {
            assert_eq!(symbol, "IBIT");
            assert!(
                (gap_pct - (-0.2039)).abs() < 1e-9,
                "Expected gap_pct=-0.2039, got {gap_pct}"
            );
            assert!(
                (threshold_pct - 0.10).abs() < 1e-12,
                "Expected threshold 0.10, got {threshold_pct}"
            );
        }
        other => {
            return Err(format!(
                "Expected HaltForManualReview on -20.39% IBIT gap, got {other:?}"
            )
            .into());
        }
    }

    // Stale quote (> 60s) must be rejected
    let stale_quote = QuoteSnapshot {
        symbol: "IBIT".to_owned(),
        bid: 50.49,
        ask: 50.51,
        last_trade: 50.50,
        quote_age_secs: 90,
    };
    let stale_decision =
        evaluate_open_gap_and_collar("IBIT", Side::Buy, 50.00, 50.50, &stale_quote, &config)?;
    assert!(
        matches!(stale_decision, GapDecision::RejectStaleOrWideQuote { .. }),
        "Expected RejectStaleOrWideQuote on stale quote, got {stale_decision:?}"
    );

    // Wide spread (> 50 bps: bid 49.50 / ask 50.50 = 200 bps) must be rejected
    let wide_quote = QuoteSnapshot {
        symbol: "IBIT".to_owned(),
        bid: 49.50,
        ask: 50.50,
        last_trade: 50.00,
        quote_age_secs: 3,
    };
    let wide_decision =
        evaluate_open_gap_and_collar("IBIT", Side::Sell, 50.00, 50.00, &wide_quote, &config)?;
    assert!(
        matches!(wide_decision, GapDecision::RejectStaleOrWideQuote { .. }),
        "Expected RejectStaleOrWideQuote on 200 bps spread, got {wide_decision:?}"
    );

    // Normal +2.00% gap with tight spread and fresh quote -> Allow with $0.01-aligned collar
    let normal_quote = QuoteSnapshot {
        symbol: "IBIT".to_owned(),
        bid: 50.99,
        ask: 51.01,
        last_trade: 51.00,
        quote_age_secs: 4,
    };
    let allow_decision =
        evaluate_open_gap_and_collar("IBIT", Side::Buy, 50.00, 51.00, &normal_quote, &config)?;
    match allow_decision {
        GapDecision::Allow {
            gap_pct,
            spread_bps,
            limit_price_1e8,
        } => {
            assert!((gap_pct - 0.02).abs() < 1e-12);
            assert!(spread_bps < 50.0);
            assert_eq!(
                limit_price_1e8 % 1_000_000,
                0,
                "Collar limit price must be $0.01-aligned (multiple of 1_000_000 in 1e8)"
            );
            assert!(
                limit_price_1e8 >= to_1e8_round_half_even(normal_quote.ask)?,
                "BUY collar limit must be >= ask price"
            );
            let px_str = format_limit_price_2dp(limit_price_1e8)?;
            let dot_idx = px_str.find('.').ok_or("limit price missing decimal point")?;
            assert_eq!(
                px_str.len() - dot_idx - 1,
                2,
                "limit price must be 2dp: {px_str}"
            );
        }
        other => {
            return Err(format!("Expected GapDecision::Allow on +2% gap, got {other:?}").into());
        }
    }

    // Verify 6dp fractional share formatter produces clean decimal without scientific notation
    let qty_str = format_fractional_qty_6dp(145_760_453)?;
    assert!(!qty_str.contains('e') && !qty_str.contains('E'));
    assert_eq!(qty_str, "1.457604");

    Ok(())
}

#[test]
fn chaos_good_faith_violation_t_plus_1_blocked() -> Result<(), Box<dyn Error>> {
    let mut ledger = PortfolioLedger::new(to_1e8_round_half_even(2_000.00)?)?;
    let spy_px = to_1e8_round_half_even(500.00)?;
    let tlt_px = to_1e8_round_half_even(95.00)?;

    // 1. Deploy nearly all settled cash (~$1,986 of $2,000) into SPY on 2024-02-01
    let spy_qty = to_1e8_round_half_even(3.97)?;
    let _ = ledger.apply_buy("2024-02-01", "SPY", spy_qty, spy_px, 5, 0, "BUY_RISKY")?;

    // 2. Sell all SPY on 2024-02-29 (T+1 settlement = 2024-03-01) -> proceeds are unsettled
    let _ = ledger.apply_sell(
        "2024-02-29",
        "2024-03-01",
        "SPY",
        spy_qty,
        spy_px,
        5,
        0,
        "SELL_RISKY",
    )?;
    assert!(
        ledger.cash_unsettled_1e8 > to_1e8_round_half_even(1_900.00)?,
        "SPY sale proceeds must sit in cash_unsettled_1e8 until T+1"
    );

    // 3. Immediately buy 10.0 TLT (~$950.48) on 2024-02-29 using unsettled SPY proceeds (Reg T allowed)
    let tlt_qty = to_1e8_round_half_even(10.0)?;
    let _ = ledger.apply_buy("2024-02-29", "TLT", tlt_qty, tlt_px, 5, 0, "BUY_RISKY")?;

    // 4. Attempting to SELL TLT on 2024-02-29 BEFORE 2024-03-01 settlement -> GoodFaithViolation!
    let gfv_res = ledger.apply_sell(
        "2024-02-29",
        "2024-03-01",
        "TLT",
        tlt_qty,
        tlt_px,
        5,
        0,
        "SELL_RISKY",
    );
    assert!(
        matches!(gfv_res, Err(DomainError::GoodFaithViolation { .. })),
        "Selling shares funded by unsettled proceeds before settle_date must fail with GoodFaithViolation, got {gfv_res:?}"
    );

    // 5. Settle cash on 2024-03-01 -> selling TLT now succeeds cleanly with Drift == 0
    let settled = ledger.settle_cash("2024-03-01")?;
    assert!(settled > 0);
    assert_eq!(ledger.cash_unsettled_1e8, 0);

    let sell_ok = ledger.apply_sell(
        "2024-03-01",
        "2024-03-04",
        "TLT",
        tlt_qty,
        tlt_px,
        5,
        0,
        "SELL_RISKY",
    )?;
    assert_eq!(sell_ok.ticker, "TLT");
    assert_eq!(sell_ok.side, Side::Sell);

    let mut prices: BTreeMap<String, i128> = BTreeMap::new();
    prices.insert("SPY".to_owned(), spy_px);
    prices.insert("TLT".to_owned(), tlt_px);
    let _ = ledger.assert_zero_drift("2024-03-01", &prices)?;

    Ok(())
}

#[test]
fn chaos_ptp_guard_blocks_all_20_forbidden_tickers() {
    let expected_20 = [
        "DBC", "UUP", "USO", "UNG", "DBA", "DBB", "DBE", "DBP", "DBO", "GSG", "USL", "UCO", "SCO",
        "BOIL", "KOLD", "UVXY", "SVXY", "VIXY", "VIXM", "UDN",
    ];
    assert_eq!(
        FORBIDDEN_PTP_TICKERS.len(),
        20,
        "FORBIDDEN_PTP_TICKERS must contain all 20 IRC Sec. 1446(f) tickers"
    );

    for ticker in expected_20 {
        let res = validate_no_ptp(ticker);
        assert!(
            matches!(res, Err(DomainError::PtpViolation { .. })),
            "Forbidden PTP {ticker} must fail with DomainError::PtpViolation, got {res:?}"
        );
    }

    // Case-insensitive & whitespace-trimmed blocking
    for variant in ["uup", " dbc ", "Uso", "vixy"] {
        let res = validate_no_ptp(variant);
        assert!(
            matches!(res, Err(DomainError::PtpViolation { .. })),
            "Variant {variant:?} must fail with DomainError::PtpViolation, got {res:?}"
        );
    }

    // Mixed universe containing even one PTP must fail
    let mixed = ["VOO", "TLT", "GLDM", "DBC"];
    let mixed_res = validate_universe_no_ptp(&mixed);
    assert!(
        matches!(mixed_res, Err(DomainError::PtpViolation { .. })),
        "Universe containing DBC must fail with DomainError::PtpViolation, got {mixed_res:?}"
    );

    // All legitimate Route A LowTer & Classic ETFs must pass
    let allowed = ["VOO", "SPY", "TLT", "GLDM", "GLD", "IBIT", "SGOV", "BIL"];
    for ticker in allowed {
        assert!(
            validate_no_ptp(ticker).is_ok(),
            "Allowed non-PTP ETF {ticker} must pass validate_no_ptp"
        );
    }
    assert!(
        validate_universe_no_ptp(&allowed).is_ok(),
        "Full allowed ETF universe must pass validate_universe_no_ptp"
    );
}

#[test]
fn chaos_double_safety_lock_live_mode() {
    let valid_live = LiveLockContext {
        mode: RunMode::Live,
        confirm_live_capital_flag: true,
        env_allow_live_trading: Some(LIVE_ENV_CONFIRM_VALUE.to_owned()),
        live_unlock_file_present: true,
        drain_mode_active: false,
        alpaca_base_url: LIVE_ALPACA_BASE_URL.to_owned(),
        first_paper_run_date: Some(IsoDate {
            year: 2026,
            month: 3,
            day: 1,
        }),
        today_ny: IsoDate {
            year: 2026,
            month: 4,
            day: 1,
        },
    };
    assert!(
        verify_live_safety_lock(&valid_live).is_ok(),
        "All live safety locks satisfied must return Ok(())"
    );

    // Lock 1: DRAIN_MODE.lock active blocks BOTH Live and Paper modes
    let mut drain_live = valid_live.clone();
    drain_live.drain_mode_active = true;
    assert_eq!(
        verify_live_safety_lock(&drain_live),
        Err(SafetyLockError::DrainModeActive)
    );
    let drain_paper = LiveLockContext {
        mode: RunMode::Paper,
        confirm_live_capital_flag: false,
        env_allow_live_trading: None,
        live_unlock_file_present: false,
        drain_mode_active: true,
        alpaca_base_url: PAPER_ALPACA_BASE_URL.to_owned(),
        first_paper_run_date: None,
        today_ny: IsoDate {
            year: 2026,
            month: 4,
            day: 1,
        },
    };
    assert_eq!(
        verify_live_safety_lock(&drain_paper),
        Err(SafetyLockError::DrainModeActive)
    );

    // Lock 2: missing --confirm-live-capital CLI flag
    let mut no_cli = valid_live.clone();
    no_cli.confirm_live_capital_flag = false;
    assert_eq!(
        verify_live_safety_lock(&no_cli),
        Err(SafetyLockError::MissingCliConfirmation)
    );

    // Lock 3: missing or wrong VORTEX_ALLOW_LIVE_TRADING env var
    let mut no_env = valid_live.clone();
    no_env.env_allow_live_trading = None;
    assert_eq!(
        verify_live_safety_lock(&no_env),
        Err(SafetyLockError::MissingEnvAuthorization)
    );
    let mut wrong_env = valid_live.clone();
    wrong_env.env_allow_live_trading = Some("YES".to_owned());
    assert_eq!(
        verify_live_safety_lock(&wrong_env),
        Err(SafetyLockError::MissingEnvAuthorization)
    );

    // Lock 4: missing LIVE_ARMED.lock operator unlock file
    let mut no_file = valid_live.clone();
    no_file.live_unlock_file_present = false;
    assert_eq!(
        verify_live_safety_lock(&no_file),
        Err(SafetyLockError::MissingUnlockFile)
    );

    // Lock 5: wrong Alpaca base URL in Live mode (paper URL rejected)
    let mut wrong_url = valid_live;
    wrong_url.alpaca_base_url = PAPER_ALPACA_BASE_URL.to_owned();
    assert!(matches!(
        verify_live_safety_lock(&wrong_url),
        Err(SafetyLockError::InvalidAlpacaEndpoint { .. })
    ));

    // Alpaca Base URL cross-mode enforcement
    assert!(validate_alpaca_base_url(PAPER_ALPACA_BASE_URL, RunMode::Paper).is_ok());
    assert!(validate_alpaca_base_url(LIVE_ALPACA_BASE_URL, RunMode::Paper).is_err());
    assert!(validate_alpaca_base_url(LIVE_ALPACA_BASE_URL, RunMode::Live).is_ok());
    assert!(validate_alpaca_base_url(PAPER_ALPACA_BASE_URL, RunMode::Live).is_err());
    assert!(validate_alpaca_base_url("http://paper-api.alpaca.markets", RunMode::Paper).is_err());
    assert!(validate_alpaca_base_url("https://evil.example.com", RunMode::Live).is_err());
}

#[test]
fn chaos_accounting_drift_1e8_aborts() -> Result<(), Box<dyn Error>> {
    let mut ledger = PortfolioLedger::new(to_1e8_round_half_even(2_000.00)?)?;
    let spy_px = to_1e8_round_half_even(500.00)?;
    let _ = ledger.apply_buy(
        "2024-01-31",
        "SPY",
        to_1e8_round_half_even(1.5)?,
        spy_px,
        5,
        0,
        "BUY_RISKY",
    )?;

    let mut prices: BTreeMap<String, i128> = BTreeMap::new();
    prices.insert("SPY".to_owned(), spy_px);
    let _ = ledger.assert_zero_drift("2024-01-31", &prices)?;

    // Inject +1e-8 USD corruption
    ledger.cash_settled_1e8 += 1;
    let err_pos = ledger.assert_zero_drift("2024-01-31", &prices);
    assert!(
        matches!(err_pos, Err(DomainError::AccountingDrift { drift_1e8: 1, .. })),
        "Expected AccountingDrift {{ drift_1e8: 1 }}, got {err_pos:?}"
    );

    // Inject -1e-8 USD corruption (net -1 from original)
    ledger.cash_settled_1e8 -= 2;
    let err_neg = ledger.assert_zero_drift("2024-01-31", &prices);
    assert!(
        matches!(
            err_neg,
            Err(DomainError::AccountingDrift { drift_1e8: -1, .. })
        ),
        "Expected AccountingDrift {{ drift_1e8: -1 }}, got {err_neg:?}"
    );

    Ok(())
}

fn generate_trading_dates(start: IsoDate, count: usize) -> Result<Vec<IsoDate>, Box<dyn Error>> {
    let mut out = Vec::with_capacity(count);
    let mut cur = start;
    while out.len() < count {
        if cur.weekday_mon1_sun7() <= 5 {
            out.push(cur);
        }
        cur = cur.add_days(1)?;
    }
    Ok(out)
}

fn make_synthetic_market_series(
    ticker: &str,
    dates: &[IsoDate],
    start_price: f64,
    daily_growth: f64,
) -> MarketSeries {
    let mut bars = Vec::with_capacity(dates.len());
    let mut prev_close = start_price;
    for (idx, dt) in dates.iter().enumerate() {
        let wave = 0.002 * ((idx as f64) * 0.31).sin();
        let open = prev_close * (1.0 + wave * 0.4);
        let close = prev_close * (1.0 + daily_growth + wave);
        let high = open.max(close) * 1.004;
        let low = open.min(close) * 0.996;
        bars.push(RawBar {
            date: dt.format(),
            open,
            high,
            low,
            close,
            volume: 1_000_000 + (idx as u64) * 500,
        });
        prev_close = close;
    }
    MarketSeries {
        ticker: ticker.to_owned(),
        bars,
        dividends: BTreeMap::new(),
        splits: BTreeMap::new(),
        raw_invalid_count: 0,
        ohlc_clamped_count: 0,
    }
}

fn build_e2e_fixtures(
    specs: [(&str, f64, f64); 5],
    ibit_gap_multiplier: f64,
) -> Result<(MockBroker, MockMarketData, IsoDate), Box<dyn Error>> {
    // 290 weekdays from 2023-02-01 cleanly covers >= 260 prior-month warmup bars + execution month
    let start = IsoDate::parse("2023-02-01")?;
    let dates = generate_trading_dates(start, 290)?;

    let exec_i = (260..dates.len())
        .find(|&i| dates[i].month != dates[i - 1].month)
        .ok_or("failed to locate first trading day of month after warmup")?;
    let exec_date = dates[exec_i];

    let calendar: Vec<TradingCalendarDay> = dates
        .iter()
        .map(|d| TradingCalendarDay {
            date: d.format(),
            open: "09:30".to_owned(),
            close: "16:00".to_owned(),
        })
        .collect();
    assert!(
        is_first_trading_day_of_month(exec_date, &calendar),
        "{exec_date} must be detected as first trading day of month"
    );

    let history_dates = &dates[..exec_i];
    let broker = MockBroker::new_default_paper(2_000.0);
    broker.set_calendar(calendar)?;

    let mut market = MockMarketData::new();
    for (ticker, px0, growth) in specs {
        let series = make_synthetic_market_series(ticker, history_dates, px0, growth);
        let prev_close = series.bars.last().ok_or("empty synthetic series")?.close;
        let open_px = if ticker == "IBIT" {
            prev_close * ibit_gap_multiplier
        } else {
            prev_close * 1.001
        };
        broker.set_quote(QuoteSnapshot {
            symbol: ticker.to_owned(),
            bid: open_px * 0.9998,
            ask: open_px * 1.0002,
            last_trade: open_px,
            quote_age_secs: 4,
        })?;
        market.insert(series);
    }

    Ok((broker, market, exec_date))
}

#[test]
fn chaos_monthly_cycle_idempotency_limit_orders_never_notional_and_ibit_halt_e2e()
-> Result<(), Box<dyn Error>> {
    let config = StrategyConfig::default();
    let universe = UniverseProfile::LowTer;

    // --- Run 1: Normal first trading day of month executes consolidated 4-step plan ---
    let normal_specs = [
        ("VOO", 420.0, 0.0008),
        ("TLT", 95.0, -0.0003),
        ("GLDM", 42.0, 0.0006),
        ("IBIT", 35.0, 0.0018),
        ("SGOV", 100.2, 0.00018),
    ];
    let (broker, market, exec_date) = build_e2e_fixtures(normal_specs, 1.002)?;
    let store = InMemoryStateStore::new();
    let notifier = RecordingNotifier::new();

    let opts = CycleOptions {
        mode: RunMode::Paper,
        universe,
        config: config.clone(),
        today_ny: exec_date,
        force_cycle_for_paper_test: false,
        confirm_live_capital: false,
        env_allow_live_trading: None,
        live_unlock_file_present: false,
        alpaca_base_url: PAPER_ALPACA_BASE_URL.to_owned(),
        initial_capital_usd: 2_000.0,
        fill_poll_attempts: 3,
        fill_poll_interval_ms: 0,
    };

    let outcome_1 = run_cycle(&opts, Some(&broker), &market, &store, &notifier)?;
    assert!(
        outcome_1.executed,
        "Run 1 must execute monthly rebalance: {outcome_1:?}"
    );
    assert_eq!(outcome_1.drift_1e8, 0, "Run 1 ledger drift must equal 0");
    assert!(
        !outcome_1.submitted_orders.is_empty(),
        "Run 1 must submit at least one limit order"
    );

    let submitted = broker.submitted_requests()?;
    let raw_payloads = broker.submitted_raw_json()?;
    assert_eq!(submitted.len(), outcome_1.planned_orders.len());
    assert_eq!(submitted.len(), raw_payloads.len());

    let cash_sweep_orders = submitted
        .iter()
        .filter(|o| o.symbol == universe.cash_ticker())
        .count();
    assert!(
        cash_sweep_orders <= 1,
        "Consolidated 4-step plan must emit <= 1 cash sweep order, got {cash_sweep_orders}"
    );

    let ym = exec_date.year_month();
    let persisted = store
        .load_state()?
        .ok_or("Run 1 must persist state atomically")?;
    assert_eq!(
        persisted.last_rebalance_month.as_deref(),
        Some(ym.as_str()),
        "Persisted state must record processed YYYY-MM"
    );

    for (idx, ((req, planned), raw_json)) in submitted
        .iter()
        .zip(outcome_1.planned_orders.iter())
        .zip(raw_payloads.iter())
        .enumerate()
    {
        assert_eq!(
            req.order_type,
            OrderType::LimitDay,
            "Order[{idx}] must be LimitDay"
        );
        assert_eq!(
            req.time_in_force, "day",
            "Order[{idx}] time_in_force must be \"day\""
        );
        let expected_coid = build_client_order_id(&ym, &planned.phase, &planned.ticker);
        assert_eq!(
            req.client_order_id, expected_coid,
            "Order[{idx}] client_order_id must be deterministic"
        );
        assert!(
            req.client_order_id.starts_with("VORTEX-") && req.client_order_id.len() <= 48,
            "Order[{idx}] client_order_id violates Alpaca format/length: {}",
            req.client_order_id
        );

        // Validate 6dp fractional qty_str (no scientific notation, positive)
        assert!(
            !req.qty_str.contains('e') && !req.qty_str.contains('E'),
            "Order[{idx}] qty_str must not use scientific notation: {}",
            req.qty_str
        );
        let qty_f: f64 = req.qty_str.parse()?;
        assert!(qty_f > 0.0, "Order[{idx}] qty must be > 0");
        let qty_dot = req
            .qty_str
            .find('.')
            .ok_or("qty_str missing decimal point")?;
        assert_eq!(
            req.qty_str.len() - qty_dot - 1,
            6,
            "Order[{idx}] qty_str must have exact 6 decimals: {}",
            req.qty_str
        );

        // Validate $0.01-aligned limit_price_str (exact 2 decimals, positive)
        let px_f: f64 = req.limit_price_str.parse()?;
        assert!(px_f > 0.0, "Order[{idx}] limit price must be > 0");
        let px_dot = req
            .limit_price_str
            .find('.')
            .ok_or("limit_price_str missing decimal point")?;
        assert_eq!(
            req.limit_price_str.len() - px_dot - 1,
            2,
            "Order[{idx}] limit_price_str must be exact 2dp: {}",
            req.limit_price_str
        );

        // Verify serialized Alpaca JSON payload contains `qty` + `limit_price` and NEVER `notional`
        let reserialized = req.to_alpaca_json_value()?;
        assert_eq!(&reserialized, raw_json);
        let obj = raw_json
            .as_object()
            .ok_or("serialized Alpaca order must be a JSON object")?;
        assert_eq!(
            obj.get("type").and_then(serde_json::Value::as_str),
            Some("limit")
        );
        assert_eq!(
            obj.get("time_in_force").and_then(serde_json::Value::as_str),
            Some("day")
        );
        assert!(
            obj.contains_key("qty"),
            "Serialized Alpaca order must include \"qty\": {raw_json}"
        );
        assert!(
            obj.contains_key("limit_price"),
            "Serialized Alpaca order must include \"limit_price\": {raw_json}"
        );
        assert!(
            !obj.contains_key("notional"),
            "Alpaca fractional LIMIT order MUST NEVER include \"notional\": {raw_json}"
        );
    }

    // --- Run 2: Re-running in the SAME month is strictly idempotent ---
    let order_count_after_run1 = broker.submitted_requests()?.len();
    let outcome_2 = run_cycle(&opts, Some(&broker), &market, &store, &notifier)?;
    assert!(
        !outcome_2.executed,
        "Run 2 in same month must skip execution"
    );
    assert!(
        outcome_2
            .skipped_reason
            .as_deref()
            .is_some_and(|r| r.contains("already completed")),
        "Run 2 must report idempotent skip reason, got {:?}",
        outcome_2.skipped_reason
    );
    assert!(outcome_2.submitted_orders.is_empty());
    assert_eq!(
        broker.submitted_requests()?.len(),
        order_count_after_run1,
        "Idempotent re-run must submit ZERO additional orders"
    );

    // --- Run 3: -20.39% IBIT open gap halts execution cleanly before any order submission ---
    // Only IBIT has positive momentum so IBIT is evaluated first in planned_orders
    let halt_specs = [
        ("VOO", 420.0, -0.0005),
        ("TLT", 95.0, -0.0005),
        ("GLDM", 42.0, -0.0005),
        ("IBIT", 35.0, 0.0020),
        ("SGOV", 100.2, 0.00018),
    ];
    let (halt_broker, halt_market, halt_date) = build_e2e_fixtures(halt_specs, 1.0 - 0.2039)?;
    let halt_store = InMemoryStateStore::new();
    let halt_notifier = RecordingNotifier::new();
    let halt_opts = CycleOptions {
        mode: RunMode::Paper,
        universe,
        config,
        today_ny: halt_date,
        force_cycle_for_paper_test: false,
        confirm_live_capital: false,
        env_allow_live_trading: None,
        live_unlock_file_present: false,
        alpaca_base_url: PAPER_ALPACA_BASE_URL.to_owned(),
        initial_capital_usd: 2_000.0,
        fill_poll_attempts: 3,
        fill_poll_interval_ms: 0,
    };

    let halt_res = run_cycle(
        &halt_opts,
        Some(&halt_broker),
        &halt_market,
        &halt_store,
        &halt_notifier,
    );
    assert!(
        matches!(
            halt_res,
            Err(AppError::HaltedForManualReview { ref symbol, .. }) if symbol == "IBIT"
        ),
        "-20.39% IBIT open gap must return Err(AppError::HaltedForManualReview {{ symbol: \"IBIT\", .. }}), got {halt_res:?}"
    );
    assert!(
        halt_broker.submitted_requests()?.is_empty(),
        "Halted cycle must submit ZERO broker orders"
    );
    let alerts = halt_notifier.messages()?;
    assert!(
        alerts
            .iter()
            .any(|(lvl, msg)| lvl == "CRITICAL" && msg.contains("IBIT")),
        "Halted cycle must emit CRITICAL IBIT alert via NotifierPort, got {alerts:?}"
    );
    let audits = halt_store.audit_entries()?;
    assert!(
        !audits.is_empty(),
        "Halted cycle must append a sealed audit ledger entry"
    );
    for entry in &audits {
        assert_eq!(entry.event, "GAP_HALT");
        assert_eq!(entry.drift_1e8, 0);
        assert_eq!(
            entry.checksum_fnv1a64,
            entry.compute_checksum_hex(),
            "Sealed audit entry FNV-1a checksum must verify"
        );
    }

    Ok(())
}

#[test]
fn chaos_secret_redaction() {
    let api_key = "PKTEST998877665544";
    let api_secret = "super-secret-alpaca-key-XYZ987654321";
    let tg_token = "123456789:AAH-TelegramBotTokenSecretValue999";

    let raw_msg = format!(
        "Cycle failed: key={api_key} secret={api_secret} url=https://api.telegram.org/bot{tg_token}/sendMessage status=503"
    );
    let sanitized = redact_secrets(&raw_msg, &[api_key, api_secret, tg_token]);

    assert!(
        !sanitized.contains(api_key),
        "Alpaca API key leaked in redacted message: {sanitized}"
    );
    assert!(
        !sanitized.contains(api_secret),
        "Alpaca API secret leaked in redacted message: {sanitized}"
    );
    assert!(
        !sanitized.contains(tg_token),
        "Telegram bot token leaked in redacted message: {sanitized}"
    );
    assert!(
        sanitized.contains("[REDACTED]")
            && sanitized.contains("Cycle failed:")
            && sanitized.contains("status=503"),
        "Non-secret diagnostic text must remain readable with [REDACTED]: {sanitized}"
    );
}

#[test]
fn chaos_buy_limit_collar_never_exceeds_cash_buying_power() -> Result<(), Box<dyn Error>> {
    // All 4 risky pillars have negative momentum -> 100% defensive deployment into SGOV
    let defensive_specs = [
        ("VOO", 420.0, -0.0006),
        ("TLT", 95.0, -0.0005),
        ("GLDM", 42.0, -0.0006),
        ("IBIT", 35.0, -0.0010),
        ("SGOV", 100.0, 0.00018),
    ];

    // --- Subcase A: Exact $2,000.00 Cash 0x deployment into 100% SGOV with 15 bps cash collar ---
    let (broker, market, exec_date) = build_e2e_fixtures(defensive_specs, 1.001)?;
    let mut acct = broker.get_account()?;
    acct.cash_usd = 2_000.00;
    acct.equity_usd = 2_000.00;
    acct.non_marginable_buying_power_usd = 2_000.00;
    // Deliberately inflate leveraged buying_power to 4x ($8,000) to prove Cash 0x ignores margin
    acct.buying_power_usd = 8_000.00;
    broker.set_account(acct)?;
    broker.set_quote(QuoteSnapshot {
        symbol: "SGOV".to_owned(),
        bid: 100.70,
        ask: 100.71,
        last_trade: 100.71,
        quote_age_secs: 4,
    })?;

    let store = InMemoryStateStore::new();
    let notifier = RecordingNotifier::new();
    let opts = CycleOptions {
        mode: RunMode::Paper,
        universe: UniverseProfile::LowTer,
        config: StrategyConfig::default(),
        today_ny: exec_date,
        force_cycle_for_paper_test: false,
        confirm_live_capital: false,
        env_allow_live_trading: None,
        live_unlock_file_present: false,
        alpaca_base_url: PAPER_ALPACA_BASE_URL.to_owned(),
        initial_capital_usd: 2_000.0,
        fill_poll_attempts: 3,
        fill_poll_interval_ms: 0,
    };

    let outcome = run_cycle(&opts, Some(&broker), &market, &store, &notifier)?;
    assert!(
        outcome.executed,
        "100% SGOV deployment must execute cleanly: {outcome:?}"
    );
    assert_eq!(outcome.drift_1e8, 0, "Ledger drift must be exactly 0");
    assert!(
        (outcome.cash_weight - 1.0).abs() < 1e-12,
        "Expected 100% SGOV cash weight, got {}",
        outcome.cash_weight
    );

    let submitted = broker.submitted_requests()?;
    assert_eq!(
        submitted.len(),
        1,
        "Expected exactly 1 consolidated SGOV order, got {submitted:?}"
    );
    assert_eq!(submitted[0].symbol, "SGOV");
    assert_eq!(submitted[0].side, Side::Buy);
    // Cash ETF collar is +15 bps: 100.71 * 1.0015 = 100.861065 -> cent-rounded up to $100.87
    assert_eq!(
        submitted[0].limit_price_str, "100.87",
        "SGOV must use 15 bps cash collar ($100.87), not 60 bps ($101.32)"
    );
    let qty_a: f64 = submitted[0].qty_str.parse()?;
    let limit_a: f64 = submitted[0].limit_price_str.parse()?;
    assert!(
        qty_a * limit_a <= 2_000.00,
        "BUY Limit notional {:.6} exceeded $2,000.00 Cash 0x",
        qty_a * limit_a
    );

    // --- Subcase B: Prove MockBroker rejects unclamped +60 bps order ($2,005.08 > $2,000.00),
    //     while run_cycle's hard buying-power clamp trims qty so MockBroker accepts & Drift == 0 ---
    let (stress_broker, stress_market, stress_date) = build_e2e_fixtures(defensive_specs, 1.001)?;
    let mut stress_acct = stress_broker.get_account()?;
    stress_acct.cash_usd = 2_000.00;
    stress_acct.equity_usd = 2_000.00;
    stress_acct.non_marginable_buying_power_usd = 2_000.00;
    stress_acct.buying_power_usd = 8_000.00;
    stress_broker.set_account(stress_acct)?;
    stress_broker.set_quote(QuoteSnapshot {
        symbol: "SGOV".to_owned(),
        bid: 100.70,
        ask: 100.71,
        last_trade: 100.71,
        quote_age_secs: 4,
    })?;

    // Direct regression check: unclamped 19.789529 * $101.32 = $2,005.08 MUST fail with insufficient buying power
    let unclamped_req = LimitOrderRequest {
        symbol: "SGOV".to_owned(),
        side: Side::Buy,
        qty_str: "19.789529".to_owned(),
        order_type: OrderType::LimitDay,
        time_in_force: "day".to_owned(),
        limit_price_str: "101.32".to_owned(),
        client_order_id: "VORTEX-TEST-UNCLAMPED-SGOV".to_owned(),
    };
    let reject_res = stress_broker.submit_limit_order(&unclamped_req);
    assert!(
        matches!(
            reject_res,
            Err(PortError::Broker(ref msg)) if msg.contains("insufficient buying power")
        ),
        "MockBroker must reject unclamped BUY Limit exceeding Cash 0x, got {reject_res:?}"
    );

    // Now force 60 bps collar on SGOV inside run_cycle -> hard buying-power clamp trims qty cleanly
    let tight_cfg = StrategyConfig {
        cash_collar_bps: 60,
        ..StrategyConfig::default()
    };
    let stress_opts = CycleOptions {
        mode: RunMode::Paper,
        universe: UniverseProfile::LowTer,
        config: tight_cfg,
        today_ny: stress_date,
        force_cycle_for_paper_test: false,
        confirm_live_capital: false,
        env_allow_live_trading: None,
        live_unlock_file_present: false,
        alpaca_base_url: PAPER_ALPACA_BASE_URL.to_owned(),
        initial_capital_usd: 2_000.0,
        fill_poll_attempts: 3,
        fill_poll_interval_ms: 0,
    };
    let stress_store = InMemoryStateStore::new();
    let stress_notifier = RecordingNotifier::new();
    let stress_outcome = run_cycle(
        &stress_opts,
        Some(&stress_broker),
        &stress_market,
        &stress_store,
        &stress_notifier,
    )?;
    assert!(stress_outcome.executed);
    assert_eq!(stress_outcome.drift_1e8, 0);
    let stress_submitted = stress_broker.submitted_requests()?;
    assert_eq!(stress_submitted.len(), 1);
    assert_eq!(stress_submitted[0].limit_price_str, "101.32");
    let qty_b: f64 = stress_submitted[0].qty_str.parse()?;
    let limit_b: f64 = stress_submitted[0].limit_price_str.parse()?;
    assert!(
        qty_b * limit_b <= 1_999.99 + 1e-9,
        "Hard buying-power clamp must retain >= $0.01 headroom: {:.6}",
        qty_b * limit_b
    );

    // --- Subcase C: Effective ceiling respects min(cash, non_marginable_buying_power) ---
    let (bp_broker, bp_market, bp_date) = build_e2e_fixtures(defensive_specs, 1.001)?;
    let mut bp_acct = bp_broker.get_account()?;
    bp_acct.cash_usd = 2_000.00;
    bp_acct.equity_usd = 2_000.00;
    bp_acct.non_marginable_buying_power_usd = 1_200.00;
    bp_acct.buying_power_usd = 8_000.00;
    bp_broker.set_account(bp_acct)?;
    bp_broker.set_quote(QuoteSnapshot {
        symbol: "SGOV".to_owned(),
        bid: 100.70,
        ask: 100.71,
        last_trade: 100.71,
        quote_age_secs: 4,
    })?;
    let bp_store = InMemoryStateStore::new();
    let bp_notifier = RecordingNotifier::new();
    let bp_opts = CycleOptions {
        today_ny: bp_date,
        ..opts
    };
    let bp_outcome = run_cycle(&bp_opts, Some(&bp_broker), &bp_market, &bp_store, &bp_notifier)?;
    assert!(bp_outcome.executed);
    assert_eq!(bp_outcome.drift_1e8, 0);
    let bp_submitted = bp_broker.submitted_requests()?;
    assert_eq!(bp_submitted.len(), 1);
    let qty_c: f64 = bp_submitted[0].qty_str.parse()?;
    let limit_c: f64 = bp_submitted[0].limit_price_str.parse()?;
    assert!(
        qty_c * limit_c <= 1_200.00,
        "BUY Limit notional {:.6} exceeded non_marginable_buying_power $1,200.00",
        qty_c * limit_c
    );

    Ok(())
}

#[test]
fn chaos_market_closed_clock_skips_cleanly_in_winter_est() -> Result<(), Box<dyn Error>> {
    let normal_specs = [
        ("VOO", 420.0, 0.0008),
        ("TLT", 95.0, -0.0003),
        ("GLDM", 42.0, 0.0006),
        ("IBIT", 35.0, 0.0018),
        ("SGOV", 100.2, 0.00018),
    ];
    let (broker, market, exec_date) = build_e2e_fixtures(normal_specs, 1.002)?;

    // Simulate systemd.timer winter firing at 13:31 UTC = 08:31 EST (NYSE opens 09:30 EST / 14:30 UTC)
    broker.set_clock(MarketClock {
        is_open: false,
        timestamp_utc: "2026-12-01T13:31:00Z".to_owned(),
        next_open_utc: "2026-12-01T14:30:00Z".to_owned(),
        next_close_utc: "2026-12-01T21:00:00Z".to_owned(),
    })?;

    let store = InMemoryStateStore::new();
    let notifier = RecordingNotifier::new();
    let opts = CycleOptions {
        mode: RunMode::Paper,
        universe: UniverseProfile::LowTer,
        config: StrategyConfig::default(),
        today_ny: exec_date,
        force_cycle_for_paper_test: false,
        confirm_live_capital: false,
        env_allow_live_trading: None,
        live_unlock_file_present: false,
        alpaca_base_url: PAPER_ALPACA_BASE_URL.to_owned(),
        initial_capital_usd: 2_000.0,
        fill_poll_attempts: 3,
        fill_poll_interval_ms: 0,
    };

    let outcome = run_cycle(&opts, Some(&broker), &market, &store, &notifier)?;
    assert!(!outcome.executed, "Closed market clock must not execute");
    assert_eq!(
        outcome.skipped_reason.as_deref(),
        Some("MARKET_CLOSED_PRE_OR_POST_SESSION"),
        "Expected exact closed-session status, got {:?}",
        outcome.skipped_reason
    );
    assert_eq!(outcome.drift_1e8, 0);
    assert!(outcome.submitted_orders.is_empty());
    assert!(
        broker.submitted_requests()?.is_empty(),
        "Closed market clock must submit 0 broker orders"
    );
    let alerts = notifier.messages()?;
    assert!(
        alerts.iter().all(|(lvl, _)| lvl != "CRITICAL"),
        "Closed market clock must NOT emit CRITICAL alerts, got {alerts:?}"
    );
    assert!(
        alerts.is_empty(),
        "Closed market clock should exit cleanly without error alerts, got {alerts:?}"
    );
    assert!(
        store.load_state()?.is_none(),
        "Closed market skip must NOT mark monthly state completed"
    );

    // 1 hour later at 14:31 UTC = 09:31 EST, NYSE is open -> cycle executes cleanly
    broker.set_clock(MarketClock {
        is_open: true,
        timestamp_utc: "2026-12-01T14:31:00Z".to_owned(),
        next_open_utc: "2026-12-02T14:30:00Z".to_owned(),
        next_close_utc: "2026-12-01T21:00:00Z".to_owned(),
    })?;
    let outcome_open = run_cycle(&opts, Some(&broker), &market, &store, &notifier)?;
    assert!(outcome_open.executed);
    assert_eq!(outcome_open.drift_1e8, 0);
    assert!(!broker.submitted_requests()?.is_empty());

    Ok(())
}

#[test]
fn chaos_cold_start_aborts_on_untracked_broker_positions() -> Result<(), Box<dyn Error>> {
    let normal_specs = [
        ("VOO", 420.0, 0.0008),
        ("TLT", 95.0, -0.0003),
        ("GLDM", 42.0, 0.0006),
        ("IBIT", 35.0, 0.0018),
        ("SGOV", 100.2, 0.00018),
    ];
    let (broker, market, exec_date) = build_e2e_fixtures(normal_specs, 1.002)?;

    // Pre-existing broker position with NO persisted state.json
    broker.set_position(BrokerPosition {
        symbol: "VOO".to_owned(),
        qty: 2.5,
        market_value_usd: 1_250.0,
        cost_basis_usd: 1_150.0,
        current_price_usd: 500.0,
    })?;

    let empty_store = InMemoryStateStore::new();
    let notifier = RecordingNotifier::new();
    let opts = CycleOptions {
        mode: RunMode::Paper,
        universe: UniverseProfile::LowTer,
        config: StrategyConfig::default(),
        today_ny: exec_date,
        force_cycle_for_paper_test: false,
        confirm_live_capital: false,
        env_allow_live_trading: None,
        live_unlock_file_present: false,
        alpaca_base_url: PAPER_ALPACA_BASE_URL.to_owned(),
        initial_capital_usd: 2_000.0,
        fill_poll_attempts: 3,
        fill_poll_interval_ms: 0,
    };

    let res = run_cycle(&opts, Some(&broker), &market, &empty_store, &notifier);
    match res {
        Err(AppError::UntrackedBrokerPositions { count, ref symbols }) => {
            assert_eq!(count, 1);
            assert_eq!(symbols, &vec!["VOO".to_owned()]);
            let msg = format!(
                "{}",
                AppError::UntrackedBrokerPositions {
                    count,
                    symbols: symbols.clone()
                }
            );
            assert!(
                msg.contains("UNTRACKED_BROKER_POSITIONS"),
                "Error message must include UNTRACKED_BROKER_POSITIONS: {msg}"
            );
        }
        other => {
            return Err(format!(
                "Expected Err(AppError::UntrackedBrokerPositions), got {other:?}"
            )
            .into());
        }
    }
    assert!(
        broker.submitted_requests()?.is_empty(),
        "Cold-start abort on untracked positions must submit 0 orders"
    );
    assert!(
        empty_store.load_state()?.is_none(),
        "Cold-start abort must NOT create or overwrite state.json"
    );

    Ok(())
}

#[test]
fn chaos_async_new_order_polls_and_reconciles_fill_with_zero_drift() -> Result<(), Box<dyn Error>> {
    let defensive_specs = [
        ("VOO", 420.0, -0.0006),
        ("TLT", 95.0, -0.0005),
        ("GLDM", 42.0, -0.0006),
        ("IBIT", 35.0, -0.0010),
        ("SGOV", 100.0, 0.00018),
    ];
    let (broker, market, exec_date) = build_e2e_fixtures(defensive_specs, 1.001)?;
    broker.set_auto_fill(false)?;
    // Return status="new" on submit_limit_order and flip to "filled" on 2nd get_order_by_client_id
    broker.set_fill_after_polls(Some(2))?;

    let store = InMemoryStateStore::new();
    let notifier = RecordingNotifier::new();
    let opts = CycleOptions {
        mode: RunMode::Paper,
        universe: UniverseProfile::LowTer,
        config: StrategyConfig::default(),
        today_ny: exec_date,
        force_cycle_for_paper_test: false,
        confirm_live_capital: false,
        env_allow_live_trading: None,
        live_unlock_file_present: false,
        alpaca_base_url: PAPER_ALPACA_BASE_URL.to_owned(),
        initial_capital_usd: 2_000.0,
        fill_poll_attempts: 5,
        fill_poll_interval_ms: 0,
    };

    let outcome = run_cycle(&opts, Some(&broker), &market, &store, &notifier)?;
    assert!(outcome.executed);
    assert_eq!(outcome.drift_1e8, 0);
    assert_eq!(outcome.submitted_orders.len(), 1);
    assert_eq!(outcome.submitted_orders[0].symbol, "SGOV");
    assert_eq!(outcome.submitted_orders[0].status, "filled");
    assert!(outcome.submitted_orders[0].filled_qty > 0.0);

    let expected_cid = build_client_order_id(&exec_date.year_month(), "CASH_SWEEP_BUY", "SGOV");
    let persisted = store
        .load_state()?
        .ok_or("async polled fill must persist state")?;
    let sgov_qty_1e8 = persisted
        .ledger
        .positions
        .get("SGOV")
        .map_or(0, |p| p.qty_1e8);
    assert!(
        sgov_qty_1e8 > 0,
        "SGOV qty must be > 0 after polled fill, got {sgov_qty_1e8}"
    );
    assert!(
        persisted.pending_client_order_ids.is_empty(),
        "Filled order must not remain in pending_client_order_ids: {:?}",
        persisted.pending_client_order_ids
    );
    assert_eq!(persisted.applied_client_order_ids, vec![expected_cid.clone()]);

    let audits = store.audit_entries()?;
    let fill_entry = audits
        .iter()
        .find(|e| e.event == "ORDER_FILL")
        .ok_or("expected ORDER_FILL audit entry")?;
    assert_eq!(fill_entry.drift_1e8, 0);
    assert_eq!(
        fill_entry.details.get("cid").and_then(serde_json::Value::as_str),
        Some(expected_cid.as_str())
    );
    assert_eq!(
        fill_entry.checksum_fnv1a64,
        fill_entry.compute_checksum_hex()
    );

    Ok(())
}

#[test]
fn chaos_pending_order_timeout_reconciles_idempotently_on_next_run() -> Result<(), Box<dyn Error>> {
    let defensive_specs = [
        ("VOO", 420.0, -0.0006),
        ("TLT", 95.0, -0.0005),
        ("GLDM", 42.0, -0.0006),
        ("IBIT", 35.0, -0.0010),
        ("SGOV", 100.0, 0.00018),
    ];
    let (broker, market, exec_date) = build_e2e_fixtures(defensive_specs, 1.001)?;
    broker.set_auto_fill(false)?;

    let store = InMemoryStateStore::new();
    let notifier = RecordingNotifier::new();
    let opts = CycleOptions {
        mode: RunMode::Paper,
        universe: UniverseProfile::LowTer,
        config: StrategyConfig::default(),
        today_ny: exec_date,
        force_cycle_for_paper_test: false,
        confirm_live_capital: false,
        env_allow_live_trading: None,
        live_unlock_file_present: false,
        alpaca_base_url: PAPER_ALPACA_BASE_URL.to_owned(),
        initial_capital_usd: 2_000.0,
        fill_poll_attempts: 3,
        fill_poll_interval_ms: 0,
    };

    // 1. Order remains "new" past poll budget -> saved as pending, ledger has 0 SGOV
    let outcome = run_cycle(&opts, Some(&broker), &market, &store, &notifier)?;
    assert!(outcome.executed);
    assert_eq!(outcome.drift_1e8, 0);
    assert_eq!(outcome.submitted_orders.len(), 1);
    assert_eq!(outcome.submitted_orders[0].status, "new");

    let cid = build_client_order_id(&exec_date.year_month(), "CASH_SWEEP_BUY", "SGOV");
    let st_after_submit = store
        .load_state()?
        .ok_or("state must be persisted when order times out pending")?;
    assert_eq!(st_after_submit.pending_client_order_ids, vec![cid.clone()]);
    assert!(st_after_submit.applied_client_order_ids.is_empty());
    assert_eq!(
        st_after_submit
            .ledger
            .positions
            .get("SGOV")
            .map_or(0, |p| p.qty_1e8),
        0
    );
    assert!(
        store
            .audit_entries()?
            .iter()
            .any(|e| e.event == "ORDER_PENDING"),
        "expected ORDER_PENDING audit entry"
    );

    // 2. Order fills out-of-band on the broker seconds later
    let filled_ord = broker.fill_open_order(&cid, None)?;
    assert_eq!(filled_ord.status, "filled");
    assert!(filled_ord.filled_qty > 0.0);

    // Clone pending state to also verify auto-reconcile on closed-clock run_cycle
    let closed_clock_store = InMemoryStateStore::with_state(st_after_submit);

    // 3. Call reconcile_pending_orders TWICE consecutively -> applies fill EXACTLY ONCE
    let rep1 = reconcile_pending_orders(RunMode::Paper, exec_date, &broker, &store)?;
    assert!(rep1.state_present);
    assert!(rep1.state_modified);
    assert_eq!(rep1.reconciled_fills, 1);
    assert_eq!(rep1.still_pending, 0);
    assert_eq!(rep1.drift_1e8, 0);
    assert!(rep1.max_qty_diff < 1e-8);
    assert!(rep1.cash_within_tolerance);

    let rep2 = reconcile_pending_orders(RunMode::Paper, exec_date, &broker, &store)?;
    assert!(rep2.state_present);
    assert!(!rep2.state_modified, "2nd reconcile must be an idempotent no-op");
    assert_eq!(rep2.reconciled_fills, 0);
    assert_eq!(rep2.still_pending, 0);
    assert_eq!(rep2.drift_1e8, 0);
    assert!(rep2.max_qty_diff < 1e-8);

    let final_st = store.load_state()?.ok_or("missing reconciled state")?;
    assert_eq!(final_st.ledger.orders.len(), 1);
    assert!(final_st.pending_client_order_ids.is_empty());
    assert_eq!(final_st.applied_client_order_ids, vec![cid]);
    let broker_sgov = broker
        .list_positions()?
        .into_iter()
        .find(|p| p.symbol == "SGOV")
        .map_or(0.0, |p| p.qty);
    let ledger_sgov = final_st
        .ledger
        .positions
        .get("SGOV")
        .map_or(0.0, |p| (p.qty_1e8 as f64) / 100_000_000.0);
    assert!(ledger_sgov > 0.0);
    assert!(
        (ledger_sgov - broker_sgov).abs() < 1e-8,
        "LDGR_QTY ({ledger_sgov}) != ALPC_QTY ({broker_sgov})"
    );
    assert_eq!(
        store
            .audit_entries()?
            .iter()
            .filter(|e| e.event == "ORDER_FILL_RECONCILED")
            .count(),
        1
    );

    // 4. Verify run_cycle auto-reconciles pending orders BEFORE clock.is_open check
    broker.set_clock(MarketClock {
        is_open: false,
        timestamp_utc: "2026-12-02T22:00:00Z".to_owned(),
        next_open_utc: "2026-12-03T14:30:00Z".to_owned(),
        next_close_utc: "2026-12-03T21:00:00Z".to_owned(),
    })?;
    let closed_outcome = run_cycle(&opts, Some(&broker), &market, &closed_clock_store, &notifier)?;
    assert!(!closed_outcome.executed);
    assert_eq!(
        closed_outcome.skipped_reason.as_deref(),
        Some("MARKET_CLOSED_PRE_OR_POST_SESSION")
    );
    let auto_reconciled = closed_clock_store
        .load_state()?
        .ok_or("missing auto-reconciled state")?;
    assert_eq!(auto_reconciled.ledger.orders.len(), 1);
    assert!(auto_reconciled.pending_client_order_ids.is_empty());

    Ok(())
}

#[test]
fn chaos_legacy_v010_state_recovers_filled_order_via_reconcile_pending()
-> Result<(), Box<dyn Error>> {
    // Exact Tokio v0.1.0 state.json schema (no pending_client_order_ids / applied_client_order_ids)
    let legacy_json = r#"{
  "schema_version": "1.0.0",
  "universe": "LowTer",
  "last_rebalance_month": "2026-12",
  "last_signal_date": "2026-11-30",
  "last_exec_date": "2026-12-02",
  "first_paper_run_date": { "year": 2026, "month": 12, "day": 2 },
  "ledger": {
    "initial_capital_1e8": 200000000000,
    "cash_settled_1e8": 200000000000,
    "cash_unsettled_1e8": 0,
    "unsettled_lots": [],
    "div_receivables": [],
    "positions": {},
    "realized_pnl_1e8": 0,
    "cum_div_net_1e8": 0,
    "cum_fees_1e8": 0,
    "round_resid_1e8": 0,
    "orders": [],
    "max_abs_drift_1e8": 0
  },
  "submitted_client_order_ids": [
    "VORTEX-202612-CASH_SWEEP_BUY-SGOV"
  ],
  "last_target_weights": {
    "GLDM": 0.0,
    "IBIT": 0.0,
    "TLT": 0.0,
    "VOO": 0.0
  }
}"#;
    let legacy_state: PersistedState = serde_json::from_str(legacy_json)?;
    assert!(legacy_state.pending_client_order_ids.is_empty());
    assert!(legacy_state.applied_client_order_ids.is_empty());

    let store = InMemoryStateStore::with_state(legacy_state);
    let broker = MockBroker::new_default_paper(6.90);
    let mut acct = broker.get_account()?;
    acct.cash_usd = 6.90;
    acct.non_marginable_buying_power_usd = 6.90;
    acct.buying_power_usd = 6.90;
    acct.equity_usd = 6.90 + 19.84569 * 100.43;
    broker.set_account(acct)?;
    broker.set_position(BrokerPosition {
        symbol: "SGOV".to_owned(),
        qty: 19.84569,
        market_value_usd: 19.84569 * 100.43,
        cost_basis_usd: 1993.10,
        current_price_usd: 100.43,
    })?;

    broker.seed_order(BrokerOrder {
        id: "ALP-SGOV-20261202".to_owned(),
        client_order_id: "VORTEX-202612-CASH_SWEEP_BUY-SGOV".to_owned(),
        symbol: "SGOV".to_owned(),
        side: Side::Buy,
        status: "filled".to_owned(),
        qty_requested: 19.84569,
        filled_qty: 19.84569,
        filled_avg_price: Some(100.43),
        limit_price: Some(100.58),
        submitted_at: Some("2026-12-02T14:31:02.100Z".to_owned()),
        filled_at: Some("2026-12-02T14:31:04.250Z".to_owned()),
    })?;
    // External non-VORTEX manual order must be strictly ignored
    broker.seed_order(BrokerOrder {
        id: "ALP-MANUAL-1".to_owned(),
        client_order_id: "MANUAL-EXTERNAL-ORDER-1".to_owned(),
        symbol: "SPY".to_owned(),
        side: Side::Buy,
        status: "filled".to_owned(),
        qty_requested: 1.0,
        filled_qty: 1.0,
        filled_avg_price: Some(500.00),
        limit_price: Some(501.00),
        submitted_at: Some("2026-12-02T14:35:00Z".to_owned()),
        filled_at: Some("2026-12-02T14:35:01Z".to_owned()),
    })?;

    let today_ny = IsoDate::parse("2026-12-02")?;
    let rep1 = reconcile_pending_orders(RunMode::Paper, today_ny, &broker, &store)?;
    assert!(rep1.state_present);
    assert!(rep1.state_modified);
    assert_eq!(rep1.reconciled_fills, 1);
    assert_eq!(rep1.still_pending, 0);
    assert_eq!(rep1.drift_1e8, 0);
    assert!(rep1.cash_within_tolerance);
    assert!(rep1.max_qty_diff < 1e-8);

    // Repeating reconciliation must be strictly idempotent
    let rep2 = reconcile_pending_orders(RunMode::Paper, today_ny, &broker, &store)?;
    assert!(!rep2.state_modified);
    assert_eq!(rep2.reconciled_fills, 0);
    assert_eq!(rep2.drift_1e8, 0);

    let recovered = store.load_state()?.ok_or("missing recovered state")?;
    assert_eq!(recovered.first_paper_run_date, Some(today_ny));
    assert_eq!(recovered.last_rebalance_month.as_deref(), Some("2026-12"));
    assert_eq!(
        recovered.ledger.positions.get("SGOV").map(|p| p.qty_1e8),
        Some(1_984_569_000)
    );
    assert!(
        !recovered.ledger.positions.contains_key("SPY"),
        "External manual order must never be applied to VORTEX ledger"
    );
    let ledger_cash = (recovered.ledger.total_cash_1e8() as f64) / 100_000_000.0;
    assert!(
        (ledger_cash - 6.90).abs() <= 0.01,
        "Expected recovered cash ~ $6.90, got {ledger_cash:.6}"
    );
    assert_eq!(
        recovered.applied_client_order_ids,
        vec!["VORTEX-202612-CASH_SWEEP_BUY-SGOV".to_owned()]
    );
    assert!(recovered.pending_client_order_ids.is_empty());

    Ok(())
}

#[test]
fn chaos_live_safety_lock_enforces_30_day_paper_burn_in() -> Result<(), Box<dyn Error>> {
    let first_paper = IsoDate::parse("2026-04-01")?;
    let day_29 = first_paper.add_days(29)?;
    let day_30 = first_paper.add_days(30)?;

    // 1. Direct lock checks with all other 5 keys satisfied
    let base_live = LiveLockContext {
        mode: RunMode::Live,
        confirm_live_capital_flag: true,
        env_allow_live_trading: Some(LIVE_ENV_CONFIRM_VALUE.to_owned()),
        live_unlock_file_present: true,
        drain_mode_active: false,
        alpaca_base_url: LIVE_ALPACA_BASE_URL.to_owned(),
        first_paper_run_date: None,
        today_ny: day_30,
    };
    assert_eq!(
        verify_live_safety_lock(&base_live),
        Err(SafetyLockError::InsufficientPaperBurnIn {
            elapsed_days: 0,
            required_days: 30,
        }),
        "Missing first_paper_run_date must be rejected with 0/30 elapsed"
    );

    let mut ctx_29 = base_live.clone();
    ctx_29.first_paper_run_date = Some(first_paper);
    ctx_29.today_ny = day_29;
    assert_eq!(
        verify_live_safety_lock(&ctx_29),
        Err(SafetyLockError::InsufficientPaperBurnIn {
            elapsed_days: 29,
            required_days: 30,
        }),
        "29 days of --paper burn-in must be rejected"
    );

    let mut ctx_30 = base_live;
    ctx_30.first_paper_run_date = Some(first_paper);
    ctx_30.today_ny = day_30;
    assert_eq!(
        verify_live_safety_lock(&ctx_30),
        Ok(()),
        "30 days of --paper burn-in + all 5 other keys must unlock --live"
    );

    // 2. End-to-end persistence check: --paper sets first_paper_run_date once;
    //    --live rejects at +29d and passes safety lock at +30d.
    let normal_specs = [
        ("VOO", 420.0, 0.0008),
        ("TLT", 95.0, -0.0003),
        ("GLDM", 42.0, 0.0006),
        ("IBIT", 35.0, 0.0018),
        ("SGOV", 100.2, 0.00018),
    ];
    let (broker, market, paper_date) = build_e2e_fixtures(normal_specs, 1.002)?;
    let store = InMemoryStateStore::new();
    let notifier = RecordingNotifier::new();

    let paper_opts = CycleOptions {
        mode: RunMode::Paper,
        universe: UniverseProfile::LowTer,
        config: StrategyConfig::default(),
        today_ny: paper_date,
        force_cycle_for_paper_test: false,
        confirm_live_capital: false,
        env_allow_live_trading: None,
        live_unlock_file_present: false,
        alpaca_base_url: PAPER_ALPACA_BASE_URL.to_owned(),
        initial_capital_usd: 2_000.0,
        fill_poll_attempts: 3,
        fill_poll_interval_ms: 0,
    };
    let paper_out = run_cycle(&paper_opts, Some(&broker), &market, &store, &notifier)?;
    assert!(paper_out.executed);
    let saved = store.load_state()?.ok_or("paper run must persist state")?;
    assert_eq!(
        saved.first_paper_run_date,
        Some(paper_date),
        "--paper run must stamp first_paper_run_date when previously None"
    );

    let orders_after_paper = broker.submitted_requests()?.len();

    // Attempt --live at +29 days -> hard-blocked by InsufficientPaperBurnIn with 0 new orders
    let live_opts_29 = CycleOptions {
        mode: RunMode::Live,
        universe: UniverseProfile::LowTer,
        config: StrategyConfig::default(),
        today_ny: paper_date.add_days(29)?,
        force_cycle_for_paper_test: false,
        confirm_live_capital: true,
        env_allow_live_trading: Some(LIVE_ENV_CONFIRM_VALUE.to_owned()),
        live_unlock_file_present: true,
        alpaca_base_url: LIVE_ALPACA_BASE_URL.to_owned(),
        initial_capital_usd: 2_000.0,
        fill_poll_attempts: 3,
        fill_poll_interval_ms: 0,
    };
    let live_res_29 = run_cycle(&live_opts_29, Some(&broker), &market, &store, &notifier);
    assert!(
        matches!(
            live_res_29,
            Err(AppError::SafetyLock(
                SafetyLockError::InsufficientPaperBurnIn {
                    elapsed_days: 29,
                    required_days: 30,
                }
            ))
        ),
        "Expected InsufficientPaperBurnIn(29/30), got {live_res_29:?}"
    );
    assert_eq!(
        broker.submitted_requests()?.len(),
        orders_after_paper,
        "Rejected --live run must submit 0 new orders"
    );

    // Attempt --live at +30 days with closed clock -> passes all 6 safety locks cleanly
    broker.set_clock(MarketClock {
        is_open: false,
        timestamp_utc: "2026-05-01T13:31:00Z".to_owned(),
        next_open_utc: "2026-05-01T14:30:00Z".to_owned(),
        next_close_utc: "2026-05-01T21:00:00Z".to_owned(),
    })?;
    let mut live_opts_30 = live_opts_29;
    live_opts_30.today_ny = paper_date.add_days(30)?;
    let live_out_30 = run_cycle(&live_opts_30, Some(&broker), &market, &store, &notifier)?;
    assert_eq!(
        live_out_30.skipped_reason.as_deref(),
        Some("MARKET_CLOSED_PRE_OR_POST_SESSION"),
        "At 30 days elapsed + all 5 other keys, --live must pass safety lock and reach clock guard"
    );

    Ok(())
}

/// Strip Rust line (`//`) and nested block (`/* ... */`) comments while respecting
/// normal string literals so URLs like `"https://..."` are never misparsed as comments.
fn strip_rust_comments(source: &str) -> String {
    let bytes = source.as_bytes();
    let len = bytes.len();
    let mut out = String::with_capacity(len);
    let mut i = 0;
    let mut block_depth: usize = 0;
    let mut in_line_comment = false;
    let mut in_string = false;

    while i < len {
        let b = bytes[i];
        if in_line_comment {
            if b == b'\n' {
                in_line_comment = false;
                out.push('\n');
            }
            i += 1;
            continue;
        }
        if block_depth > 0 {
            if b == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
                block_depth += 1;
                i += 2;
            } else if b == b'*' && i + 1 < len && bytes[i + 1] == b'/' {
                block_depth -= 1;
                i += 2;
            } else {
                if b == b'\n' {
                    out.push('\n');
                }
                i += 1;
            }
            continue;
        }
        if in_string {
            out.push(b as char);
            if b == b'\\' && i + 1 < len {
                out.push(bytes[i + 1] as char);
                i += 2;
                continue;
            }
            if b == b'"' {
                in_string = false;
            }
            i += 1;
            continue;
        }

        if b == b'"' {
            in_string = true;
            out.push('"');
            i += 1;
        } else if b == b'/' && i + 1 < len && bytes[i + 1] == b'/' {
            in_line_comment = true;
            i += 2;
        } else if b == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
            block_depth = 1;
            i += 2;
        } else {
            out.push(b as char);
            i += 1;
        }
    }
    out
}

fn collect_files_recursive(
    root: &Path,
    excluded_dirs: &[&str],
    out: &mut Vec<PathBuf>,
) -> Result<(), Box<dyn Error>> {
    for entry in fs::read_dir(root)? {
        let entry = entry?;
        let path = entry.path();
        let file_name = entry.file_name();
        let name_str = file_name.to_string_lossy();
        if path.is_dir() {
            if excluded_dirs.iter().any(|&ex| ex == name_str.as_ref()) {
                continue;
            }
            collect_files_recursive(&path, excluded_dirs, out)?;
        } else if path.is_file() {
            out.push(path);
        }
    }
    Ok(())
}

#[test]
fn static_hygiene_src_zero_unwrap_panic_unsafe_and_repo_utf8_lf() -> Result<(), Box<dyn Error>> {
    let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"));
    let src_dir = repo_root.join("src");

    // 1. Both crate roots must enforce #![forbid(unsafe_code)]
    for crate_root in [src_dir.join("lib.rs"), src_dir.join("main.rs")] {
        let content = fs::read_to_string(&crate_root)?;
        assert!(
            content.contains("#![forbid(unsafe_code)]"),
            "{} must contain #![forbid(unsafe_code)]",
            crate_root.display()
        );
    }

    // 2. Scan ALL .rs files in src/ for forbidden panic / unwrap / unsafe tokens
    let mut src_files = Vec::new();
    collect_files_recursive(&src_dir, &[], &mut src_files)?;
    src_files.sort();
    assert!(
        !src_files.is_empty(),
        "Expected Rust source files under src/"
    );

    let forbidden_tokens = [
        ".unwrap(",
        ".expect(",
        "panic!(",
        "todo!(",
        "unimplemented!(",
        "unsafe {",
        "unsafe fn",
        "unsafe trait",
        "unsafe impl",
    ];
    let mut code_violations = Vec::new();

    for path in &src_files {
        if path.extension().and_then(|s| s.to_str()) != Some("rs") {
            continue;
        }
        let raw = fs::read_to_string(path)?;
        let stripped = strip_rust_comments(&raw);
        for (line_idx, line) in stripped.lines().enumerate() {
            for token in forbidden_tokens {
                if line.contains(token) {
                    let rel = path.strip_prefix(repo_root).unwrap_or(path);
                    code_violations.push(format!(
                        "{}:{}: forbidden token `{token}`",
                        rel.display(),
                        line_idx + 1
                    ));
                }
            }
        }
    }
    assert!(
        code_violations.is_empty(),
        "Static safety violations in src/:\n  {}",
        code_violations.join("\n  ")
    );

    // 3. Repository-wide UTF-8 (no BOM) and pure LF (\n, zero \r) check
    let excluded_dirs = ["target", "data_cache", ".git", "__pycache__", ".venv", "venv"];
    let checked_exts = ["rs", "toml", "md", "service", "timer"];
    let checked_names = [".env.example", ".gitignore"];

    let mut all_files = Vec::new();
    collect_files_recursive(repo_root, &excluded_dirs, &mut all_files)?;
    all_files.sort();

    let mut checked_count: usize = 0;
    let mut encoding_violations = Vec::new();

    for path in &all_files {
        let name = path
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or_default();
        let ext = path
            .extension()
            .and_then(|s| s.to_str())
            .unwrap_or_default();

        if !checked_exts.contains(&ext) && !checked_names.contains(&name) {
            continue;
        }

        checked_count += 1;
        let bytes = fs::read(path)?;
        let rel = path.strip_prefix(repo_root).unwrap_or(path);

        if bytes.starts_with(&[0xEF, 0xBB, 0xBF]) {
            encoding_violations.push(format!("{}: contains UTF-8 BOM", rel.display()));
        }
        if std::str::from_utf8(&bytes).is_err() {
            encoding_violations.push(format!("{}: invalid UTF-8 bytes", rel.display()));
        }
        if bytes.contains(&b'\r') {
            encoding_violations.push(format!("{}: contains CR/CRLF (\\r)", rel.display()));
        }
    }

    assert!(
        checked_count > 0,
        "Expected repository text files to verify for UTF-8/LF hygiene"
    );
    assert!(
        encoding_violations.is_empty(),
        "Encoding / line-ending hygiene violations:\n  {}",
        encoding_violations.join("\n  ")
    );

    Ok(())
}

#[test]
fn yahoo_history_uses_query2_first_and_mozilla_5_0_user_agent() {
    assert_eq!(
        YAHOO_HOSTS,
        ["query2.finance.yahoo.com", "query1.finance.yahoo.com"]
    );
    assert_eq!(YAHOO_USER_AGENT, "Mozilla/5.0");
}

#[test]
fn alpaca_sip_parser_reconstructs_bars_dividends_and_splits_with_exact_tr_parity()
-> Result<(), Box<dyn Error>> {
    // 1. Verify anti-403 SIP history window & corporate-actions +30d payable_date lookahead
    // 2026-12-01T14:31:00Z = 1796135460 (09:31 EST)
    let now_unix: i64 = 1_796_135_460;
    let win = compute_alpaca_history_window(now_unix)?;
    assert_eq!(win.bars_start_iso, "2024-06-14");
    assert_eq!(win.bars_end_iso, "2026-12-01T14:11:00Z");
    assert_eq!(win.ca_start_iso, "2024-06-14");
    assert_eq!(win.ca_end_iso, "2026-12-31");

    let bars_url = build_alpaca_bars_url(
        "https://data.alpaca.markets",
        "sgov",
        &win,
        Some("tok+page/1=="),
    );
    assert!(bars_url.contains("/v2/stocks/bars?symbols=SGOV&timeframe=1Day"));
    assert!(bars_url.contains("adjustment=raw"));
    assert!(bars_url.contains("feed=sip"));
    assert!(bars_url.contains("limit=10000"));
    assert!(bars_url.contains("page_token=tok%2Bpage%2F1%3D%3D"));

    let ca_url = build_alpaca_corp_actions_url("https://data.alpaca.markets", "SGOV", &win, None);
    assert!(ca_url.contains("/v1/corporate-actions?symbols=SGOV"));
    assert!(ca_url.contains("types=cash_dividend,forward_split,reverse_split"));
    assert!(ca_url.contains("end=2026-12-31"));
    assert!(ca_url.contains("limit=1000"));

    // 2. SGOV real-world ex-dividend scenario: 65 bars across 2 paginated pages,
    //    ex_date=2026-12-01, payable_date=2026-12-04, rate=0.323116
    let start_sgov = IsoDate::parse("2026-09-01")?;
    let sgov_dates = generate_trading_dates(start_sgov, 65)?;
    let ex_div_date = sgov_dates[64].format();
    let div_rate = 0.323116_f64;
    let net_drop = (1.0 - 0.15) * div_rate;

    let mut sgov_bars_json = Vec::with_capacity(65);
    let mut prev_c = 100.30_f64;
    for (idx, dt) in sgov_dates.iter().enumerate() {
        let (o, h, l, c) = if idx == 64 {
            let ex_px = prev_c - net_drop;
            (ex_px, ex_px, ex_px, ex_px)
        } else {
            (prev_c, prev_c, prev_c, prev_c)
        };
        sgov_bars_json.push(serde_json::json!({
            "t": format!("{}T05:00:00Z", dt.format()),
            "o": o,
            "h": h,
            "l": l,
            "c": c,
            "v": 2_500_000_u64 + (idx as u64) * 100
        }));
        prev_c = c;
    }

    let sgov_pages = vec![
        serde_json::json!({
            "bars": { "SGOV": &sgov_bars_json[..32] },
            "next_page_token": "page-2"
        }),
        serde_json::json!({
            "bars": { "SGOV": &sgov_bars_json[32..] },
            "next_page_token": null
        }),
    ];
    let sgov_ca_pages = vec![serde_json::json!({
        "corporate_actions": {
            "cash_dividends": [{
                "id": "div-sgov-20261201",
                "symbol": "SGOV",
                "ex_date": ex_div_date,
                "payable_date": "2026-12-04",
                "process_date": "2026-12-04",
                "rate": div_rate
            }],
            "forward_splits": [],
            "reverse_splits": []
        },
        "next_page_token": null
    })];

    let sgov_series = parse_alpaca_unadjusted_series("SGOV", &sgov_pages, &sgov_ca_pages)?;
    assert_eq!(sgov_series.bars.len(), 65);
    assert!(
        (sgov_series.dividends.get(&ex_div_date).copied().unwrap_or(0.0) - div_rate).abs() < 1e-12
    );

    let sgov_ptr = compute_causal_total_return(
        &sgov_series.bars,
        &sgov_series.dividends,
        &sgov_series.splits,
        0.15,
    )?;
    assert!(
        (sgov_ptr[64] - sgov_ptr[63]).abs() < 1e-12,
        "After-WHT total return must remain continuous across SGOV ex-div: {} vs {}",
        sgov_ptr[63],
        sgov_ptr[64]
    );
    let sgov_yz = compute_yang_zhang_components(
        &sgov_series.bars,
        &sgov_series.dividends,
        &sgov_series.splits,
        0.15,
        64,
        63,
        0.05,
    )?;
    assert!(
        sgov_yz.sigma_yz_annual_raw < 1e-10,
        "SGOV ex-div drop must not cause false YZ volatility spike, got {}",
        sgov_yz.sigma_yz_annual_raw
    );
    assert!((sgov_yz.sigma_yz_annual - 0.05).abs() < 1e-12);

    // 3. Forward 2:1 split + cash dividend continuity check (raw Alpaca prices halve on ex_date)
    let split_dates = generate_trading_dates(IsoDate::parse("2025-01-02")?, 65)?;
    let split_idx = 40usize;
    let split_date = split_dates[split_idx].format();
    let div_date = split_dates[50].format();
    let base_series = make_synthetic_market_series("VOO", &split_dates, 200.0, 0.0);

    let split_bars_json: Vec<serde_json::Value> = base_series
        .bars
        .iter()
        .enumerate()
        .map(|(idx, b)| {
            let scale = if idx >= split_idx { 0.5 } else { 1.0 };
            let div_shift = if idx == 50 { 0.85 * 1.00 } else { 0.0 };
            serde_json::json!({
                "t": format!("{}T05:00:00Z", b.date),
                "o": (b.open * scale - div_shift).max(1.0),
                "h": (b.high * scale - div_shift).max(1.0),
                "l": (b.low * scale - div_shift).max(1.0),
                "c": (b.close * scale - div_shift).max(1.0),
                "v": b.volume
            })
        })
        .collect();
    let split_ca_pages = vec![serde_json::json!({
        "corporate_actions": {
            "cash_dividends": [{
                "id": "div-voo-50",
                "symbol": "VOO",
                "ex_date": div_date,
                "rate": 1.00
            }],
            "forward_splits": [{
                "id": "split-voo-40",
                "symbol": "VOO",
                "ex_date": split_date,
                "old_rate": 1.0,
                "new_rate": 2.0
            }],
            "reverse_splits": []
        },
        "next_page_token": null
    })];
    let split_series = parse_alpaca_unadjusted_series(
        "VOO",
        &[serde_json::json!({ "bars": { "VOO": split_bars_json }, "next_page_token": null })],
        &split_ca_pages,
    )?;
    assert_eq!(split_series.splits.get(&split_date), Some(&(2.0, 1.0)));
    // Raw unadjusted pre-split prices must NOT be retroactively divided by 2
    assert!((split_series.bars[split_idx - 1].close - base_series.bars[split_idx - 1].close).abs() < 1e-9);
    let split_ptr = compute_causal_total_return(
        &split_series.bars,
        &split_series.dividends,
        &split_series.splits,
        0.15,
    )?;
    let step_ratio = split_ptr[split_idx] / split_ptr[split_idx - 1];
    let expected_step_ratio = base_series.bars[split_idx].close / base_series.bars[split_idx - 1].close;
    assert!(
        (step_ratio - expected_step_ratio).abs() < 1e-9,
        "2:1 forward split must preserve P_TR return ({step_ratio} vs {expected_step_ratio})"
    );
    let yz_split = compute_yang_zhang_components(
        &split_series.bars,
        &split_series.dividends,
        &split_series.splits,
        0.15,
        64,
        63,
        0.05,
    )?;
    assert!(
        yz_split.sigma_yz_annual < 0.25,
        "2:1 forward split must NOT trigger a 100%+ YZ volatility spike, got {}",
        yz_split.sigma_yz_annual
    );

    // 4. Reject duplicate dates, out-of-order dates, and non-positive OHLC
    let dup_payload = vec![serde_json::json!({
        "bars": {
            "VOO": [
                { "t": "2026-12-01T05:00:00Z", "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.5, "v": 10 },
                { "t": "2026-12-01T05:00:00Z", "o": 100.5, "h": 101.5, "l": 100.0, "c": 101.0, "v": 10 }
            ]
        }
    })];
    let empty_ca = vec![serde_json::json!({ "corporate_actions": {} })];
    assert!(matches!(
        parse_alpaca_unadjusted_series("VOO", &dup_payload, &empty_ca),
        Err(PortError::DataIntegrity { .. })
    ));

    let unordered_payload = vec![serde_json::json!({
        "bars": {
            "VOO": [
                { "t": "2026-12-02T05:00:00Z", "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.5, "v": 10 },
                { "t": "2026-12-01T05:00:00Z", "o": 100.5, "h": 101.5, "l": 100.0, "c": 101.0, "v": 10 }
            ]
        }
    })];
    assert!(matches!(
        parse_alpaca_unadjusted_series("VOO", &unordered_payload, &empty_ca),
        Err(PortError::DataIntegrity { .. })
    ));

    let non_pos_payload = vec![serde_json::json!({
        "bars": {
            "VOO": [
                { "t": "2026-12-01T05:00:00Z", "o": 100.0, "h": 101.0, "l": 0.0, "c": 100.5, "v": 10 }
            ]
        }
    })];
    assert!(matches!(
        parse_alpaca_unadjusted_series("VOO", &non_pos_payload, &empty_ca),
        Err(PortError::DataIntegrity { .. })
    ));

    Ok(())
}

struct FailingPrimaryMarketData {
    err_message: String,
}

impl MarketDataPort for FailingPrimaryMarketData {
    fn fetch_daily_series(&self, ticker: &str) -> Result<MarketSeries, PortError> {
        Err(PortError::Http {
            context: format!("FailingPrimary({ticker})"),
            status: Some(403),
            message: self.err_message.clone(),
        })
    }
}

#[test]
fn resilient_market_data_falls_back_from_primary_error_to_secondary_cleanly()
-> Result<(), Box<dyn Error>> {
    let canary_key = "PK_CANARY_KEY_ALPHA99";
    let canary_secret = "SK_CANARY_SECRET_OMEGA77";

    // 1. AlpacaMarketDataAdapter must redact credentials in fmt::Debug
    let alpaca_adapter =
        AlpacaMarketDataAdapter::new("https://data.alpaca.markets", canary_key, canary_secret)?;
    let dbg_str = format!("{alpaca_adapter:?}");
    assert!(!dbg_str.contains(canary_key));
    assert!(!dbg_str.contains(canary_secret));
    assert!(dbg_str.contains("[REDACTED]"));

    // 2. ResilientMarketDataAdapter falls back cleanly from failing primary to secondary MockMarketData
    let dates = generate_trading_dates(IsoDate::parse("2026-10-01")?, 10)?;
    let sgov_series = make_synthetic_market_series("SGOV", &dates, 100.0, 0.0002);
    let mut secondary = MockMarketData::new();
    secondary.insert(sgov_series.clone());

    let failing_primary = FailingPrimaryMarketData {
        err_message: redact_secrets(
            &format!("403 subscription error key={canary_key} secret={canary_secret}"),
            &[canary_key, canary_secret],
        ),
    };
    let resilient = ResilientMarketDataAdapter::new(failing_primary, secondary.clone());
    let loaded = resilient.fetch_daily_series("SGOV")?;
    assert_eq!(loaded, sgov_series);

    // 3. Anti-PTP barrier is enforced even on ResilientMarketDataAdapter
    let ptp_res = resilient.fetch_daily_series("DBC");
    assert!(matches!(
        ptp_res,
        Err(PortError::Domain(DomainError::PtpViolation { .. }))
    ));

    // 4. When both fail, composite error remains informative and never leaks secrets
    let failing_both = ResilientMarketDataAdapter::new(
        FailingPrimaryMarketData {
            err_message: redact_secrets(
                &format!("primary failed with {canary_key}"),
                &[canary_key, canary_secret],
            ),
        },
        secondary,
    );
    let both_err = failing_both
        .fetch_daily_series("VOO")
        .err()
        .ok_or("expected error when both primary and secondary lack VOO")?;
    let err_txt = both_err.to_string();
    assert!(!err_txt.contains(canary_key));
    assert!(!err_txt.contains(canary_secret));
    assert!(err_txt.contains("alpaca_sip") && err_txt.contains("yahoo_fallback"));

    Ok(())
}
