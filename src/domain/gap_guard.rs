//! Open-gap circuit breaker (IBIT weekend gap guard), NBBO spread/staleness hygiene,
//! and protective Limit Day collar pricing.

use serde::{Deserialize, Serialize};

use crate::domain::types::{DomainError, Price1e8, Qty1e8, Side, StrategyConfig};

/// Live NBBO quote snapshot used for pre-trade execution hygiene and collar pricing.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct QuoteSnapshot {
    pub symbol: String,
    pub bid: f64,
    pub ask: f64,
    pub last_trade: f64,
    pub quote_age_secs: i64,
}

/// Pre-trade decision emitted by `evaluate_open_gap_and_collar`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum GapDecision {
    Allow {
        gap_pct: f64,
        spread_bps: f64,
        limit_price_1e8: i128,
    },
    HaltForManualReview {
        symbol: String,
        gap_pct: f64,
        threshold_pct: f64,
        reason: String,
    },
    RejectStaleOrWideQuote {
        symbol: String,
        spread_bps: f64,
        quote_age_secs: i64,
        reason: String,
    },
}

/// Evaluates open-gap circuit breaker, quote freshness/spread hygiene, and computes
/// the cent-rounded protective Limit Day collar price (`+collar_bps` for BUY, `-collar_bps` for SELL).
pub fn evaluate_open_gap_and_collar(
    symbol: &str,
    side: Side,
    prev_close: f64,
    open_ref: f64,
    quote: &QuoteSnapshot,
    config: &StrategyConfig,
) -> Result<GapDecision, DomainError> {
    let norm_symbol = symbol.trim().to_ascii_uppercase();
    if !prev_close.is_finite() || prev_close <= 0.0 {
        return Err(DomainError::InvalidPrice {
            symbol: norm_symbol,
            detail: format!("prev_close must be finite and > 0, got {prev_close}"),
        });
    }
    if !open_ref.is_finite() || open_ref <= 0.0 {
        return Err(DomainError::InvalidPrice {
            symbol: norm_symbol,
            detail: format!("open_ref must be finite and > 0, got {open_ref}"),
        });
    }
    if !quote.bid.is_finite() || quote.bid <= 0.0 {
        return Err(DomainError::InvalidPrice {
            symbol: norm_symbol,
            detail: format!("quote.bid must be finite and > 0, got {}", quote.bid),
        });
    }
    if !quote.ask.is_finite() || quote.ask <= 0.0 {
        return Err(DomainError::InvalidPrice {
            symbol: norm_symbol,
            detail: format!("quote.ask must be finite and > 0, got {}", quote.ask),
        });
    }
    if quote.ask < quote.bid {
        return Err(DomainError::InvalidPrice {
            symbol: norm_symbol,
            detail: format!(
                "crossed quote: ask {} < bid {}",
                quote.ask, quote.bid
            ),
        });
    }
    if !quote.last_trade.is_finite() || quote.last_trade <= 0.0 {
        return Err(DomainError::InvalidPrice {
            symbol: norm_symbol,
            detail: format!(
                "quote.last_trade must be finite and > 0, got {}",
                quote.last_trade
            ),
        });
    }
    if !(0..10_000).contains(&config.collar_bps) {
        return Err(DomainError::InvalidInput {
            detail: format!("collar_bps must be in [0, 9999], got {}", config.collar_bps),
        });
    }

    let gap_pct = (open_ref / prev_close) - 1.0;

    // Hard IBIT weekend/overnight gap circuit breaker
    if (norm_symbol == "IBIT" || norm_symbol == "IBIT_STITCH")
        && gap_pct.abs() > config.ibit_gap_halt_pct
    {
        return Ok(GapDecision::HaltForManualReview {
            symbol: norm_symbol,
            gap_pct,
            threshold_pct: config.ibit_gap_halt_pct,
            reason: format!(
                "IBIT open gap {:+.2}% exceeds +/-{:.2}% manual-review halt threshold",
                gap_pct * 100.0,
                config.ibit_gap_halt_pct * 100.0
            ),
        });
    }

    let mid = 0.5 * (quote.bid + quote.ask);
    let spread_bps = ((quote.ask - quote.bid) / mid) * 10_000.0;

    if quote.quote_age_secs < 0 || quote.quote_age_secs > config.max_quote_age_secs {
        return Ok(GapDecision::RejectStaleOrWideQuote {
            symbol: norm_symbol,
            spread_bps,
            quote_age_secs: quote.quote_age_secs,
            reason: format!(
                "quote age {}s outside allowed [0, {}]s",
                quote.quote_age_secs, config.max_quote_age_secs
            ),
        });
    }

    if spread_bps > config.max_quote_spread_bps {
        return Ok(GapDecision::RejectStaleOrWideQuote {
            symbol: norm_symbol,
            spread_bps,
            quote_age_secs: quote.quote_age_secs,
            reason: format!(
                "NBBO spread {:.2} bps exceeds max {:.2} bps",
                spread_bps, config.max_quote_spread_bps
            ),
        });
    }

    let limit_price = match side {
        Side::Buy => {
            let ask_1e8 = Price1e8::from_f64_round(quote.ask)?;
            let factor = 10_000_i128 + config.collar_bps;
            let raw_limit = ask_1e8
                .raw()
                .checked_mul(factor)
                .and_then(|v| v.checked_add(9_999))
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "evaluate_open_gap_and_collar buy collar".to_string(),
                })?
                / 10_000;
            Price1e8(raw_limit).round_cent_up()?
        }
        Side::Sell => {
            let bid_1e8 = Price1e8::from_f64_round(quote.bid)?;
            let factor = 10_000_i128 - config.collar_bps;
            let raw_limit = bid_1e8
                .raw()
                .checked_mul(factor)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "evaluate_open_gap_and_collar sell collar".to_string(),
                })?
                / 10_000;
            Price1e8(raw_limit).round_cent_down()?
        }
    };

    Ok(GapDecision::Allow {
        gap_pct,
        spread_bps,
        limit_price_1e8: limit_price.raw(),
    })
}

/// Formats a positive `SCALE_1E8` share quantity conservatively truncated to 6 decimal places.
pub fn format_fractional_qty_6dp(qty_1e8: i128) -> Result<String, DomainError> {
    Qty1e8(qty_1e8).format_6dp()
}

/// Formats a positive `SCALE_1E8` limit price to 2 decimal places (`"123.45"`).
pub fn format_limit_price_2dp(limit_price_1e8: i128) -> Result<String, DomainError> {
    Price1e8(limit_price_1e8).format_2dp()
}
