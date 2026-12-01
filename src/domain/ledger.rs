//! Exact `SCALE_1E8` integer double-entry portfolio ledger with `Drift_1e8 == 0`
//! and T+1 Good Faith Violation (GFV) protection.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::domain::ptp_guard::validate_no_ptp;
use crate::domain::types::{DomainError, Side, SCALE_1E8};

/// Parses a decimal string representation of a finite float into `(is_neg, digits, exp10)`
/// such that the exact decimal value is `(-1)^is_neg * int(digits) * 10^exp10`.
fn parse_decimal_components(s: &str) -> Result<(bool, Vec<u8>, i32), DomainError> {
    let trimmed = s.trim();
    if trimmed.is_empty() {
        return Err(DomainError::InvalidInput {
            detail: "empty numeric string".to_string(),
        });
    }
    let (is_neg, rest) = if let Some(stripped) = trimmed.strip_prefix('-') {
        (true, stripped)
    } else if let Some(stripped) = trimmed.strip_prefix('+') {
        (false, stripped)
    } else {
        (false, trimmed)
    };

    let (mantissa, exp10) = match rest.find(['e', 'E']) {
        Some(idx) => {
            let exp_part = &rest[idx + 1..];
            let parsed_exp = exp_part
                .parse::<i32>()
                .map_err(|_| DomainError::InvalidInput {
                    detail: format!("invalid exponent in '{s}'"),
                })?;
            (&rest[..idx], parsed_exp)
        }
        None => (rest, 0i32),
    };

    let (int_part, frac_part) = match mantissa.find('.') {
        Some(dot_idx) => (&mantissa[..dot_idx], &mantissa[dot_idx + 1..]),
        None => (mantissa, ""),
    };

    let mut digits = Vec::with_capacity(int_part.len() + frac_part.len());
    for b in int_part.bytes().chain(frac_part.bytes()) {
        if !b.is_ascii_digit() {
            return Err(DomainError::InvalidInput {
                detail: format!("non-digit byte in numeric string '{s}'"),
            });
        }
        digits.push(b - b'0');
    }

    let first_nonzero = digits.iter().position(|&d| d != 0);
    let normalized_digits = match first_nonzero {
        Some(pos) => digits[pos..].to_vec(),
        None => Vec::new(),
    };

    let frac_len = i32::try_from(frac_part.len()).map_err(|_| DomainError::ArithmeticOverflow {
        context: "parse_decimal_components frac_len".to_string(),
    })?;
    let total_exp = exp10
        .checked_sub(frac_len)
        .ok_or_else(|| DomainError::ArithmeticOverflow {
            context: "parse_decimal_components exp".to_string(),
        })?;

    Ok((is_neg, normalized_digits, total_exp))
}

fn digits_to_i128(digits: &[u8], context: &str) -> Result<i128, DomainError> {
    let mut acc = 0_i128;
    for &d in digits {
        acc = acc
            .checked_mul(10)
            .and_then(|v| v.checked_add(i128::from(d)))
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: context.to_string(),
            })?;
    }
    Ok(acc)
}

fn pow10_mul_i128(mut val: i128, exp: u32, context: &str) -> Result<i128, DomainError> {
    for _ in 0..exp {
        val = val
            .checked_mul(10)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: context.to_string(),
            })?;
    }
    Ok(val)
}

fn gcd_i128(mut a: i128, mut b: i128) -> i128 {
    a = a.abs();
    b = b.abs();
    while b != 0 {
        let r = a % b;
        a = b;
        b = r;
    }
    a
}

