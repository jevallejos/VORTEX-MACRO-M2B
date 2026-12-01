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

use vortex_macro_m2b::adapters::mock_broker::{
    InMemoryStateStore, MockBroker, MockMarketData, RecordingNotifier,
};
use vortex_macro_m2b::adapters::telegram::redact_secrets;
use vortex_macro_m2b::application::cycle_runner::{
    build_client_order_id, is_first_trading_day_of_month, run_cycle, AppError, CycleOptions,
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
use vortex_macro_m2b::domain::types::{
    DomainError, OrderType, RawBar, Side, StrategyConfig, UniverseProfile,
};
use vortex_macro_m2b::ports::{MarketSeries, StateStorePort, TradingCalendarDay};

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
        poll_max_attempts: 3,
        poll_interval_ms: 0,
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
        poll_max_attempts: 3,
        poll_interval_ms: 0,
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
