//! Alpaca Market Data API v2/v1 historical SIP adapter (`adjustment=raw`, `feed=sip`)
//! with `/v1/corporate-actions` dividends & splits and primary/secondary resilience composition.

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::adapters::telegram::redact_secrets;
use crate::domain::date::IsoDate;
use crate::domain::ptp_guard::validate_no_ptp;
use crate::domain::types::{DomainError, RawBar};
use crate::ports::{MarketDataPort, MarketSeries, PortError};

/// Lookback calendar days (`~620` trading sessions, ample for `252d` TSMOM + `63d` Yang-Zhang).
pub const HISTORY_LOOKBACK_DAYS: i64 = 900;

/// Free-tier SIP delay safety margin (`20` minutes) applied to `end` on daily bars queries.
pub const SIP_DELAY_SAFETY_SECS: i64 = 20 * 60;

/// Forward calendar days added to corporate-actions `end` because Alpaca filters by `process_date`/`payable_date`.
pub const CORP_ACTIONS_LOOKAHEAD_DAYS: i64 = 30;

/// Hard upper bound on `next_page_token` pagination loops.
pub const MAX_PAGINATION_PAGES: usize = 64;

const SECS_PER_DAY: i64 = 86_400;

/// Date/timestamp bounds for Alpaca `/v2/stocks/bars` and `/v1/corporate-actions` queries.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AlpacaHistoryWindow {
    pub bars_start_iso: String,
    pub bars_end_iso: String,
    pub ca_start_iso: String,
    pub ca_end_iso: String,
}

/// Formats Unix epoch seconds into strict UTC RFC3339 (`"YYYY-MM-DDTHH:MM:SSZ"`).
pub fn format_unix_secs_rfc3339_utc(unix_secs: i64) -> Result<String, PortError> {
    let iso = IsoDate::from_unix_secs_utc(unix_secs)?;
    let secs_in_day = unix_secs.rem_euclid(SECS_PER_DAY);
    let hh = secs_in_day / 3_600;
    let mm = (secs_in_day % 3_600) / 60;
    let ss = secs_in_day % 60;
    Ok(format!("{}T{hh:02}:{mm:02}:{ss:02}Z", iso.format()))
}

/// Computes the anti-403 SIP history window (`start = today - 900d`, `end = now - 20m`, `ca_end = today + 30d`).
pub fn compute_alpaca_history_window(now_unix_secs: i64) -> Result<AlpacaHistoryWindow, PortError> {
    let today_utc = IsoDate::from_unix_secs_utc(now_unix_secs)?;
    let start_iso = today_utc.add_days(-HISTORY_LOOKBACK_DAYS)?.format();
    let safe_end_secs = now_unix_secs.saturating_sub(SIP_DELAY_SAFETY_SECS);
    let bars_end_iso = format_unix_secs_rfc3339_utc(safe_end_secs)?;
    let ca_end_iso = today_utc.add_days(CORP_ACTIONS_LOOKAHEAD_DAYS)?.format();
    Ok(AlpacaHistoryWindow {
        bars_start_iso: start_iso.clone(),
        bars_end_iso,
        ca_start_iso: start_iso,
        ca_end_iso,
    })
}

