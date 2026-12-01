//! Hard IRS Section 1446(f) Publicly Traded Partnership (PTP) prohibition guard.

use crate::domain::types::DomainError;

/// Exact Phase 1A forbidden PTP ticker list (10% gross proceeds withholding hazard for NRA accounts).
pub const FORBIDDEN_PTP_TICKERS: [&str; 20] = [
    "DBC", "UUP", "USO", "UNG", "DBA", "DBB", "DBE", "DBP", "DBO", "GSG", "USL", "UCO", "SCO",
    "BOIL", "KOLD", "UVXY", "SVXY", "VIXY", "VIXM", "UDN",
];

/// Rejects any forbidden PTP ticker (case-insensitive, trimmed).
pub fn validate_no_ptp(symbol: &str) -> Result<(), DomainError> {
    let normalized = symbol.trim().to_ascii_uppercase();
    if FORBIDDEN_PTP_TICKERS.contains(&normalized.as_str()) {
        return Err(DomainError::PtpViolation { symbol: normalized });
    }
    Ok(())
}

/// Validates every symbol in a slice against the forbidden PTP list.
pub fn validate_universe_no_ptp<S: AsRef<str>>(symbols: &[S]) -> Result<(), DomainError> {
    for sym in symbols {
        validate_no_ptp(sym.as_ref())?;
    }
    Ok(())
}
