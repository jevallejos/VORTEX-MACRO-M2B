#![forbid(unsafe_code)]

//! VORTEX-MACRO-M2B CLI entrypoint (pure std argument parser, zero external CLI crates).

use std::env;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::{SystemTime, UNIX_EPOCH};

use vortex_macro_m2b::adapters::alpaca_client::{AlpacaBrokerClient, DEFAULT_ALPACA_DATA_BASE_URL};
use vortex_macro_m2b::adapters::alpaca_history::{
    AlpacaMarketDataAdapter, ResilientMarketDataAdapter,
};
use vortex_macro_m2b::adapters::file_store::FileStateStore;
use vortex_macro_m2b::adapters::hash_std::sha256_file;
use vortex_macro_m2b::adapters::telegram::TelegramNotifier;
use vortex_macro_m2b::adapters::yahoo_history::YahooMarketDataAdapter;
use vortex_macro_m2b::application::cycle_runner::{
    reconcile_pending_orders, run_cycle, AppError, CycleOptions,
};
use vortex_macro_m2b::application::golden_verifier::verify_golden_vectors_file;
use vortex_macro_m2b::application::safety_lock::{
    validate_alpaca_base_url, verify_live_safety_lock, LiveLockContext, RunMode,
    DRAIN_MODE_FILENAME, LIVE_ALPACA_BASE_URL, LIVE_UNLOCK_FILENAME, PAPER_ALPACA_BASE_URL,
};
use vortex_macro_m2b::domain::date::IsoDate;
use vortex_macro_m2b::domain::gap_guard::{format_fractional_qty_6dp, format_limit_price_2dp};
use vortex_macro_m2b::domain::types::{StrategyConfig, UniverseProfile, SCALE_1E8};
use vortex_macro_m2b::ports::{BrokerPort, MarketDataPort, StateStorePort};

const PKG_VERSION: &str = env!("CARGO_PKG_VERSION");

#[derive(Debug)]
struct CliArgs {
    mode: RunMode,
    universe: UniverseProfile,
    golden_path: PathBuf,
    force_cycle_for_paper_test: bool,
    confirm_live_capital: bool,
    reconcile_pending: bool,
    show_help: bool,
}

fn print_usage() {
    println!(
        "VORTEX-MACRO-M2B v{PKG_VERSION}\n\
         Usage:\n  \
         vortex-macro-m2b --health [--universe low-ter|classic]\n  \
         vortex-macro-m2b --verify-golden [--path tests/golden_vectors_v1.json]\n  \
         vortex-macro-m2b --dry-run [--universe low-ter|classic]\n  \
         vortex-macro-m2b --paper [--universe low-ter|classic] [--force-cycle-for-paper-test]\n  \
         vortex-macro-m2b --reconcile-pending [--paper|--live] [--universe low-ter|classic]\n  \
         vortex-macro-m2b --live --confirm-live-capital [--universe low-ter|classic]"
    );
}

