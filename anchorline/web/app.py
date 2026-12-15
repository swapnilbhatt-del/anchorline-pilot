"""Read-only dashboard + /health + worker watchdog. Reads the same SQLite DB the worker writes."""
from __future__ import annotations

import hmac
import json
import logging
import os
import threading
import time as _time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from anchorline import db
from anchorline import queries as Q
from anchorline import tradingcal as tc
from anchorline.config import PAPER_BASE_URL, load_settings
from anchorline.rules.store import RulesStore

log = logging.getLogger("anchorline.web")
UTC = timezone.utc
ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
STARTED = datetime.now(UTC)

STALE_ALERT_S = 300
STALE_RESTART_S = 600
MAX_RESTARTS_PER_HOUR = 4

settings = load_settings(require_broker=False)
_conn_lock = threading.Lock()
_conn = None


def conn():
    global _conn
    with _conn_lock:
        if _conn is None:
            c = db.connect(settings.db_path)
            db.migrate(c)  # no-op once the worker has migrated
            c.execute("PRAGMA query_only = ON")
            _conn = c
        return _conn


def rules_now() -> dict:
    try:
        return RulesStore(settings.rules_path, seed_path=ROOT / "config" / "rules.yaml").current(datetime.now(UTC))
    except Exception:
        return {"paused": False, "pilot_start": "2026-12-14", "pilot_end": "2026-12-18"}


def fmt_dt(s: str | None, tz=tc.IST) -> str:
    if not s:
        return "—"
    try:
        d = datetime.fromisoformat(s)
        return f"{d.astimezone(tc.NY):%d %b %H:%M ET} · {d.astimezone(tz):%H:%M IST}"
    except ValueError:
        return s


TEMPLATES.env.filters["dt"] = fmt_dt
TEMPLATES.env.filters["pct"] = lambda v: "—" if v is None else f"{v:+.2%}"
TEMPLATES.env.filters["usd"] = lambda v: "—" if v is None else f"${v:,.2f}"

@asynccontextmanager
async def lifespan(_app):
    if os.environ.get("DISABLE_WATCHDOG") != "1":
        threading.Thread(target=_watchdog_loop, name="watchdog", daemon=True).start()
    yield


