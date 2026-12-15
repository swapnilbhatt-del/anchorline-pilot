"""Unattended worker: scheduler for ingest, decision cycles, exits, inbox, reports, heartbeats.

Run: python -m anchorline.worker
"""
from __future__ import annotations

import json
import logging
import os
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from dotenv import load_dotenv

from anchorline import db, registry, report, statesync
from anchorline import tradingcal as tc
from anchorline.config import load_settings
from anchorline.engine import Engine
from anchorline.ingest.feeds import MACRO_ETFS, EdgarClient, rss_items
from anchorline.llm import LLM
from anchorline.mail.client import MailClient, nudge_if_stuck
from anchorline.rules.email_handler import EmailHandler
from anchorline.rules.store import RulesStore, apply_owner_changes

ROOT = Path(__file__).resolve().parents[1]
UTC = timezone.utc
log = logging.getLogger("anchorline.worker")


def setup_logging() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for noisy in ("httpx", "apscheduler.executors.default", "apscheduler.scheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def kv_funcs(conn):
    def get(k):
        r = conn.execute("SELECT value FROM kv WHERE key=?", (k,)).fetchone()
        return r[0] if r else None

    def put(k, v):
        conn.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
    return get, put


def build(settings):
    now = datetime.now(UTC)
    conn = db.connect(settings.db_path)
    db.migrate(conn)
    registry.seed_sources(conn, ROOT / "config" / "sources.yaml", now)
    registry.seed_families(conn, ROOT / "config" / "families.yaml", now)
    store = RulesStore(settings.rules_path, seed_path=ROOT / "config" / "rules.yaml")
    owner_changes = apply_owner_changes(store, ROOT / "config" / "owner_changes.yaml", now)
    registry.sync_rules_versions(conn, store.versions())
    from anchorline.broker import AlpacaBroker
    broker = AlpacaBroker(settings)
    llm = LLM(settings.llm_model)
    edgar = EdgarClient(settings.edgar_user_agent)
    rss = lambda url, sid: rss_items(url, sid, settings.edgar_user_agent, MACRO_ETFS)  # noqa: E731
    engine = Engine(conn, broker, store, llm, settings, edgar=edgar, rss_fetch=rss)
    # Mail runs on its own thread with its own SQLite connection.
    mconn = db.connect(settings.db_path)
    kget, kput = kv_funcs(mconn)
    mail = MailClient(settings, kget, kput, outbox_conn=mconn)
    record_llm = lambda usd, d: mconn.execute(  # noqa: E731
        "INSERT INTO cost_ledger(day, ts, kind, detail, usd) VALUES (?,?,?,?,?)",
        (datetime.now(UTC).astimezone(tc.NY).date().isoformat(), datetime.now(UTC).isoformat(), "llm", d, usd))
    for oc in owner_changes:
        log.info(json.dumps({"evt": "owner_rule_change", **{k: (str(v) if k == "effective_at" else v)
                                                                for k, v in oc.items()}}))
        if oc["ok"] and settings.report_to:
            lines = "\n".join(f"  - {k}: {a!r} -> {b!r}" for k, (a, b) in oc["diff"].items())
            try:
                mail.send(settings.report_to, f"[Applied v{oc['version']}] Owner rule change",
                          f"The pilot owner changed a rule; it is versioned as v{oc['version']}.\n\nChanged:\n{lines}\n\n"
                          f"Effective from: {oc['effective_at'].astimezone(tc.IST).strftime('%a %d %b %H:%M IST')}\n"
                          "Applied to decisions from then on; not retroactive. Hard rules are unchanged.\n"
                          "Full history: Karthik view -> Rule-change log.")
            except Exception as e:      # the change stands even if the note cannot be sent
                log.warning("owner change acknowledgement not sent: %s", type(e).__name__)
    handler = EmailHandler(mconn, store, LLM(settings.llm_model), settings, send=mail.send,
                           now_fn=lambda: datetime.now(UTC), cost_cb=record_llm)
    return engine, handler, mail, mconn


def guarded(name, fn, *, market_only=False):
    def run():
        now = datetime.now(UTC)
        if market_only and not tc.is_market_open(now):
            return
        try:
            fn()
        except Exception:
            log.exception("job %s failed", name)
    run.__name__ = run.__qualname__ = name
    return run


def main() -> None:
    load_dotenv()
    setup_logging()
    settings = load_settings()           # refuses to start on a non-paper URL
    engine, handler, mail, mconn = build(settings)
    public_url = os.environ.get("PUBLIC_URL", "")

    def heartbeat():
        mconn.execute("INSERT INTO heartbeats(component, ts, info) VALUES ('worker', ?, 'alive') ON CONFLICT(component)"
                      " DO UPDATE SET ts=excluded.ts", (datetime.now(UTC).isoformat(),))

    def relay_nudge():
        nudge_if_stuck(mconn)

    def inbox():
        if not (settings.sender_email and settings.sender_app_password):
            return
        for msg in mail.fetch_new():
            handler.handle(msg)

    def ingest():
        if not tc.is_trading_day(datetime.now(UTC).astimezone(tc.NY).date()):
            return
        c = engine.ingest()
        log.info(json.dumps({"evt": "ingest", **{k: v for k, v in c.items()}}))

    def daily_report():
        now = datetime.now(UTC)
        ist_day = now.astimezone(tc.IST).date()
        if ist_day.weekday() == 6:     # Sunday: nothing new since Saturday's report
            return
        key = f"report_sent:{ist_day.isoformat()}"
        get, put = kv_funcs(mconn)
        if get(key):
            return
        try:
            acct = engine.broker.account()
        except Exception:
            acct = None
        subject, text, html = report.build(mconn, now, engine.rules_store.current(now), acct, public_url)
        mid = mail.send(settings.report_to, subject, text, html)
        put(key, now.isoformat())
        queued = mconn.execute("SELECT 1 FROM outbox WHERE message_id=? AND sent_at IS NULL", (mid,)).fetchone()
        mconn.execute("INSERT OR IGNORE INTO emails(message_id, direction, from_addr, to_addr, subject, received_at, status, reason)"
                      " VALUES (?,?,?,?,?,?,?,?)", (mid, "out", settings.sender_email, settings.report_to,
                                                    subject, now.isoformat(), "queued" if queued else "sent", "daily report"))

    # Startup: reconcile with Alpaca before anything else (no double trading after a restart).
    try:
        rec = engine.reconcile()
        engine.heartbeat("worker", "startup")
        log.info(json.dumps({"evt": "startup_reconcile", **rec}))
    except Exception:
        log.exception("startup reconcile failed; continuing, will retry every cycle")

    # Free hosting support: snapshot state to Postgres (no persistent disk) and keep the service awake.
    state_store, data_dir, rules_path = statesync.from_env()
    snap_sha: dict = {}

    def snapshot_state():
        if state_store is not None:
            up = statesync.snapshot(state_store, data_dir, rules_path, snap_sha)
            if up:
                log.info(json.dumps({"evt": "state_snapshot", "uploaded": up}))

    self_url = (os.environ.get("RENDER_EXTERNAL_URL") or public_url).rstrip("/")

    def keepalive():
        if self_url:
            import httpx
            httpx.get(f"{self_url}/health", timeout=20)

    sched = BlockingScheduler(timezone=tc.NY, executors={"default": ThreadPoolExecutor(1), "mail": ThreadPoolExecutor(1),
                                                         "aux": ThreadPoolExecutor(1)},
                              job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 120})
    wk = "mon-fri"
    sched.add_job(guarded("heartbeat", heartbeat), IntervalTrigger(seconds=60), executor="mail")
    sched.add_job(guarded("inbox", inbox), IntervalTrigger(minutes=2), executor="mail")
    sched.add_job(guarded("relay_nudge", relay_nudge), IntervalTrigger(minutes=10), executor="mail")
    sched.add_job(guarded("daily_report", daily_report), CronTrigger(hour=19, minute=30, timezone=tc.IST), executor="mail")
    sched.add_job(guarded("ingest", ingest), CronTrigger(day_of_week=wk, hour="8-15", minute="*/2", timezone=tc.NY))
    sched.add_job(guarded("decision_cycle", engine.decision_cycle, market_only=True),
                  CronTrigger(day_of_week=wk, hour="9-15", minute="5,15,25,35,45,55", timezone=tc.NY))
    sched.add_job(guarded("price_exit", engine.price_exit_check, market_only=True),
                  CronTrigger(day_of_week=wk, hour="9-15", minute="1-59/2", timezone=tc.NY))
    sched.add_job(guarded("time_exit_sweep", engine.price_exit_check, market_only=True),
                  CronTrigger(day_of_week=wk, hour=15, minute="45,46,50,52,54", timezone=tc.NY))
    sched.add_job(guarded("end_of_day", engine.end_of_day), CronTrigger(day_of_week=wk, hour=16, minute=10, timezone=tc.NY))
    if state_store is not None:
        sched.add_job(guarded("snapshot_state", snapshot_state), IntervalTrigger(minutes=1), executor="aux")
    if self_url:
        sched.add_job(guarded("keepalive", keepalive), IntervalTrigger(minutes=4), executor="aux")

    def stop(*_):
        log.info("shutdown signal; final state snapshot, then stopping scheduler")
        try:
            snapshot_state()
        except Exception:
            log.exception("final snapshot failed")
        sched.shutdown(wait=False)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("worker started; paper endpoint %s; jobs: %s", settings.alpaca_base_url, [j.name for j in sched.get_jobs()])
    sched.start()


if __name__ == "__main__":
    main()