fn parse_cli_args() -> Result<CliArgs, String> {
    let raw_args: Vec<String> = env::args().skip(1).collect();
    if raw_args.is_empty() {
        return Ok(CliArgs {
            mode: RunMode::Health,
            universe: UniverseProfile::LowTer,
            golden_path: PathBuf::from("tests/golden_vectors_v1.json"),
            force_cycle_for_paper_test: false,
            confirm_live_capital: false,
            reconcile_pending: false,
            show_help: true,
        });
    }

    let mut mode: Option<RunMode> = None;
    let default_universe = env::var("VORTEX_UNIVERSE")
        .ok()
        .and_then(|v| UniverseProfile::parse(&v).ok())
        .unwrap_or(UniverseProfile::LowTer);
    let mut universe = default_universe;
    let mut golden_path = PathBuf::from("tests/golden_vectors_v1.json");
    let mut force_cycle_for_paper_test = false;
    let mut confirm_live_capital = false;
    let mut reconcile_pending = false;
    let mut show_help = false;

    let mut i = 0usize;
    while i < raw_args.len() {
        let arg = raw_args[i].as_str();
        match arg {
            "-h" | "--help" => {
                show_help = true;
            }
            "--health" => {
                set_unique_mode(&mut mode, RunMode::Health)?;
            }
            "--verify-golden" => {
                set_unique_mode(&mut mode, RunMode::VerifyGolden)?;
            }
            "--dry-run" => {
                set_unique_mode(&mut mode, RunMode::DryRun)?;
            }
            "--paper" => {
                set_unique_mode(&mut mode, RunMode::Paper)?;
            }
            "--live" => {
                set_unique_mode(&mut mode, RunMode::Live)?;
            }
            "--reconcile-pending" => {
                reconcile_pending = true;
            }
            "--force-cycle-for-paper-test" => {
                force_cycle_for_paper_test = true;
            }
            "--confirm-live-capital" => {
                confirm_live_capital = true;
            }
            "--universe" => {
                i += 1;
                let val = raw_args
                    .get(i)
                    .ok_or_else(|| "--universe requires a value ('low-ter' or 'classic')".to_string())?;
                universe = UniverseProfile::parse(val).map_err(|e| e.to_string())?;
            }
            "--path" => {
                i += 1;
                let val = raw_args
                    .get(i)
                    .ok_or_else(|| "--path requires a file path".to_string())?;
                golden_path = PathBuf::from(val);
            }
            other => {
                return Err(format!("unrecognized CLI argument '{other}'"));
            }
        }
        i += 1;
    }

    if show_help {
        return Ok(CliArgs {
            mode: RunMode::Health,
            universe,
            golden_path,
            force_cycle_for_paper_test,
            confirm_live_capital,
            reconcile_pending: false,
            show_help: true,
        });
    }

    let selected_mode = if reconcile_pending {
        let m = mode.unwrap_or(RunMode::Paper);
        if !matches!(m, RunMode::Paper | RunMode::Live) {
            return Err(format!(
                "--reconcile-pending only supports --paper (default) or --live, got --{}",
                m.as_str()
            ));
        }
        m
    } else {
        mode.ok_or_else(|| {
            "missing mode flag (--health, --verify-golden, --dry-run, --paper, --reconcile-pending, or --live)"
                .to_string()
        })?
    };

    Ok(CliArgs {
        mode: selected_mode,
        universe,
        golden_path,
        force_cycle_for_paper_test,
        confirm_live_capital,
        reconcile_pending,
        show_help: false,
    })
}

fn set_unique_mode(slot: &mut Option<RunMode>, next: RunMode) -> Result<(), String> {
    if let Some(prev) = *slot {
        return Err(format!(
            "conflicting mode flags: --{} and --{}",
            prev.as_str(),
            next.as_str()
        ));
    }
    *slot = Some(next);
    Ok(())
}

fn today_ny_iso() -> Result<IsoDate, AppError> {
    let now_secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|e| AppError::Io {
            context: "system clock".to_string(),
            message: e.to_string(),
        })?
        .as_secs();
    let secs_i64 = i64::try_from(now_secs).map_err(|_| AppError::Io {
        context: "system clock".to_string(),
        message: "timestamp exceeds i64".to_string(),
    })?;
    Ok(IsoDate::from_unix_secs_ny_est(secs_i64)?)
}

fn env_non_empty(key: &str) -> Option<String> {
    env::var(key)
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
}

