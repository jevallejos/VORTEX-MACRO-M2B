//! Optional Telegram operator alert notifier with deterministic secret redaction.

use std::fmt;
use std::time::Duration;

use crate::ports::{NotifierPort, PortError};

/// Replaces every non-empty secret substring in `input` with `"[REDACTED]"`.
#[must_use]
pub fn redact_secrets(input: &str, secrets: &[&str]) -> String {
    let mut sanitized = input.to_string();
    for secret in secrets {
        if !secret.is_empty() {
            sanitized = sanitized.replace(secret, "[REDACTED]");
        }
    }
    sanitized
}

/// Telegram Bot API notifier implementing `NotifierPort` (no-op when credentials are unset).
#[derive(Clone)]
pub struct TelegramNotifier {
    bot_token: Option<String>,
    chat_id: Option<String>,
    secrets_to_redact: Vec<String>,
    agent: ureq::Agent,
}

impl fmt::Debug for TelegramNotifier {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("TelegramNotifier")
            .field("configured", &(self.bot_token.is_some() && self.chat_id.is_some()))
            .field("bot_token", &"[REDACTED]")
            .field("chat_id", &self.chat_id)
            .finish()
    }
}

impl TelegramNotifier {
    /// Creates a Telegram notifier; if `bot_token` or `chat_id` is empty/None, notifications are no-ops.
    #[must_use]
    pub fn new(
        bot_token: Option<String>,
        chat_id: Option<String>,
        secrets_to_redact: Vec<String>,
    ) -> Self {
        let clean_token = bot_token
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty());
        let clean_chat = chat_id
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty());
        let agent = ureq::AgentBuilder::new()
            .timeout_connect(Duration::from_secs(5))
            .timeout_read(Duration::from_secs(10))
            .timeout_write(Duration::from_secs(5))
            .build();
        Self {
            bot_token: clean_token,
            chat_id: clean_chat,
            secrets_to_redact,
            agent,
        }
    }

    /// Creates an inert no-op notifier for dry-runs and offline tools.
    #[must_use]
    pub fn noop() -> Self {
        Self::new(None, None, Vec::new())
    }
}

impl NotifierPort for TelegramNotifier {
    fn notify(&self, level: &str, message: &str) -> Result<(), PortError> {
        let (Some(ref token), Some(ref chat_id)) = (&self.bot_token, &self.chat_id) else {
            return Ok(());
        };

        let mut secret_refs: Vec<&str> = self.secrets_to_redact.iter().map(String::as_str).collect();
        secret_refs.push(token.as_str());

        let clean_msg = redact_secrets(message, &secret_refs);
        let text = format!("[VORTEX-MACRO-M2B][{}] {clean_msg}", level.trim().to_ascii_uppercase());

        let payload = serde_json::json!({
            "chat_id": chat_id,
            "text": text,
        });
        let body = serde_json::to_string(&payload).map_err(|e| PortError::Serialization {
            context: "TelegramNotifier::notify".to_string(),
            message: e.to_string(),
        })?;

        let url = format!("https://api.telegram.org/bot{token}/sendMessage");
        let resp = self
            .agent
            .post(&url)
            .set("Content-Type", "application/json")
            .send_string(&body);

        match resp {
            Ok(_) => Ok(()),
            Err(ureq::Error::Status(code, _)) => Err(PortError::Http {
                context: "TelegramNotifier::notify".to_string(),
                status: Some(code),
                message: format!("Telegram API returned HTTP {code}"),
            }),
            Err(ureq::Error::Transport(t)) => Err(PortError::Http {
                context: "TelegramNotifier::notify".to_string(),
                status: None,
                message: redact_secrets(&t.to_string(), &secret_refs),
            }),
        }
    }
}
