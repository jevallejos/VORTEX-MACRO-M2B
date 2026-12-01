#![forbid(unsafe_code)]

//! VORTEX-MACRO-M2B Hexagonal Clean DDD Execution Engine.
//!
//! Layers:
//! - `domain`: pure deterministic financial mathematics, exact SCALE_1E8 ledger,
//!   anti-PTP guard, Yang-Zhang volatility, TSMOM-RP strategy, rebalancer, and gap guard.
//! - `ports`: trait boundaries and DTOs separating core logic from external IO.
//! - `application`: multi-layer live safety locks, golden vector parity verifier,
//!   and monthly execution cycle orchestration.
//! - `adapters`: pure-std crypto/hashing, atomic state store, Yahoo Finance raw history,
//!   Alpaca REST broker client, Telegram alerts, and deterministic test doubles.

pub mod adapters;
pub mod application;
pub mod domain;
pub mod ports;
