CREATE TABLE sources (
  source_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  type TEXT NOT NULL,
  url TEXT,
  prior_trust REAL NOT NULL,
  alpha REAL NOT NULL,
  beta REAL NOT NULL,
  trust REAL NOT NULL,
  trials INTEGER NOT NULL DEFAULT 0,
  hits INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'active',
  notes TEXT,
  last_updated TEXT NOT NULL
);

CREATE TABLE source_trust_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  ts TEXT NOT NULL,
  old_trust REAL NOT NULL,
  new_trust REAL NOT NULL,
  trade_id TEXT,
  reason TEXT NOT NULL
);

CREATE TABLE raw_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  external_id TEXT NOT NULL,
  headline TEXT NOT NULL,
  url TEXT,
  published_at TEXT NOT NULL,
  fetched_at TEXT NOT NULL,
  snippet TEXT,
  symbols_json TEXT NOT NULL DEFAULT '[]',
  content_hash TEXT NOT NULL,
  event_id TEXT,
  UNIQUE (source_id, external_id)
);
CREATE INDEX idx_raw_items_published ON raw_items(published_at);

CREATE TABLE news_events (
  event_id TEXT PRIMARY KEY,
  canonical_headline TEXT NOT NULL,
  first_published_at TEXT NOT NULL,
  symbols_json TEXT NOT NULL DEFAULT '[]',
  source_ids_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'new',      -- new|classified|skipped|traded
  skip_reason TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE classifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL REFERENCES news_events(event_id),
  ts TEXT NOT NULL,
  model TEXT NOT NULL,
  prompt_redacted TEXT NOT NULL,
  output_json TEXT,
  valid INTEGER NOT NULL,
  error TEXT,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0
);

CREATE TABLE cycles (
  cycle_id TEXT PRIMARY KEY,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  summary_json TEXT
);

CREATE TABLE candidates (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  cycle_id TEXT,
  event_id TEXT NOT NULL REFERENCES news_events(event_id),
  ticker TEXT NOT NULL,
  direction TEXT NOT NULL,
  confidence REAL NOT NULL,
  trust REAL NOT NULL,
  freshness REAL NOT NULL,
  score REAL NOT NULL,
  threshold REAL NOT NULL,
  decision TEXT NOT NULL,                 -- trade|reject
  reject_reason TEXT,
  ts TEXT NOT NULL
);

CREATE TABLE trades (
  trade_id TEXT PRIMARY KEY,
  news_event_id TEXT NOT NULL REFERENCES news_events(event_id),
  phase TEXT NOT NULL DEFAULT 'pilot',     -- dry_run|pilot
  ticker TEXT NOT NULL,
  side TEXT NOT NULL,
  qty REAL NOT NULL,
  filled_qty REAL NOT NULL DEFAULT 0,
  entry_client_order_id TEXT NOT NULL UNIQUE,
  entry_order_id TEXT,
  entry_limit REAL,
  entry_price REAL,
  entry_ts TEXT,
  entry_trading_day TEXT,
  exit_deadline_ts TEXT,
  take_profit REAL,
  stop_loss REAL,
  reason_json TEXT NOT NULL,
  source_trust_snapshot_json TEXT NOT NULL,
  status TEXT NOT NULL,                    -- pending|open|closing|closed|cancelled
  exit_client_order_id TEXT UNIQUE,
  exit_order_id TEXT,
  exit_price REAL,
  exit_ts TEXT,
  exit_reason TEXT,
  gross_return REAL,
  net_return REAL,
  pnl_usd REAL,
  hit INTEGER,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX idx_trades_status ON trades(status);

CREATE TABLE orders (
  client_order_id TEXT PRIMARY KEY,
  alpaca_order_id TEXT,
  trade_id TEXT REFERENCES trades(trade_id),
  side TEXT NOT NULL,
  type TEXT NOT NULL,
  ticker TEXT NOT NULL,
  qty REAL NOT NULL,
  limit_price REAL,
  status TEXT NOT NULL,
  filled_qty REAL NOT NULL DEFAULT 0,
  filled_avg_price REAL,
  submitted_at TEXT,
  updated_at TEXT NOT NULL,
  raw_json TEXT
);

CREATE TABLE gate_decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  client_order_id TEXT NOT NULL,
  ticker TEXT NOT NULL,
  purpose TEXT NOT NULL,
  passed INTEGER NOT NULL,
  failures_json TEXT NOT NULL,
  snapshot_json TEXT NOT NULL
);

CREATE TABLE rules_versions (
  version INTEGER PRIMARY KEY,
  effective_at TEXT NOT NULL,
  applied_at TEXT NOT NULL,
  author TEXT NOT NULL,
  email_message_id TEXT,
  original_text TEXT NOT NULL,
  diff_json TEXT NOT NULL
);

CREATE TABLE emails (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id TEXT NOT NULL UNIQUE,
  direction TEXT NOT NULL,                -- in|out
  from_addr TEXT,
  to_addr TEXT,
  subject TEXT,
  received_at TEXT NOT NULL,
  status TEXT NOT NULL,                   -- accepted|ignored|clarify|rejected|sent|failed
  reason TEXT,
  parsed_json TEXT,
  body_excerpt TEXT
);

CREATE TABLE portfolio_snapshots (
  ts TEXT PRIMARY KEY,
  equity REAL NOT NULL,
  cash REAL NOT NULL,
  positions_json TEXT NOT NULL
);

CREATE TABLE family_shares (
  family_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  share REAL NOT NULL,
  is_placeholder INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL
);

CREATE TABLE cost_ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT NOT NULL,
  ts TEXT NOT NULL,
  kind TEXT NOT NULL,                     -- llm|hosting|data
  detail TEXT,
  usd REAL NOT NULL
);
CREATE INDEX idx_cost_day ON cost_ledger(day);

CREATE TABLE heartbeats (
  component TEXT PRIMARY KEY,
  ts TEXT NOT NULL,
  info TEXT
);

CREATE TABLE lessons (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  trade_id TEXT,
  source_id TEXT,
  text TEXT NOT NULL
);

CREATE TABLE kv (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
