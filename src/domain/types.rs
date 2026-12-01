//! Core domain value types, configuration, and strongly-typed errors.

use serde::{Deserialize, Serialize};
use thiserror::Error;

use crate::domain::ledger::to_1e8_round_half_even;

/// Fixed-point integer scale: 1.00000000 USD or share = 100_000_000.
pub const SCALE_1E8: i128 = 100_000_000;

/// Standard annualization constant (NYSE trading days per year).
pub const ANNUAL_TRADING_DAYS: f64 = 252.0;

const ONE_CENT_1E8: i128 = 1_000_000;

/// Exact USD monetary amount scaled by 1e8.
#[derive(
    Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Default, Serialize, Deserialize,
)]
pub struct Usd1e8(pub i128);

impl Usd1e8 {
    /// Returns the raw SCALE_1E8 integer value.
    #[must_use]
    pub const fn raw(self) -> i128 {
        self.0
    }

    /// Converts SCALE_1E8 integer to floating-point USD.
    #[must_use]
    pub fn to_f64(self) -> f64 {
        (self.0 as f64) / (SCALE_1E8 as f64)
    }

    /// Converts finite floating-point USD to SCALE_1E8 using exact decimal half-even rounding.
    pub fn from_f64_round(value: f64) -> Result<Self, DomainError> {
        Ok(Self(to_1e8_round_half_even(value)?))
    }

    /// Checked addition returning `DomainError::ArithmeticOverflow` on overflow.
    pub fn checked_add(self, rhs: Self) -> Result<Self, DomainError> {
        self.0
            .checked_add(rhs.0)
            .map(Self)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "Usd1e8::checked_add".to_string(),
            })
    }

    /// Checked subtraction returning `DomainError::ArithmeticOverflow` on overflow.
    pub fn checked_sub(self, rhs: Self) -> Result<Self, DomainError> {
        self.0
            .checked_sub(rhs.0)
            .map(Self)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "Usd1e8::checked_sub".to_string(),
            })
    }
}

/// Exact share quantity scaled by 1e8.
#[derive(
    Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Default, Serialize, Deserialize,
)]
pub struct Qty1e8(pub i128);

impl Qty1e8 {
    /// Returns the raw SCALE_1E8 share count.
    #[must_use]
    pub const fn raw(self) -> i128 {
        self.0
    }

    /// Converts SCALE_1E8 share count to floating-point shares.
    #[must_use]
    pub fn to_f64(self) -> f64 {
        (self.0 as f64) / (SCALE_1E8 as f64)
    }

    /// Converts finite floating-point share count to SCALE_1E8 using half-even rounding.
    pub fn from_f64_round(value: f64) -> Result<Self, DomainError> {
        Ok(Self(to_1e8_round_half_even(value)?))
    }

    /// Formats a positive share quantity conservatively truncated to 6 decimal places.
    pub fn format_6dp(self) -> Result<String, DomainError> {
        if self.0 <= 0 {
            return Err(DomainError::InvalidInput {
                detail: format!("quantity must be strictly positive, got {}", self.0),
            });
        }
        let qty_1e6 = self.0 / 100;
        if qty_1e6 <= 0 {
            return Err(DomainError::InvalidInput {
                detail: format!(
                    "quantity {} truncates to 0.000000 at 6 decimal places",
                    self.0
                ),
            });
        }
        let whole = qty_1e6 / 1_000_000;
        let frac = qty_1e6 % 1_000_000;
        Ok(format!("{whole}.{frac:06}"))
    }
}

/// Exact per-share USD price scaled by 1e8.
#[derive(
    Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Default, Serialize, Deserialize,
)]
pub struct Price1e8(pub i128);

impl Price1e8 {
    /// Returns the raw SCALE_1E8 price.
    #[must_use]
    pub const fn raw(self) -> i128 {
        self.0
    }

    /// Converts SCALE_1E8 price to floating-point USD.
    #[must_use]
    pub fn to_f64(self) -> f64 {
        (self.0 as f64) / (SCALE_1E8 as f64)
    }

    /// Converts finite floating-point price to SCALE_1E8 using half-even rounding.
    pub fn from_f64_round(value: f64) -> Result<Self, DomainError> {
        Ok(Self(to_1e8_round_half_even(value)?))
    }

