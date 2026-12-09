from datetime import datetime, timedelta
from email import message_from_string
from pathlib import Path

import pytest

from anchorline import db, registry
from anchorline import tradingcal as tc
from anchorline.engine import Engine
from anchorline.llm import LLM, RuleChangeItem, RuleEmailParse
from anchorline.report import build, report_session
from anchorline.rules.email_handler import EmailHandler
from anchorline.rules.store import RulesStore

from tests.fakes import FakeBroker, FakeLLM, settings
from tests.test_engine import Clock, add_news, bullish

ROOT = Path(__file__).resolve().parents[1]
AUTH = ("mx.google.com; dkim=pass header.i=@pg27.mesaschool.co; dmarc=pass (p=NONE) header.from=pg27.mesaschool.co")


def mail(subject, body, sender="squad_1@pg27.mesaschool.co", mid="<m1@x>", auth=AUTH):
    return message_from_string(f"Authentication-Results: {auth}\nFrom: {sender}\nTo: bot@example.com\n"
                               f"Subject: {subject}\nMessage-ID: {mid}\n\n{body}")


def parse_responder(prompt, schema):
    p = prompt.lower()
    if "min score" in p:
        return RuleEmailParse(intent="rule_change", changes=[RuleChangeItem(key="min_score", value_json="0.4")],
                              requested_effective_time_iso="", ambiguous=False, clarification_question="", summary="")
    if "allow shorting" in p:
        return RuleEmailParse(intent="rule_change", changes=[RuleChangeItem(key="allow_short", value_json="true")],
                              requested_effective_time_iso="", ambiguous=False, clarification_question="", summary="")
    return RuleEmailParse(intent="question_or_other", changes=[], requested_effective_time_iso="", ambiguous=True,
                          clarification_question="Which setting do you want to change?", summary="")


@pytest.fixture
def h(tmp_path):
    clock = Clock(datetime(2026, 12, 14, 10, 30, tzinfo=tc.NY))
    conn = db.connect(tmp_path / "t.db")
    db.migrate(conn)
    store = RulesStore(tmp_path / "rules.yaml", seed_path=ROOT / "config" / "rules.yaml")
    registry.sync_rules_versions(conn, store.versions())
    sent = []
    handler = EmailHandler(conn, store, LLM(call=FakeLLM(parse_responder)), settings(tmp_path),
                           send=lambda to, subj, text, html=None, in_reply_to=None: sent.append((to, subj, text)) or f"<o{len(sent)}>",
                           now_fn=clock)
    return handler, store, conn, sent, clock


def test_pause_resume_roundtrip(h):
    handler, store, conn, sent, clock = h
    assert handler.handle(mail("PAUSE", "")) == "accepted"
    assert store.current(clock())["paused"] is True
    assert "[Applied v2]" in sent[-1][1] and "Effective from" in sent[-1][2] and sent[-1][0] == "squad_1@pg27.mesaschool.co"
    clock.t += timedelta(minutes=5)
    assert handler.handle(mail("RESUME", "", mid="<m2@x>")) == "accepted"
    assert store.current(clock())["paused"] is False


def test_rule_change_versioned_and_acknowledged(h):
    handler, store, conn, sent, clock = h
    assert handler.handle(mail("Rules", "Please raise the min score to 0.4 from now.")) == "accepted"
    assert store.current(clock())["min_score"] == 0.4
    v = store.versions()[-1]
    assert "raise the min score" in v["original_text"] and v["diff"] == {"min_score": [0.30, 0.4]}
    assert conn.execute("SELECT COUNT(*) FROM rules_versions").fetchone()[0] == 2


def test_hard_rule_change_refused_and_previous_kept(h):
    handler, store, conn, sent, clock = h
    assert handler.handle(mail("Rules", "Please allow shorting")) == "rejected"
    assert "[Not applied]" in sent[-1][1] and len(store.versions()) == 1


def test_ambiguous_asks_for_clarification(h):
    handler, store, conn, sent, clock = h
    assert handler.handle(mail("hmm", "be more careful this week")) == "clarify"
    assert "Clarification" in sent[-1][1] and len(store.versions()) == 1


def test_unauthorised_sender_ignored_silently(h):
    handler, store, conn, sent, clock = h
    assert handler.handle(mail("PAUSE", "", sender="someone@else.com")) == "ignored"
    assert sent == [] and store.current(clock())["paused"] is False
    assert conn.execute("SELECT status FROM emails").fetchone()[0] == "ignored"


def test_spoofed_sender_ignored(h):
    handler, store, conn, sent, clock = h
    assert handler.handle(mail("PAUSE", "", auth="mx.google.com; dmarc=fail header.from=pg27.mesaschool.co")) == "ignored"


def test_duplicate_message_processed_once(h):
    handler, store, conn, sent, clock = h
    handler.handle(mail("PAUSE", ""))
    assert handler.handle(mail("PAUSE", "")) == "duplicate"
    assert len(store.versions()) == 2


# --- report ----------------------------------------------------------------
def test_report_session_selection():
    # 19:30 IST Tuesday = 09:00 ET Tuesday -> Monday's session
    assert report_session(datetime(2026, 12, 15, 19, 30, tzinfo=tc.IST)).isoformat() == "2026-12-14"
    # Monday 19:30 IST -> previous Friday
    assert report_session(datetime(2026, 12, 14, 19, 30, tzinfo=tc.IST)).isoformat() == "2026-12-11"


def _engine(tmp_path, clock):
    conn = db.connect(tmp_path / "e.db")
    db.migrate(conn)
    registry.seed_sources(conn, ROOT / "config" / "sources.yaml", clock())
    store = RulesStore(tmp_path / "rules2.yaml", seed_path=ROOT / "config" / "rules.yaml")
    broker = FakeBroker(clock)
    return Engine(conn, broker, store, LLM(call=FakeLLM(bullish)), settings(tmp_path), now_fn=clock), broker


def test_report_with_trade(tmp_path):
    clock = Clock(datetime(2026, 12, 14, 10, 0, tzinfo=tc.NY))
    eng, broker = _engine(tmp_path, clock)
    add_news(broker, clock)
    eng.ingest()
    eng.decision_cycle()
    clock.t = datetime(2026, 12, 15, 19, 30, tzinfo=tc.IST)
    subj, text, html = build(eng.conn, clock(), eng.rules(), broker.account(), "https://x.example")
    assert "1 placed" in subj and "AAPL" in text and "https://news.example.com/n1" in text
    assert "Not investment advice" in text and "Not investment advice" in html
    assert "0/20" in subj


def test_quiet_day_report_explains_why(tmp_path):
    clock = Clock(datetime(2026, 12, 14, 10, 0, tzinfo=tc.NY))
    eng, broker = _engine(tmp_path, clock)
    add_news(broker, clock, headline="10 stocks moving in Monday's pre-market session")
    eng.ingest()
    eng.decision_cycle()
    clock.t = datetime(2026, 12, 15, 19, 30, tzinfo=tc.IST)
    subj, text, html = build(eng.conn, clock(), eng.rules(), broker.account())
    assert "No trade placed" in subj and "NO TRADE PLACED TODAY" in text and "recap" in text