fn percent_encode_query_value(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for byte in raw.bytes() {
        let unreserved =
            byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.' | b'~');
        if unreserved {
            out.push(byte as char);
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
    }
    out
}

/// Builds the `/v2/stocks/bars` query URL (`timeframe=1Day`, `adjustment=raw`, `feed=sip`, `limit=10000`).
#[must_use]
pub fn build_alpaca_bars_url(
    data_base_url: &str,
    ticker: &str,
    window: &AlpacaHistoryWindow,
    page_token: Option<&str>,
) -> String {
    let base = data_base_url.trim().trim_end_matches('/');
    let sym = percent_encode_query_value(&ticker.trim().to_ascii_uppercase());
    let mut url = format!(
        "{base}/v2/stocks/bars?symbols={sym}&timeframe=1Day&start={}&end={}&adjustment=raw&feed=sip&limit=10000",
        window.bars_start_iso, window.bars_end_iso
    );
    if let Some(tok) = page_token.map(str::trim).filter(|s| !s.is_empty()) {
        url.push_str("&page_token=");
        url.push_str(&percent_encode_query_value(tok));
    }
    url
}

/// Builds the `/v1/corporate-actions` query URL (`cash_dividend,forward_split,reverse_split`, `limit=1000`).
#[must_use]
pub fn build_alpaca_corp_actions_url(
    data_base_url: &str,
    ticker: &str,
    window: &AlpacaHistoryWindow,
    page_token: Option<&str>,
) -> String {
    let base = data_base_url.trim().trim_end_matches('/');
    let sym = percent_encode_query_value(&ticker.trim().to_ascii_uppercase());
    let mut url = format!(
        "{base}/v1/corporate-actions?symbols={sym}&types=cash_dividend,forward_split,reverse_split&start={}&end={}&limit=1000",
        window.ca_start_iso, window.ca_end_iso
    );
    if let Some(tok) = page_token.map(str::trim).filter(|s| !s.is_empty()) {
        url.push_str("&page_token=");
        url.push_str(&percent_encode_query_value(tok));
    }
    url
}

fn parse_f64_value(val: &serde_json::Value) -> Option<f64> {
    val.as_f64()
        .or_else(|| val.as_i64().map(|v| v as f64))
        .or_else(|| val.as_u64().map(|v| v as f64))
        .or_else(|| val.as_str().and_then(|s| s.trim().parse::<f64>().ok()))
}

fn parse_volume(val: Option<&serde_json::Value>) -> u64 {
    let Some(v) = val else {
        return 0;
    };
    if let Some(u) = v.as_u64() {
        return u;
    }
    match parse_f64_value(v) {
        Some(f) if f.is_finite() && f >= 0.0 => f.round_ties_even() as u64,
        _ => 0,
    }
}

fn parse_iso_prefix(raw: &str, symbol: &str, field_name: &str) -> Result<String, PortError> {
    let s = raw.trim();
    if !s.is_ascii() || s.len() < 10 {
        return Err(PortError::DataIntegrity {
            symbol: symbol.to_string(),
            message: format!("invalid {field_name} timestamp/date '{s}'"),
        });
    }
    let iso = IsoDate::parse(&s[..10])?;
    Ok(iso.format())
}

fn should_skip_for_symbol(obj: &serde_json::Map<String, serde_json::Value>, sym: &str) -> bool {
    match obj.get("symbol").and_then(serde_json::Value::as_str) {
        Some(s) if !s.trim().is_empty() => !s.trim().eq_ignore_ascii_case(sym),
        _ => false,
    }
}

fn record_id_if_new(
    obj: &serde_json::Map<String, serde_json::Value>,
    seen_ids: &mut BTreeSet<String>,
) -> bool {
    match obj.get("id").and_then(serde_json::Value::as_str) {
        Some(id) if !id.trim().is_empty() => seen_ids.insert(id.trim().to_string()),
        _ => true,
    }
}

/// Parses paginated Alpaca `/v2/stocks/bars` (`adjustment=raw`, `feed=sip`) and `/v1/corporate-actions`
/// JSON pages into `MarketSeries` with zero retroactive split un-adjustment.
pub fn parse_alpaca_unadjusted_series(
    ticker: &str,
    bars_pages: &[serde_json::Value],
    corp_action_pages: &[serde_json::Value],
) -> Result<MarketSeries, PortError> {
    validate_no_ptp(ticker)?;
    let sym = ticker.trim().to_ascii_uppercase();
    if sym.is_empty() {
        return Err(PortError::DataIntegrity {
            symbol: ticker.to_string(),
            message: "ticker must be non-empty".to_string(),
        });
    }

    let mut bars: Vec<RawBar> = Vec::new();
    let mut prev_date: Option<String> = None;
    let mut ohlc_clamped_count = 0usize;

    for page in bars_pages {
        let bars_obj = page
            .get("bars")
            .and_then(serde_json::Value::as_object)
            .ok_or_else(|| PortError::DataIntegrity {
                symbol: sym.clone(),
                message: "malformed Alpaca bars payload (missing 'bars' object)".to_string(),
            })?;

        let sym_entry = bars_obj.get(&sym).or_else(|| {
            bars_obj
                .iter()
                .find(|(k, _)| k.trim().eq_ignore_ascii_case(&sym))
                .map(|(_, v)| v)
        });

        let Some(arr_val) = sym_entry else {
            continue;
        };
        if arr_val.is_null() {
            continue;
        }
        let arr = arr_val.as_array().ok_or_else(|| PortError::DataIntegrity {
            symbol: sym.clone(),
            message: format!("expected JSON array for Alpaca bars['{sym}']"),
        })?;

        for item in arr {
            let obj = item.as_object().ok_or_else(|| PortError::DataIntegrity {
                symbol: sym.clone(),
                message: "Alpaca bar entry is not a JSON object".to_string(),
            })?;
            let ts_raw = obj
                .get("t")
                .and_then(serde_json::Value::as_str)
                .ok_or_else(|| PortError::DataIntegrity {
                    symbol: sym.clone(),
                    message: "Alpaca bar missing timestamp field 't'".to_string(),
                })?;
            let date_str = parse_iso_prefix(ts_raw, &sym, "bar.t")?;

            if let Some(ref prev) = prev_date {
                if date_str == *prev {
                    return Err(PortError::DataIntegrity {
                        symbol: sym.clone(),
                        message: format!("duplicate Alpaca bar date '{date_str}'"),
                    });
                }
                if date_str < *prev {
                    return Err(PortError::DataIntegrity {
                        symbol: sym.clone(),
                        message: format!(
                            "Alpaca bars out of ascending order: '{date_str}' after '{prev}'"
                        ),
                    });
                }
            }
            prev_date = Some(date_str.clone());

            let fo = obj.get("o").and_then(parse_f64_value);
            let fh = obj.get("h").and_then(parse_f64_value);
            let fl = obj.get("l").and_then(parse_f64_value);
            let fc = obj.get("c").and_then(parse_f64_value);
            let (Some(open), Some(raw_high), Some(raw_low), Some(close)) = (fo, fh, fl, fc) else {
                return Err(PortError::DataIntegrity {
                    symbol: sym.clone(),
                    message: format!("missing OHLC field on Alpaca bar {date_str}"),
                });
            };
            if !(open.is_finite()
                && raw_high.is_finite()
                && raw_low.is_finite()
                && close.is_finite()
                && open > 0.0
                && raw_high > 0.0
                && raw_low > 0.0
                && close > 0.0)
            {
                return Err(PortError::DataIntegrity {
                    symbol: sym.clone(),
                    message: format!("non-positive or non-finite OHLC on Alpaca bar {date_str}"),
                });
            }

            let high = raw_high.max(open).max(close);
            let low = raw_low.min(open).min(close);
            if high != raw_high || low != raw_low {
                ohlc_clamped_count += 1;
            }
            if !(low > 0.0 && low <= open && open <= high && low <= close && close <= high) {
                return Err(PortError::DataIntegrity {
                    symbol: sym.clone(),
                    message: format!("invalid clean OHLC bar on {date_str}"),
                });
            }

            bars.push(RawBar {
                date: date_str,
                open,
                high,
                low,
                close,
                volume: parse_volume(obj.get("v")),
            });
        }
    }

    if bars.is_empty() {
        return Err(PortError::DataIntegrity {
            symbol: sym,
            message: "empty Alpaca bars series".to_string(),
        });
    }

    let mut dividends: BTreeMap<String, f64> = BTreeMap::new();
    let mut splits: BTreeMap<String, (f64, f64)> = BTreeMap::new();
    let mut seen_ids: BTreeSet<String> = BTreeSet::new();

    for page in corp_action_pages {
        let Some(ca_val) = page.get("corporate_actions") else {
            return Err(PortError::DataIntegrity {
                symbol: sym.clone(),
                message: "malformed Alpaca corporate-actions payload (missing 'corporate_actions')"
                    .to_string(),
            });
        };
        if ca_val.is_null() {
            continue;
        }
        let ca_obj = ca_val.as_object().ok_or_else(|| PortError::DataIntegrity {
            symbol: sym.clone(),
            message: "malformed Alpaca corporate-actions payload ('corporate_actions' not object)"
                .to_string(),
        })?;

        if let Some(divs_val) = ca_obj.get("cash_dividends") {
            if !divs_val.is_null() {
                let divs = divs_val.as_array().ok_or_else(|| PortError::DataIntegrity {
                    symbol: sym.clone(),
                    message: "Alpaca cash_dividends is not a JSON array".to_string(),
                })?;
                for item in divs {
                    let obj = item.as_object().ok_or_else(|| PortError::DataIntegrity {
                        symbol: sym.clone(),
                        message: "Alpaca cash_dividend entry is not an object".to_string(),
                    })?;
                    if should_skip_for_symbol(obj, &sym) {
                        continue;
                    }
                    if !record_id_if_new(obj, &mut seen_ids) {
                        continue;
                    }
                    let ex_raw = obj
                        .get("ex_date")
                        .and_then(serde_json::Value::as_str)
                        .ok_or_else(|| PortError::DataIntegrity {
                            symbol: sym.clone(),
                            message: "Alpaca cash_dividend missing 'ex_date'".to_string(),
                        })?;
                    let ex_date = parse_iso_prefix(ex_raw, &sym, "cash_dividend.ex_date")?;
                    let rate = obj
                        .get("rate")
                        .and_then(parse_f64_value)
                        .ok_or_else(|| PortError::DataIntegrity {
                            symbol: sym.clone(),
                            message: format!(
                                "Alpaca cash_dividend on {ex_date} missing numeric 'rate'"
                            ),
                        })?;
                    if !rate.is_finite() || rate < 0.0 {
                        return Err(PortError::DataIntegrity {
                            symbol: sym.clone(),
                            message: format!(
                                "invalid Alpaca cash_dividend rate {rate} on {ex_date}"
                            ),
                        });
                    }
                    if rate > 0.0 {
                        let entry = dividends.entry(ex_date).or_insert(0.0);
                        *entry += rate;
                    }
                }
            }
        }

        for split_key in ["forward_splits", "reverse_splits"] {
            let Some(splits_val) = ca_obj.get(split_key) else {
                continue;
            };
            if splits_val.is_null() {
                continue;
            }
            let arr = splits_val.as_array().ok_or_else(|| PortError::DataIntegrity {
                symbol: sym.clone(),
                message: format!("Alpaca {split_key} is not a JSON array"),
            })?;
            for item in arr {
                let obj = item.as_object().ok_or_else(|| PortError::DataIntegrity {
                    symbol: sym.clone(),
                    message: format!("Alpaca {split_key} entry is not an object"),
                })?;
                if should_skip_for_symbol(obj, &sym) {
                    continue;
                }
                if !record_id_if_new(obj, &mut seen_ids) {
                    continue;
                }
                let ex_raw = obj
                    .get("ex_date")
                    .and_then(serde_json::Value::as_str)
                    .ok_or_else(|| PortError::DataIntegrity {
                        symbol: sym.clone(),
                        message: format!("Alpaca {split_key} missing 'ex_date'"),
                    })?;
                let ex_date = parse_iso_prefix(ex_raw, &sym, "split.ex_date")?;
                let old_rate = obj
                    .get("old_rate")
                    .and_then(parse_f64_value)
                    .ok_or_else(|| PortError::DataIntegrity {
                        symbol: sym.clone(),
                        message: format!("Alpaca {split_key} on {ex_date} missing 'old_rate'"),
                    })?;
                let new_rate = obj
                    .get("new_rate")
                    .and_then(parse_f64_value)
                    .ok_or_else(|| PortError::DataIntegrity {
                        symbol: sym.clone(),
                        message: format!("Alpaca {split_key} on {ex_date} missing 'new_rate'"),
                    })?;
                if !old_rate.is_finite()
                    || !new_rate.is_finite()
                    || old_rate <= 0.0
                    || new_rate <= 0.0
                {
                    return Err(PortError::DataIntegrity {
                        symbol: sym.clone(),
                        message: format!(
                            "invalid Alpaca split ratio old={old_rate}, new={new_rate} on {ex_date}"
                        ),
                    });
                }
                let ratio = new_rate / old_rate;
                if !ratio.is_finite() || ratio <= 0.0 {
                    return Err(PortError::DataIntegrity {
                        symbol: sym.clone(),
                        message: format!("non-finite Alpaca split ratio on {ex_date}"),
                    });
                }

                if let Some(&(prev_num, prev_den)) = splits.get(&ex_date) {
                    let comb_num = prev_num * new_rate;
                    let comb_den = prev_den * old_rate;
                    if comb_num.is_finite()
                        && comb_den.is_finite()
                        && comb_num > 0.0
                        && comb_den > 0.0
                    {
                        splits.insert(ex_date, (comb_num, comb_den));
                    } else {
                        splits.insert(ex_date, ((prev_num / prev_den) * ratio, 1.0));
                    }
                } else {
                    splits.insert(ex_date, (new_rate, old_rate));
                }
            }
        }
    }

    Ok(MarketSeries {
        ticker: sym,
        bars,
        dividends,
        splits,
        raw_invalid_count: 0,
        ohlc_clamped_count,
    })
}

/// Authenticated Alpaca Market Data SIP historical adapter implementing `MarketDataPort`.
#[derive(Clone)]
pub struct AlpacaMarketDataAdapter {
    data_base_url: String,
    api_key_id: String,
    api_secret_key: String,
    agent: ureq::Agent,
}

impl fmt::Debug for AlpacaMarketDataAdapter {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("AlpacaMarketDataAdapter")
            .field("data_base_url", &self.data_base_url)
            .field("api_key_id", &"[REDACTED]")
            .field("api_secret_key", &"[REDACTED]")
            .finish()
    }
}

