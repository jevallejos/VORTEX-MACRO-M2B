//! Alpaca Markets REST v2 brokerage adapter with strict endpoint/mode isolation
//! and fractional Limit Day (`qty` + `limit_price`, zero `notional`) enforcement.

use std::fmt;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::application::safety_lock::{validate_alpaca_base_url, RunMode};
use crate::domain::date::IsoDate;
use crate::domain::gap_guard::QuoteSnapshot;
use crate::domain::ptp_guard::validate_no_ptp;
use crate::domain::types::Side;
use crate::ports::{
    AccountInfo, ActivityKind, AssetInfo, BrokerOrder, BrokerPort, BrokerPosition,
    CorporateActivity, LimitOrderRequest, MarketClock, PortError, TradingCalendarDay,
};

/// Default Alpaca Market Data API base URL.
pub const DEFAULT_ALPACA_DATA_BASE_URL: &str = "https://data.alpaca.markets";

/// Alpaca Markets REST API adapter implementing `BrokerPort`.
#[derive(Clone)]
pub struct AlpacaBrokerClient {
    mode: RunMode,
    trading_base_url: String,
    data_base_url: String,
    api_key_id: String,
    api_secret_key: String,
    agent: ureq::Agent,
}

impl fmt::Debug for AlpacaBrokerClient {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("AlpacaBrokerClient")
            .field("mode", &self.mode)
            .field("trading_base_url", &self.trading_base_url)
            .field("data_base_url", &self.data_base_url)
            .field("api_key_id", &"[REDACTED]")
            .field("api_secret_key", &"[REDACTED]")
            .finish()
    }
}

impl AlpacaBrokerClient {
    /// Creates an authenticated Alpaca client after strictly validating `trading_base_url` against `mode`.
    pub fn new(
        mode: RunMode,
        trading_base_url: impl Into<String>,
        data_base_url: impl Into<String>,
        api_key_id: impl Into<String>,
        api_secret_key: impl Into<String>,
    ) -> Result<Self, PortError> {
        let trading = trading_base_url.into().trim().trim_end_matches('/').to_string();
        let data = data_base_url.into().trim().trim_end_matches('/').to_string();
        let key_id = api_key_id.into().trim().to_string();
        let secret = api_secret_key.into().trim().to_string();

        validate_alpaca_base_url(&trading, mode).map_err(|e| PortError::Config {
            message: e.to_string(),
        })?;
        if !data.starts_with("https://") {
            return Err(PortError::Config {
                message: format!("Alpaca data_base_url must use https://, got '{data}'"),
            });
        }
        if key_id.is_empty() || secret.is_empty() {
            return Err(PortError::Config {
                message: "Alpaca API credentials must be non-empty".to_string(),
            });
        }

        let agent = ureq::AgentBuilder::new()
            .timeout_connect(Duration::from_secs(10))
            .timeout_read(Duration::from_secs(20))
            .timeout_write(Duration::from_secs(10))
            .build();

        Ok(Self {
            mode,
            trading_base_url: trading,
            data_base_url: data,
            api_key_id: key_id,
            api_secret_key: secret,
            agent,
        })
    }

    /// Returns the validated trading API base URL.
    #[must_use]
    pub fn trading_base_url(&self) -> &str {
        &self.trading_base_url
    }

    fn get_json(&self, url: &str, context: &str) -> Result<serde_json::Value, PortError> {
        let resp = self
            .agent
            .get(url)
            .set("APCA-API-KEY-ID", &self.api_key_id)
            .set("APCA-API-SECRET-KEY", &self.api_secret_key)
            .set("Accept", "application/json")
            .call();

        parse_ureq_json_response(resp, context)
    }

    fn get_json_optional(&self, url: &str, context: &str) -> Result<Option<serde_json::Value>, PortError> {
        let resp = self
            .agent
            .get(url)
            .set("APCA-API-KEY-ID", &self.api_key_id)
            .set("APCA-API-SECRET-KEY", &self.api_secret_key)
            .set("Accept", "application/json")
            .call();

        match resp {
            Ok(r) => {
                let body = r.into_string().map_err(|e| PortError::Http {
                    context: context.to_string(),
                    status: None,
                    message: e.to_string(),
                })?;
                let parsed = serde_json::from_str(&body).map_err(|e| PortError::Serialization {
                    context: context.to_string(),
                    message: e.to_string(),
                })?;
                Ok(Some(parsed))
            }
            Err(ureq::Error::Status(404, _)) => Ok(None),
            Err(other) => Err(map_ureq_error(other, context)),
        }
    }

