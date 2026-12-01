//! Atomic file-backed state persistence and append-only FNV-1a JSONL audit journal.

use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};

use crate::ports::{AuditLedgerEntry, PersistedState, PortError, StateStorePort};

/// Filesystem implementation of `StateStorePort` using `.tmp` + `sync_all` + atomic `rename`.
#[derive(Debug, Clone)]
pub struct FileStateStore {
    state_dir: PathBuf,
    state_file: PathBuf,
    audit_file: PathBuf,
    drain_lock_file: PathBuf,
}

impl FileStateStore {
    /// Creates a new `FileStateStore` rooted at `state_dir` with kill-switch path `drain_lock_file`.
    #[must_use]
    pub fn new(state_dir: impl Into<PathBuf>, drain_lock_file: impl Into<PathBuf>) -> Self {
        let dir = state_dir.into();
        let state_file = dir.join("state.json");
        let audit_file = dir.join("audit_ledger.jsonl");
        Self {
            state_dir: dir,
            state_file,
            audit_file,
            drain_lock_file: drain_lock_file.into(),
        }
    }

    /// Path to the persisted JSON state file.
    #[must_use]
    pub fn state_file(&self) -> &Path {
        &self.state_file
    }

    /// Path to the append-only JSONL audit journal.
    #[must_use]
    pub fn audit_file(&self) -> &Path {
        &self.audit_file
    }

    /// Path to the operator `DRAIN_MODE.lock` kill-switch file.
    #[must_use]
    pub fn drain_lock_file(&self) -> &Path {
        &self.drain_lock_file
    }
}

impl StateStorePort for FileStateStore {
    fn load_state(&self) -> Result<Option<PersistedState>, PortError> {
        if !self.state_file.exists() {
            return Ok(None);
        }
        let raw = fs::read_to_string(&self.state_file).map_err(|e| PortError::Io {
            context: format!("read state '{}'", self.state_file.display()),
            message: e.to_string(),
        })?;
        let state: PersistedState =
            serde_json::from_str(&raw).map_err(|e| PortError::Serialization {
                context: format!("parse state '{}'", self.state_file.display()),
                message: e.to_string(),
            })?;
        Ok(Some(state))
    }

    fn save_state_atomic(&self, state: &PersistedState) -> Result<(), PortError> {
        fs::create_dir_all(&self.state_dir).map_err(|e| PortError::Io {
            context: format!("create state dir '{}'", self.state_dir.display()),
            message: e.to_string(),
        })?;

        let mut payload =
            serde_json::to_string_pretty(state).map_err(|e| PortError::Serialization {
                context: "serialize PersistedState".to_string(),
                message: e.to_string(),
            })?;
        payload.push('\n');

        let tmp_path = self.state_dir.join("state.json.tmp");
        {
            let mut tmp_file = File::create(&tmp_path).map_err(|e| PortError::Io {
                context: format!("create temp state '{}'", tmp_path.display()),
                message: e.to_string(),
            })?;
            tmp_file
                .write_all(payload.as_bytes())
                .map_err(|e| PortError::Io {
                    context: format!("write temp state '{}'", tmp_path.display()),
                    message: e.to_string(),
                })?;
            tmp_file.sync_all().map_err(|e| PortError::Io {
                context: format!("sync temp state '{}'", tmp_path.display()),
                message: e.to_string(),
            })?;
        }

        fs::rename(&tmp_path, &self.state_file).map_err(|e| PortError::Io {
            context: format!(
                "atomic rename '{}' -> '{}'",
                tmp_path.display(),
                self.state_file.display()
            ),
            message: e.to_string(),
        })?;
        Ok(())
    }

    fn append_audit_entry(&self, entry: &AuditLedgerEntry) -> Result<(), PortError> {
        fs::create_dir_all(&self.state_dir).map_err(|e| PortError::Io {
            context: format!("create audit dir '{}'", self.state_dir.display()),
            message: e.to_string(),
        })?;

        let mut finalized = entry.clone();
        if finalized.checksum_fnv1a64.trim().is_empty() {
            finalized.checksum_fnv1a64 = finalized.compute_checksum_hex();
        }

        let mut line =
            serde_json::to_string(&finalized).map_err(|e| PortError::Serialization {
                context: "serialize AuditLedgerEntry".to_string(),
                message: e.to_string(),
            })?;
        line.push('\n');

        let mut file = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&self.audit_file)
            .map_err(|e| PortError::Io {
                context: format!("open audit journal '{}'", self.audit_file.display()),
                message: e.to_string(),
            })?;
        file.write_all(line.as_bytes()).map_err(|e| PortError::Io {
            context: format!("append audit journal '{}'", self.audit_file.display()),
            message: e.to_string(),
        })?;
        file.sync_all().map_err(|e| PortError::Io {
            context: format!("sync audit journal '{}'", self.audit_file.display()),
            message: e.to_string(),
        })?;
        Ok(())
    }

    fn drain_lock_exists(&self) -> Result<bool, PortError> {
        Ok(self.drain_lock_file.exists())
    }
}
