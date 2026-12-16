# Anchorline Capital — News-Driven Pilot

An autonomous, news-driven trading system for US stocks on an **Alpaca paper account** ($100,000 of paper money, real prices). It reads news, SEC filings and regulator releases, asks an LLM (Google Gemini by default; Claude supported) to classify each event, sizes positions under a deterministic risk gate, sells every position within three NYSE trading days, learns which sources to trust, emails a daily report, takes rule changes by email, and serves a live read-only dashboard.

> **Learning exercise. Not investment advice.** Paper trading only; no real money is involved.

- Plan: [PLAN.md](PLAN.md) · Design decisions: [DECISIONS.md](DECISIONS.md) · Rules + version history: [config/rules.yaml](config/rules.yaml)
- Samples: [samples/](samples/) — real report and trade log from the 11 Dec dry run (`live_*`), real-news replays (`replay_*`); format examples with trades in `samples/synthetic/` (labelled SYNTHETIC)
- Submission checklist: [SUBMISSION.md](SUBMISSION.md)

## Architecture

```
 Alpaca News ─┐                      ┌──── one free Render container; state snapshotted to free Postgres ───────┐
 SEC EDGAR ───┼─► ingest ─► dedupe ─►│ worker (APScheduler, America/New_York + Asia/Kolkata triggers)           │
 Fed / BLS ───┘                      │  classify (Gemini or Claude, strict JSON) → tradable filter → score → size         │
                                     │  → RISK GATE → limit order (client_order_id) ──────────────► Alpaca PAPER │
                                     │  reconcile · 3-trading-day exit · TP/SL · learning loop · cost ledger     │
 squad_1@ ── IMAP ─► sender check ─► │  rule parser → validator → rules.yaml version → ack (SMTP) ──► squad_1@   │
                                     │  daily report 19:30 IST · heartbeat 60 s                                  │
                                     │                 │ SQLite (WAL), numbered migrations                       │
                                     │ web (FastAPI): /karthik /family /anand /health · watchdog                 │
                                     └─ honcho: if either process exits, both stop and Render restarts the box ─┘
```

Code map: `anchorline/config.py` (paper guard, hard limits) · `risk/gate.py` · `tradingcal.py` · `engine.py` · `llm.py` · `ingest/` · `learning/trust.py` · `strategy/scoring.py` · `rules/` · `mail/` · `report.py` · `web/` · `worker.py`.

## Run it

Local (Python 3.12):

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env        # fill in values; .env is git-ignored
.venv/bin/python -m pytest -q
.venv/bin/python -m scripts.preflight --send   # checks Alpaca, Claude, EDGAR, RSS, IMAP, SMTP
./run.sh                                         # web on :8000 + worker
```

Offline dashboard demo (synthetic data, fake broker): `python -m scripts.demo_seed ./demo-data`, then run uvicorn with `DATA_DIR=./demo-data`.

Cloud (Render, $0): `render.yaml` defines a free web service (Docker) plus a free Postgres used only for state snapshots, since free services have no disk ([anchorline/statesync.py](anchorline/statesync.py)). The worker pings its own `/health` every 4 minutes so the free service never sleeps. Secrets marked `sync: false` are set in Render, never in git. Live: https://anchorline-pilot.onrender.com. Deploy/redeploy, status and logs: `python -m scripts.render_deploy [--status | --logs 100]` (reads secrets from `.env`, never prints them).

## Hard rules and how they are enforced in code

| Rule | Enforcement |
|---|---|
| Paper only | `config.assert_paper()` refuses any `ALPACA_BASE_URL` other than `https://paper-api.alpaca.markets` at startup; `AlpacaBroker` builds `TradingClient(paper=True)` and re-asserts the resolved URL; gate check **G1** per order; a test greps the source tree for live endpoints. |
| Every entry tied to a news event | Trade row requires `news_event_id` (NOT NULL FK). Gate **G2** checks the event has a stored item with URL, published time and snippet. The trade and its full reason are written **before** the order is sent. |
| Sold within 3 trading days | `tradingcal.exit_deadline()` (XNYS calendar, entry day = day 1, 15:45 ET, earlier on half-days) is stored at fill. Scheduler sweeps at 15:45–15:54 ET plus every 2 min; exits ignore PAUSE, caps and the order limit; a second attempt is a market order. |
| ≤ 10% per stock at entry | Gate **G4** (existing + pending + new ≤ cap; the cap can be lowered, never raised); drift is re-checked every cycle and logged. |
| Never run out of cash | Gate **G5**: cash − reserved open buys − order ≥ 5% buffer and ≥ 0; long-only (**G3**); `buying_power` is never used, so no margin. |
| Quiet days are valid | No candidate above threshold → no order; the report lists why (skip reasons, rejected candidates, gate failures). |
| Written, checkable reason | `trades.reason_json`: news items (headline, source, URL, time, snippet), event type, what happened, why it should move the price, direction, magnitude, confidence, score, entry rule, exit rule, source trust at entry, rules version; plus order IDs. |
| 20 closed trades only from news | No other entry path exists. The report states plainly when the count is short. Dry-run trades (before 14 Dec) are tagged and not counted. |
| Deterministic risk gate | `risk/gate.check()`: pure function, every rule evaluated, every rejection logged to `gate_decisions` with the failing codes. Also checks US-listed tradable asset (**G6**), duplicates (**G7**), daily order count (**G8**), pause and market hours (**G9**), pilot window (**G10**). |
| Untrusted text | News and email go to the model inside delimited data blocks; outputs are schema-constrained and re-validated; tickers must be tagged by a source; suspected injection makes the event non-actionable; nothing from news can touch config. |