    fn post_json(
        &self,
        url: &str,
        payload: &serde_json::Value,
        context: &str,
    ) -> Result<serde_json::Value, PortError> {
        let body_str = serde_json::to_string(payload).map_err(|e| PortError::Serialization {
            context: context.to_string(),
            message: e.to_string(),
        })?;
        let resp = self
            .agent
            .post(url)
            .set("APCA-API-KEY-ID", &self.api_key_id)
            .set("APCA-API-SECRET-KEY", &self.api_secret_key)
            .set("Content-Type", "application/json")
            .set("Accept", "application/json")
            .send_string(&body_str);

        parse_ureq_json_response(resp, context)
    }

    fn delete_req(&self, url: &str, context: &str) -> Result<(), PortError> {
        let resp = self
            .agent
            .delete(url)
            .set("APCA-API-KEY-ID", &self.api_key_id)
            .set("APCA-API-SECRET-KEY", &self.api_secret_key)
            .call();

        match resp {
            Ok(_) => Ok(()),
            Err(e) => Err(map_ureq_error(e, context)),
        }
    }
}

fn parse_ureq_json_response(
    resp: Result<ureq::Response, ureq::Error>,
    context: &str,
) -> Result<serde_json::Value, PortError> {
    match resp {
        Ok(r) => {
            let body = r.into_string().map_err(|e| PortError::Http {
                context: context.to_string(),
                status: None,
                message: e.to_string(),
            })?;
            serde_json::from_str(&body).map_err(|e| PortError::Serialization {
                context: context.to_string(),
                message: e.to_string(),
            })
        }
        Err(e) => Err(map_ureq_error(e, context)),
    }
}

fn map_ureq_error(err: ureq::Error, context: &str) -> PortError {
    match err {
        ureq::Error::Status(code, resp) => {
            let body = resp.into_string().unwrap_or_default();
            if code == 403 || code == 422 {
                let err_code = serde_json::from_str::<serde_json::Value>(&body)
                    .ok()
                    .and_then(|v| {
                        v.get("code")
                            .map(|c| c.to_string().trim_matches('"').to_string())
                    });
                PortError::BrokerRejected {
                    code: err_code,
                    message: format!("HTTP {code} in {context}: {body}"),
                }
            } else {
                PortError::Http {
                    context: context.to_string(),
                    status: Some(code),
                    message: body,
                }
            }
        }
        ureq::Error::Transport(t) => PortError::Http {
            context: context.to_string(),
            status: None,
            message: t.to_string(),
        },
    }
}

fn parse_f64_opt(val: Option<&serde_json::Value>) -> Option<f64> {
    let v = val?;
    if let Some(f) = v.as_f64() {
        return Some(f);
    }
    if let Some(s) = v.as_str() {
        return s.trim().parse::<f64>().ok();
    }
    None
}

fn parse_f64_req(obj: &serde_json::Value, key: &str, context: &str) -> Result<f64, PortError> {
    parse_f64_opt(obj.get(key)).ok_or_else(|| PortError::Serialization {
        context: context.to_string(),
        message: format!("missing or non-numeric field '{key}'"),
    })
}

fn parse_str_field(obj: &serde_json::Value, key: &str) -> String {
    obj.get(key)
        .and_then(serde_json::Value::as_str)
        .unwrap_or("")
        .to_string()
}

fn parse_opt_str_field(obj: &serde_json::Value, key: &str) -> Option<String> {
    obj.get(key)
        .and_then(serde_json::Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string)
}

fn parse_side(s: &str, context: &str) -> Result<Side, PortError> {
    match s.trim().to_ascii_lowercase().as_str() {
        "buy" => Ok(Side::Buy),
        "sell" => Ok(Side::Sell),
        other => Err(PortError::Serialization {
            context: context.to_string(),
            message: format!("unknown order side '{other}'"),
        }),
    }
}

fn parse_broker_order(v: &serde_json::Value, context: &str) -> Result<BrokerOrder, PortError> {
    let side = parse_side(&parse_str_field(v, "side"), context)?;
    Ok(BrokerOrder {
        id: parse_str_field(v, "id"),
        client_order_id: parse_str_field(v, "client_order_id"),
        symbol: parse_str_field(v, "symbol").to_ascii_uppercase(),
        side,
        status: parse_str_field(v, "status"),
        qty_requested: parse_f64_opt(v.get("qty")).unwrap_or(0.0),
        filled_qty: parse_f64_opt(v.get("filled_qty")).unwrap_or(0.0),
        filled_avg_price: parse_f64_opt(v.get("filled_avg_price")),
        limit_price: parse_f64_opt(v.get("limit_price")),
        submitted_at: parse_opt_str_field(v, "submitted_at"),
        filled_at: parse_opt_str_field(v, "filled_at"),
    })
}

