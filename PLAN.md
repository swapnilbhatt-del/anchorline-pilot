# Anchorline Capital — News-Driven Pilot: PLAN

> Learning exercise on an Alpaca **paper** account. Nothing here is investment advice.

Status: draft v1, written Wed 9 Dec 2026 (IST). Deadline for submission: ~~Sun 13 Dec~~ Wed 16 Dec 2026 EoD (moved on 12 Dec). Test window unchanged: Mon 14 – Fri 18 Dec 2026.

---

## 1. Architecture

```
                      ┌──────────────────────── one container (always-on host + persistent volume) ────────────────────────┐
                      │                                                                                                      │
  Alpaca News ───┐    │  ┌──────────────── worker (APScheduler, America/New_York + Asia/Kolkata jobs) ────────────────┐     │
  SEC EDGAR  ────┼──► │  │ ingest → dedupe → classify (LLM, strict JSON) → filter tradable → score → size → RISK GATE │     │
  Fed RSS / BLS ─┘    │  │        │                                                                       │            │     │
                      │  │        ▼                                                                       ▼            │     │
                      │  │   news_events / sources                                         orders (client_order_id) ──┼──► Alpaca PAPER
                      │  │                                                                                            │     │  (paper-api only)
                      │  │ exit engine (3 trading days, price triggers) · reconcile · learning loop · cost ledger     │     │
                      │  │ inbox poller (IMAP) → rule parser → validator → rules.yaml version → ack email (SMTP) ─────┼──► squad_1@…
                      │  │ daily report 19:30 IST (HTML + text) · heartbeat every 60 s                                │     │
                      │  └───────────────────────────────────────────┬────────────────────────────────────────────────┘     │
                      │                                              │ SQLite (WAL) on /data volume, migrations             │
                      │  ┌───────────────────────────────────────────┴──────────────┐                                       │
                      │  │ web (FastAPI): /karthik /family /anand /health  (read-only)│ ◄── graders / Karthik / Mr Anand     │
                      │  │ watchdog thread: heartbeat stale → alert email + restart   │                                       │
                      │  └────────────────────────────────────────────────────────────┘                                       │
                      │  supervisor (honcho/supervisord) restarts any process that exits                                     │
                      └──────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

Why one container + SQLite: the web app must read "the same database the live system writes to". A single container on a persistent volume gives that with no network DB dependency, and the supervisor gives in-container restarts. The platform's health check (`/health`) restarts the whole container if it hangs. (Postgres on Supabase is the fallback if the chosen host can't attach a volume.)

## 2. Stack

| Concern | Choice |
|---|---|
| Language | Python 3.12 |
| Scheduler | APScheduler 3.x (`BlockingScheduler`, cron triggers with explicit `ZoneInfo`) |
| Broker / data | `alpaca-py` (TradingClient paper=True, StockHistoricalDataClient feed=IEX, NewsClient) |
| Calendar | `exchange_calendars` (XNYS) + cross-check against Alpaca `/v2/calendar` at startup |
| LLM | Anthropic SDK, structured outputs (`output_config.format` JSON schema) + pydantic re-validation |
| DB | SQLite (WAL) on volume, plain SQL numbered migrations + `schema_version` table |
| Web | FastAPI + Jinja2 templates + Chart.js (CDN), no JS build |
| Email | IMAP (read) + SMTP (send) via env-var credentials; provider TBD (section 13) |
| Tests | pytest, freezegun, fakes for Alpaca/LLM/IMAP |
| Deploy | Dockerfile + `Procfile` (honcho) + `render.yaml`/`fly.toml` depending on host |
| CI | GitHub Actions: pytest + gitleaks secret scan |

## 3. Data model (SQLite)

- `sources(source_id PK, name, type, url, prior_trust, alpha, beta, trust, trials, hits, status, last_updated)`
- `source_trust_log(id, source_id, ts, old_trust, new_trust, trade_id, reason)`
- `raw_items(id PK, source_id, external_id UNIQUE per source, headline, url, published_at, fetched_at, snippet, symbols_json, content_hash)`
- `news_events(event_id PK, canonical_headline, first_published_at, cluster_key, item_ids_json, source_ids_json, status)` — dedup cluster
- `classifications(id, event_id, model, prompt_redacted, output_json, valid, error, input_tokens, output_tokens, cost_usd, ts)`
- `candidates(id, event_id, ticker, direction, confidence, trust_at_score, freshness, score, threshold, decision, reject_reason, cycle_id)`
- `trades(trade_id PK, news_event_id FK NOT NULL, ticker, side, qty, entry_order_id, entry_client_order_id UNIQUE, entry_price, entry_ts, entry_trading_day, exit_deadline_ts, take_profit, stop_loss, reason_json, source_trust_snapshot_json, status[pending|open|closing|closed|cancelled], exit_order_id, exit_client_order_id, exit_price, exit_ts, exit_reason, gross_return, net_return, hit)`
- `orders(client_order_id PK, alpaca_order_id, trade_id, side, type, limit_price, qty, status, filled_qty, filled_avg_price, submitted_at, updated_at, raw_json)`
- `gate_decisions(id, ts, client_order_id, ticker, passed, failed_rules_json, snapshot_json)`
- `rules_versions(version, effective_at, applied_at, source_email_id, original_text, diff_json)` (mirrored in `config/rules.yaml`)
- `emails(id, message_id UNIQUE, from_addr, auth_results, subject, received_at, status[accepted|ignored|clarify|rejected], parsed_json, reply_message_id)`
- `portfolio_snapshots(ts, equity, cash, positions_json)`; `family_shares(family_id, name, share, is_placeholder, effective_at)`
- `cost_ledger(date, kind[llm|hosting|data], detail, usd)`; `heartbeats(component, ts, info)`; `cycles(cycle_id, started, finished, summary)`; `lessons(id, ts, trade_id, source_id, text)`

Every trade row is written **before** the order is submitted (status `pending`), with the full reason, so no order can exist without a reason.

## 4. Risk gate (deterministic, `anchorline/risk/gate.py`)

Pure function `check(order_intent, account_snapshot, rules, context) -> GateResult(passed, failures[])`. Every check runs (not short-circuit) so the log shows all failures.

| # | Check | Source |
|---|---|---|
| G1 | Base URL is exactly `https://paper-api.alpaca.markets` (also asserted at process start; process exits otherwise) | Rule 1 |
| G2 | `news_event_id` present and resolves to a stored event with ≥1 item having URL + published_at + snippet | Rule 2 |
| G3 | Entry: side=buy only (long-only), qty>0, whole shares, no short (sell qty ≤ held qty) | Rule 5 |
| G4 | Post-trade position value ≤ `max_position_pct` (10%, hard ceiling) of current equity, using limit price | Rule 4 |
| G5 | Post-trade cash ≥ `cash_buffer_pct` × equity (5%) and ≥ 0, counting open buy orders' reserved cash; `buying_power` never relied on beyond cash (no margin) | Rule 5 |
| G6 | Asset is `us_equity`, `tradable`, `status=active`, on NYSE/NASDAQ/ARCA/AMEX/BATS | Rule 9 |
| G7 | Not a duplicate: no open order or open trade for (ticker) and no trade already for (event_id, ticker); client_order_id unused | Rule 9 |
| G8 | Daily order count < `max_orders_per_day` | Rule 9 |
| G9 | Entries only: not PAUSED; market open; not within `no_entry_minutes_before_close`; time exit computable | §6 / §2 |
| G10 | Entry date allows the time exit to fall inside the pilot rules (see open question Q3) | Rule 3/8 |