## Source trust and the learning loop

Registry: `sources` table seeded from [config/sources.yaml](config/sources.yaml) (Alpaca News outlets, EDGAR 8-K/6-K/4/10-Q/10-K, Fed press RSS, BLS RSS); new outlets auto-register at 0.50.

- Trust = posterior mean of a Beta(α, β) on hit rate. Prior strength 4 pseudo-observations at `prior_trust`.
- On every close: net return = gross − 10 bps spread assumption; hit = net > 0 or take-profit reached. For each contributing source, α and β decay 10% toward the prior (old results count less), then +1 to α or β. Trust is clamped to [0.15, 0.90], so no source is zeroed out permanently.
- Trust feeds `score = confidence × trust × freshness` (freshness = e^(−age/45 min), +0.05 per extra corroborating source, capped). Size = min(10%, 3% × score / min_score), so a source that keeps losing shrinks position sizes and eventually falls below the threshold.
- Every change goes to `source_trust_log` and a plain-English line in `lessons`, shown in the dashboard and the daily report.

## Email rule changes

1. Inbox polled every 2 min (IMAP, read-only, UID cursor; mail older than first start is never replayed).
2. Accepted only if the single From address is `squad_1@pg27.mesaschool.co` **and** Google's `Authentication-Results` shows DMARC or DKIM pass for that domain. Anything else is logged as ignored and gets no reply.
3. `PAUSE` / `RESUME` alone in the subject or first line are handled without the LLM. Otherwise the LLM (Gemini, or Claude if a key is set) parses the email into `{key, value}` changes against a whitelist; `rules/store.validate_change()` decides. Hard-rule conflicts and ambiguous requests get a reply asking for clarification, and the previous rules stay.
4. Accepted changes are appended to `rules.yaml` as a new version with effective time, applied time and the original text, and acknowledged by email within minutes. Rules are looked up by effective time, so changes apply from then on and never retroactively.

## Schedule (timezone database, no hard-coded offsets)

Heartbeat 60 s · inbox 2 min · ingest every 2 min 08:00–16:00 ET · decision cycle every 10 min from 09:35 ET · price exits every 2 min · time-exit sweep 15:45–15:54 ET · end-of-day snapshot and costs 16:10 ET · daily report 19:30 Asia/Kolkata, Monday to Saturday. 14–18 Dec 2026 are five full NYSE sessions (a unit test checks this).

## Verify each claim

| Claim | How to check |
|---|---|
| Paper only | `pytest tests/test_trust_scoring_guard.py -k paper`; set `ALPACA_BASE_URL` to anything else and the worker exits at start. `/health` shows `broker_endpoint`. |
| Risk gate | `pytest tests/test_risk_gate.py`; dashboard → Karthik → "Risk-gate rejections". |
| 3-day NYSE exit | `pytest tests/test_calendar_exit.py`; each trade shows its deadline and actual exit time. |
| News link + reason | Karthik view → every trade has news links and a "full reason" panel; `python -m scripts.replay <date>` checks this automatically. |
| No double trading after restart | `pytest tests/test_engine.py -k restart`; live: stop the service mid-session, restart, and compare Alpaca orders by `client_order_id`. |
| Email sender check | `pytest tests/test_sender_check.py tests/test_email_and_report.py`; Karthik → Email log. |
| Trust update | `pytest tests/test_trust_scoring_guard.py`; Karthik → Source registry + trust changes. |
| Costs | Karthik → Daily system cost; `cost_ledger` table (per-call LLM tokens × price, hosting pro-rated). |

## Known limitations

- **IEX feed**: the free Alpaca feed covers IEX only (a small share of US volume); quotes can be stale or wide, which affects limit prices and price exits.
- **Paper fills** are simulated by Alpaca and ignore queue position and market impact; real costs and slippage are not modelled beyond a flat 10 bps round-trip.
- Price exits are checked every 2 minutes in software, so a stop can slip.
- Long-only: bearish news is logged but never traded.
- EDGAR's current-filings feed gives the filing summary, not the full document text.
- SQLite on one instance, snapshotted to Postgres every minute: a crash can lose up to ~1 minute of local records (Alpaca orders are still reconciled). Free Render instances are slow (0.1 CPU) and may restart at any time.
- Gemini free tier allows ~20 calls per model per day, so a deterministic catalyst classifier (`rules-v1`) ranks stories for the LLM and stands in when quota runs out; rule-only trades are marked as such in their reasons. Free tier: low rate limits and Google may use free-tier prompts to improve its products (prompts contain only public news text, never secrets); newest Flash models are often overloaded, hence the fallback chain.
- Render's free plan blocks outbound SMTP, so mail is queued and sent by a GitHub Actions job (`.github/workflows/mail-relay.yml`). The worker starts that job the moment mail is queued (`GITHUB_DISPATCH_TOKEN`, DECISIONS #35), so mail normally arrives within 1–2 minutes; a 10-minute nudge and the 5-minute cron are backups.
- Classification batches up to 8 news events per LLM request to fit the free-tier request quota.
- Family shares are placeholders (equal 1/14) until Anchorline supplies the table.

## Repository hygiene

No keys in the repo: `.env` is git-ignored and `.env.example` has placeholders only. CI runs the tests and a gitleaks secret scan on every push.
