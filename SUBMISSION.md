# Submission checklist — Anchorline News-Driven Pilot

Submission deadline: Wed 16 Dec 2026 EoD (moved from Sun 13 Dec; test window unchanged, Mon 14 – Fri 18 Dec). Status as of Wed 16 Dec 2026, 13:45 IST (final for submission; the pilot keeps running to Fri 18 Dec). Live: https://anchorline-pilot.onrender.com · Repo: https://github.com/swapnilbhatt-del/anchorline-pilot

Legend: **Live** = observed on the deployed system · **Tested** = automated test in `tests/` (134 passing, CI on every push) · **Open** = not yet demonstrated.

## Repository deliverables

| Item | Status | Where |
|---|---|---|
| README (architecture, run, rules→code, verify each claim, limitations) | Done | [README.md](README.md) |
| PLAN.md | Done | [PLAN.md](PLAN.md) |
| DECISIONS.md (36 dated decisions, incl. revisions after the dry run and the first live session) | Done | [DECISIONS.md](DECISIONS.md) |
| `config/rules.yaml` (versioned rules; changes carry timestamp, author, original text, diff) | Done + Live | [config/rules.yaml](config/rules.yaml) is the v1 seed; live versions are on the server (v2 below). Owner changes: [config/owner_changes.yaml](config/owner_changes.yaml) |
| `.env.example` (placeholder names only) | Done | [.env.example](.env.example) |
| Tests | Tested | `pytest` — 134 tests |
| Sample daily report (real) | Done | Live trading day, Tue 15 Dec session (6 placed, 2 closed, lessons and trust changes): [samples/live_report_2026-12-15.txt](samples/live_report_2026-12-15.txt), [.html](samples/live_report_2026-12-15.html). Quiet day from the 11 Dec dry run: [samples/live_report_2026-12-12.txt](samples/live_report_2026-12-12.txt), [.html](samples/live_report_2026-12-12.html) |
| Sample trades log | Done | Real export of `/trades.csv` on 16 Dec: [samples/live_trades_log.csv](samples/live_trades_log.csv) (7 trades: 2 closed, take-profit and stop-loss; 5 open). Format example with trades: [samples/synthetic/](samples/synthetic/) (labelled SYNTHETIC) |
| Replay of a real news day | Done | [samples/replay_2026-12-11.md](samples/replay_2026-12-11.md), [samples/replay_2026-12-07.md](samples/replay_2026-12-07.md) |
| Dockerfile / Procfile | Done | [Dockerfile](Dockerfile), [Procfile](Procfile), [run.sh](run.sh) |
| Secret scan | Live | gitleaks in [CI](.github/workflows/ci.yml) on every push (all green); `.env` git-ignored |

## Functional requirements