Exits (sell to close) pass G1, G3, G6, G7 (dup exit) only — they must never be blocked by caps, PAUSE, or order count. Drift: every cycle recomputes weights; a position > 10% is flagged and trimmed back to 10% (configurable: trim vs alert-only).

Hard rules live in code constants (`HARD_LIMITS`); `rules.yaml` may only tighten them. Email changes that try to loosen them are refused.

## 5. Decision pipeline per cycle

1. **Ingest** (every 2 min): Alpaca News REST since cursor; EDGAR current-filings Atom for forms 8-K/10-Q/10-K/4/6-K/SC 13D (UA header, ≤5 req/s); Fed press RSS; BLS calendar (macro events map to ETFs only, e.g. SPY/TLT/XLF, if enabled).
2. **Dedupe**: cluster by ticker set ∩ + headline token Jaccard ≥ 0.6 within 6 h, or same URL/content hash. One `news_events` row; all contributing sources attached.
3. **Classify** (decision cycle, every 10 min 09:35–15:30 ET; also immediately for high-priority items): LLM with strict JSON schema `{event_type, tickers[], direction, expected_magnitude_pct, horizon_days, confidence, rationale, is_actionable}`. Pre-filter cheaply first (has tradable symbols, not a recap/listicle, fresh < 90 min) to keep cost down. Invalid output → rejected + logged.
4. **Tradable filter**: Alpaca asset cache refreshed daily.
5. **Score**: `confidence × source_trust × freshness`, freshness = `exp(-age_min / tau)` (tau 45 min). Multi-source events use max trust + small corroboration bonus (capped). Below `min_score` → no trade, reason logged.
6. **Size**: `target_weight = min(max_position_pct, base_weight × score / min_score)` → trust visibly scales size. Then floor to whole shares, then gate.
7. **Order**: limit buy at `ask × (1 + band_bps)` (band 20 bps), `time_in_force=day`, client_order_id = `al-{event_id[:8]}-{ticker}-{yyyymmdd}-e`. Unfilled after N min → cancel; partial fill → trade sized to filled qty.
8. **Exit**: every cycle and a dedicated 15:45 ET job. Time exit always runs; price exit (TP/SL from expected magnitude, set at entry) checked every 2 min on latest IEX trade.

