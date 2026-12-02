//! Deterministic in-memory test doubles for `BrokerPort`, `MarketDataPort`,
//! `StateStorePort`, and `NotifierPort`.

use std::collections::BTreeMap;
use std::sync::Mutex;

use crate::domain::gap_guard::QuoteSnapshot;
use crate::domain::ledger::to_1e8_round_half_even;
use crate::domain::ptp_guard::validate_no_ptp;
use crate::domain::types::{Side, SCALE_1E8};
use crate::ports::{
    AccountInfo, AssetInfo, AuditLedgerEntry, BrokerOrder, BrokerPort, BrokerPosition,
    CorporateActivity, LimitOrderRequest, MarketClock, MarketDataPort, MarketSeries, NotifierPort,
    PersistedState, PortError, StateStorePort, TradingCalendarDay,
};

#[derive(Debug)]
struct MockBrokerInner {
    clock: MarketClock,
    account: AccountInfo,
    positions: BTreeMap<String, BrokerPosition>,
    assets: BTreeMap<String, AssetInfo>,
    calendar: Vec<TradingCalendarDay>,
    quotes: BTreeMap<String, QuoteSnapshot>,
    activities: Vec<CorporateActivity>,
    orders_by_id: BTreeMap<String, BrokerOrder>,
    orders_by_client_id: BTreeMap<String, String>,
    order_insertion_order: Vec<String>,
    submitted_requests: Vec<LimitOrderRequest>,
    submitted_raw_json: Vec<serde_json::Value>,
    reject_next_order: Option<String>,
    auto_fill: bool,
    fill_after_polls: Option<usize>,
    poll_counts: BTreeMap<String, usize>,
    open_buy_holds: BTreeMap<String, f64>,
    next_order_seq: u64,
}

/// Configurable thread-safe in-memory `BrokerPort` test double.
#[derive(Debug)]
pub struct MockBroker {
    inner: Mutex<MockBrokerInner>,
}

impl MockBroker {
    /// Creates a healthy active Paper mock broker funded with `cash_usd`
    /// and all standard Phase 1A/1B universe ETFs marked tradable + fractionable.
    #[must_use]
    pub fn new_default_paper(cash_usd: f64) -> Self {
        let mut assets = BTreeMap::new();
        for sym in ["VOO", "SPY", "TLT", "GLDM", "GLD", "IBIT", "SGOV", "BIL"] {
            assets.insert(
                sym.to_string(),
                AssetInfo {
                    symbol: sym.to_string(),
                    tradable: true,
                    fractionable: true,
                    status: "active".to_string(),
                },
            );
        }

        let inner = MockBrokerInner {
            clock: MarketClock {
                is_open: true,
                timestamp_utc: "2026-04-01T13:31:00Z".to_string(),
                next_open_utc: "2026-04-02T13:30:00Z".to_string(),
                next_close_utc: "2026-04-01T20:00:00Z".to_string(),
            },
            account: AccountInfo {
                account_id: "MOCK-PAPER-001".to_string(),
                status: "ACTIVE".to_string(),
                currency: "USD".to_string(),
                cash_usd,
                equity_usd: cash_usd,
                buying_power_usd: cash_usd,
                pattern_day_trader: false,
                trading_blocked: false,
                account_blocked: false,
                non_marginable_buying_power_usd: cash_usd,
            },
            positions: BTreeMap::new(),
            assets,
            calendar: Vec::new(),
            quotes: BTreeMap::new(),
            activities: Vec::new(),
            orders_by_id: BTreeMap::new(),
            orders_by_client_id: BTreeMap::new(),
            order_insertion_order: Vec::new(),
            submitted_requests: Vec::new(),
            submitted_raw_json: Vec::new(),
            reject_next_order: None,
            auto_fill: true,
            fill_after_polls: None,
            poll_counts: BTreeMap::new(),
            open_buy_holds: BTreeMap::new(),
            next_order_seq: 1,
        };
        Self {
            inner: Mutex::new(inner),
        }
    }

    fn lock_err(context: &str) -> PortError {
        PortError::Io {
            context: context.to_string(),
            message: "mock broker mutex poisoned".to_string(),
        }
    }

    pub fn set_clock(&self, clock: MarketClock) -> Result<(), PortError> {
        let mut g = self.inner.lock().map_err(|_| Self::lock_err("set_clock"))?;
        g.clock = clock;
        Ok(())
    }