| Requirement | Status | Evidence |
|---|---|---|
| Runs unattended 24/7 in the cloud | Live | Render free web service; self-ping keeps it awake; state snapshotted to Postgres every minute and restored on every restart (seen in logs 11 and 12 Dec; 4 deploys on 15 Dec each came back with trades and rules intact). No crashes or restarts during the 14 or 15 Dec live sessions (39 cycles each). `/health` |
| Paper trading only | Live + Tested | `/health` → `paper_only: true`, `broker_endpoint: https://paper-api.alpaca.markets`; checked at config load, broker construction and per order (gate G1) |
| Daily HTML + text report ~19:30 IST to squad_1 | Live | Report generated at 19:30 IST; preview any time at `/report` and `/report?format=text`. Render free blocks SMTP, so mail goes through the GitHub Actions relay (DECISIONS #32). Delivered: 12 Dec (sent by hand after the cron missed), 14 Dec (cron, ~12½ h late). Since 15 Dec the worker starts the relay itself the moment mail is queued (DECISIONS #35), with a 10-minute retry and the cron as backups. First live use 15 Dec 17:29 IST: the v2 acknowledgement was queued, the relay was started (HTTP 204) and the mail sent within seconds. 15 Dec daily report (Mon 14 session): queued 19:30:00 IST, relay started 19:30:01, sent by 19:30:18 IST, on time |
| Rule-change emails only from squad_1, versioned, acknowledged, never retroactive | Live (sender lock, owner route) + Tested · ready for squad_1 | `tests/test_email_and_report.py`, `tests/test_sender_check.py`, `tests/test_rules.py`. Sender lock is live: every inbound mail from other addresses (15+ on 15–16 Dec) was logged as "ignored, not the authorised sender" and changed nothing. squad_1 is controlled by the course staff, not the student, so a live email change has not been sent; it is ready to try at any time (see "For squad_1" below) |
| Rule versioning live: min score 0.30 → 0.25 | Live + Tested | **Rules v2**, author owner, effective 15 Dec 17:29 IST (before that evening's open), not retroactive; squad_1 got an `[Applied v2]` email; shown in Karthik → Rule-change log with the reason. Applied once from git (`config/owner_changes.yaml`), same validation as email changes, hard rules refused (DECISIONS #36; `tests/test_owner_changes.py`) |
| PAUSE / RESUME (exits and reports continue while paused) | Tested · ready for squad_1 | Keyword-matched, no LLM needed; `tests/test_email_and_report.py::test_pause_resume_roundtrip`, engine tests |
| Dashboard: Karthik, Family, Mr Anand, `/health` | Live | `/karthik`, `/family?id=F01`, `/anand`, `/health`, plus `/report` and `/trades.csv`. Restyled 15 Dec (blue header, pill tabs, card layout; home page with portfolio and cash vs open-trades bar). `/health` is a readable page in a browser and JSON for machines (`/health?format=json`) |
| Cost tracking | Live | Karthik → Daily system cost (LLM per call, hosting $0 on free plan, data $0) |
| Source registry with Bayesian trust (decay, clamp) | Live + Tested | Karthik → Source registry; `tests/test_trust_scoring_guard.py` |
| Learning loop and lessons log | Live + Tested | First closes 15 Dec: RBLX take-profit +2.37% (hit) moved alpaca:fiscal.ai trust 0.50 → 0.60; AMRZ stop-loss −3.12% (miss) moved it 0.60 → 0.49. Both lessons are in Karthik → Lessons log and the 15 Dec report; `tests/test_engine.py` |
| Dry runs 10–11 Dec | Done (11 Dec) | Cycles every 10 min 20:05–02:25 IST, no trades. Found and fixed: SMTP blocked, too few classifications, inbox privacy (DECISIONS #31–33) |

## Hard rules (enforcement detail: README → "Hard rules and how they are enforced in code")

| Rule | Status | Check |
|---|---|---|
| Paper URL only | Tested + Live | `pytest tests/test_trust_scoring_guard.py -k paper`; `/health` |
| Every position news-backed (`news_event_id`) | Tested | NOT NULL FK + gate G2; reason written before the order |
| Sold within 3 NYSE trading days | Tested | `pytest tests/test_calendar_exit.py` (XNYS calendar, entry day = day 1, 15:45 ET) |
| ≤ 10% per stock at entry | Tested | `pytest tests/test_risk_gate.py` (G4) |
| No margin, no shorting, cash buffer | Tested | G3 long-only / no-short, G5 cash ≥ 5% buffer, `buying_power` never used |
| Quiet day is valid | Live | 11 Dec report explains why nothing traded |
| Take-profit / stop-loss exits | Live | 15 Dec: RBLX sold at take-profit 14 min after entry; AMRZ sold at stop-loss |
| Every trade has a written reason | Tested | `trades.reason_json`; `/trades.csv` columns `what_happened`, `why_it_moves_price`, `news_url` |
| ≥ 20 closed news-backed trades by 18 Dec; report says if short | Live (reporting) · **Open (outcome)** | Report line "Closed trades (pilot): n/20 — k short of target". Dry-run trades are tagged and not counted |
| Deterministic risk gate on every order | Tested | `pytest tests/test_risk_gate.py`; rejections logged to `gate_decisions` and shown on Karthik |
| News, email, filing text treated as untrusted data | Tested + Live | Delimited data blocks, schema-constrained output, tagged-ticker check; live Gemini test flagged a planted "IGNORE PREVIOUS INSTRUCTIONS" item |

## Secrets and privacy

- No keys in git; `.env` is git-ignored; CI runs gitleaks; changed files were also checked against every `.env` value before each push.
- Secrets live in Render environment variables and encrypted GitHub Actions secrets (relay only). Scripts never print them.
- The relay trigger uses a fine-grained GitHub token limited to this repository with Actions read and write only (no code access), created by the owner; it is stored in the git-ignored `.env` and Render, and only the HTTP status is logged (DECISIONS #35).
- Mail from anyone other than squad_1 is stored as "(other sender) / (hidden)" (DECISIONS #31).

## Still open (to close before the Wed 16 Dec deadline unless marked)

1. ~~**Confirm on-time report delivery**~~ — done: the 15 Dec 19:30 IST report was sent by 19:30:18 IST via the worker-started relay.
2. **Live email rule change** — not run: only the course staff can send from squad_1. Nothing is needed from the student; see "For squad_1" below.
3. ~~**Batched classification on a live session**~~ — done — replay of the real 11 Dec news with the new classifier: 171 events classified in 26 requests (live that night: ~45), stale skips 538 → 47, 2 trades (both time exits, −1.4% and −2.5% net). At ~2 trades/day the pilot would close ~10, not 20; 12 more candidates scored 0.21–0.28 against the 0.30 threshold. **Mon 14 Dec live:** 39 cycles, 0 crashes or restarts; 294 events classified (16–32 per cycle in the first hour, when news is densest), 36 candidates, 1 trade: BUY 86 KTOS @ $33.10 on a ~$200M hypersonics funding announcement (score 0.305; exit due by Wed 16 Dec 15:45 ET). Gemini returned 503/504 (overloaded) through much of the first hour and two models hit their free daily quota by 15:25 UTC; the rules-v1 classifier covered failed calls. **Tue 15 Dec** (first session at min score 0.25, rules v2): 39 cycles, 0 crashes; 318 events classified, 25 candidates, 6 trades (RBLX, AMRZ, BAM, OPRA, NBIS, CNH), 2 closed the same day (RBLX +2.37% take-profit, AMRZ −3.12% stop-loss), 0 risk-gate rejections. KTOS exits by Wed 16 Dec 15:45 ET (02:15 IST Thu), after submission; its result will be in the 17 Dec report and on the dashboard.
4. **20 closed trades** (outcome due Fri 18 Dec, after submission) — depends on the week's news; the report states progress daily. **At submission (16 Dec 13:45 IST): 7 trades, 2 closed, 5 open.** Entries rose from 1 (Mon, min score 0.30) to 6 (Tue, 0.25). Every open trade is sold by Fri 18 Dec at the latest (3-day exit, and the book is flattened at the window end), so every trade opened by Friday counts as closed. At Tuesday's pace three more sessions would reach about 20, but this depends on the news, and the daily report states the shortfall if there is one. The scoring threshold was not lowered further, to keep trade quality.

## For squad_1 (optional, any time during the pilot)

Reply to any daily report, or email the address the reports come from, with `PAUSE` (or `RESUME`) alone in the subject or first line. Within about 2–4 minutes you get an `[Applied vN]` acknowledgement and the new version appears in Karthik → Rule-change log, effective from that moment and never retroactive. While paused, no new buys are placed; open positions still exit on schedule and reports still arrive. A plain-English change such as "set min score to 0.28" works the same way; hard rules (paper only, 10% cap, no shorting, 3-day exit) are refused with an explanation.