fn run_health(universe: UniverseProfile) -> Result<(), AppError> {
    let cfg = StrategyConfig::default();
    let exe_sha = env::current_exe()
        .ok()
        .and_then(|p| sha256_file(&p).ok())
        .unwrap_or_else(|| "UNAVAILABLE".to_string());

    println!("Binary Version: {PKG_VERSION}");
    println!("Binary SHA256: {exe_sha}");
    println!(
        "Strategy Params: A1_4P_TSMOM_RP | horizons={:?} | weights={:?} | yz={}d(floor={:.2}) | sigma_tgt={:.2} | phi={:.2} | deadband={:.2} | reserve={}bps | w_max_core={:.2} | w_max_ibit={:.2} | collar={}bps(cash={}bps) | ibit_gap_halt={:.1}%",
        cfg.horizons,
        cfg.horizon_weights,
        cfg.yz_window,
        cfg.yz_floor,
        cfg.sigma_tgt,
        cfg.phi,
        cfg.deadband,
        cfg.cash_reserve_bps,
        cfg.w_max_core,
        cfg.w_max_ibit,
        cfg.collar_bps,
        cfg.cash_collar_bps,
        cfg.ibit_gap_halt_pct * 100.0
    );
    let risky = universe.risky_tickers();
    println!(
        "Universe: {} ({}, {}, {}, {} + {})",
        universe.as_str(),
        risky[0],
        risky[1],
        risky[2],
        risky[3],
        universe.cash_ticker()
    );
    println!("Drift=0");

    let key_id = env_non_empty("APCA_API_KEY_ID");
    let secret = env_non_empty("APCA_API_SECRET_KEY");
    match (key_id, secret) {
        (Some(k), Some(s)) => {
            let base_url = env_non_empty("APCA_API_BASE_URL")
                .unwrap_or_else(|| PAPER_ALPACA_BASE_URL.to_string());
            let data_url = env_non_empty("APCA_DATA_BASE_URL")
                .unwrap_or_else(|| DEFAULT_ALPACA_DATA_BASE_URL.to_string());
            let client = AlpacaBrokerClient::new(RunMode::Health, base_url, data_url, k, s)?;
            let acct = client.get_account()?;
            let clock = client.get_clock()?;
            println!(
                "ALPACA_CREDS=OK | endpoint={} | status={} | equity_usd={:.2}",
                client.trading_base_url(),
                acct.status,
                acct.equity_usd
            );
            println!(
                "NYSE_CLOCK: is_open={} | timestamp_utc={} | next_open_utc={} | next_close_utc={}",
                clock.is_open, clock.timestamp_utc, clock.next_open_utc, clock.next_close_utc
            );
            println!("ACCOUNT_CASH: {:.2}", acct.cash_usd);
            println!(
                "NON_MARGINABLE_BP: {:.2}",
                acct.non_marginable_buying_power_usd
            );
            println!("Universe Asset Eligibility ({}):", universe.as_str());
            for sym in universe.all_tickers() {
                let asset = client.get_asset(sym)?;
                println!(
                    "  {:<5} | status={:<8} | tradable={:<5} | fractionable={}",
                    asset.symbol, asset.status, asset.tradable, asset.fractionable
                );
            }
        }
        _ => {
            println!("ALPACA_CREDS=NOT_CONFIGURED");
        }
    }
    Ok(())
}

fn run_verify_golden(path: &Path) -> Result<(), AppError> {
    let report = verify_golden_vectors_file(path)?;
    println!(
        "GOLDEN VECTORS V1 PARITY OK | Drift={} | schema={} | S1_steps={} (max_diff={:.2e}) | S2_windows={} (max_diff={:.2e}) | S3_events={} | S3_orders={}",
        report.suite_3_max_abs_drift_1e8,
        report.schema_version,
        report.suite_1_steps_checked,
        report.suite_1_max_abs_diff,
        report.suite_2_windows_checked,
        report.suite_2_max_abs_diff,
        report.suite_3_events_checked,
        report.suite_3_orders_checked
    );
    Ok(())
}