    pub fn set_account(&self, account: AccountInfo) -> Result<(), PortError> {
        let mut g = self.inner.lock().map_err(|_| Self::lock_err("set_account"))?;
        g.account = account;
        Ok(())
    }

    pub fn set_position(&self, pos: BrokerPosition) -> Result<(), PortError> {
        let mut g = self.inner.lock().map_err(|_| Self::lock_err("set_position"))?;
        g.positions.insert(pos.symbol.to_ascii_uppercase(), pos);
        Ok(())
    }

    pub fn set_asset(&self, asset: AssetInfo) -> Result<(), PortError> {
        let mut g = self.inner.lock().map_err(|_| Self::lock_err("set_asset"))?;
        g.assets.insert(asset.symbol.to_ascii_uppercase(), asset);
        Ok(())
    }

    pub fn set_calendar(&self, calendar: Vec<TradingCalendarDay>) -> Result<(), PortError> {
        let mut g = self.inner.lock().map_err(|_| Self::lock_err("set_calendar"))?;
        g.calendar = calendar;
        Ok(())
    }

    pub fn set_quote(&self, quote: QuoteSnapshot) -> Result<(), PortError> {
        let mut g = self.inner.lock().map_err(|_| Self::lock_err("set_quote"))?;
        g.quotes.insert(quote.symbol.to_ascii_uppercase(), quote);
        Ok(())
    }

    pub fn set_activities(&self, activities: Vec<CorporateActivity>) -> Result<(), PortError> {
        let mut g = self.inner.lock().map_err(|_| Self::lock_err("set_activities"))?;
        g.activities = activities;
        Ok(())
    }

    pub fn set_auto_fill(&self, auto_fill: bool) -> Result<(), PortError> {
        let mut g = self.inner.lock().map_err(|_| Self::lock_err("set_auto_fill"))?;
        g.auto_fill = auto_fill;
        Ok(())
    }

    pub fn set_fill_after_polls(&self, polls: Option<usize>) -> Result<(), PortError> {
        let mut g = self
            .inner
            .lock()
            .map_err(|_| Self::lock_err("set_fill_after_polls"))?;
        g.fill_after_polls = polls;
        Ok(())
    }

    pub fn fill_open_order(
        &self,
        client_order_id: &str,
        fill_price_override: Option<f64>,
    ) -> Result<BrokerOrder, PortError> {
        let mut g = self
            .inner
            .lock()
            .map_err(|_| Self::lock_err("fill_open_order"))?;
        let oid = g
            .orders_by_client_id
            .get(client_order_id)
            .cloned()
            .ok_or_else(|| PortError::BrokerRejected {
                code: Some("ORDER_NOT_FOUND".to_string()),
                message: format!("mock order with client_order_id '{client_order_id}' not found"),
            })?;
        apply_mock_fill(&mut g, &oid, fill_price_override)
    }

    pub fn seed_order(&self, order: BrokerOrder) -> Result<(), PortError> {
        let mut g = self.inner.lock().map_err(|_| Self::lock_err("seed_order"))?;
        if !order.client_order_id.is_empty() {
            g.orders_by_client_id
                .insert(order.client_order_id.clone(), order.id.clone());
        }
        if !g.orders_by_id.contains_key(&order.id) {
            g.order_insertion_order.push(order.id.clone());
        }
        g.orders_by_id.insert(order.id.clone(), order);
        Ok(())
    }

    pub fn reject_next_order(&self, reason: impl Into<String>) -> Result<(), PortError> {
        let mut g = self
            .inner
            .lock()
            .map_err(|_| Self::lock_err("reject_next_order"))?;
        g.reject_next_order = Some(reason.into());
        Ok(())
    }

    pub fn submitted_requests(&self) -> Result<Vec<LimitOrderRequest>, PortError> {
        let g = self
            .inner
            .lock()
            .map_err(|_| Self::lock_err("submitted_requests"))?;
        Ok(g.submitted_requests.clone())
    }

    pub fn submitted_raw_json(&self) -> Result<Vec<serde_json::Value>, PortError> {
        let g = self
            .inner
            .lock()
            .map_err(|_| Self::lock_err("submitted_raw_json"))?;
        Ok(g.submitted_raw_json.clone())
    }
}

