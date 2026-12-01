//! Yahoo Finance v8 daily chart adapter with hard `1d` granularity enforcement
//! and exact Phase 1A retroactive split un-adjustment.

use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io::Write;
use std::path::PathBuf;
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::domain::date::IsoDate;
use crate::domain::ptp_guard::validate_no_ptp;
use crate::domain::types::RawBar;
use crate::ports::{MarketDataPort, MarketSeries, PortError};

const YAHOO_HOSTS: [&str; 2] = ["query1.finance.yahoo.com", "query2.finance.yahoo.com"];
const USER_AGENT: &str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36";

fn ts_to_date_str(ts: i64, ticker: &str) -> Result<String, PortError> {
    let iso = if ticker.trim().eq_ignore_ascii_case("BTC-USD") {
        IsoDate::from_unix_secs_utc(ts)?
    } else {
        IsoDate::from_unix_secs_ny_est(ts)?
    };
    Ok(iso.format())
}

fn value_as_f64(val: &serde_json::Value) -> Option<f64> {
    val.as_f64()
        .or_else(|| val.as_i64().map(|v| v as f64))
        .or_else(|| val.as_u64().map(|v| v as f64))
}

fn value_as_i64(val: &serde_json::Value) -> Option<i64> {
    val.as_i64()
        .or_else(|| val.as_f64().filter(|f| f.is_finite()).map(|f| f as i64))
}