fn run_engine_cycle(args: &CliArgs) -> Result<(), AppError> {
    let state_dir = env_non_empty("VORTEX_STATE_DIR")
        .map_or_else(|| PathBuf::from("state"), PathBuf::from);
    let cache_dir = env_non_empty("VORTEX_CACHE_DIR")
        .map_or_else(|| PathBuf::from("data_cache"), PathBuf::from);
    let drain_lock = env_non_empty("VORTEX_DRAIN_LOCK")
        .map_or_else(|| PathBuf::from(DRAIN_MODE_FILENAME), PathBuf::from);
    let live_unlock = env_non_empty("VORTEX_LIVE_UNLOCK_FILE")
        .map_or_else(|| PathBuf::from(LIVE_UNLOCK_FILENAME), PathBuf::from);

    let default_base = match args.mode {
        RunMode::Live => LIVE_ALPACA_BASE_URL.to_string(),
        _ => PAPER_ALPACA_BASE_URL.to_string(),
    };
    let alpaca_base_url = env_non_empty("APCA_API_BASE_URL").unwrap_or(default_base);
    let alpaca_data_url = env_non_empty("APCA_DATA_BASE_URL")
        .unwrap_or_else(|| DEFAULT_ALPACA_DATA_BASE_URL.to_string());

    let env_allow_live = env_non_empty("VORTEX_ALLOW_LIVE_TRADING");
    let live_unlock_present = live_unlock.exists();

    let state_store = FileStateStore::new(state_dir, drain_lock);
    let drain_active = state_store
        .drain_lock_exists()
        .map_err(AppError::Port)?;
    let today_ny = today_ny_iso()?;

    // Fail-fast safety lock before touching credentials or network
    if matches!(args.mode, RunMode::Paper | RunMode::Live) {
        let first_paper_run_date = state_store
            .load_state()
            .map_err(AppError::Port)?
            .and_then(|st| st.first_paper_run_date);
        let lock_ctx = LiveLockContext {
            mode: args.mode,
            confirm_live_capital_flag: args.confirm_live_capital,
            env_allow_live_trading: env_allow_live.clone(),
            live_unlock_file_present: live_unlock_present,
            drain_mode_active: drain_active,
            alpaca_base_url: alpaca_base_url.clone(),
            first_paper_run_date,
            today_ny,
        };
        verify_live_safety_lock(&lock_ctx)?;
    }

    let refresh_market = matches!(args.mode, RunMode::Paper | RunMode::Live);
    let yahoo_adapter = YahooMarketDataAdapter::new(Some(cache_dir), refresh_market);

    let alpaca_key_id =
        env_non_empty("APCA_API_KEY_ID").filter(|v| !v.starts_with("REPLACE_WITH_"));
    let alpaca_secret =
        env_non_empty("APCA_API_SECRET_KEY").filter(|v| !v.starts_with("REPLACE_WITH_"));

    let mut secrets_to_redact: Vec<String> = Vec::new();
    let market_data: Box<dyn MarketDataPort> = match (&alpaca_key_id, &alpaca_secret) {
        (Some(k), Some(s)) => {
            secrets_to_redact.push(k.clone());
            secrets_to_redact.push(s.clone());
            let alpaca_md = AlpacaMarketDataAdapter::new(alpaca_data_url.clone(), k, s)?;
            Box::new(ResilientMarketDataAdapter::new(alpaca_md, yahoo_adapter))
        }
        _ => Box::new(yahoo_adapter),
    };

    let broker_client: Option<AlpacaBrokerClient> = match args.mode {
        RunMode::DryRun => None,
        RunMode::Paper | RunMode::Live => {
            let key_id = alpaca_key_id.ok_or_else(|| AppError::BrokerPrecondition {
                detail: "APCA_API_KEY_ID environment variable is required".to_string(),
            })?;
            let secret = alpaca_secret.ok_or_else(|| AppError::BrokerPrecondition {
                detail: "APCA_API_SECRET_KEY environment variable is required".to_string(),
            })?;
            Some(AlpacaBrokerClient::new(
                args.mode,
                alpaca_base_url.clone(),
                alpaca_data_url,
                key_id,
                secret,
            )?)
        }
        RunMode::Health | RunMode::VerifyGolden => None,
    };

    let notifier = if args.mode == RunMode::DryRun {
        TelegramNotifier::noop()
    } else {
        TelegramNotifier::new(
            env_non_empty("TELEGRAM_BOT_TOKEN"),
            env_non_empty("TELEGRAM_CHAT_ID"),
            secrets_to_redact,
        )
    };

    let options = CycleOptions {
        mode: args.mode,
        universe: args.universe,
        config: StrategyConfig::default(),
        today_ny,
        force_cycle_for_paper_test: args.force_cycle_for_paper_test,
        confirm_live_capital: args.confirm_live_capital,
        env_allow_live_trading: env_allow_live,
        live_unlock_file_present: live_unlock_present,
        alpaca_base_url,
        initial_capital_usd: 2_000.0,
        fill_poll_attempts: 30,
        fill_poll_interval_ms: 500,
    };

    let broker_ref: Option<&dyn BrokerPort> = broker_client
        .as_ref()
        .map(|c| c as &dyn BrokerPort);

    let outcome = run_cycle(&options, broker_ref, market_data.as_ref(), &state_store, &notifier)?;

    println!(
        "VORTEX-MACRO-M2B | mode={} | universe={} | exec_date={} | signal_date={} | executed={} | Drift={}",
        args.mode.as_str(),
        args.universe.as_str(),
        outcome.exec_date,
        outcome.signal_date.as_deref().unwrap_or("N/A"),
        outcome.executed,
        outcome.drift_1e8
    );
    if let Some(ref reason) = outcome.skipped_reason {
        println!("Status: {reason}");
    }
    if !outcome.target_weights.is_empty() {
        println!("Target Weights:");
        for (sym, w) in &outcome.target_weights {
            println!("  {sym:<6}: {:6.2}%", w * 100.0);
        }
        println!(
            "  {:<6}: {:6.2}% (cash sleeve)",
            args.universe.cash_ticker(),
            outcome.cash_weight * 100.0
        );
    }
    println!("Planned Orders ({}):", outcome.planned_orders.len());
    for ord in &outcome.planned_orders {
        let qty_s = format_fractional_qty_6dp(ord.qty_1e8).unwrap_or_else(|_| "N/A".to_string());
        let px_s = format_limit_price_2dp(ord.raw_price_1e8).unwrap_or_else(|_| "N/A".to_string());
        let approx_usd = ((ord.qty_1e8 as f64) / (SCALE_1E8 as f64))
            * ((ord.raw_price_1e8 as f64) / (SCALE_1E8 as f64));
        println!(
            "  [{:<15}] {:<4} {:<5} qty={} @ ~${} (~${:.2})",
            ord.phase,
            ord.side.as_str(),
            ord.ticker,
            qty_s,
            px_s,
            approx_usd
        );
    }
    if !outcome.submitted_orders.is_empty() {
        println!("Submitted Broker Orders ({}):", outcome.submitted_orders.len());
        for bo in &outcome.submitted_orders {
            println!(
                "  id={} cid={} {} {} status={} filled_qty={:.6} avg_px={:?}",
                bo.id,
                bo.client_order_id,
                bo.side.as_str(),
                bo.symbol,
                bo.status,
                bo.filled_qty,
                bo.filled_avg_price
            );
        }
    }

    Ok(())
}