impl BrokerPort for MockBroker {
    fn get_clock(&self) -> Result<MarketClock, PortError> {
        let g = self.inner.lock().map_err(|_| Self::lock_err("get_clock"))?;
        Ok(g.clock.clone())
    }

    fn get_account(&self) -> Result<AccountInfo, PortError> {
        let g = self.inner.lock().map_err(|_| Self::lock_err("get_account"))?;
        Ok(g.account.clone())
    }

    fn list_positions(&self) -> Result<Vec<BrokerPosition>, PortError> {
        let g = self
            .inner
            .lock()
            .map_err(|_| Self::lock_err("list_positions"))?;
        Ok(g.positions.values().cloned().collect())
    }

    fn get_asset(&self, symbol: &str) -> Result<AssetInfo, PortError> {
        validate_no_ptp(symbol)?;
        let sym = symbol.trim().to_ascii_uppercase();
        let g = self.inner.lock().map_err(|_| Self::lock_err("get_asset"))?;
        g.assets
            .get(&sym)
            .cloned()
            .ok_or_else(|| PortError::BrokerRejected {
                code: Some("ASSET_NOT_FOUND".to_string()),
                message: format!("mock asset '{sym}' not registered"),
            })
    }

    fn get_calendar(
        &self,
        start_date: &str,
        end_date: &str,
    ) -> Result<Vec<TradingCalendarDay>, PortError> {
        let g = self.inner.lock().map_err(|_| Self::lock_err("get_calendar"))?;
        Ok(g.calendar
            .iter()
            .filter(|d| d.date.as_str() >= start_date && d.date.as_str() <= end_date)
            .cloned()
            .collect())
    }

    fn get_latest_quote(&self, symbol: &str) -> Result<QuoteSnapshot, PortError> {
        validate_no_ptp(symbol)?;
        let sym = symbol.trim().to_ascii_uppercase();
        let g = self
            .inner
            .lock()
            .map_err(|_| Self::lock_err("get_latest_quote"))?;
        g.quotes
            .get(&sym)
            .cloned()
            .ok_or_else(|| PortError::DataIntegrity {
                symbol: sym.clone(),
                message: format!("mock quote missing for {sym}"),
            })
    }

    fn list_activities(&self, after_date: &str) -> Result<Vec<CorporateActivity>, PortError> {
        let g = self
            .inner
            .lock()
            .map_err(|_| Self::lock_err("list_activities"))?;
        Ok(g.activities
            .iter()
            .filter(|a| a.date.as_str() >= after_date)
            .cloned()
            .collect())
    }

    fn get_order_by_client_id(
        &self,
        client_order_id: &str,
    ) -> Result<Option<BrokerOrder>, PortError> {
        let mut g = self
            .inner
            .lock()
            .map_err(|_| Self::lock_err("get_order_by_client_id"))?;
        let Some(oid) = g.orders_by_client_id.get(client_order_id).cloned() else {
            return Ok(None);
        };
        let is_open = g
            .orders_by_id
            .get(&oid)
            .is_some_and(|ord| is_mock_open_status(&ord.status));
        if is_open {
            if let Some(target_polls) = g.fill_after_polls {
                let count = g
                    .poll_counts
                    .entry(client_order_id.to_string())
                    .or_insert(0);
                *count += 1;
                if *count >= target_polls.max(1) {
                    let filled = apply_mock_fill(&mut g, &oid, None)?;
                    return Ok(Some(filled));
                }
            }
        }
        Ok(g.orders_by_id.get(&oid).cloned())
    }