/// Pure-std RFC3339 timestamp parser (`"YYYY-MM-DDTHH:MM:SS[.frac](Z|+HH:MM|-HH:MM)"`) -> Unix seconds.
fn parse_rfc3339_to_unix_secs(ts: &str) -> Result<i64, PortError> {
    let s = ts.trim();
    if !s.is_ascii() || s.len() < 20 {
        return Err(PortError::Serialization {
            context: "parse_rfc3339".to_string(),
            message: format!("invalid or short ASCII timestamp: '{s}'"),
        });
    }
    let iso = IsoDate::parse(&s[0..10])?;
    let sep = s.as_bytes()[10];
    if sep != b'T' && sep != b't' && sep != b' ' {
        return Err(PortError::Serialization {
            context: "parse_rfc3339".to_string(),
            message: format!("missing 'T' separator in '{s}'"),
        });
    }
    let hh: i64 = s[11..13].parse().map_err(|_| PortError::Serialization {
        context: "parse_rfc3339".to_string(),
        message: format!("invalid hour in '{s}'"),
    })?;
    let mm: i64 = s[14..16].parse().map_err(|_| PortError::Serialization {
        context: "parse_rfc3339".to_string(),
        message: format!("invalid minute in '{s}'"),
    })?;
    let ss: i64 = s[17..19].parse().map_err(|_| PortError::Serialization {
        context: "parse_rfc3339".to_string(),
        message: format!("invalid second in '{s}'"),
    })?;

    let mut tz_part = &s[19..];
    if let Some(after_dot) = tz_part.strip_prefix('.') {
        let non_digit = after_dot
            .find(|c: char| !c.is_ascii_digit())
            .unwrap_or(after_dot.len());
        tz_part = &after_dot[non_digit..];
    }

    let tz_offset_secs: i64 = if tz_part.eq_ignore_ascii_case("Z") {
        0
    } else if tz_part.len() == 6
        && (tz_part.starts_with('+') || tz_part.starts_with('-'))
        && tz_part.as_bytes()[3] == b':'
    {
        let sign: i64 = if tz_part.starts_with('-') { -1 } else { 1 };
        let th: i64 = tz_part[1..3].parse().map_err(|_| PortError::Serialization {
            context: "parse_rfc3339".to_string(),
            message: format!("invalid tz hour in '{s}'"),
        })?;
        let tm: i64 = tz_part[4..6].parse().map_err(|_| PortError::Serialization {
            context: "parse_rfc3339".to_string(),
            message: format!("invalid tz minute in '{s}'"),
        })?;
        sign * (th * 3_600 + tm * 60)
    } else {
        return Err(PortError::Serialization {
            context: "parse_rfc3339".to_string(),
            message: format!("unsupported timezone suffix '{tz_part}' in '{s}'"),
        });
    };

    Ok(iso.days_since_unix_epoch() * 86_400 + hh * 3_600 + mm * 60 + ss - tz_offset_secs)
}

impl BrokerPort for AlpacaBrokerClient {
    fn get_clock(&self) -> Result<MarketClock, PortError> {
        let url = format!("{}/v2/clock", self.trading_base_url);
        let v = self.get_json(&url, "Alpaca::get_clock")?;
        let is_open = v
            .get("is_open")
            .and_then(serde_json::Value::as_bool)
            .ok_or_else(|| PortError::Serialization {
                context: "Alpaca::get_clock".to_string(),
                message: "missing or non-boolean field 'is_open'".to_string(),
            })?;
        Ok(MarketClock {
            is_open,
            timestamp_utc: parse_str_field(&v, "timestamp"),
            next_open_utc: parse_str_field(&v, "next_open"),
            next_close_utc: parse_str_field(&v, "next_close"),
        })
    }