impl AlpacaMarketDataAdapter {
    /// Creates an Alpaca Market Data historical adapter with redacted credentials.
    pub fn new(
        data_base_url: impl Into<String>,
        api_key_id: impl Into<String>,
        api_secret_key: impl Into<String>,
    ) -> Result<Self, PortError> {
        let data = data_base_url.into().trim().trim_end_matches('/').to_string();
        let key_id = api_key_id.into().trim().to_string();
        let secret = api_secret_key.into().trim().to_string();

        let valid_https = data.starts_with("https://") && data.len() > "https://".len();
        let valid_local_http =
            data.starts_with("http://127.0.0.1") || data.starts_with("http://localhost");
        if !valid_https && !valid_local_http {
            return Err(PortError::Config {
                message: format!(
                    "Alpaca data_base_url must use https:// (or loopback http:// for tests), got '{data}'"
                ),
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
            data_base_url: data,
            api_key_id: key_id,
            api_secret_key: secret,
            agent,
        })
    }

    /// Returns the configured data API base URL.
    #[must_use]
    pub fn data_base_url(&self) -> &str {
        &self.data_base_url
    }

    fn redact(&self, text: &str) -> String {
        redact_secrets(
            text,
            &[self.api_key_id.as_str(), self.api_secret_key.as_str()],
        )
    }

    fn get_json(&self, url: &str, context: &str) -> Result<serde_json::Value, PortError> {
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
                    message: self.redact(&e.to_string()),
                })?;
                serde_json::from_str(&body).map_err(|e| PortError::Serialization {
                    context: context.to_string(),
                    message: self.redact(&e.to_string()),
                })
            }
            Err(ureq::Error::Status(code, r)) => {
                let body = r.into_string().unwrap_or_default();
                Err(PortError::Http {
                    context: context.to_string(),
                    status: Some(code),
                    message: self.redact(&body),
                })
            }
            Err(ureq::Error::Transport(t)) => Err(PortError::Http {
                context: context.to_string(),
                status: None,
                message: self.redact(&t.to_string()),
            }),
        }
    }

    fn fetch_paginated_json<F>(
        &self,
        context: &str,
        build_url: F,
    ) -> Result<Vec<serde_json::Value>, PortError>
    where
        F: Fn(Option<&str>) -> String,
    {
        let mut pages = Vec::new();
        let mut page_token: Option<String> = None;

        for _ in 0..MAX_PAGINATION_PAGES {
            let url = build_url(page_token.as_deref());
            let page = self.get_json(&url, context)?;
            let next_token = page
                .get("next_page_token")
                .and_then(serde_json::Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(ToString::to_string);
            pages.push(page);

            match next_token {
                None => return Ok(pages),
                Some(ref next) if page_token.as_deref() == Some(next.as_str()) => {
                    return Err(PortError::Http {
                        context: context.to_string(),
                        status: None,
                        message: "pagination stalled on repeated next_page_token".to_string(),
                    });
                }
                Some(next) => page_token = Some(next),
            }
        }

        Err(PortError::Http {
            context: context.to_string(),
            status: None,
            message: format!("pagination exceeded {MAX_PAGINATION_PAGES} pages"),
        })
    }
}