fn run_reconcile_pending(args: &CliArgs) -> Result<(), AppError> {
    let state_dir = env_non_empty("VORTEX_STATE_DIR")
        .map_or_else(|| PathBuf::from("state"), PathBuf::from);
    let drain_lock = env_non_empty("VORTEX_DRAIN_LOCK")
        .map_or_else(|| PathBuf::from(DRAIN_MODE_FILENAME), PathBuf::from);
    let default_base = match args.mode {
        RunMode::Live => LIVE_ALPACA_BASE_URL.to_string(),
        _ => PAPER_ALPACA_BASE_URL.to_string(),
    };
    let alpaca_base_url = env_non_empty("APCA_API_BASE_URL").unwrap_or(default_base);
    let alpaca_data_url = env_non_empty("APCA_DATA_BASE_URL")
        .unwrap_or_else(|| DEFAULT_ALPACA_DATA_BASE_URL.to_string());

    validate_alpaca_base_url(&alpaca_base_url, args.mode)?;

    let key_id = env_non_empty("APCA_API_KEY_ID").ok_or_else(|| AppError::BrokerPrecondition {
        detail: "APCA_API_KEY_ID environment variable is required".to_string(),
    })?;
    let secret = env_non_empty("APCA_API_SECRET_KEY").ok_or_else(|| AppError::BrokerPrecondition {
        detail: "APCA_API_SECRET_KEY environment variable is required".to_string(),
    })?;

    let broker = AlpacaBrokerClient::new(
        args.mode,
        alpaca_base_url,
        alpaca_data_url,
        key_id,
        secret,
    )?;
    let state_store = FileStateStore::new(state_dir, drain_lock);
    let today_ny = today_ny_iso()?;

    let report = reconcile_pending_orders(args.mode, today_ny, &broker, &state_store)?;
    println!(
        "VORTEX-MACRO-M2B RECONCILE | mode={} | universe={} | state_present={} | state_modified={} | reconciled_fills={} | terminal_no_fill={} | still_pending={} | ledger_cash_usd={:.2} | alpaca_cash_usd={:.2} | cash_diff_usd={:.4} (ok={}) | max_qty_diff={:.6} | Drift={}",
        args.mode.as_str(),
        args.universe.as_str(),
        report.state_present,
        report.state_modified,
        report.reconciled_fills,
        report.terminal_no_fill,
        report.still_pending,
        report.ledger_cash_usd,
        report.alpaca_cash_usd,
        report.cash_diff_usd,
        report.cash_within_tolerance,
        report.max_qty_diff,
        report.drift_1e8
    );
    Ok(())
}

fn main() -> ExitCode {
    let args = match parse_cli_args() {
        Ok(a) => a,
        Err(msg) => {
            eprintln!("CLI Error: {msg}");
            print_usage();
            return ExitCode::FAILURE;
        }
    };

    if args.show_help {
        print_usage();
        return ExitCode::SUCCESS;
    }

    let res = if args.reconcile_pending {
        run_reconcile_pending(&args)
    } else {
        match args.mode {
            RunMode::Health => run_health(args.universe),
            RunMode::VerifyGolden => run_verify_golden(&args.golden_path),
            RunMode::DryRun | RunMode::Paper | RunMode::Live => run_engine_cycle(&args),
        }
    };

    match res {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("ERROR: {err}");
            ExitCode::FAILURE
        }
    }
}