    fn get_account(&self) -> Result<AccountInfo, PortError> {
        let url = format!("{}/v2/account", self.trading_base_url);
        let v = self.get_json(&url, "Alpaca::get_account")?;
        let cash_usd = parse_f64_req(&v, "cash", "Alpaca::get_account")?;
        let non_marginable_buying_power_usd = parse_f64_req(
            &v,
            "non_marginable_buying_power",
            "Alpaca::get_account",
        )?;
        // Strict Cash 0x isolation: NEVER read leveraged `buying_power` (2x/4x margin).
        let cash_0x_bp_usd = cash_usd.min(non_marginable_buying_power_usd).max(0.0);
        Ok(AccountInfo {
            account_id: parse_str_field(&v, "id"),
            status: parse_str_field(&v, "status"),
            currency: parse_str_field(&v, "currency"),
            cash_usd,
            equity_usd: parse_f64_req(&v, "equity", "Alpaca::get_account")?,
            buying_power_usd: cash_0x_bp_usd,
            pattern_day_trader: v
                .get("pattern_day_trader")
                .and_then(serde_json::Value::as_bool)
                .unwrap_or(false),
            trading_blocked: v
                .get("trading_blocked")
                .and_then(serde_json::Value::as_bool)
                .unwrap_or(false),
            account_blocked: v
                .get("account_blocked")
                .and_then(serde_json::Value::as_bool)
                .unwrap_or(false),
            non_marginable_buying_power_usd,
        })
    }

    fn list_positions(&self) -> Result<Vec<BrokerPosition>, PortError> {
        let url = format!("{}/v2/positions", self.trading_base_url);
        let v = self.get_json(&url, "Alpaca::list_positions")?;
        let arr = v.as_array().ok_or_else(|| PortError::Serialization {
            context: "Alpaca::list_positions".to_string(),
            message: "expected JSON array".to_string(),
        })?;
        let mut out = Vec::with_capacity(arr.len());
        for item in arr {
            out.push(BrokerPosition {
                symbol: parse_str_field(item, "symbol").to_ascii_uppercase(),
                qty: parse_f64_req(item, "qty", "Alpaca::list_positions")?,
                market_value_usd: parse_f64_opt(item.get("market_value")).unwrap_or(0.0),
                cost_basis_usd: parse_f64_opt(item.get("cost_basis")).unwrap_or(0.0),
                current_price_usd: parse_f64_opt(item.get("current_price")).unwrap_or(0.0),
            });
        }
        Ok(out)
    }

    fn get_asset(&self, symbol: &str) -> Result<AssetInfo, PortError> {
        validate_no_ptp(symbol)?;
        let sym = symbol.trim().to_ascii_uppercase();
        let url = format!("{}/v2/assets/{sym}", self.trading_base_url);
        let v = self.get_json(&url, "Alpaca::get_asset")?;
        Ok(AssetInfo {
            symbol: parse_str_field(&v, "symbol").to_ascii_uppercase(),
            tradable: v
                .get("tradable")
                .and_then(serde_json::Value::as_bool)
                .unwrap_or(false),
            fractionable: v
                .get("fractionable")
                .and_then(serde_json::Value::as_bool)
                .unwrap_or(false),
            status: parse_str_field(&v, "status"),
        })
    }

    fn get_calendar(
        &self,
        start_date: &str,
        end_date: &str,
    ) -> Result<Vec<TradingCalendarDay>, PortError> {
        let url = format!(
            "{}/v2/calendar?start={start_date}&end={end_date}",
            self.trading_base_url
        );
        let v = self.get_json(&url, "Alpaca::get_calendar")?;
        let arr = v.as_array().ok_or_else(|| PortError::Serialization {
            context: "Alpaca::get_calendar".to_string(),
            message: "expected JSON array".to_string(),
        })?;
        let mut out = Vec::with_capacity(arr.len());
        for item in arr {
            out.push(TradingCalendarDay {
                date: parse_str_field(item, "date"),
                open: parse_str_field(item, "open"),
                close: parse_str_field(item, "close"),
            });
        }
        Ok(out)
    }

    fn get_latest_quote(&self, symbol: &str) -> Result<QuoteSnapshot, PortError> {
        validate_no_ptp(symbol)?;
        let sym = symbol.trim().to_ascii_uppercase();
        let url = format!("{}/v2/stocks/{sym}/snapshot?feed=iex", self.data_base_url);
        let v = self.get_json(&url, "Alpaca::get_latest_quote")?;

        let latest_q = v.get("latestQuote").ok_or_else(|| PortError::DataIntegrity {
            symbol: sym.clone(),
            message: "missing latestQuote in Alpaca snapshot".to_string(),
        })?;
        let bid = parse_f64_req(latest_q, "bp", "Alpaca::get_latest_quote")?;
        let ask = parse_f64_req(latest_q, "ap", "Alpaca::get_latest_quote")?;
        let last_trade = v
            .get("latestTrade")
            .and_then(|t| parse_f64_opt(t.get("p")))
            .unwrap_or(0.5 * (bid + ask));

        let q_ts_str = parse_str_field(latest_q, "t");
        let quote_unix = parse_rfc3339_to_unix_secs(&q_ts_str)?;
        let now_unix = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(quote_unix, |d| i64::try_from(d.as_secs()).unwrap_or(quote_unix));
        let raw_age = now_unix.saturating_sub(quote_unix);
        // Absorb up to 5s minor NTP clock skew; preserve large negative skew as invalid
        let quote_age_secs = if (-5..0).contains(&raw_age) { 0 } else { raw_age };

        Ok(QuoteSnapshot {
            symbol: sym,
            bid,
            ask,
            last_trade,
            quote_age_secs,
        })
    }