impl MarketDataPort for AlpacaMarketDataAdapter {
    fn fetch_daily_series(&self, ticker: &str) -> Result<MarketSeries, PortError> {
        validate_no_ptp(ticker)?;
        let sym = ticker.trim().to_ascii_uppercase();
        let now_secs_u64 = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|e| PortError::Io {
                context: "AlpacaMarketDataAdapter::system_clock".to_string(),
                message: e.to_string(),
            })?
            .as_secs();
        let now_secs = i64::try_from(now_secs_u64).map_err(|_| PortError::Io {
            context: "AlpacaMarketDataAdapter::system_clock".to_string(),
            message: "unix timestamp exceeds i64".to_string(),
        })?;
        let window = compute_alpaca_history_window(now_secs)?;

        let bars_pages = self.fetch_paginated_json(
            &format!("AlpacaMarketDataAdapter::bars({sym})"),
            |tok| build_alpaca_bars_url(&self.data_base_url, &sym, &window, tok),
        )?;
        let ca_pages = self.fetch_paginated_json(
            &format!("AlpacaMarketDataAdapter::corporate_actions({sym})"),
            |tok| build_alpaca_corp_actions_url(&self.data_base_url, &sym, &window, tok),
        )?;

        parse_alpaca_unadjusted_series(&sym, &bars_pages, &ca_pages)
    }
}