/// Converts a positive floating-point ratio `(num, den)` into a reduced exact rational `(r_num, r_den)`
/// matching Python `Fraction(str(num)) / Fraction(str(den))`.
fn ratio_to_exact_rational(num: f64, den: f64) -> Result<(i128, i128), DomainError> {
    if !num.is_finite() || !den.is_finite() || num <= 0.0 || den <= 0.0 {
        return Err(DomainError::InvalidInput {
            detail: format!("invalid split ratio ({num}, {den})"),
        });
    }
    let num_s = format!("{num}");
    let den_s = format!("{den}");
    let (n_neg, n_digits, n_exp) = parse_decimal_components(&num_s)?;
    let (d_neg, d_digits, d_exp) = parse_decimal_components(&den_s)?;
    if n_neg || d_neg || n_digits.is_empty() || d_digits.is_empty() {
        return Err(DomainError::InvalidInput {
            detail: format!("split ratio must be strictly positive, got ({num}, {den})"),
        });
    }

    let mut r_num = digits_to_i128(&n_digits, "ratio_to_exact_rational num")?;
    let mut r_den = digits_to_i128(&d_digits, "ratio_to_exact_rational den")?;

    let net_exp = n_exp
        .checked_sub(d_exp)
        .ok_or_else(|| DomainError::ArithmeticOverflow {
            context: "ratio_to_exact_rational net_exp".to_string(),
        })?;
    if net_exp > 0 {
        r_num = pow10_mul_i128(r_num, net_exp as u32, "ratio_to_exact_rational scale num")?;
    } else if net_exp < 0 {
        r_den = pow10_mul_i128(
            r_den,
            (-net_exp) as u32,
            "ratio_to_exact_rational scale den",
        )?;
    }

    let g = gcd_i128(r_num, r_den);
    if g > 1 {
        r_num /= g;
        r_den /= g;
    }
    Ok((r_num, r_den))
}

/// Converts a finite floating-point number to exact `SCALE_1E8` using decimal half-to-even rounding,
/// matching Phase 1A Python `Decimal(str(value)) * Decimal(1e8)` with `ROUND_HALF_EVEN`.
pub fn to_1e8_round_half_even(value: f64) -> Result<i128, DomainError> {
    if !value.is_finite() {
        return Err(DomainError::InvalidInput {
            detail: format!("non-finite float cannot be converted to SCALE_1E8: {value}"),
        });
    }
    let formatted = format!("{value}");
    let (is_neg, digits, dec_exp) = parse_decimal_components(&formatted)?;
    if digits.is_empty() {
        return Ok(0);
    }

    let shift = dec_exp
        .checked_add(8)
        .ok_or_else(|| DomainError::ArithmeticOverflow {
            context: "to_1e8_round_half_even shift".to_string(),
        })?;

    let mut quotient = if shift >= 0 {
        let base = digits_to_i128(&digits, "to_1e8_round_half_even base")?;
        pow10_mul_i128(base, shift as u32, "to_1e8_round_half_even mul10")?
    } else {
        let drop = usize::try_from(-shift).map_err(|_| DomainError::ArithmeticOverflow {
            context: "to_1e8_round_half_even drop".to_string(),
        })?;
        if drop > digits.len() {
            0_i128
        } else {
            let split_at = digits.len() - drop;
            let mut q = digits_to_i128(&digits[..split_at], "to_1e8_round_half_even q")?;
            let dropped = &digits[split_at..];
            let first_dropped = dropped[0];
            let has_nonzero_tail = dropped[1..].iter().any(|&d| d > 0);
            let round_up =
                first_dropped > 5 || (first_dropped == 5 && (has_nonzero_tail || q % 2 != 0));
            if round_up {
                q = q
                    .checked_add(1)
                    .ok_or_else(|| DomainError::ArithmeticOverflow {
                        context: "to_1e8_round_half_even round_up".to_string(),
                    })?;
            }
            q
        }
    };

    if is_neg && quotient != 0 {
        quotient = quotient
            .checked_neg()
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "to_1e8_round_half_even negate".to_string(),
            })?;
    }
    Ok(quotient)
}

/// Applies symmetric basis-point execution slippage with half-up integer rounding.
///
/// Exact Phase 1A parity:
/// - `BUY`:  `(raw_price_1e8 * (10_000 + slip_bps) + 5_000) / 10_000`
/// - `SELL`: `(raw_price_1e8 * (10_000 - slip_bps) + 5_000) / 10_000`
pub fn compute_exec_price_1e8(
    raw_price_1e8: i128,
    side: Side,
    slip_bps: i128,
) -> Result<i128, DomainError> {
    if raw_price_1e8 <= 0 {
        return Err(DomainError::InvalidPrice {
            symbol: "EXEC".to_string(),
            detail: format!("raw_price_1e8 must be > 0, got {raw_price_1e8}"),
        });
    }
    if !(0..10_000).contains(&slip_bps) {
        return Err(DomainError::InvalidInput {
            detail: format!("slip_bps must be in [0, 9999], got {slip_bps}"),
        });
    }
    let factor = match side {
        Side::Buy => 10_000_i128 + slip_bps,
        Side::Sell => 10_000_i128 - slip_bps,
    };
    let numer = raw_price_1e8
        .checked_mul(factor)
        .and_then(|v| v.checked_add(5_000))
        .ok_or_else(|| DomainError::ArithmeticOverflow {
            context: "compute_exec_price_1e8".to_string(),
        })?;
    Ok(numer / 10_000)
}