    fn list_activities(&self, after_date: &str) -> Result<Vec<CorporateActivity>, PortError> {
        let url = format!(
            "{}/v2/account/activities?after={after_date}&direction=asc",
            self.trading_base_url
        );
        let v = self.get_json(&url, "Alpaca::list_activities")?;
        let arr = v.as_array().ok_or_else(|| PortError::Serialization {
            context: "Alpaca::list_activities".to_string(),
            message: "expected JSON array".to_string(),
        })?;
        let mut out = Vec::with_capacity(arr.len());
        for item in arr {
            let act_type = parse_str_field(item, "activity_type").to_ascii_uppercase();
            let kind = match act_type.as_str() {
                "DIV" | "DIVCGL" | "DIVCGS" | "DIVROC" => ActivityKind::Dividend,
                "DIVNRA" | "DIVFT" | "DIVTW" => ActivityKind::DividendTax,
                "SPLIT" => ActivityKind::Split,
                "FEE" => ActivityKind::Fee,
                _ => ActivityKind::Other,
            };
            let sym_str = parse_str_field(item, "symbol");
            out.push(CorporateActivity {
                id: parse_str_field(item, "id"),
                date: parse_str_field(item, "date"),
                symbol: if sym_str.is_empty() {
                    None
                } else {
                    Some(sym_str.to_ascii_uppercase())
                },
                kind,
                net_amount_usd: parse_f64_opt(item.get("net_amount")).unwrap_or(0.0),
                qty: parse_f64_opt(item.get("qty")),
                description: parse_str_field(item, "description"),
            });
        }
        Ok(out)
    }

    fn get_order_by_client_id(
        &self,
        client_order_id: &str,
    ) -> Result<Option<BrokerOrder>, PortError> {
        let url = format!(
            "{}/v2/orders:by_client_order_id?client_order_id={client_order_id}",
            self.trading_base_url
        );
        let Some(v) = self.get_json_optional(&url, "Alpaca::get_order_by_client_id")? else {
            return Ok(None);
        };
        Ok(Some(parse_broker_order(&v, "Alpaca::get_order_by_client_id")?))
    }

    fn submit_limit_order(&self, req: &LimitOrderRequest) -> Result<BrokerOrder, PortError> {
        validate_no_ptp(&req.symbol)?;
        let payload = req.to_alpaca_json_value()?;
        let url = format!("{}/v2/orders", self.trading_base_url);
        let v = self.post_json(&url, &payload, "Alpaca::submit_limit_order")?;
        parse_broker_order(&v, "Alpaca::submit_limit_order")
    }

    fn get_order(&self, order_id: &str) -> Result<BrokerOrder, PortError> {
        let url = format!("{}/v2/orders/{order_id}", self.trading_base_url);
        let v = self.get_json(&url, "Alpaca::get_order")?;
        parse_broker_order(&v, "Alpaca::get_order")
    }

    fn list_orders(&self, status: &str, limit: usize) -> Result<Vec<BrokerOrder>, PortError> {
        let status_clean = status.trim();
        let url = format!(
            "{}/v2/orders?status={status_clean}&limit={limit}&direction=asc",
            self.trading_base_url
        );
        let v = self.get_json(&url, "Alpaca::list_orders")?;
        let arr = v.as_array().ok_or_else(|| PortError::Serialization {
            context: "Alpaca::list_orders".to_string(),
            message: "expected JSON array".to_string(),
        })?;
        let mut out = Vec::with_capacity(arr.len());
        for item in arr {
            out.push(parse_broker_order(item, "Alpaca::list_orders")?);
        }
        Ok(out)
    }

    fn cancel_order(&self, order_id: &str) -> Result<(), PortError> {
        let url = format!("{}/v2/orders/{order_id}", self.trading_base_url);
        self.delete_req(&url, "Alpaca::cancel_order")
    }
}