    /// Rounds a positive price UP to the next whole US cent ($0.01 tick).
    pub fn round_cent_up(self) -> Result<Self, DomainError> {
        if self.0 <= 0 {
            return Err(DomainError::InvalidPrice {
                symbol: "PRICE".to_string(),
                detail: format!("price must be > 0 for cent rounding, got {}", self.0),
            });
        }
        let numerator =
            self.0
                .checked_add(ONE_CENT_1E8 - 1)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "Price1e8::round_cent_up add".to_string(),
                })?;
        let cents = numerator / ONE_CENT_1E8;
        let rounded =
            cents
                .checked_mul(ONE_CENT_1E8)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "Price1e8::round_cent_up mul".to_string(),
                })?;
        Ok(Self(rounded))
    }

    /// Rounds a positive price DOWN to the whole US cent ($0.01 tick), rejecting $0.00.
    pub fn round_cent_down(self) -> Result<Self, DomainError> {
        if self.0 <= 0 {
            return Err(DomainError::InvalidPrice {
                symbol: "PRICE".to_string(),
                detail: format!("price must be > 0 for cent rounding, got {}", self.0),
            });
        }
        let cents = self.0 / ONE_CENT_1E8;
        if cents <= 0 {
            return Err(DomainError::InvalidPrice {
                symbol: "PRICE".to_string(),
                detail: format!("price {} rounds down to $0.00", self.0),
            });
        }
        let rounded =
            cents
                .checked_mul(ONE_CENT_1E8)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "Price1e8::round_cent_down mul".to_string(),
                })?;
        Ok(Self(rounded))
    }

    /// Formats a positive price to 2 decimal places (`"123.45"`).
    pub fn format_2dp(self) -> Result<String, DomainError> {
        if self.0 <= 0 {
            return Err(DomainError::InvalidPrice {
                symbol: "PRICE".to_string(),
                detail: format!("price must be > 0 to format as 2dp, got {}", self.0),
            });
        }
        let rounded_cents = self
            .0
            .checked_add(ONE_CENT_1E8 / 2)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "Price1e8::format_2dp".to_string(),
            })?
            / ONE_CENT_1E8;
        if rounded_cents <= 0 {
            return Err(DomainError::InvalidPrice {
                symbol: "PRICE".to_string(),
                detail: format!("price {} formats to $0.00", self.0),
            });
        }
        let dollars = rounded_cents / 100;
        let cents = rounded_cents % 100;
        Ok(format!("{dollars}.{cents:02}"))
    }
}

/// Trade direction.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "UPPERCASE")]
pub enum Side {
    Buy,
    Sell,
}

impl Side {
    /// Canonical uppercase representation (`"BUY"` / `"SELL"`).
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Buy => "BUY",
            Self::Sell => "SELL",
        }
    }

    /// Alpaca API lowercase representation (`"buy"` / `"sell"`).
    #[must_use]
    pub const fn alpaca_str(self) -> &'static str {
        match self {
            Self::Buy => "buy",
            Self::Sell => "sell",
        }
    }
}

/// Supported order execution types.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum OrderType {
    LimitDay,
    MarketDay,
}

impl OrderType {
    /// Alpaca API order type string.
    #[must_use]
    pub const fn alpaca_type(self) -> &'static str {
        match self {
            Self::LimitDay => "limit",
            Self::MarketDay => "market",
        }
    }

    /// Alpaca API time-in-force string.
    #[must_use]
    pub const fn alpaca_tif(self) -> &'static str {
        "day"
    }
}

/// Pre-registered Phase 1A / 1B ETF universe profiles (zero PTP exposure).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum UniverseProfile {
    /// Low-TER A4 champion profile: VOO, TLT, GLDM, IBIT + SGOV cash sleeve.
    LowTer,
    /// Classic A1 benchmark profile: SPY, TLT, GLD, IBIT + BIL cash sleeve.
    Classic,
}

impl UniverseProfile {
    /// The 4 risky macro pillars for this profile.
    #[must_use]
    pub const fn risky_tickers(self) -> [&'static str; 4] {
        match self {
            Self::LowTer => ["VOO", "TLT", "GLDM", "IBIT"],
            Self::Classic => ["SPY", "TLT", "GLD", "IBIT"],
        }
    }

    /// The short-duration T-Bill defensive cash ETF for this profile.
    #[must_use]
    pub const fn cash_ticker(self) -> &'static str {
        match self {
            Self::LowTer => "SGOV",
            Self::Classic => "BIL",
        }
    }

    /// All 5 ETFs in the universe (4 risky + 1 defensive cash).
    #[must_use]
    pub const fn all_tickers(self) -> [&'static str; 5] {
        match self {
            Self::LowTer => ["VOO", "TLT", "GLDM", "IBIT", "SGOV"],
            Self::Classic => ["SPY", "TLT", "GLD", "IBIT", "BIL"],
        }
    }

    /// Canonical CLI identifier (`"low-ter"` or `"classic"`).
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::LowTer => "low-ter",
            Self::Classic => "classic",
        }
    }

    /// Parses a universe profile identifier case-insensitively.
    pub fn parse(s: &str) -> Result<Self, DomainError> {
        match s.trim().to_ascii_lowercase().as_str() {
            "low-ter" | "low_ter" | "lowter" | "a4" => Ok(Self::LowTer),
            "classic" | "a1" => Ok(Self::Classic),
            other => Err(DomainError::InvalidInput {
                detail: format!(
                    "unknown universe profile '{other}' (supported: 'low-ter', 'classic')"
                ),
            }),
        }
    }
}

/// Raw unadjusted daily OHLCV market bar.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RawBar {
    pub date: String,
    pub open: f64,
    pub high: f64,
    pub low: f64,
    pub close: f64,
    pub volume: u64,
}

