//! Multi-layer live capital safety lock and strict Alpaca endpoint/mode isolation.

use serde::{Deserialize, Serialize};
use thiserror::Error;

/// Canonical Alpaca paper trading API base URL.
pub const PAPER_ALPACA_BASE_URL: &str = "https://paper-api.alpaca.markets";

/// Canonical Alpaca live trading API base URL.
pub const LIVE_ALPACA_BASE_URL: &str = "https://api.alpaca.markets";

/// Exact environment variable authorization token required for live capital execution.
pub const LIVE_ENV_CONFIRM_VALUE: &str = "YES_LIVE_CAPITAL";

/// Operator kill-switch filename blocking order submission in both Paper and Live modes.
pub const DRAIN_MODE_FILENAME: &str = "DRAIN_MODE.lock";

/// Operator live-arming lock file required as the 3rd live authorization factor.
pub const LIVE_UNLOCK_FILENAME: &str = "LIVE_ARMED.lock";

/// Execution mode selected by the CLI.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum RunMode {
    Health,
    VerifyGolden,
    DryRun,
    Paper,
    Live,
}

impl RunMode {
    /// Canonical lowercase identifier.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Health => "health",
            Self::VerifyGolden => "verify-golden",
            Self::DryRun => "dry-run",
            Self::Paper => "paper",
            Self::Live => "live",
        }
    }
}

/// Complete authorization context evaluated before any broker execution is permitted.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LiveLockContext {
    pub mode: RunMode,
    pub confirm_live_capital_flag: bool,
    pub env_allow_live_trading: Option<String>,
    pub live_unlock_file_present: bool,
    pub drain_mode_active: bool,
    pub alpaca_base_url: String,
}

/// Safety lock failure reasons (every failure is hard-blocking).
#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum SafetyLockError {
    #[error("DRAIN_MODE.lock is active — all order submission is blocked")]
    DrainModeActive,

    #[error("live execution requires explicit --confirm-live-capital CLI flag")]
    MissingCliConfirmation,

    #[error("live execution requires VORTEX_ALLOW_LIVE_TRADING={LIVE_ENV_CONFIRM_VALUE}")]
    MissingEnvAuthorization,

    #[error("live execution requires operator unlock file ({LIVE_UNLOCK_FILENAME}) to exist")]
    MissingUnlockFile,

    #[error("invalid Alpaca base URL '{url}' for mode {mode}: {reason}")]
    InvalidAlpacaEndpoint {
        url: String,
        mode: String,
        reason: String,
    },
}

/// Strictly validates that `base_url` uses HTTPS and matches the required Alpaca host for `mode`.
///
/// Guarantees:
/// - `RunMode::Paper` ONLY permits `paper-api.alpaca.markets` (blocks `api.alpaca.markets`).
/// - `RunMode::Live` ONLY permits `api.alpaca.markets` (blocks `paper-api.alpaca.markets`).
/// - Plain `http://` and arbitrary hosts are always rejected.
pub fn validate_alpaca_base_url(base_url: &str, mode: RunMode) -> Result<(), SafetyLockError> {
    let trimmed = base_url.trim().trim_end_matches('/');
    let rest = trimmed
        .strip_prefix("https://")
        .ok_or_else(|| SafetyLockError::InvalidAlpacaEndpoint {
            url: trimmed.to_string(),
            mode: mode.as_str().to_string(),
            reason: "endpoint must use https:// scheme".to_string(),
        })?;

    if rest.is_empty() || rest.contains('@') {
        return Err(SafetyLockError::InvalidAlpacaEndpoint {
            url: trimmed.to_string(),
            mode: mode.as_str().to_string(),
            reason: "malformed host in endpoint URL".to_string(),
        });
    }

    let host_and_port = rest.split('/').next().unwrap_or("");
    let host = host_and_port
        .split(':')
        .next()
        .unwrap_or("")
        .to_ascii_lowercase();

    match mode {
        RunMode::Paper => {
            if host != "paper-api.alpaca.markets" {
                return Err(SafetyLockError::InvalidAlpacaEndpoint {
                    url: trimmed.to_string(),
                    mode: mode.as_str().to_string(),
                    reason: "paper mode strictly requires host 'paper-api.alpaca.markets'"
                        .to_string(),
                });
            }
        }
        RunMode::Live => {
            if host != "api.alpaca.markets" {
                return Err(SafetyLockError::InvalidAlpacaEndpoint {
                    url: trimmed.to_string(),
                    mode: mode.as_str().to_string(),
                    reason: "live mode strictly requires host 'api.alpaca.markets'".to_string(),
                });
            }
        }
        RunMode::Health | RunMode::DryRun | RunMode::VerifyGolden => {
            if host != "paper-api.alpaca.markets" && host != "api.alpaca.markets" {
                return Err(SafetyLockError::InvalidAlpacaEndpoint {
                    url: trimmed.to_string(),
                    mode: mode.as_str().to_string(),
                    reason: "endpoint host must be an official Alpaca trading host".to_string(),
                });
            }
        }
    }

    Ok(())
}

/// Evaluates all safety locks for the requested run mode.
///
/// - `DryRun` / `Health` / `VerifyGolden`: read-only modes; pass without live unlock.
/// - `Paper`: blocks if `DRAIN_MODE.lock` is present; requires `paper-api.alpaca.markets`.
/// - `Live`: requires ALL FOUR independent locks simultaneously:
///   1. No `DRAIN_MODE.lock` active
///   2. `--confirm-live-capital` CLI flag set
///   3. `VORTEX_ALLOW_LIVE_TRADING=YES_LIVE_CAPITAL`
///   4. Operator unlock file present AND `https://api.alpaca.markets` endpoint.
pub fn verify_live_safety_lock(ctx: &LiveLockContext) -> Result<(), SafetyLockError> {
    match ctx.mode {
        RunMode::Health | RunMode::VerifyGolden | RunMode::DryRun => Ok(()),
        RunMode::Paper => {
            if ctx.drain_mode_active {
                return Err(SafetyLockError::DrainModeActive);
            }
            validate_alpaca_base_url(&ctx.alpaca_base_url, RunMode::Paper)?;
            Ok(())
        }
        RunMode::Live => {
            if ctx.drain_mode_active {
                return Err(SafetyLockError::DrainModeActive);
            }
            if !ctx.confirm_live_capital_flag {
                return Err(SafetyLockError::MissingCliConfirmation);
            }
            if ctx.env_allow_live_trading.as_deref() != Some(LIVE_ENV_CONFIRM_VALUE) {
                return Err(SafetyLockError::MissingEnvAuthorization);
            }
            if !ctx.live_unlock_file_present {
                return Err(SafetyLockError::MissingUnlockFile);
            }
            validate_alpaca_base_url(&ctx.alpaca_base_url, RunMode::Live)?;
            Ok(())
        }
    }
}
