"""Mail outbox (Render free blocks SMTP), privacy of ignored mail, and batched LLM classification."""
import smtplib

import pytest

from anchorline import db
from anchorline.llm import LLM, classify_batch
from anchorline.mail.client import MailClient
from tests.fakes import FakeLLM, settings
from tests.test_email_and_report import h, mail  # noqa: F401
from tests.test_engine import add_news, bullish, env  # noqa: F401
from tests.test_web import make_app

TOKEN = "t" * 40


# ------------------------------------------------------------------ privacy
def test_ignored_mail_keeps_no_sender_subject_or_body(h):  # noqa: F811
    handler, store, conn, sent, clock = h
    handler.handle(mail("Your sign-in code 123456", "private body", sender="friend@example.com"))
    row = dict(conn.execute("SELECT * FROM emails").fetchone())
    assert row["status"] == "ignored" and row["from_addr"] == "(other sender)" and row["subject"] == "(hidden)"
    assert row["body_excerpt"] is None and "friend" not in str(row)


def test_migration_scrubs_previously_logged_ignored_mail(tmp_path):
    conn = db.connect(tmp_path / "m.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
    from anchorline.db import MIGRATIONS_DIR, _split
    for f in sorted(MIGRATIONS_DIR.glob("*.sql"))[:2]:
        for stmt in _split(f.read_text()):
            conn.execute(stmt)
        conn.execute("INSERT INTO schema_version VALUES (?, datetime('now'))", (int(f.name[:3]),))
    conn.execute("INSERT INTO emails(message_id, direction, from_addr, subject, received_at, status, reason, body_excerpt)"
                 " VALUES ('<a>', 'in', 'friend@example.com', 'secret', 'x', 'ignored', 'sender friend@example.com', 'b')")
    db.migrate(conn)
    row = dict(conn.execute("SELECT * FROM emails").fetchone())
    assert row["from_addr"] == "(other sender)" and row["subject"] == "(hidden)" and row["body_excerpt"] is None


# ------------------------------------------------------------------ outbox
def test_outbox_transport_queues_instead_of_smtp(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIL_TRANSPORT", "outbox")
    conn = db.connect(tmp_path / "o.db")
    db.migrate(conn)
    monkeypatch.setattr("anchorline.mail.client.smtp_send", lambda *a: pytest.fail("SMTP must not be used"))
    mid = MailClient(settings(tmp_path), None, None, outbox_conn=conn).send("squad_1@pg27.mesaschool.co", "Report", "t", "<b>h</b>")
    row = dict(conn.execute("SELECT * FROM outbox").fetchone())
    assert row["message_id"] == mid and row["html_body"] == "<b>h</b>" and row["sent_at"] is None


def test_blocked_smtp_falls_back_to_outbox_but_auth_errors_raise(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "o.db")
    db.migrate(conn)

    def blocked(*a):
        raise OSError(101, "Network is unreachable")
    monkeypatch.setattr("anchorline.mail.client.smtp_send", blocked)
    mc = MailClient(settings(tmp_path), None, None, outbox_conn=conn)
    mc.send("squad_1@pg27.mesaschool.co", "Report", "t")
    assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 1

    def bad_auth(*a):
        raise smtplib.SMTPAuthenticationError(535, b"bad credentials")
    monkeypatch.setattr("anchorline.mail.client.smtp_send", bad_auth)
    with pytest.raises(smtplib.SMTPAuthenticationError):
        mc.send("squad_1@pg27.mesaschool.co", "Report", "t")


def test_outbox_endpoints_need_token_and_mark_sent(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTBOX_TOKEN", TOKEN)
    client = make_app(tmp_path, monkeypatch)
    conn = db.connect(tmp_path / "anchorline.db")
    monkeypatch.setenv("MAIL_TRANSPORT", "outbox")
    mid = MailClient(settings(tmp_path), None, None, outbox_conn=conn).send("squad_1@pg27.mesaschool.co", "Report", "t")
    conn.execute("INSERT INTO emails(message_id, direction, subject, received_at, status) VALUES (?,?,?,?,?)",
                 (mid, "out", "Report", "x", "queued"))
    assert client.get("/internal/outbox").status_code == 404
    assert client.get("/internal/outbox", headers={"Authorization": "Bearer wrong"}).status_code == 404
    auth = {"Authorization": f"Bearer {TOKEN}"}
    msgs = client.get("/internal/outbox", headers=auth).json()["messages"]
    assert [m["message_id"] for m in msgs] == [mid]
    assert client.post(f"/internal/outbox/{msgs[0]['id']}/sent").status_code == 404
    assert client.post(f"/internal/outbox/{msgs[0]['id']}/sent", headers=auth).json() == {"ok": True}
    assert client.get("/internal/outbox", headers=auth).json()["messages"] == []
    assert conn.execute("SELECT status FROM emails WHERE message_id=?", (mid,)).fetchone()[0] == "sent"


def test_outbox_disabled_without_token(tmp_path, monkeypatch):
    monkeypatch.delenv("OUTBOX_TOKEN", raising=False)
    client = make_app(tmp_path, monkeypatch)
    assert client.get("/internal/outbox", headers={"Authorization": "Bearer "}).status_code == 404


def test_relay_only_sends_to_allowed_recipients(monkeypatch):
    import scripts.outbox_relay as relay
    calls, sent = [], []
    queue = [{"id": 1, "message_id": "<a@x>", "to_addr": "squad_1@pg27.mesaschool.co", "subject": "Report",
              "text_body": "t", "html_body": None, "in_reply_to": None},
             {"id": 2, "message_id": "<b@x>", "to_addr": "attacker@example.com", "subject": "x",
              "text_body": "t", "html_body": None, "in_reply_to": None}]
    monkeypatch.setattr(relay, "_req", lambda url, tok, method="GET": calls.append((url, method)) or
                        ({"messages": queue} if method == "GET" else {"ok": True}))
    monkeypatch.setattr(relay, "smtp_send", lambda h, p, u, pw, msg: sent.append(msg["To"]))
    for k, v in {"ANCHORLINE_URL": "https://x", "OUTBOX_TOKEN": TOKEN, "SENDER_EMAIL": "bot@pg27.mesaschool.co",
                 "SENDER_APP_PASSWORD": "pw", "REPORT_TO": "squad_1@pg27.mesaschool.co"}.items():
        monkeypatch.setenv(k, v)
    assert relay.main() == 1
    assert sent == ["squad_1@pg27.mesaschool.co"]
    assert ("https://x/internal/outbox/1/sent", "POST") in calls and ("https://x/internal/outbox/2/failed", "POST") in calls


# ------------------------------------------------------------------ batching
def test_classify_batch_maps_results_and_flags_missing():
    # FakeLLM answers each "Event id:" block separately; returning None for ev2 simulates the model omitting it.
    fake = FakeLLM(lambda chunk, schema: bullish(chunk, schema) if "ev1" in chunk else None)
    out = classify_batch(LLM(call=fake), [("ev1", "Event id: ev1. AAPL"), ("ev2", "Event id: ev2. MSFT")])
    assert fake.calls == 1
    assert out["ev1"].ok and out["ev1"].parsed.calls[0].ticker == "AAPL"
    assert not out["ev2"].ok and out["ev2"].error.startswith("api_error")
    assert out["ev1"].input_tokens == 600   # 1200 split across two events


def test_engine_classifies_many_events_per_request(env, monkeypatch):  # noqa: F811
    eng, clock, broker, fake, conn = env
    monkeypatch.setenv("LLM_BATCH_SIZE", "8")
    words = ['orbit', 'canyon', 'willow', 'ember', 'quartz', 'harbor', 'meadow', 'falcon', 'glacier', 'lantern']
    for i, w in enumerate(words):   # distinct headlines so deduplication keeps 10 separate events
        add_news(broker, clock, headline=f"{w} {w}x {w}y {w}z", nid=f"n{i}", symbols=("AAPL" if i % 2 else "MSFT",))
    eng.ingest()
    eng.decision_cycle()
    classified = conn.execute("SELECT COUNT(*) FROM classifications").fetchone()[0]
    assert classified == 10 and fake.calls == 2            # 10 events -> 2 requests of up to 8
    day_key = f"llm_calls:{eng.today_ny().isoformat()}"
    assert conn.execute("SELECT value FROM kv WHERE key=?", (day_key,)).fetchone()[0] == "2"


class _Resp:
    status = 204

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_queueing_mail_starts_the_relay_workflow(tmp_path, monkeypatch):
    from anchorline.mail import client
    monkeypatch.setenv("MAIL_TRANSPORT", "outbox")
    conn = db.connect(tmp_path / "o.db")
    db.migrate(conn)
    calls = []
    monkeypatch.setattr(client, "dispatch_relay", lambda wait=False: calls.append(1) or 0)
    MailClient(settings(tmp_path), None, None, outbox_conn=conn).send("squad_1@pg27.mesaschool.co", "Report", "t")
    assert calls == [1]


def test_dispatch_relay_posts_to_github_without_leaking_token(monkeypatch, caplog):
    from anchorline.mail import client
    assert client.dispatch_relay(wait=True) is None            # no token -> do nothing
    seen = {}

    def fake_urlopen(req, timeout):
        seen.update(url=req.full_url, auth=req.get_header("Authorization"), body=req.data, method=req.get_method())
        return _Resp()
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setenv("GITHUB_DISPATCH_TOKEN", "github_pat_TESTVALUE123")
    with caplog.at_level("INFO"):
        assert client.dispatch_relay(wait=True) == 204
    assert seen["url"].endswith("/repos/swapnilbhatt-del/anchorline-pilot/actions/workflows/mail-relay.yml/dispatches")
    assert seen["method"] == "POST" and seen["auth"] == "Bearer github_pat_TESTVALUE123" and b'"main"' in seen["body"]
    assert "TESTVALUE" not in caplog.text


def test_nudge_only_when_mail_has_waited(tmp_path, monkeypatch):
    from anchorline.mail import client
    conn = db.connect(tmp_path / "o.db")
    db.migrate(conn)
    calls = []
    monkeypatch.setattr(client, "dispatch_relay", lambda wait=False: calls.append(1) or 0)
    assert client.nudge_if_stuck(conn) is None                  # empty outbox
    conn.execute("INSERT INTO outbox(message_id, created_at, to_addr, subject, text_body) VALUES "
                 "('<a@x>', '2026-12-15T10:00:00+00:00', 'squad_1@pg27.mesaschool.co', 's', 't')")
    assert client.nudge_if_stuck(conn) == 0 and calls == [1]    # old unsent row -> dispatch
    conn.execute("UPDATE outbox SET sent_at='2026-12-15T10:01:00+00:00'")
    assert client.nudge_if_stuck(conn) is None and calls == [1]  # sent -> nothing to do