/// Parses a Yahoo Finance `/v8/finance/chart` JSON payload into true raw unadjusted bars,
/// dividends, and splits — 100% parity with Phase 1A `lab/fetch_market_data.py::parse_unadjusted_series`.
pub fn parse_yahoo_unadjusted_series(
    raw_json: &serde_json::Value,
    ticker: &str,
) -> Result<MarketSeries, PortError> {
    let chart = raw_json
        .get("chart")
        .and_then(serde_json::Value::as_object)
        .ok_or_else(|| PortError::DataIntegrity {
            symbol: ticker.to_string(),
            message: "malformed Yahoo Finance payload (missing 'chart')".to_string(),
        })?;

    if let Some(err) = chart.get("error") {
        if !err.is_null() {
            return Err(PortError::DataIntegrity {
                symbol: ticker.to_string(),
                message: format!("Yahoo Finance API error: {err}"),
            });
        }
    }

    let result = chart
        .get("result")
        .and_then(serde_json::Value::as_array)
        .and_then(|arr| arr.first())
        .and_then(serde_json::Value::as_object)
        .ok_or_else(|| PortError::DataIntegrity {
            symbol: ticker.to_string(),
            message: "empty Yahoo Finance chart result".to_string(),
        })?;

    let granularity = result
        .get("meta")
        .and_then(|m| m.get("dataGranularity"))
        .and_then(serde_json::Value::as_str)
        .unwrap_or("");
    if granularity != "1d" {
        return Err(PortError::DataIntegrity {
            symbol: ticker.to_string(),
            message: format!("expected dataGranularity=='1d', got '{granularity}'"),
        });
    }

    let timestamps = result
        .get("timestamp")
        .and_then(serde_json::Value::as_array)
        .map_or(&[][..], Vec::as_slice);
    let quote = result
        .get("indicators")
        .and_then(|ind| ind.get("quote"))
        .and_then(serde_json::Value::as_array)
        .and_then(|arr| arr.first())
        .and_then(serde_json::Value::as_object);

    let opens = quote
        .and_then(|q| q.get("open"))
        .and_then(serde_json::Value::as_array)
        .map_or(&[][..], Vec::as_slice);
    let highs = quote
        .and_then(|q| q.get("high"))
        .and_then(serde_json::Value::as_array)
        .map_or(&[][..], Vec::as_slice);
    let lows = quote
        .and_then(|q| q.get("low"))
        .and_then(serde_json::Value::as_array)
        .map_or(&[][..], Vec::as_slice);
    let closes = quote
        .and_then(|q| q.get("close"))
        .and_then(serde_json::Value::as_array)
        .map_or(&[][..], Vec::as_slice);
    let volumes = quote
        .and_then(|q| q.get("volume"))
        .and_then(serde_json::Value::as_array)
        .map_or(&[][..], Vec::as_slice);

    let mut raw_invalid_count = 0usize;
    let mut bars_by_date: BTreeMap<String, RawBar> = BTreeMap::new();

    for (i, ts_val) in timestamps.iter().enumerate() {
        let Some(ts) = value_as_i64(ts_val) else {
            raw_invalid_count += 1;
            continue;
        };
        let o_opt = opens.get(i).and_then(value_as_f64);
        let h_opt = highs.get(i).and_then(value_as_f64);
        let l_opt = lows.get(i).and_then(value_as_f64);
        let c_opt = closes.get(i).and_then(value_as_f64);

        let (Some(fo), Some(fh), Some(fl), Some(fc)) = (o_opt, h_opt, l_opt, c_opt) else {
            raw_invalid_count += 1;
            continue;
        };
        if !(fo.is_finite()
            && fh.is_finite()
            && fl.is_finite()
            && fc.is_finite()
            && fo > 0.0
            && fh > 0.0
            && fl > 0.0
            && fc > 0.0)
        {
            raw_invalid_count += 1;
            continue;
        }

        let vol = match volumes.get(i).and_then(value_as_f64) {
            Some(v) if v.is_finite() && v >= 0.0 => v.round_ties_even() as u64,
            _ => 0u64,
        };

        let date_str = ts_to_date_str(ts, ticker)?;
        bars_by_date.insert(
            date_str.clone(),
            RawBar {
                date: date_str,
                open: fo,
                high: fh,
                low: fl,
                close: fc,
                volume: vol,
            },
        );
    }

    let mut bars: Vec<RawBar> = bars_by_date.into_values().collect();

    let events = result.get("events").and_then(serde_json::Value::as_object);
    let mut dividends: BTreeMap<String, f64> = BTreeMap::new();
    if let Some(raw_divs) = events
        .and_then(|ev| ev.get("dividends"))
        .and_then(serde_json::Value::as_object)
    {
        for item in raw_divs.values() {
            let Some(obj) = item.as_object() else {
                continue;
            };
            let Some(amt) = obj.get("amount").and_then(value_as_f64) else {
                continue;
            };
            let Some(ev_ts) = obj.get("date").and_then(value_as_i64) else {
                continue;
            };
            if !amt.is_finite() || amt <= 0.0 {
                continue;
            }
            let div_date = ts_to_date_str(ev_ts, ticker)?;
            let entry = dividends.entry(div_date).or_insert(0.0);
            *entry += amt;
        }
    }

    let mut splits: BTreeMap<String, (f64, f64)> = BTreeMap::new();
    if let Some(raw_splits) = events
        .and_then(|ev| ev.get("splits"))
        .and_then(serde_json::Value::as_object)
    {
        for item in raw_splits.values() {
            let Some(obj) = item.as_object() else {
                continue;
            };
            let Some(ev_ts) = obj.get("date").and_then(value_as_i64) else {
                continue;
            };
            let Some(num) = obj.get("numerator").and_then(value_as_f64) else {
                continue;
            };
            let Some(den) = obj.get("denominator").and_then(value_as_f64) else {
                continue;
            };
            if !num.is_finite() || !den.is_finite() || num <= 0.0 || den <= 0.0 {
                return Err(PortError::DataIntegrity {
                    symbol: ticker.to_string(),
                    message: format!("invalid split ratio ({num}, {den})"),
                });
            }
            let split_date = ts_to_date_str(ev_ts, ticker)?;
            splits.insert(split_date, (num, den));
        }
    }

    // Reverse Yahoo Finance retroactive split adjustment on bars and dividends strictly prior to split_date
    for (split_date, &(num, den)) in &splits {
        let kappa = num / den;
        for bar in &mut bars {
            if bar.date.as_str() < split_date.as_str() {
                bar.open *= kappa;
                bar.high *= kappa;
                bar.low *= kappa;
                bar.close *= kappa;
                if bar.volume > 0 {
                    bar.volume = ((bar.volume as f64) / kappa).round_ties_even() as u64;
                }
            }
        }
        for (div_date, amt) in &mut dividends {
            if div_date.as_str() < split_date.as_str() {
                *amt *= kappa;
            }
        }
    }

    let mut ohlc_clamped_count = 0usize;
    for bar in &mut bars {
        let clamped_high = bar.high.max(bar.open).max(bar.close);
        let clamped_low = bar.low.min(bar.open).min(bar.close);
        if clamped_high != bar.high || clamped_low != bar.low {
            ohlc_clamped_count += 1;
            bar.high = clamped_high;
            bar.low = clamped_low;
        }
        if !(bar.open.is_finite()
            && bar.high.is_finite()
            && bar.low.is_finite()
            && bar.close.is_finite()
            && bar.low > 0.0
            && bar.low <= bar.open
            && bar.open <= bar.high
            && bar.low <= bar.close
            && bar.close <= bar.high)
        {
            return Err(PortError::DataIntegrity {
                symbol: ticker.to_string(),
                message: format!("invalid clean OHLC bar on {}", bar.date),
            });
        }
    }

    Ok(MarketSeries {
        ticker: ticker.to_string(),
        bars,
        dividends,
        splits,
        raw_invalid_count,
        ohlc_clamped_count,
    })
}

