//! Pure-std Gregorian ISO-8601 calendar arithmetic (Howard Hinnant civil-date algorithms).

use std::fmt;

use serde::{Deserialize, Serialize};

use crate::domain::types::DomainError;

const SECS_PER_DAY: i64 = 86_400;
const NY_EST_OFFSET_SECS: i64 = 5 * 3_600;

/// Validated proleptic Gregorian calendar date (`YYYY-MM-DD`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub struct IsoDate {
    pub year: i32,
    pub month: u8,
    pub day: u8,
}

impl IsoDate {
    /// Constructs a validated calendar date.
    pub fn new(year: i32, month: u8, day: u8) -> Result<Self, DomainError> {
        if !(1..=12).contains(&month) {
            return Err(DomainError::InvalidInput {
                detail: format!("invalid month {month} in date {year:04}-{month:02}-{day:02}"),
            });
        }
        let max_day = days_in_month(year, month);
        if day < 1 || day > max_day {
            return Err(DomainError::InvalidInput {
                detail: format!(
                    "invalid day {day} for {year:04}-{month:02} (max {max_day})"
                ),
            });
        }
        Ok(Self { year, month, day })
    }

    /// Parses a strict `"YYYY-MM-DD"` ISO-8601 date string.
    pub fn parse(s: &str) -> Result<Self, DomainError> {
        let trimmed = s.trim();
        let bytes = trimmed.as_bytes();
        if !trimmed.is_ascii() || bytes.len() != 10 || bytes[4] != b'-' || bytes[7] != b'-' {
            return Err(DomainError::InvalidInput {
                detail: format!("invalid ISO date format '{s}' (must be YYYY-MM-DD)"),
            });
        }
        let year = trimmed[0..4]
            .parse::<i32>()
            .map_err(|_| DomainError::InvalidInput {
                detail: format!("invalid year in ISO date '{s}'"),
            })?;
        let month = trimmed[5..7]
            .parse::<u8>()
            .map_err(|_| DomainError::InvalidInput {
                detail: format!("invalid month in ISO date '{s}'"),
            })?;
        let day = trimmed[8..10]
            .parse::<u8>()
            .map_err(|_| DomainError::InvalidInput {
                detail: format!("invalid day in ISO date '{s}'"),
            })?;
        Self::new(year, month, day)
    }

    /// Formats the date as `"YYYY-MM-DD"`.
    #[must_use]
    pub fn format(self) -> String {
        format!("{:04}-{:02}-{:02}", self.year, self.month, self.day)
    }

    /// Formats the year and month as `"YYYY-MM"`.
    #[must_use]
    pub fn year_month(self) -> String {
        format!("{:04}-{:02}", self.year, self.month)
    }

    /// Returns signed days elapsed since `1970-01-01` (Howard Hinnant `days_from_civil`).
    #[must_use]
    pub fn days_since_unix_epoch(self) -> i64 {
        let y = i64::from(self.year) - if self.month <= 2 { 1 } else { 0 };
        let era = y.div_euclid(400);
        let yoe = y - era * 400;
        let m = i64::from(self.month);
        let d = i64::from(self.day);
        let doy = (153 * (m + if m > 2 { -3 } else { 9 }) + 2) / 5 + d - 1;
        let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
        era * 146_097 + doe - 719_468
    }

    /// Constructs an `IsoDate` from signed days since `1970-01-01` (`civil_from_days`).
    pub fn from_days_since_unix_epoch(days: i64) -> Result<Self, DomainError> {
        let z = days
            .checked_add(719_468)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "IsoDate::from_days_since_unix_epoch".to_string(),
            })?;
        let era = z.div_euclid(146_097);
        let doe = z - era * 146_097;
        let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
        let y = yoe + era * 400;
        let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
        let mp = (5 * doy + 2) / 153;
        let d = doy - (153 * mp + 2) / 5 + 1;
        let m = mp + if mp < 10 { 3 } else { -9 };
        let year_i64 = y + if m <= 2 { 1 } else { 0 };
        let year = i32::try_from(year_i64).map_err(|_| DomainError::ArithmeticOverflow {
            context: "IsoDate year out of i32 range".to_string(),
        })?;
        let month = u8::try_from(m).map_err(|_| DomainError::ArithmeticOverflow {
            context: "IsoDate month out of u8 range".to_string(),
        })?;
        let day = u8::try_from(d).map_err(|_| DomainError::ArithmeticOverflow {
            context: "IsoDate day out of u8 range".to_string(),
        })?;
        Self::new(year, month, day)
    }

    /// Adds signed calendar days to this date.
    pub fn add_days(self, delta_days: i64) -> Result<Self, DomainError> {
        let new_days = self
            .days_since_unix_epoch()
            .checked_add(delta_days)
            .ok_or_else(|| DomainError::ArithmeticOverflow {
                context: "IsoDate::add_days".to_string(),
            })?;
        Self::from_days_since_unix_epoch(new_days)
    }

    /// Converts a Unix timestamp (seconds) to a UTC calendar date.
    pub fn from_unix_secs_utc(unix_secs: i64) -> Result<Self, DomainError> {
        let days = unix_secs.div_euclid(SECS_PER_DAY);
        Self::from_days_since_unix_epoch(days)
    }

    /// Converts a Unix timestamp (seconds) to fixed New York EST (UTC-5) calendar date.
    ///
    /// Matches Phase 1A `_NY_FIXED_TZ = timezone(timedelta(hours=-5))` so NYSE timestamps
    /// (13:30-21:00 UTC) always map identically to their New York trading session date.
    pub fn from_unix_secs_ny_est(unix_secs: i64) -> Result<Self, DomainError> {
        let shifted =
            unix_secs
                .checked_sub(NY_EST_OFFSET_SECS)
                .ok_or_else(|| DomainError::ArithmeticOverflow {
                    context: "IsoDate::from_unix_secs_ny_est".to_string(),
                })?;
        Self::from_unix_secs_utc(shifted)
    }

    /// Returns ISO weekday where Monday = 1 and Sunday = 7.
    #[must_use]
    pub fn weekday_mon1_sun7(self) -> u8 {
        // 1970-01-01 was Thursday (4).
        let idx = (self.days_since_unix_epoch() + 3).rem_euclid(7) + 1;
        idx as u8
    }
}

impl fmt::Display for IsoDate {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{:04}-{:02}-{:02}", self.year, self.month, self.day)
    }
}

#[must_use]
const fn is_leap_year(year: i32) -> bool {
    (year % 4 == 0 && year % 100 != 0) || (year % 400 == 0)
}

#[must_use]
const fn days_in_month(year: i32, month: u8) -> u8 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if is_leap_year(year) {
                29
            } else {
                28
            }
        }
        _ => 0,
    }
}