/// Immutable frozen strategy parameters for A1_4P_TSMOM_RP / A4_LOW_TER.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct StrategyConfig {
    pub horizons: [usize; 3],
    pub horizon_weights: [f64; 3],
    pub yz_window: usize,
    pub yz_floor: f64,
    pub sigma_tgt: f64,
    pub phi: f64,
    pub deadband: f64,
    pub cash_reserve_bps: i128,
    pub w_max_core: f64,
    pub w_max_ibit: f64,
    pub wht_rate_equity: f64,
    pub wht_rate_treasury: f64,
    pub collar_bps: i128,
    #[serde(default = "default_cash_collar_bps")]
    pub cash_collar_bps: i128,
    pub ibit_gap_halt_pct: f64,
    pub max_quote_spread_bps: f64,
    pub max_quote_age_secs: i64,
    pub min_order_usd: f64,
    pub slip_bps: i128,
    pub commission_usd: f64,
}

const fn default_cash_collar_bps() -> i128 {
    15
}

impl Default for StrategyConfig {
    fn default() -> Self {
        Self {
            horizons: [21, 63, 252],
            horizon_weights: [0.25, 0.35, 0.40],
            yz_window: 63,
            yz_floor: 0.05,
            sigma_tgt: 0.14,
            phi: 1.0,
            deadband: 0.04,
            cash_reserve_bps: 30,
            w_max_core: 0.35,
            w_max_ibit: 0.20,
            wht_rate_equity: 0.15,
            wht_rate_treasury: 0.15,
            collar_bps: 60,
            cash_collar_bps: default_cash_collar_bps(),
            ibit_gap_halt_pct: 0.10,
            max_quote_spread_bps: 50.0,
            max_quote_age_secs: 60,
            min_order_usd: 1.0,
            slip_bps: 5,
            commission_usd: 0.0,
        }
    }
}

impl StrategyConfig {
    /// Returns the single-pillar weight cap for `symbol` (`w_max_ibit` for IBIT, `w_max_core` otherwise).
    #[must_use]
    pub fn w_max_for(&self, symbol: &str) -> f64 {
        let upper = symbol.trim().to_ascii_uppercase();
        if upper == "IBIT" || upper == "IBIT_STITCH" {
            self.w_max_ibit
        } else {
            self.w_max_core
        }
    }

    /// Returns the dividend withholding tax rate for `symbol`.
    #[must_use]
    pub fn wht_rate_for(&self, symbol: &str) -> f64 {
        let upper = symbol.trim().to_ascii_uppercase();
        if matches!(upper.as_str(), "TLT" | "BIL" | "SGOV") {
            self.wht_rate_treasury
        } else {
            self.wht_rate_equity
        }
    }

    /// Returns the protective Limit Day collar in basis points for `symbol`
    /// (`cash_collar_bps` = 15 bps for cash ETFs `SGOV`/`BIL`; `collar_bps` = 60 bps for risky pillars).
    #[must_use]
    pub fn collar_bps_for(&self, symbol: &str) -> i128 {
        let upper = symbol.trim().to_ascii_uppercase();
        if matches!(upper.as_str(), "SGOV" | "BIL") {
            self.cash_collar_bps
        } else {
            self.collar_bps
        }
    }
}

/// Typed domain error variants covering accounting, compliance, risk, and arithmetic invariants.
#[derive(Debug, Error, Clone, PartialEq)]
pub enum DomainError {
    #[error(
        "accounting drift on {date}: drift_1e8={drift_1e8} (equity_mtm={equity_mtm_1e8}, reconciled={reconciled_equity_1e8})"
    )]
    AccountingDrift {
        date: String,
        drift_1e8: i128,
        equity_mtm_1e8: i128,
        reconciled_equity_1e8: i128,
    },

    #[error("forbidden PTP (IRS Sec. 1446(f)) ticker blocked: {symbol}")]
    PtpViolation { symbol: String },

    #[error(
        "T+1 good faith violation blocked for {symbol}: trade_date={trade_date} precedes lock_until={lock_until}"
    )]
    GoodFaithViolation {
        symbol: String,
        trade_date: String,
        lock_until: String,
    },

    #[error("insufficient history for {symbol}: have {have}, need {need}")]
    InsufficientHistory {
        symbol: String,
        have: usize,
        need: usize,
    },

    #[error("invalid price for {symbol}: {detail}")]
    InvalidPrice { symbol: String, detail: String },

    #[error(
        "extreme open gap halt for {symbol}: gap_pct={gap_pct:.4}, threshold_pct={threshold_pct:.4}"
    )]
    ExtremeGapHalt {
        symbol: String,
        gap_pct: f64,
        threshold_pct: f64,
    },

    #[error("insufficient cash: need_1e8={need_1e8}, avail_1e8={avail_1e8}")]
    InsufficientCash { need_1e8: i128, avail_1e8: i128 },

    #[error("insufficient shares for {symbol}: need_1e8={need_1e8}, held_1e8={held_1e8}")]
    InsufficientShares {
        symbol: String,
        need_1e8: i128,
        held_1e8: i128,
    },

    #[error("arithmetic overflow in {context}")]
    ArithmeticOverflow { context: String },

    #[error("invalid input: {detail}")]
    InvalidInput { detail: String },
}