app = FastAPI(title="Anchorline pilot dashboard", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


def common() -> dict:
    c = conn()
    r = rules_now()
    snap = Q.latest_snapshot(c)
    equity = snap["equity"] if snap else Q.STARTING_EQUITY
    return {"rules": r, "status": Q.status(c, datetime.now(UTC), r), "equity": equity,
            "cash": snap["cash"] if snap else Q.STARTING_EQUITY, "ret": equity / Q.STARTING_EQUITY - 1,
            "counts": Q.closed_counts(c), "now": datetime.now(UTC).isoformat()}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return TEMPLATES.TemplateResponse(request, "index.html", {**common(), "view": "home"})


@app.get("/karthik", response_class=HTMLResponse)
def karthik(request: Request):
    c = conn()
    gates = [dict(r) for r in c.execute("SELECT * FROM gate_decisions WHERE passed=0 ORDER BY ts DESC LIMIT 25")]
    for g in gates:
        g["failures"] = json.loads(g["failures_json"])
    cycles = [dict(r) for r in c.execute("SELECT cycle_id, finished_at, summary_json FROM cycles ORDER BY finished_at DESC LIMIT 10")]
    for cy in cycles:
        s = json.loads(cy["summary_json"] or "{}").get("entries", {})
        cy["line"] = (f"classified {s.get('classified', 0)}, candidates {s.get('candidates', 0)}, orders {s.get('orders', 0)}"
                      + (f" — {'; '.join(s.get('why_none', []))}" if s.get("why_none") else ""))
    return TEMPLATES.TemplateResponse(request, "karthik.html", {
        **common(), "view": "karthik", "trades": Q.trades(c), "history": Q.equity_history(c),
        "costs": Q.cost_by_day(c), "rule_versions": Q.rule_versions(c), "sources": Q.sources(c),
        "emails": Q.emails(c, 30), "lessons": Q.lessons(c, limit=20), "gates": gates, "cycles": cycles,
        "trust_log": [dict(r) for r in c.execute("SELECT * FROM source_trust_log ORDER BY ts DESC LIMIT 30")]})


@app.get("/family", response_class=HTMLResponse)
def family(request: Request, id: str | None = None):
    c = conn()
    fams = [dict(r) for r in c.execute("SELECT * FROM family_shares ORDER BY family_id")]
    sel = next((f for f in fams if f["family_id"] == id), fams[0] if fams else None)
    hist = Q.equity_history(c)
    series = [{"ts": h["ts"], "value": h["equity"] * sel["share"]} for h in hist] if sel else []
    return TEMPLATES.TemplateResponse(request, "family.html", {**common(), "view": "family", "families": fams,
                                                               "sel": sel, "series": series})


@app.get("/anand", response_class=HTMLResponse)
def anand(request: Request):
    c = conn()
    top, bottom = Q.top_bottom_sources(c)
    n_trades = c.execute("SELECT COUNT(*) FROM trades WHERE status != 'cancelled'").fetchone()[0]
    return TEMPLATES.TemplateResponse(request, "anand.html", {**common(), "view": "anand", "top": top,
                                                              "bottom": bottom, "n_trades": n_trades,
                                                              "history": Q.equity_history(c)})


@app.get("/report", response_class=HTMLResponse)
def report_preview(format: str = "html"):
    """What the 19:30 IST email would contain if it were sent now (read-only; no account call from the web process)."""
    from anchorline import report
    from fastapi.responses import PlainTextResponse
    now = datetime.now(UTC)
    subject, text, html = report.build(conn(), now, rules_now(), None, os.environ.get("PUBLIC_URL", ""))
    if format == "text":
        return PlainTextResponse(f"Subject: {subject}\n\n{text}\n")
    return HTMLResponse(f"<!-- Subject: {subject} -->\n{html}")


@app.get("/trades.csv")
def trades_csv():
    from fastapi.responses import Response
    return Response(Q.trades_csv(conn()), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=anchorline_trades.csv"})


def _health_body() -> tuple[dict, int]:
    body = {"service": "anchorline-pilot", "paper_only": True, "broker_endpoint": PAPER_BASE_URL,
            "time_utc": datetime.now(UTC).isoformat()}
    try:
        c = conn()
        c.execute("SELECT 1").fetchone()
        st = Q.status(c, datetime.now(UTC), rules_now())
        body.update(db="ok", worker_state=st["state"], worker_heartbeat_age_s=st["heartbeat_age_s"],
                    last_cycle=st["last_cycle"], paused=st["paused"])
    except Exception as e:
        body.update(status="error", db=f"error: {type(e).__name__}")
        return body, 503
    age = body["worker_heartbeat_age_s"]
    in_grace = (datetime.now(UTC) - STARTED).total_seconds() < STALE_RESTART_S
    healthy = (age is not None and age < STALE_RESTART_S) or in_grace
    body["status"] = "ok" if healthy else "worker_stale"
    return body, 200 if healthy else 503


@app.get("/health")
def health(request: Request, format: str | None = None):
    """JSON for machines (keepalive, uptime checks, `?format=json`); a readable page when a browser asks for HTML."""
    body, code = _health_body()
    wants_html = format != "json" and "text/html" in request.headers.get("accept", "")
    if not wants_html:
        return JSONResponse(body, status_code=code)
    mail = {"waiting": None, "last_sent": None}
    try:
        c = conn()
        mail["waiting"] = c.execute("SELECT COUNT(*) FROM outbox WHERE sent_at IS NULL").fetchone()[0]
        row = c.execute("SELECT MAX(sent_at) FROM outbox").fetchone()
        mail["last_sent"] = row[0] if row else None
    except Exception:
        pass
    try:
        ctx = common()
    except Exception:
        ctx = {"status": {"state": "STALE", "last_cycle": None}, "rules": {}}
    return TEMPLATES.TemplateResponse(request, "health.html", {**ctx, "view": "health", "h": body, "mail": mail},
                                      status_code=code)


@app.get("/favicon.ico")
def favicon():
    return RedirectResponse("data:,")


# --------------------------------------------------------------------- mail outbox (for scripts/outbox_relay.py)
def _outbox_ok(request: Request) -> bool:
    tok = os.environ.get("OUTBOX_TOKEN", "")
    got = request.headers.get("authorization", "")
    return len(tok) >= 32 and hmac.compare_digest(got.encode(), f"Bearer {tok}".encode())


def _outbox_write(sql: str, args: tuple) -> int:
    c = db.connect(settings.db_path)
    try:
        return c.execute(sql, args).rowcount
    finally:
        c.close()


@app.get("/internal/outbox")
def outbox_pending(request: Request):
    if not _outbox_ok(request):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    rows = conn().execute("SELECT id, message_id, to_addr, subject, text_body, html_body, in_reply_to, created_at"
                          " FROM outbox WHERE sent_at IS NULL AND attempts < 20 ORDER BY id LIMIT 20").fetchall()
    return {"messages": [dict(r) for r in rows]}


@app.post("/internal/outbox/{oid}/{result}")
def outbox_mark(oid: int, result: str, request: Request):
    if not _outbox_ok(request) or result not in ("sent", "failed"):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    now = datetime.now(UTC).isoformat()
    if result == "failed":
        n = _outbox_write("UPDATE outbox SET attempts = attempts + 1 WHERE id=? AND sent_at IS NULL", (oid,))
        return {"ok": bool(n)}
    n = _outbox_write("UPDATE outbox SET sent_at=?, attempts = attempts + 1 WHERE id=? AND sent_at IS NULL", (now, oid))
    _outbox_write("UPDATE emails SET status='sent' WHERE status='queued' AND message_id ="
                  " (SELECT message_id FROM outbox WHERE id=?)", (oid,))
    return {"ok": bool(n)}


# --------------------------------------------------------------------- watchdog
def _send_alert(subject: str, text: str) -> None:
    if not (settings.sender_email and settings.sender_app_password):
        log.error("watchdog alert (email not configured): %s", subject)
        return
    from anchorline.mail.client import MailClient
    try:
        MailClient(settings, lambda k: None, lambda k, v: None, outbox_conn=db.connect(settings.db_path)).send(
            settings.sender_email, subject, text)
    except Exception:
        log.exception("watchdog alert email failed")


def _watchdog_loop():
    alerted = False
    restarts: list[float] = []
    marker = settings.data_dir / "watchdog_restarts.json"
    try:
        restarts = [t for t in json.loads(marker.read_text()) if _time.time() - t < 3600]
    except Exception:
        restarts = []
    while True:
        _time.sleep(60)
        try:
            c = conn()
            st = Q.status(c, datetime.now(UTC), rules_now())
            age = st["heartbeat_age_s"]
            uptime = (datetime.now(UTC) - STARTED).total_seconds()
            if age is None or uptime < STALE_ALERT_S:
                continue
            if age >= STALE_ALERT_S and not alerted:
                _send_alert("[Anchorline ALERT] worker heartbeat stale",
                            f"No worker heartbeat for {age:.0f}s (last {st['heartbeat_ts']}). The container will be "
                            f"restarted if it does not recover within {STALE_RESTART_S}s.")
                alerted = True
            elif age < STALE_ALERT_S and alerted:
                _send_alert("[Anchorline] worker recovered", f"Heartbeat age back to {age:.0f}s.")
                alerted = False
            if age >= STALE_RESTART_S and len(restarts) < MAX_RESTARTS_PER_HOUR:
                restarts.append(_time.time())
                marker.write_text(json.dumps(restarts))
                log.error("watchdog: worker stale %ss; exiting so the supervisor/platform restarts the container", age)
                os._exit(3)   # honcho stops the worker too -> Render restarts the whole service
        except Exception:
            log.exception("watchdog loop error")