/// Share quantity, aggregate cost basis, and T+1 Good Faith Violation lock state for a position.
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct PositionState {
    pub qty_1e8: i128,
    pub cost_basis_1e8: i128,
    pub unsettled_lock_until_date: Option<String>,
}

impl PositionState {
    /// Returns average per-share cost basis in `SCALE_1E8` units (`0` if flat).
    #[must_use]
    pub fn avg_cost_1e8(&self) -> i128 {
        if self.qty_1e8 <= 0 {
            return 0;
        }
        match self.cost_basis_1e8.checked_mul(SCALE_1E8) {
            Some(prod) => prod / self.qty_1e8,
            None => (self.cost_basis_1e8 / self.qty_1e8).saturating_mul(SCALE_1E8),
        }
    }
}

/// Accrued net-of-WHT dividend waiting between `ex_date` and `pay_date`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DividendReceivable {
    pub ticker: String,
    pub ex_date: String,
    pub pay_date: String,
    pub net_amount_1e8: i128,
}

/// Unsettled T+1 sale proceeds lot.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct UnsettledCashLot {
    pub settle_date: String,
    pub amount_1e8: i128,
}

/// Immutable audit record of an executed order in exact `SCALE_1E8` units.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct OrderRecord {
    pub date: String,
    pub ticker: String,
    pub side: Side,
    pub qty_1e8: i128,
    pub raw_price_1e8: i128,
    pub exec_price_1e8: i128,
    pub notional_1e8: i128,
    pub fee_1e8: i128,
    pub round_resid_1e8: i128,
    pub phase: String,
}

/// Point-in-time valuation for a single held position.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PositionSnapshot {
    pub qty_1e8: i128,
    pub cost_basis_1e8: i128,
    pub mtm_1e8: i128,
}

/// Complete mark-to-market double-entry ledger snapshot with exact `drift_1e8 == 0`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LedgerSnapshot {
    pub date: String,
    pub cash_settled_1e8: i128,
    pub cash_unsettled_1e8: i128,
    pub div_receivable_net_1e8: i128,
    pub positions: BTreeMap<String, PositionSnapshot>,
    pub realized_pnl_1e8: i128,
    pub upl_1e8: i128,
    pub cum_div_net_1e8: i128,
    pub cum_fees_1e8: i128,
    pub round_resid_1e8: i128,
    pub equity_mtm_1e8: i128,
    pub reconciled_equity_1e8: i128,
    pub drift_1e8: i128,
}

/// Exact `SCALE_1E8` double-entry portfolio ledger with hard `Drift_1e8 == 0` invariant
/// and cash-account T+1 Good Faith Violation guard.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PortfolioLedger {
    pub initial_capital_1e8: i128,
    pub cash_settled_1e8: i128,
    pub cash_unsettled_1e8: i128,
    pub unsettled_lots: Vec<UnsettledCashLot>,
    pub div_receivables: Vec<DividendReceivable>,
    pub positions: BTreeMap<String, PositionState>,
    pub realized_pnl_1e8: i128,
    pub cum_div_net_1e8: i128,
    pub cum_fees_1e8: i128,
    pub round_resid_1e8: i128,
    pub orders: Vec<OrderRecord>,
    pub max_abs_drift_1e8: i128,
}

impl PortfolioLedger {
    /// Creates a new double-entry ledger funded with `initial_capital_1e8` settled cash.
    pub fn new(initial_capital_1e8: i128) -> Result<Self, DomainError> {
        if initial_capital_1e8 <= 0 {
            return Err(DomainError::InvalidInput {
                detail: format!("initial_capital_1e8 must be > 0, got {initial_capital_1e8}"),
            });
        }
        Ok(Self {
            initial_capital_1e8,
            cash_settled_1e8: initial_capital_1e8,
            cash_unsettled_1e8: 0,
            unsettled_lots: Vec::new(),
            div_receivables: Vec::new(),
            positions: BTreeMap::new(),
            realized_pnl_1e8: 0,
            cum_div_net_1e8: 0,
            cum_fees_1e8: 0,
            round_resid_1e8: 0,
            orders: Vec::new(),
            max_abs_drift_1e8: 0,
        })
    }

