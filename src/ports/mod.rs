//! Hexagonal port traits and boundary DTOs separating core domain logic from external I/O.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};
use thiserror::Error;

use crate::domain::date::IsoDate;
use crate::domain::gap_guard::QuoteSnapshot;
use crate::domain::ledger::{to_1e8_round_half_even, PortfolioLedger};
use crate::domain::types::{DomainError, OrderType, RawBar, Side, UniverseProfile};

/// Typed boundary error returned by external adapters implementing port traits.
#[derive(Debug, Error)]
pub enum PortError {
    #[error("HTTP error in {context} (status={status:?}): {message}")]
    Http {
        context: String,
        status: Option<u16>,
        message: String,
    },

    #[error("serialization error in {context}: {message}")]
    Serialization { context: String, message: String },

    #[error("I/O error in {context}: {message}")]
    Io { context: String, message: String },

    #[error("broker error: {0}")]
    Broker(String),

    #[error("broker rejected request (code={code:?}): {message}")]
    BrokerRejected {
        code: Option<String>,
        message: String,
    },

    #[error("data integrity error for {symbol}: {message}")]
    DataIntegrity { symbol: String, message: String },

    #[error("configuration error: {message}")]
    Config { message: String },

    #[error(transparent)]
    Domain(#[from] DomainError),
}

/// Broker account balance and compliance flags.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct AccountInfo {
    pub account_id: String,
    pub status: String,
    pub currency: String,
    pub cash_usd: f64,
    pub equity_usd: f64,
    pub buying_power_usd: f64,
    pub pattern_day_trader: bool,
    pub trading_blocked: bool,
    pub account_blocked: bool,
    pub non_marginable_buying_power_usd: f64,
}

impl AccountInfo {
    /// Exact cash balance in `SCALE_1E8` units.
    pub fn cash_1e8(&self) -> Result<i128, DomainError> {
        to_1e8_round_half_even(self.cash_usd)
    }

    /// Exact `non_marginable_buying_power` in `SCALE_1E8` units.
    pub fn non_marginable_buying_power_1e8(&self) -> Result<i128, DomainError> {
        to_1e8_round_half_even(self.non_marginable_buying_power_usd)
    }

    /// Strict Cash `0x` buying power ceiling: `min(cash, non_marginable_buying_power).max(0)`.
    ///
    /// Never uses leveraged `buying_power` (`2x`/`4x` margin).
    pub fn cash_0x_buying_power_1e8(&self) -> Result<i128, DomainError> {
        let cash = self.cash_1e8()?;
        let nmbp = self.non_marginable_buying_power_1e8()?;
        Ok(cash.min(nmbp).max(0))
    }
}

/// Real-time NYSE session clock reported by the brokerage (`GET /v2/clock`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct MarketClock {
    pub is_open: bool,
    pub timestamp_utc: String,
    pub next_open_utc: String,
    pub next_close_utc: String,
}

/// Live position reported by the brokerage account.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BrokerPosition {
    pub symbol: String,
    pub qty: f64,
    pub market_value_usd: f64,
    pub cost_basis_usd: f64,
    pub current_price_usd: f64,
}

/// Asset tradability and fractional-share capability reported by the broker.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AssetInfo {
    pub symbol: String,
    pub tradable: bool,
    pub fractionable: bool,
    pub status: String,
}

/// NYSE trading session calendar day.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TradingCalendarDay {
    pub date: String,
    pub open: String,
    pub close: String,
}

/// Normalized broker corporate action / cash activity type.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum ActivityKind {
    Dividend,
    DividendTax,
    Split,
    Fee,
    Other,
}

/// Broker corporate action or dividend/WHT activity record.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CorporateActivity {
    pub id: String,
    pub date: String,
    pub symbol: Option<String>,
    pub kind: ActivityKind,
    pub net_amount_usd: f64,
    pub qty: Option<f64>,
    pub description: String,
}

/// Strict fractional Limit Day order payload.
///
/// By construction this struct contains ONLY share-quantity (`qty_str`) and protective
/// `limit_price_str` fields — NEVER a `notional` field (Alpaca rejects `notional` on limit orders).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LimitOrderRequest {
    pub symbol: String,
    pub side: Side,
    pub qty_str: String,
    pub order_type: OrderType,
    pub time_in_force: String,
    pub limit_price_str: String,
    pub client_order_id: String,
}

impl LimitOrderRequest {
    /// Serializes strictly to Alpaca `/v2/orders` Limit Day JSON with ZERO `notional` field.
    pub fn to_alpaca_json_value(&self) -> Result<serde_json::Value, PortError> {
        if self.order_type != OrderType::LimitDay {
            return Err(PortError::Config {
                message: format!(
                    "only LimitDay orders are permitted for broker submission, got {:?}",
                    self.order_type
                ),
            });
        }
        if self.time_in_force != "day" {
            return Err(PortError::Config {
                message: format!(
                    "fractional limit orders require time_in_force='day', got '{}'",
                    self.time_in_force
                ),
            });
        }
        if self.symbol.trim().is_empty()
            || self.qty_str.trim().is_empty()
            || self.limit_price_str.trim().is_empty()
            || self.client_order_id.trim().is_empty()
        {
            return Err(PortError::Config {
                message: "LimitOrderRequest contains empty required field".to_string(),
            });
        }

        let mut map = serde_json::Map::new();
        map.insert(
            "symbol".to_string(),
            serde_json::Value::String(self.symbol.trim().to_ascii_uppercase()),
        );
        map.insert(
            "qty".to_string(),
            serde_json::Value::String(self.qty_str.clone()),
        );
        map.insert(
            "side".to_string(),
            serde_json::Value::String(self.side.alpaca_str().to_string()),
        );
        map.insert(
            "type".to_string(),
            serde_json::Value::String(self.order_type.alpaca_type().to_string()),
        );
        map.insert(
            "time_in_force".to_string(),
            serde_json::Value::String(self.time_in_force.clone()),
        );
        map.insert(
            "limit_price".to_string(),
            serde_json::Value::String(self.limit_price_str.clone()),
        );
        map.insert(
            "client_order_id".to_string(),
            serde_json::Value::String(self.client_order_id.clone()),
        );
        Ok(serde_json::Value::Object(map))
    }
}

