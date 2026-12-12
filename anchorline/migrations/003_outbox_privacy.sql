-- Outgoing mail queue. Render's free plan blocks outbound SMTP, so the worker queues mail here and a
-- GitHub Actions job (scripts/outbox_relay.py) fetches it over HTTPS and sends it through Gmail SMTP.
CREATE TABLE outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL,
  to_addr TEXT NOT NULL,
  subject TEXT NOT NULL,
  text_body TEXT NOT NULL,
  html_body TEXT,
  in_reply_to TEXT,
  sent_at TEXT,
  attempts INTEGER NOT NULL DEFAULT 0
);

-- Privacy: mail from anyone other than the authorised commander is never shown or kept in detail.
UPDATE emails SET from_addr = '(other sender)', to_addr = NULL, subject = '(hidden)', reason = 'not the authorised sender',
  parsed_json = NULL, body_excerpt = NULL
WHERE direction = 'in' AND status = 'ignored';