    fn submit_limit_order(&self, req: &LimitOrderRequest) -> Result<BrokerOrder, PortError> {
        validate_no_ptp(&req.symbol)?;
        let raw_json = req.to_alpaca_json_value()?;
        let qty: f64 = req
            .qty_str
            .parse()
            .map_err(|_| PortError::Config {
                message: format!("invalid qty_str '{}'", req.qty_str),
            })?;
        let limit_px: f64 = req
            .limit_price_str
            .parse()
            .map_err(|_| PortError::Config {
                message: format!("invalid limit_price_str '{}'", req.limit_price_str),
            })?;

        let mut g = self
            .inner
            .lock()
            .map_err(|_| Self::lock_err("submit_limit_order"))?;

        if let Some(reason) = g.reject_next_order.take() {
            return Err(PortError::BrokerRejected {
                code: Some("MOCK_REJECT".to_string()),
                message: reason,
            });
        }
        if g.orders_by_client_id.contains_key(&req.client_order_id) {
            return Err(PortError::BrokerRejected {
                code: Some("DUPLICATE_CLIENT_ORDER_ID".to_string()),
                message: format!("duplicate client_order_id '{}'", req.client_order_id),
            });
        }

        // Strict Alpaca Cash 0x buying-power validation on BUY Limit orders:
        // Rejects whenever qty * limit_price > min(cash, non_marginable_buying_power).
        if req.side == Side::Buy {
            let cash_available_1e8 = g.account.cash_0x_buying_power_1e8()?;
            let qty_1e8 = to_1e8_round_half_even(qty)?;
            let limit_px_1e8 = to_1e8_round_half_even(limit_px)?;
            let required_scaled = qty_1e8.checked_mul(limit_px_1e8).ok_or_else(|| {
                PortError::Broker("order notional overflow".to_string())
            })?;
            let avail_scaled = cash_available_1e8.checked_mul(SCALE_1E8).ok_or_else(|| {
                PortError::Broker("available cash overflow".to_string())
            })?;
            if required_scaled > avail_scaled {
                return Err(PortError::Broker(format!(
                    "insufficient buying power: required={:.6} > cash_available={:.6}",
                    qty * limit_px,
                    (cash_available_1e8 as f64) / (SCALE_1E8 as f64)
                )));
            }
        }

        let seq = g.next_order_seq;
        g.next_order_seq += 1;
        let order_id = format!("MOCK-ORD-{seq:06}");
        let sym = req.symbol.trim().to_ascii_uppercase();
        let auto_fill = g.auto_fill;
        let submitted_ts = g.clock.timestamp_utc.clone();

        let order = BrokerOrder {
            id: order_id.clone(),
            client_order_id: req.client_order_id.clone(),
            symbol: sym,
            side: req.side,
            status: "new".to_string(),
            qty_requested: qty,
            filled_qty: 0.0,
            filled_avg_price: None,
            limit_price: Some(limit_px),
            submitted_at: Some(submitted_ts),
            filled_at: None,
        };

        g.submitted_requests.push(req.clone());
        g.submitted_raw_json.push(raw_json);
        g.orders_by_client_id
            .insert(req.client_order_id.clone(), order_id.clone());
        g.order_insertion_order.push(order_id.clone());
        g.orders_by_id.insert(order_id.clone(), order.clone());

        if auto_fill {
            apply_mock_fill(&mut g, &order_id, None)
        } else {
            if req.side == Side::Buy {
                let limit_hold = qty * limit_px;
                g.account.non_marginable_buying_power_usd =
                    (g.account.non_marginable_buying_power_usd - limit_hold).max(0.0);
                g.open_buy_holds.insert(order_id, limit_hold);
            }
            Ok(order)
        }
    }

    fn get_order(&self, order_id: &str) -> Result<BrokerOrder, PortError> {
        let g = self.inner.lock().map_err(|_| Self::lock_err("get_order"))?;
        g.orders_by_id
            .get(order_id)
            .cloned()
            .ok_or_else(|| PortError::BrokerRejected {
                code: Some("ORDER_NOT_FOUND".to_string()),
                message: format!("mock order '{order_id}' not found"),
            })
    }

    fn list_orders(&self, status: &str, limit: usize) -> Result<Vec<BrokerOrder>, PortError> {
        let g = self.inner.lock().map_err(|_| Self::lock_err("list_orders"))?;
        let status_filter = status.trim().to_ascii_lowercase();
        let mut out = Vec::new();
        for oid in &g.order_insertion_order {
            let Some(ord) = g.orders_by_id.get(oid) else {
                continue;
            };
            let matches = match status_filter.as_str() {
                "" | "all" => true,
                "open" => is_mock_open_status(&ord.status),
                "closed" => is_mock_closed_status(&ord.status),
                other => ord.status.trim().eq_ignore_ascii_case(other),
            };
            if matches {
                out.push(ord.clone());
                if out.len() >= limit {
                    break;
                }
            }
        }
        Ok(out)
    }