/// Broker order representation returned on submission or status poll.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BrokerOrder {
    pub id: String,
    pub client_order_id: String,
    pub symbol: String,
    pub side: Side,
    pub status: String,
    pub qty_requested: f64,
    pub filled_qty: f64,
    pub filled_avg_price: Option<f64>,
    pub limit_price: Option<f64>,
    #[serde(default)]
    pub submitted_at: Option<String>,
    #[serde(default)]
    pub filled_at: Option<String>,
}

/// Raw unadjusted historical daily series plus dividend and split events.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MarketSeries {
    pub ticker: String,
    pub bars: Vec<RawBar>,
    pub dividends: BTreeMap<String, f64>,
    pub splits: BTreeMap<String, (f64, f64)>,
    pub raw_invalid_count: usize,
    pub ohlc_clamped_count: usize,
}

/// Atomically persisted engine execution state and double-entry ledger snapshot.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PersistedState {
    pub schema_version: String,
    pub universe: UniverseProfile,
    pub last_rebalance_month: Option<String>,
    pub last_signal_date: Option<String>,
    pub last_exec_date: Option<String>,
    #[serde(default)]
    pub first_paper_run_date: Option<IsoDate>,
    pub ledger: PortfolioLedger,
    pub submitted_client_order_ids: Vec<String>,
    #[serde(default)]
    pub pending_client_order_ids: Vec<String>,
    #[serde(default)]
    pub applied_client_order_ids: Vec<String>,
    pub last_target_weights: BTreeMap<String, f64>,
}

/// Append-only audit journal entry with deterministic FNV-1a 64-bit integrity checksum.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct AuditLedgerEntry {
    pub timestamp_unix: i64,
    pub run_id: String,
    pub mode: String,
    pub event: String,
    pub date: String,
    pub drift_1e8: i128,
    pub details: serde_json::Value,
    pub checksum_fnv1a64: String,
}

impl AuditLedgerEntry {
    /// Computes canonical FNV-1a 64-bit hex checksum over all fields except `checksum_fnv1a64`.
    #[must_use]
    pub fn compute_checksum_hex(&self) -> String {
        let canonical = format!(
            "{}|{}|{}|{}|{}|{}|{}",
            self.timestamp_unix,
            self.run_id,
            self.mode,
            self.event,
            self.date,
            self.drift_1e8,
            self.details
        );
        let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
        for byte in canonical.as_bytes() {
            hash ^= u64::from(*byte);
            hash = hash.wrapping_mul(0x0100_0000_01b3);
        }
        format!("{hash:016x}")
    }
}

/// Outbound brokerage execution and account-state port.
pub trait BrokerPort {
    fn get_clock(&self) -> Result<MarketClock, PortError>;
    fn get_account(&self) -> Result<AccountInfo, PortError>;
    fn list_positions(&self) -> Result<Vec<BrokerPosition>, PortError>;
    fn get_asset(&self, symbol: &str) -> Result<AssetInfo, PortError>;
    fn get_calendar(
        &self,
        start_date: &str,
        end_date: &str,
    ) -> Result<Vec<TradingCalendarDay>, PortError>;
    fn get_latest_quote(&self, symbol: &str) -> Result<QuoteSnapshot, PortError>;
    fn list_activities(&self, after_date: &str) -> Result<Vec<CorporateActivity>, PortError>;
    fn get_order_by_client_id(
        &self,
        client_order_id: &str,
    ) -> Result<Option<BrokerOrder>, PortError>;
    fn submit_limit_order(&self, req: &LimitOrderRequest) -> Result<BrokerOrder, PortError>;
    fn get_order(&self, order_id: &str) -> Result<BrokerOrder, PortError>;
    fn list_orders(&self, status: &str, limit: usize) -> Result<Vec<BrokerOrder>, PortError>;
    fn cancel_order(&self, order_id: &str) -> Result<(), PortError>;
}

/// Outbound historical market data port returning true raw unadjusted daily series.
pub trait MarketDataPort {
    fn fetch_daily_series(&self, ticker: &str) -> Result<MarketSeries, PortError>;
}

/// Outbound atomic state and append-only audit persistence port.
pub trait StateStorePort {
    fn load_state(&self) -> Result<Option<PersistedState>, PortError>;
    fn save_state_atomic(&self, state: &PersistedState) -> Result<(), PortError>;
    fn append_audit_entry(&self, entry: &AuditLedgerEntry) -> Result<(), PortError>;
    fn drain_lock_exists(&self) -> Result<bool, PortError>;
}

/// Outbound operator notification port (e.g., redacted Telegram alerts).
pub trait NotifierPort {
    fn notify(&self, level: &str, message: &str) -> Result<(), PortError>;
}