/// Composes a primary and secondary `MarketDataPort` with automatic fallback on failure.
#[derive(Debug, Clone)]
pub struct ResilientMarketDataAdapter<P, S> {
    primary: P,
    secondary: S,
    primary_label: String,
    secondary_label: String,
}

impl<P, S> ResilientMarketDataAdapter<P, S> {
    /// Creates a resilient adapter (`alpaca_sip` primary -> `yahoo_fallback` secondary).
    #[must_use]
    pub fn new(primary: P, secondary: S) -> Self {
        Self {
            primary,
            secondary,
            primary_label: "alpaca_sip".to_string(),
            secondary_label: "yahoo_fallback".to_string(),
        }
    }

    /// Creates a resilient adapter with custom diagnostic provider labels.
    #[must_use]
    pub fn with_labels(
        primary: P,
        secondary: S,
        primary_label: impl Into<String>,
        secondary_label: impl Into<String>,
    ) -> Self {
        Self {
            primary,
            secondary,
            primary_label: primary_label.into(),
            secondary_label: secondary_label.into(),
        }
    }
}

impl<P: MarketDataPort, S: MarketDataPort> MarketDataPort for ResilientMarketDataAdapter<P, S> {
    fn fetch_daily_series(&self, ticker: &str) -> Result<MarketSeries, PortError> {
        validate_no_ptp(ticker)?;
        match self.primary.fetch_daily_series(ticker) {
            Ok(series) => Ok(series),
            Err(err @ PortError::Domain(DomainError::PtpViolation { .. })) => Err(err),
            Err(primary_err) => match self.secondary.fetch_daily_series(ticker) {
                Ok(series) => Ok(series),
                Err(secondary_err) => Err(PortError::Http {
                    context: format!("ResilientMarketDataAdapter({ticker})"),
                    status: None,
                    message: format!(
                        "{} failed ({primary_err}); {} failed ({secondary_err})",
                        self.primary_label, self.secondary_label
                    ),
                }),
            },
        }
    }
}