    fn cancel_order(&self, order_id: &str) -> Result<(), PortError> {
        let mut g = self.inner.lock().map_err(|_| Self::lock_err("cancel_order"))?;
        if let Some(hold) = g.open_buy_holds.remove(order_id) {
            g.account.non_marginable_buying_power_usd += hold;
        }
        let ord = g
            .orders_by_id
            .get_mut(order_id)
            .ok_or_else(|| PortError::BrokerRejected {
                code: Some("ORDER_NOT_FOUND".to_string()),
                message: format!("mock order '{order_id}' not found"),
            })?;
        ord.status = "canceled".to_string();
        Ok(())
    }
}

fn is_mock_open_status(status: &str) -> bool {
    matches!(
        status.trim().to_ascii_lowercase().as_str(),
        "new" | "accepted" | "pending_new" | "accepted_for_bidding" | "partially_filled"
    )
}

fn is_mock_closed_status(status: &str) -> bool {
    matches!(
        status.trim().to_ascii_lowercase().as_str(),
        "filled" | "canceled" | "cancelled" | "expired" | "rejected" | "replaced" | "done_for_day"
    )
}

fn apply_mock_fill(
    g: &mut MockBrokerInner,
    order_id: &str,
    fill_price_override: Option<f64>,
) -> Result<BrokerOrder, PortError> {
    let order = g
        .orders_by_id
        .get(order_id)
        .cloned()
        .ok_or_else(|| PortError::BrokerRejected {
            code: Some("ORDER_NOT_FOUND".to_string()),
            message: format!("mock order '{order_id}' not found"),
        })?;

    if order.status.trim().eq_ignore_ascii_case("filled") {
        return Ok(order);
    }

    let qty = order.qty_requested;
    let sym = order.symbol.clone();
    let side = order.side;
    let limit_px = order.limit_price.unwrap_or(0.0);
    let fill_px = match fill_price_override {
        Some(px) => px,
        None => match g.quotes.get(&sym) {
            Some(q) => match side {
                Side::Buy => {
                    if limit_px > 0.0 {
                        q.ask.min(limit_px)
                    } else {
                        q.ask
                    }
                }
                Side::Sell => {
                    if limit_px > 0.0 {
                        q.bid.max(limit_px)
                    } else {
                        q.bid
                    }
                }
            },
            None => limit_px,
        },
    };

    if let Some(hold) = g.open_buy_holds.remove(order_id) {
        g.account.non_marginable_buying_power_usd += hold;
    }

    let notional = qty * fill_px;
    match side {
        Side::Buy => {
            g.account.cash_usd -= notional;
            g.account.non_marginable_buying_power_usd =
                (g.account.non_marginable_buying_power_usd - notional).max(0.0);
            g.account.buying_power_usd = (g.account.buying_power_usd - notional).max(0.0);
            let pos = g.positions.entry(sym.clone()).or_insert(BrokerPosition {
                symbol: sym,
                qty: 0.0,
                market_value_usd: 0.0,
                cost_basis_usd: 0.0,
                current_price_usd: fill_px,
            });
            pos.qty += qty;
            pos.cost_basis_usd += notional;
            pos.current_price_usd = fill_px;
            pos.market_value_usd = pos.qty * fill_px;
        }
        Side::Sell => {
            g.account.cash_usd += notional;
            g.account.non_marginable_buying_power_usd += notional;
            g.account.buying_power_usd += notional;
            if let Some(pos) = g.positions.get_mut(&sym) {
                let frac = if pos.qty > 0.0 {
                    (qty / pos.qty).clamp(0.0, 1.0)
                } else {
                    1.0
                };
                pos.cost_basis_usd *= 1.0 - frac;
                pos.qty = (pos.qty - qty).max(0.0);
                pos.current_price_usd = fill_px;
                pos.market_value_usd = pos.qty * fill_px;
            }
        }
    }

    let filled_ts = g.clock.timestamp_utc.clone();
    let stored = g
        .orders_by_id
        .get_mut(order_id)
        .ok_or_else(|| PortError::BrokerRejected {
            code: Some("ORDER_NOT_FOUND".to_string()),
            message: format!("mock order '{order_id}' not found"),
        })?;
    stored.status = "filled".to_string();
    stored.filled_qty = qty;
    stored.filled_avg_price = Some(fill_px);
    stored.filled_at = Some(filled_ts);
    Ok(stored.clone())
}

/// Deterministic in-memory `MarketDataPort` test double.
#[derive(Debug, Default, Clone)]
pub struct MockMarketData {
    series: BTreeMap<String, MarketSeries>,
}