Long-only in v1 (negative news → no trade, logged as "bearish, shorting disallowed"). Rationale in DECISIONS.md.

## 6. Learning loop

On close: net_return = (exit − entry)/entry − `cost_bps` (10 bps round trip spread assumption; Alpaca paper has no commissions). `hit` = net_return > 0 (or TP touched). For each contributing source: decay α,β by λ=0.9 toward prior, add hit/miss, trust = α/(α+β) clamped to [0.15, 0.90]. Log to `source_trust_log` + `lessons`. Trust feeds step 5 next cycle.

## 7. Email

- Poll IMAP every 2 min, 24/7. Accept only if `From` address == `squad_1@pg27.mesaschool.co` **and** `Authentication-Results` shows DMARC/DKIM pass for that domain (anti-spoof). Everything else → `ignored`, logged.
- Commands: `PAUSE`, `RESUME` (keyword match, deterministic). Everything else → LLM parses into a change against a **whitelist** of keys with bounds (`min_score`, `max_position_pct`≤0.10, `cash_buffer_pct`≥0.05, `max_orders_per_day`, `take_profit_pct`, `stop_loss_pct`, `source_status`, `blocked_tickers`, `allowed_event_types`, …). Deterministic validator re-checks. Ambiguous / out-of-whitelist / conflicts with hard rules → clarification reply, rule unchanged.
- Applied changes: new version appended to `config/rules.yaml` (persisted on the volume, mirrored to DB) with timestamp + original text; effective at next cycle boundary; ack email within ~2–4 min stating old→new and exact effective time (ET + IST).
- Daily report 19:30 IST Mon–Fri, plus Sat 19 Dec for the final Friday session (see Q5). HTML + plain text, one screen.

## 8. Schedule (all jobs carry explicit zones; no hard-coded offsets)

| Job | When |
|---|---|
| heartbeat | every 60 s |
| inbox poll | every 2 min, always |
| news ingest | every 2 min, 08:00–16:00 ET on trading days |
| decision cycle (incl. exit check, drift, reconcile) | every 10 min, 09:35–15:55 ET |
| price-exit check | every 2 min, 09:31–15:59 ET |
| forced time exit | 15:45 ET on exit day (retry 15:52 with market order) |
| EOD snapshot + learning | 16:10 ET |
| daily report | 19:30 Asia/Kolkata |
| startup reconcile | on every process start |

NYSE check: 14–18 Dec 2026 are all full trading days (Christmas observed Fri 25 Dec; no early close in the window). Unit test asserts this from `exchange_calendars`.

## 9. Milestones (target dates IST)

| M | Content | Target |
|---|---|---|
| M1 | Skeleton, config, migrations, calendar, risk gate, trust math + unit tests | Wed 9 Dec |
| M2 | Alpaca adapter (paper guard), ingest (Alpaca/EDGAR/Fed/BLS), dedupe, LLM classify + cost ledger | Thu 10 Dec AM |
| M3 | Scoring, sizing, orders, reconcile/idempotency, exit engine, learning loop | Thu 10 Dec |
| M4 | Email in/out, rule parser + versioning, PAUSE/RESUME, daily report | Thu 10 Dec |
| M5 | Dashboard (3 views) + /health + watchdog; Docker; deploy | Thu 10 Dec evening (first dry run) |
| M6 | Replay test, restart test, Fri 11 dry run, README, samples, secret scan, submission | Fri 11 – Wed 16 Dec (deadline moved from Sun 13) |

## 10. Open questions (decisions I need from you are in section 13 of the brief; these are interpretation calls with my default)

- **Q1 "within three trading days"** — default: entry day = day 1, forced exit at 15:45 ET on trading day 3 (Mon→Wed). Configurable.
- **Q2 Closing everything by Fri 18 Dec** — with Q1, entries after Wed 16 Dec can't close by the 18th. Default: entries allowed through Thu 17; positions opened Thu/Fri still exit on their time limit; plus an optional "flatten at 15:45 ET Fri 18 Dec" flag (default ON) so the closed-trade count is final.
- **Q3 Dry-run trades (10–11 Dec)** — default: they're real paper trades with real news but tagged `phase=dry_run` and do NOT count toward the 20.
- **Q4 Short selling** — the brief bans shorting, so bearish news is logged but not traded (no inverse ETFs either). Default: long-only.
- **Q5 Report days** — default Mon 14 – Sat 19 Dec at 19:30 IST (Sat covers the Fri 18 session), plus dry-run reports 10–12 Dec.
- **Q6 Trust "hit"** — default: net return > 0 after 10 bps cost.
