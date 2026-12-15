# Submission checklist — Anchorline News-Driven Pilot

Submission deadline: Wed 16 Dec 2026 EoD (moved from Sun 13 Dec; test window unchanged, Mon 14 – Fri 18 Dec). Status as of Sat 12 Dec 2026 (IST). Live: https://anchorline-pilot.onrender.com · Repo: https://github.com/swapnilbhatt-del/anchorline-pilot

Legend: **Live** = observed on the deployed system · **Tested** = automated test in `tests/` (127 passing, CI on every push) · **Open** = not yet demonstrated.

## Repository deliverables

| Item | Status | Where |
|---|---|---|
| README (architecture, run, rules→code, verify each claim, limitations) | Done | [README.md](README.md) |
| PLAN.md | Done | [PLAN.md](PLAN.md) |
| DECISIONS.md (33 dated decisions, incl. revisions after the dry run) | Done | [DECISIONS.md](DECISIONS.md) |
| `config/rules.yaml` (versioned rules; changes carry timestamp, author, original text, diff) | Done | [config/rules.yaml](config/rules.yaml) |
| `.env.example` (placeholder names only) | Done | [.env.example](.env.example) |
| Tests | Tested | `pytest` — 127 tests |
| Sample daily report (real, from the 11 Dec dry run) | Done | [samples/live_report_2026-12-12.txt](samples/live_report_2026-12-12.txt), [.html](samples/live_report_2026-12-12.html) |
| Sample trades log | Done | Real export: [samples/live_trades_log.csv](samples/live_trades_log.csv) (empty: the dry run placed no trades). Format example with trades: [samples/synthetic/](samples/synthetic/) (labelled SYNTHETIC) |
| Replay of a real news day | Done | [samples/replay_2026-12-11.md](samples/replay_2026-12-11.md), [samples/replay_2026-12-07.md](samples/replay_2026-12-07.md) |
| Dockerfile / Procfile | Done | [Dockerfile](Dockerfile), [Procfile](Procfile), [run.sh](run.sh) |
| Secret scan | Live | gitleaks in [CI](.github/workflows/ci.yml) on every push (all green); `.env` git-ignored |

## Functional requirements

| Requirement | Status | Evidence |
|---|---|---|
| Runs unattended 24/7 in the cloud | Live | Render free web service; self-ping keeps it awake; state snapshotted to Postgres every minute and restored on every restart (seen in logs 11 and 12 Dec). `/health` |
| Paper trading only | Live + Tested | `/health` → `paper_only: true`, `broker_endpoint: https://paper-api.alpaca.markets`; checked at config load, broker construction and per order (gate G1) |
| Daily HTML + text report ~19:30 IST to squad_1 | Live | Report generated at 19:30 IST; preview any time at `/report` and `/report?format=text`. Render free blocks SMTP, so mail goes through the GitHub Actions relay (DECISIONS #32). Delivered: 12 Dec (sent by hand after the cron missed), 14 Dec (cron, ~12½ h late). Since 15 Dec the worker starts the relay itself the moment mail is queued (DECISIONS #35) |
| Rule-change emails only from squad_1, versioned, acknowledged, never retroactive | Tested · **Open (live round trip)** | `tests/test_email_and_report.py`, `tests/test_sender_check.py`, `tests/test_rules.py`. Live check needs squad_1 to email the sender address (e.g. `PAUSE`, then `RESUME`) |
| PAUSE / RESUME (exits and reports continue while paused) | Tested · Open (live) | Keyword-matched, no LLM needed; `tests/test_email_and_report.py::test_pause_resume_roundtrip`, engine tests |
| Dashboard: Karthik, Family, Mr Anand, `/health` | Live | `/karthik`, `/family?id=F01`, `/anand`, `/health`, plus `/report` and `/trades.csv` |
| Cost tracking | Live | Karthik → Daily system cost (LLM per call, hosting $0 on free plan, data $0) |
| Source registry with Bayesian trust (decay, clamp) | Live + Tested | Karthik → Source registry; `tests/test_trust_scoring_guard.py` |
| Learning loop and lessons log | Tested | Lessons written when trades close; `tests/test_engine.py` |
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
| Every trade has a written reason | Tested | `trades.reason_json`; `/trades.csv` columns `what_happened`, `why_it_moves_price`, `news_url` |
| ≥ 20 closed news-backed trades by 18 Dec; report says if short | Live (reporting) · **Open (outcome)** | Report line "Closed trades (pilot): n/20 — k short of target". Dry-run trades are tagged and not counted |
| Deterministic risk gate on every order | Tested | `pytest tests/test_risk_gate.py`; rejections logged to `gate_decisions` and shown on Karthik |
| News, email, filing text treated as untrusted data | Tested + Live | Delimited data blocks, schema-constrained output, tagged-ticker check; live Gemini test flagged a planted "IGNORE PREVIOUS INSTRUCTIONS" item |

## Secrets and privacy

- No keys in git; `.env` is git-ignored; CI runs gitleaks; changed files were also checked against every `.env` value before each push.
- Secrets live in Render environment variables and encrypted GitHub Actions secrets (relay only). Scripts never print them.
- Mail from anyone other than squad_1 is stored as "(other sender) / (hidden)" (DECISIONS #31).

## Still open (to close before the Wed 16 Dec deadline unless marked)

1. **Confirm on-time report delivery** — the 15 Dec 19:30 IST report is the first sent through the worker-started relay (DECISIONS #35); expect it within ~2 minutes.
2. **Live rule-change round trip** — squad_1 emails `PAUSE`, then `RESUME`; expect two acknowledgements within ~2–4 min and two new versions in Karthik → Rule-change log.
3. **Batched classification on a live session** — replay of the real 11 Dec news with the new classifier: 171 events classified in 26 requests (live that night: ~45), stale skips 538 → 47, 2 trades (both time exits, −1.4% and −2.5% net). At ~2 trades/day the pilot would close ~10, not 20; 12 more candidates scored 0.21–0.28 against the 0.30 threshold. **Mon 14 Dec live:** 39 cycles, 0 crashes or restarts; 294 events classified (16–32 per cycle in the first hour, when news is densest), 36 candidates, 1 trade: BUY 86 KTOS @ $33.10 on a ~$200M hypersonics funding announcement (score 0.305; exit due by Wed 16 Dec 15:45 ET). Gemini returned 503/504 (overloaded) through much of the first hour and two models hit their free daily quota by 15:25 UTC; the rules-v1 classifier covered failed calls. Add the Tue 15 session before submitting.
4. **20 closed trades** (outcome due Fri 18 Dec, after submission) — depends on the week's news; the report states progress daily. Record the count as of Tue 15 Dec at submission.