impl MockMarketData {
    #[must_use]
    pub fn new() -> Self {
        Self {
            series: BTreeMap::new(),
        }
    }

    pub fn insert(&mut self, series: MarketSeries) {
        self.series
            .insert(series.ticker.trim().to_ascii_uppercase(), series);
    }
}

impl MarketDataPort for MockMarketData {
    fn fetch_daily_series(&self, ticker: &str) -> Result<MarketSeries, PortError> {
        validate_no_ptp(ticker)?;
        let key = ticker.trim().to_ascii_uppercase();
        self.series
            .get(&key)
            .cloned()
            .ok_or_else(|| PortError::DataIntegrity {
                symbol: key,
                message: "series not loaded in MockMarketData".to_string(),
            })
    }
}

/// Thread-safe in-memory `StateStorePort` test double.
#[derive(Debug, Default)]
pub struct InMemoryStateStore {
    state: Mutex<Option<PersistedState>>,
    audits: Mutex<Vec<AuditLedgerEntry>>,
    drain_lock: Mutex<bool>,
}

impl InMemoryStateStore {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    #[must_use]
    pub fn with_state(state: PersistedState) -> Self {
        Self {
            state: Mutex::new(Some(state)),
            audits: Mutex::new(Vec::new()),
            drain_lock: Mutex::new(false),
        }
    }

    pub fn set_drain_lock(&self, active: bool) -> Result<(), PortError> {
        let mut g = self.drain_lock.lock().map_err(|_| PortError::Io {
            context: "InMemoryStateStore::set_drain_lock".to_string(),
            message: "mutex poisoned".to_string(),
        })?;
        *g = active;
        Ok(())
    }

    pub fn audit_entries(&self) -> Result<Vec<AuditLedgerEntry>, PortError> {
        let g = self.audits.lock().map_err(|_| PortError::Io {
            context: "InMemoryStateStore::audit_entries".to_string(),
            message: "mutex poisoned".to_string(),
        })?;
        Ok(g.clone())
    }
}

impl StateStorePort for InMemoryStateStore {
    fn load_state(&self) -> Result<Option<PersistedState>, PortError> {
        let g = self.state.lock().map_err(|_| PortError::Io {
            context: "InMemoryStateStore::load_state".to_string(),
            message: "mutex poisoned".to_string(),
        })?;
        Ok(g.clone())
    }

    fn save_state_atomic(&self, state: &PersistedState) -> Result<(), PortError> {
        let mut g = self.state.lock().map_err(|_| PortError::Io {
            context: "InMemoryStateStore::save_state_atomic".to_string(),
            message: "mutex poisoned".to_string(),
        })?;
        *g = Some(state.clone());
        Ok(())
    }

    fn append_audit_entry(&self, entry: &AuditLedgerEntry) -> Result<(), PortError> {
        let mut g = self.audits.lock().map_err(|_| PortError::Io {
            context: "InMemoryStateStore::append_audit_entry".to_string(),
            message: "mutex poisoned".to_string(),
        })?;
        g.push(entry.clone());
        Ok(())
    }

    fn drain_lock_exists(&self) -> Result<bool, PortError> {
        let g = self.drain_lock.lock().map_err(|_| PortError::Io {
            context: "InMemoryStateStore::drain_lock_exists".to_string(),
            message: "mutex poisoned".to_string(),
        })?;
        Ok(*g)
    }
}

/// Thread-safe in-memory `NotifierPort` test double recording every emitted alert.
#[derive(Debug, Default)]
pub struct RecordingNotifier {
    messages: Mutex<Vec<(String, String)>>,
}

impl RecordingNotifier {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    pub fn messages(&self) -> Result<Vec<(String, String)>, PortError> {
        let g = self.messages.lock().map_err(|_| PortError::Io {
            context: "RecordingNotifier::messages".to_string(),
            message: "mutex poisoned".to_string(),
        })?;
        Ok(g.clone())
    }
}

impl NotifierPort for RecordingNotifier {
    fn notify(&self, level: &str, message: &str) -> Result<(), PortError> {
        let mut g = self.messages.lock().map_err(|_| PortError::Io {
            context: "RecordingNotifier::notify".to_string(),
            message: "mutex poisoned".to_string(),
        })?;
        g.push((level.to_string(), message.to_string()));
        Ok(())
    }
}