/// Yahoo Finance v8 historical data adapter implementing `MarketDataPort`.
#[derive(Debug, Clone)]
pub struct YahooMarketDataAdapter {
    agent: ureq::Agent,
    cache_dir: Option<PathBuf>,
    refresh: bool,
}

impl YahooMarketDataAdapter {
    /// Creates a Yahoo Finance daily chart adapter with optional local JSON disk cache.
    #[must_use]
    pub fn new(cache_dir: Option<PathBuf>, refresh: bool) -> Self {
        let agent = ureq::AgentBuilder::new()
            .timeout_connect(Duration::from_secs(10))
            .timeout_read(Duration::from_secs(20))
            .timeout_write(Duration::from_secs(10))
            .build();
        Self {
            agent,
            cache_dir,
            refresh,
        }
    }

    fn fetch_raw_json(&self, ticker: &str) -> Result<serde_json::Value, PortError> {
        if !self.refresh {
            if let Some(ref dir) = self.cache_dir {
                let path = dir.join(format!("{ticker}.json"));
                if path.exists() {
                    let raw = fs::read_to_string(&path).map_err(|e| PortError::Io {
                        context: format!("read Yahoo cache '{}'", path.display()),
                        message: e.to_string(),
                    })?;
                    let parsed: serde_json::Value =
                        serde_json::from_str(&raw).map_err(|e| PortError::Serialization {
                            context: format!("parse Yahoo cache '{}'", path.display()),
                            message: e.to_string(),
                        })?;
                    return Ok(parsed);
                }
            }
        }

        let period2 = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0, |d| d.as_secs());
        let mut last_err = String::from("no attempts executed");

        for attempt in 0..3usize {
            let host = YAHOO_HOSTS[attempt % YAHOO_HOSTS.len()];
            let url = format!(
                "https://{host}/v8/finance/chart/{ticker}?period1=0&period2={period2}&interval=1d&events=div,split"
            );
            let resp = self
                .agent
                .get(&url)
                .set("User-Agent", USER_AGENT)
                .set("Accept", "application/json")
                .call();

            match resp {
                Ok(r) => match r.into_string() {
                    Ok(body) => match serde_json::from_str::<serde_json::Value>(&body) {
                        Ok(parsed) => {
                            // Validate before caching
                            let _ = parse_yahoo_unadjusted_series(&parsed, ticker)?;
                            if let Some(ref dir) = self.cache_dir {
                                let _ = fs::create_dir_all(dir);
                                let cache_path = dir.join(format!("{ticker}.json"));
                                let tmp_path = dir.join(format!("{ticker}.json.tmp"));
                                if let Ok(mut f) = File::create(&tmp_path) {
                                    if f.write_all(body.as_bytes()).is_ok()
                                        && f.write_all(b"\n").is_ok()
                                        && f.sync_all().is_ok()
                                    {
                                        drop(f);
                                        let _ = fs::rename(&tmp_path, &cache_path);
                                    }
                                }
                            }
                            return Ok(parsed);
                        }
                        Err(e) => {
                            last_err = format!("JSON parse error: {e}");
                        }
                    },
                    Err(e) => {
                        last_err = format!("read body error: {e}");
                    }
                },
                Err(ureq::Error::Status(code, _)) => {
                    last_err = format!("HTTP {code} from {host}");
                }
                Err(ureq::Error::Transport(t)) => {
                    last_err = format!("transport error from {host}: {t}");
                }
            }

            if attempt < 2 {
                thread::sleep(Duration::from_millis(500 * ((attempt + 1) as u64)));
            }
        }

        Err(PortError::Http {
            context: format!("Yahoo Finance chart fetch for {ticker}"),
            status: None,
            message: last_err,
        })
    }
}

impl MarketDataPort for YahooMarketDataAdapter {
    fn fetch_daily_series(&self, ticker: &str) -> Result<MarketSeries, PortError> {
        validate_no_ptp(ticker)?;
        let raw_json = self.fetch_raw_json(ticker)?;
        parse_yahoo_unadjusted_series(&raw_json, ticker)
    }
}