    /// Total available cash (settled + unsettled) in `SCALE_1E8`.
    #[must_use]
    pub fn total_cash_1e8(&self) -> i128 {
        self.cash_settled_1e8.saturating_add(self.cash_unsettled_1e8)
    }

    /// Total accrued unpaid net-of-WHT dividends in `SCALE_1E8`.
    #[must_use]
    pub fn div_receivable_net_1e8(&self) -> i128 {
        self.div_receivables
            .iter()
            .fold(0_i128, |acc, r| acc.saturating_add(r.net_amount_1e8))
    }

    /// Debits cash (settled first, then FIFO from unsettled lots).
    /// Returns the latest `settle_date` of any unsettled lot consumed, or `None` if purely settled.
    fn debit_cash(&mut self, amount_1e8: i128) -> Result<Option<String>, DomainError> {
        if amount_1e8 < 0 {
            return Err(DomainError::InvalidInput {
                detail: format!("negative cash debit: {amount_1e8}"),
            });
        }
        if amount_1e8 == 0 {
            return Ok(None);
        }

        let avail = self
            .cash_settled_1e8
            .checked_add(self.cash_unsettled_1e8)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::debit_cash avail".to_string(),
            })?;
        if amount_1e8 > avail {
            return Err(DomainError::InsufficientCash {
                need_1e8: amount_1e8,
                avail_1e8: avail,
            });
        }

        if self.cash_settled_1e8 >= amount_1e8 {
            self.cash_settled_1e8 = self
                .cash_settled_1e8
                .checked_sub(amount_1e8)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "PortfolioLedger::debit_cash settled".to_string(),
                })?;
            return Ok(None);
        }

        let mut rem = amount_1e8
            .checked_sub(self.cash_settled_1e8)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::debit_cash rem".to_string(),
            })?;
        self.cash_settled_1e8 = 0;

        let mut new_lots = Vec::with_capacity(self.unsettled_lots.len());
        let mut latest_consumed_settle: Option<String> = None;

        for lot in &self.unsettled_lots {
            if rem <= 0 {
                new_lots.push(lot.clone());
            } else if lot.amount_1e8 <= rem {
                rem = rem
                    .checked_sub(lot.amount_1e8)
                    .ok_or_else(|| DomainError::ArithmeticOverflow {
                        context: "PortfolioLedger::debit_cash lot full".to_string(),
                    })?;
                if lot.amount_1e8 > 0 {
                    update_max_date(&mut latest_consumed_settle, &lot.settle_date);
                }
            } else {
                let left = lot
                    .amount_1e8
                    .checked_sub(rem)
                    .ok_or_else(|| DomainError::ArithmeticOverflow {
                        context: "PortfolioLedger::debit_cash lot partial".to_string(),
                    })?;
                update_max_date(&mut latest_consumed_settle, &lot.settle_date);
                new_lots.push(UnsettledCashLot {
                    settle_date: lot.settle_date.clone(),
                    amount_1e8: left,
                });
                rem = 0;
            }
        }

        if rem != 0 {
            return Err(DomainError::AccountingDrift {
                date: "DEBIT_CASH".to_string(),
                drift_1e8: rem,
                equity_mtm_1e8: 0,
                reconciled_equity_1e8: 0,
            });
        }

        let mut new_unsettled = 0_i128;
        for lot in &new_lots {
            new_unsettled = new_unsettled
                .checked_add(lot.amount_1e8)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "PortfolioLedger::debit_cash sum unsettled".to_string(),
                })?;
        }
        self.unsettled_lots = new_lots;
        self.cash_unsettled_1e8 = new_unsettled;
        Ok(latest_consumed_settle)
    }

    /// Settles all T+1 unsettled cash lots with `settle_date <= current_date`
    /// and lifts any position GFV locks with `lock_until <= current_date`.
    pub fn settle_cash(&mut self, current_date: &str) -> Result<i128, DomainError> {
        let mut settled_now = 0_i128;
        let mut remaining = Vec::with_capacity(self.unsettled_lots.len());

        for lot in &self.unsettled_lots {
            if lot.settle_date.as_str() <= current_date {
                settled_now = settled_now
                    .checked_add(lot.amount_1e8)
                    .ok_or_else(|| DomainError::ArithmeticOverflow {
                        context: "PortfolioLedger::settle_cash settled_now".to_string(),
                    })?;
            } else {
                remaining.push(lot.clone());
            }
        }

        let mut remaining_unsettled = 0_i128;
        for lot in &remaining {
            remaining_unsettled = remaining_unsettled
                .checked_add(lot.amount_1e8)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "PortfolioLedger::settle_cash remaining".to_string(),
                })?;
        }

        self.cash_settled_1e8 = self
            .cash_settled_1e8
            .checked_add(settled_now)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::settle_cash add settled".to_string(),
            })?;
        self.unsettled_lots = remaining;
        self.cash_unsettled_1e8 = remaining_unsettled;

        for pos in self.positions.values_mut() {
            if let Some(ref lock_date) = pos.unsettled_lock_until_date {
                if lock_date.as_str() <= current_date {
                    pos.unsettled_lock_until_date = None;
                }
            }
        }

        Ok(settled_now)
    }

    /// Accrues a net-of-WHT dividend receivable on `ex_date` for shares currently held.
    pub fn apply_dividend_ex_date(
        &mut self,
        ticker: &str,
        ex_date: &str,
        pay_date: &str,
        raw_div_usd: f64,
        wht_bps: i128,
    ) -> Result<i128, DomainError> {
        if !(0..=10_000).contains(&wht_bps) {
            return Err(DomainError::InvalidInput {
                detail: format!("wht_bps must be in [0, 10000], got {wht_bps}"),
            });
        }
        if !raw_div_usd.is_finite() || raw_div_usd < 0.0 {
            return Err(DomainError::InvalidInput {
                detail: format!("raw_div_usd must be finite and >= 0, got {raw_div_usd}"),
            });
        }

        let held_qty = self.positions.get(ticker).map_or(0, |p| p.qty_1e8);
        if held_qty <= 0 || raw_div_usd <= 0.0 {
            return Ok(0);
        }

        let div_per_share_1e8 = to_1e8_round_half_even(raw_div_usd)?;
        let gross_div = held_qty
            .checked_mul(div_per_share_1e8)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_dividend_ex_date gross".to_string(),
            })?
            / SCALE_1E8;
        let wht = gross_div
            .checked_mul(wht_bps)
            .and_then(|v| v.checked_add(9_999))
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_dividend_ex_date wht".to_string(),
            })?
            / 10_000;
        let net_div = gross_div
            .checked_sub(wht)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_dividend_ex_date net".to_string(),
            })?;

        if net_div > 0 {
            self.div_receivables.push(DividendReceivable {
                ticker: ticker.to_string(),
                ex_date: ex_date.to_string(),
                pay_date: pay_date.to_string(),
                net_amount_1e8: net_div,
            });
            self.cum_div_net_1e8 = self
                .cum_div_net_1e8
                .checked_add(net_div)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "PortfolioLedger::apply_dividend_ex_date cum_div".to_string(),
                })?;
        }
        Ok(net_div)
    }

    /// Pays all accrued net dividends with `pay_date <= current_date` into settled cash.
    pub fn apply_dividend_pay_date(&mut self, current_date: &str) -> Result<i128, DomainError> {
        let mut paid_now = 0_i128;
        let mut remaining = Vec::with_capacity(self.div_receivables.len());

        for rec in &self.div_receivables {
            if rec.pay_date.as_str() <= current_date {
                paid_now = paid_now
                    .checked_add(rec.net_amount_1e8)
                    .ok_or_else(|| DomainError::ArithmeticOverflow {
                        context: "PortfolioLedger::apply_dividend_pay_date paid_now".to_string(),
                    })?;
            } else {
                remaining.push(rec.clone());
            }
        }

        self.cash_settled_1e8 = self
            .cash_settled_1e8
            .checked_add(paid_now)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_dividend_pay_date credit".to_string(),
            })?;
        self.div_receivables = remaining;
        Ok(paid_now)
    }

    /// Applies an exact forward/reverse share split without modifying aggregate cost basis.
    pub fn apply_split(&mut self, ticker: &str, num: f64, den: f64) -> Result<(), DomainError> {
        let (r_num, r_den) = ratio_to_exact_rational(num, den)?;
        if let Some(pos) = self.positions.get_mut(ticker) {
            if pos.qty_1e8 <= 0 {
                return Ok(());
            }
            let scaled = pos
                .qty_1e8
                .checked_mul(r_num)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "PortfolioLedger::apply_split".to_string(),
                })?;
            pos.qty_1e8 = scaled / r_den;
        }
        Ok(())
    }

    /// Executes a BUY order with conservative ceil debit, exact rounding residual tracking,
    /// and automatic T+1 Good Faith Violation lock propagation if unsettled cash is consumed.
    #[allow(clippy::too_many_arguments)]
    pub fn apply_buy(
        &mut self,
        date: &str,
        ticker: &str,
        qty_1e8: i128,
        raw_price_1e8: i128,
        slip_bps: i128,
        fee_1e8: i128,
        phase: &str,
    ) -> Result<OrderRecord, DomainError> {
        validate_no_ptp(ticker)?;
        if qty_1e8 <= 0 {
            return Err(DomainError::InvalidInput {
                detail: format!("BUY qty_1e8 must be > 0, got {qty_1e8}"),
            });
        }
        if fee_1e8 < 0 {
            return Err(DomainError::InvalidInput {
                detail: format!("fee_1e8 must be >= 0, got {fee_1e8}"),
            });
        }

        let exec_p = compute_exec_price_1e8(raw_price_1e8, Side::Buy, slip_bps)?;
        let prod = qty_1e8
            .checked_mul(exec_p)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_buy prod".to_string(),
            })?;
        let notional_floor = prod / SCALE_1E8;
        let cash_out = prod
            .checked_add(SCALE_1E8 - 1)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_buy cash_out".to_string(),
            })?
            / SCALE_1E8;
        let resid = cash_out
            .checked_sub(notional_floor)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_buy resid".to_string(),
            })?;
        if resid != 0 && resid != 1 {
            return Err(DomainError::AccountingDrift {
                date: date.to_string(),
                drift_1e8: resid,
                equity_mtm_1e8: 0,
                reconciled_equity_1e8: 0,
            });
        }

        let total_debit = cash_out
            .checked_add(fee_1e8)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_buy total_debit".to_string(),
            })?;
        let consumed_unsettled_lock = self.debit_cash(total_debit)?;

        let pos = self.positions.entry(ticker.to_string()).or_default();
        pos.qty_1e8 = pos
            .qty_1e8
            .checked_add(qty_1e8)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_buy pos.qty".to_string(),
            })?;
        pos.cost_basis_1e8 = pos
            .cost_basis_1e8
            .checked_add(notional_floor)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_buy pos.basis".to_string(),
            })?;
        if let Some(lock_date) = consumed_unsettled_lock {
            update_max_date(&mut pos.unsettled_lock_until_date, &lock_date);
        }

        self.cum_fees_1e8 = self
            .cum_fees_1e8
            .checked_add(fee_1e8)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_buy cum_fees".to_string(),
            })?;
        self.round_resid_1e8 = self
            .round_resid_1e8
            .checked_add(resid)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_buy round_resid".to_string(),
            })?;

        let rec = OrderRecord {
            date: date.to_string(),
            ticker: ticker.to_string(),
            side: Side::Buy,
            qty_1e8,
            raw_price_1e8,
            exec_price_1e8: exec_p,
            notional_1e8: notional_floor,
            fee_1e8,
            round_resid_1e8: resid,
            phase: phase.to_string(),
        };
        self.orders.push(rec.clone());
        Ok(rec)
    }

    /// Executes a SELL order crediting T+1 unsettled net proceeds and enforcing
    /// the cash-account Good Faith Violation guard (`date >= lock_until`).
    #[allow(clippy::too_many_arguments)]
    pub fn apply_sell(
        &mut self,
        date: &str,
        settle_date: &str,
        ticker: &str,
        qty_1e8: i128,
        raw_price_1e8: i128,
        slip_bps: i128,
        fee_1e8: i128,
        phase: &str,
    ) -> Result<OrderRecord, DomainError> {
        if qty_1e8 <= 0 {
            return Err(DomainError::InvalidInput {
                detail: format!("SELL qty_1e8 must be > 0, got {qty_1e8}"),
            });
        }
        if fee_1e8 < 0 {
            return Err(DomainError::InvalidInput {
                detail: format!("fee_1e8 must be >= 0, got {fee_1e8}"),
            });
        }

        let (held_qty, held_basis, lock_until) = match self.positions.get(ticker) {
            Some(pos) => (
                pos.qty_1e8,
                pos.cost_basis_1e8,
                pos.unsettled_lock_until_date.clone(),
            ),
            None => (0, 0, None),
        };
        if qty_1e8 > held_qty {
            return Err(DomainError::InsufficientShares {
                symbol: ticker.to_string(),
                need_1e8: qty_1e8,
                held_1e8: held_qty,
            });
        }

        if let Some(lock_date) = lock_until {
            if date < lock_date.as_str() {
                return Err(DomainError::GoodFaithViolation {
                    symbol: ticker.to_string(),
                    trade_date: date.to_string(),
                    lock_until: lock_date,
                });
            }
        }

        let exec_p = compute_exec_price_1e8(raw_price_1e8, Side::Sell, slip_bps)?;
        let gross_proceeds = qty_1e8
            .checked_mul(exec_p)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_sell gross".to_string(),
            })?
            / SCALE_1E8;

        let net_p = gross_proceeds
            .checked_sub(fee_1e8)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_sell net_p".to_string(),
            })?;

        // Validate cash cover before mutating position if fee exceeds gross proceeds.
        if net_p < 0 {
            let need = net_p
                .checked_neg()
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "PortfolioLedger::apply_sell neg net_p".to_string(),
                })?;
            let avail = self
                .cash_settled_1e8
                .checked_add(self.cash_unsettled_1e8)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "PortfolioLedger::apply_sell avail".to_string(),
                })?;
            if need > avail {
                return Err(DomainError::InsufficientCash {
                    need_1e8: need,
                    avail_1e8: avail,
                });
            }
        }

        let basis_removed = if qty_1e8 == held_qty {
            held_basis
        } else {
            held_basis
                .checked_mul(qty_1e8)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "PortfolioLedger::apply_sell basis".to_string(),
                })?
                / held_qty
        };

        let pnl_delta = gross_proceeds
            .checked_sub(basis_removed)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_sell pnl_delta".to_string(),
            })?;

        if let Some(pos) = self.positions.get_mut(ticker) {
            if qty_1e8 == held_qty {
                pos.qty_1e8 = 0;
                pos.cost_basis_1e8 = 0;
                pos.unsettled_lock_until_date = None;
            } else {
                pos.qty_1e8 = pos
                    .qty_1e8
                    .checked_sub(qty_1e8)
                    .ok_or_else(|| DomainError::ArithmeticOverflow {
                        context: "PortfolioLedger::apply_sell sub qty".to_string(),
                    })?;
                pos.cost_basis_1e8 = pos
                    .cost_basis_1e8
                    .checked_sub(basis_removed)
                    .ok_or_else(|| DomainError::ArithmeticOverflow {
                        context: "PortfolioLedger::apply_sell sub basis".to_string(),
                    })?;
            }
        }

        self.realized_pnl_1e8 = self
            .realized_pnl_1e8
            .checked_add(pnl_delta)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_sell realized_pnl".to_string(),
            })?;
        self.cum_fees_1e8 = self
            .cum_fees_1e8
            .checked_add(fee_1e8)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::apply_sell cum_fees".to_string(),
            })?;

        if net_p > 0 {
            self.unsettled_lots.push(UnsettledCashLot {
                settle_date: settle_date.to_string(),
                amount_1e8: net_p,
            });
            self.cash_unsettled_1e8 = self
                .cash_unsettled_1e8
                .checked_add(net_p)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "PortfolioLedger::apply_sell add unsettled".to_string(),
                })?;
        } else if net_p < 0 {
            let deficit = net_p
                .checked_neg()
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "PortfolioLedger::apply_sell deficit".to_string(),
                })?;
            let _ = self.debit_cash(deficit)?;
        }

        let rec = OrderRecord {
            date: date.to_string(),
            ticker: ticker.to_string(),
            side: Side::Sell,
            qty_1e8,
            raw_price_1e8,
            exec_price_1e8: exec_p,
            notional_1e8: gross_proceeds,
            fee_1e8,
            round_resid_1e8: 0,
            phase: phase.to_string(),
        };
        self.orders.push(rec.clone());
        Ok(rec)
    }

    /// Asserts exact double-entry zero accounting drift (`Drift_1e8 == 0`) and returns `equity_mtm_1e8`.
    pub fn assert_zero_drift(
        &mut self,
        date: &str,
        prices_1e8: &BTreeMap<String, i128>,
    ) -> Result<i128, DomainError> {
        let snap = self.snapshot(date, prices_1e8)?;
        Ok(snap.equity_mtm_1e8)
    }

    /// Computes a full mark-to-market snapshot and enforces `Drift_1e8 == 0`.
    pub fn snapshot(
        &mut self,
        date: &str,
        prices_1e8: &BTreeMap<String, i128>,
    ) -> Result<LedgerSnapshot, DomainError> {
        let mut pos_mtm_total = 0_i128;
        let mut upl_1e8 = 0_i128;
        let mut pos_summary = BTreeMap::new();

        for (ticker, pos) in &self.positions {
            if pos.qty_1e8 == 0 {
                if pos.cost_basis_1e8 != 0 {
                    return Err(DomainError::AccountingDrift {
                        date: date.to_string(),
                        drift_1e8: pos.cost_basis_1e8,
                        equity_mtm_1e8: 0,
                        reconciled_equity_1e8: 0,
                    });
                }
                continue;
            }
            let price_1e8 = prices_1e8
                .get(ticker)
                .copied()
                .ok_or_else(|| DomainError::InvalidPrice {
                    symbol: ticker.clone(),
                    detail: format!("missing price on {date} for held position {ticker}"),
                })?;
            if price_1e8 <= 0 {
                return Err(DomainError::InvalidPrice {
                    symbol: ticker.clone(),
                    detail: format!("non-positive price_1e8={price_1e8} on {date}"),
                });
            }

            let mtm_i = pos
                .qty_1e8
                .checked_mul(price_1e8)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: format!("PortfolioLedger::snapshot mtm {ticker}"),
                })?
                / SCALE_1E8;
            pos_mtm_total = pos_mtm_total
                .checked_add(mtm_i)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "PortfolioLedger::snapshot pos_mtm_total".to_string(),
                })?;
            let pos_upl = mtm_i
                .checked_sub(pos.cost_basis_1e8)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: format!("PortfolioLedger::snapshot upl {ticker}"),
                })?;
            upl_1e8 = upl_1e8
                .checked_add(pos_upl)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "PortfolioLedger::snapshot total upl".to_string(),
                })?;
            pos_summary.insert(
                ticker.clone(),
                PositionSnapshot {
                    qty_1e8: pos.qty_1e8,
                    cost_basis_1e8: pos.cost_basis_1e8,
                    mtm_1e8: mtm_i,
                },
            );
        }

        let mut div_recv_1e8 = 0_i128;
        for rec in &self.div_receivables {
            div_recv_1e8 = div_recv_1e8
                .checked_add(rec.net_amount_1e8)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "PortfolioLedger::snapshot div_recv".to_string(),
                })?;
        }

        let equity_mtm_1e8 = self
            .cash_settled_1e8
            .checked_add(self.cash_unsettled_1e8)
            .and_then(|v| v.checked_add(div_recv_1e8))
            .and_then(|v| v.checked_add(pos_mtm_total))
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::snapshot equity_mtm".to_string(),
            })?;

        let reconciled_equity_1e8 = self
            .initial_capital_1e8
            .checked_add(self.realized_pnl_1e8)
            .and_then(|v| v.checked_add(upl_1e8))
            .and_then(|v| v.checked_add(self.cum_div_net_1e8))
            .and_then(|v| v.checked_sub(self.cum_fees_1e8))
            .and_then(|v| v.checked_sub(self.round_resid_1e8))
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::snapshot reconciled_equity".to_string(),
            })?;

        let drift_1e8 = equity_mtm_1e8
            .checked_sub(reconciled_equity_1e8)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "PortfolioLedger::snapshot drift".to_string(),
            })?;

        let abs_drift = drift_1e8.abs();
        if abs_drift > self.max_abs_drift_1e8 {
            self.max_abs_drift_1e8 = abs_drift;
        }
        if drift_1e8 != 0 {
            return Err(DomainError::AccountingDrift {
                date: date.to_string(),
                drift_1e8,
                equity_mtm_1e8,
                reconciled_equity_1e8,
            });
        }

        Ok(LedgerSnapshot {
            date: date.to_string(),
            cash_settled_1e8: self.cash_settled_1e8,
            cash_unsettled_1e8: self.cash_unsettled_1e8,
            div_receivable_net_1e8: div_recv_1e8,
            positions: pos_summary,
            realized_pnl_1e8: self.realized_pnl_1e8,
            upl_1e8,
            cum_div_net_1e8: self.cum_div_net_1e8,
            cum_fees_1e8: self.cum_fees_1e8,
            round_resid_1e8: self.round_resid_1e8,
            equity_mtm_1e8,
            reconciled_equity_1e8,
            drift_1e8,
        })
    }
}

fn update_max_date(slot: &mut Option<String>, candidate: &str) {
    match slot {
        Some(existing) => {
            if candidate > existing.as_str() {
                *existing = candidate.to_string();
            }
        }
        None => {
            *slot = Some(candidate.to_string());
        }
    }
}
