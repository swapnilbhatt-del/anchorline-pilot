import importlib
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

from anchorline import db, registry
from anchorline import tradingcal as tc

ROOT = Path(__file__).resolve().parents[1]


def make_app(tmp_path, monkeypatch, with_trade=False):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RULES_PATH", str(tmp_path / "rules.yaml"))
    monkeypatch.setenv("DISABLE_WATCHDOG", "1")
    if with_trade:
        from tests.test_email_and_report import _engine
        from tests.test_engine import Clock, add_news
        clock = Clock(datetime(2026, 12, 14, 10, 0, tzinfo=tc.NY))
        eng, broker = _engine(tmp_path, clock)
        add_news(broker, clock)
        eng.ingest()
        eng.decision_cycle()
        import shutil
        eng.conn.close()
        shutil.copy(tmp_path / "e.db", tmp_path / "anchorline.db")
        c = db.connect(tmp_path / "anchorline.db")
        registry.seed_families(c, ROOT / "config" / "families.yaml", datetime.now(tc.UTC))
        c.close()
    else:
        c = db.connect(tmp_path / "anchorline.db")
        db.migrate(c)
        registry.seed_sources(c, ROOT / "config" / "sources.yaml", datetime.now(tc.UTC))
        registry.seed_families(c, ROOT / "config" / "families.yaml", datetime.now(tc.UTC))
    import anchorline.web.app as webapp
    importlib.reload(webapp)
    return TestClient(webapp.app)


def test_all_views_load_empty(tmp_path, monkeypatch):
    c = make_app(tmp_path, monkeypatch)
    for path in ("/", "/karthik", "/family", "/anand"):
        r = c.get(path)
        assert r.status_code == 200, path
        assert "Not investment advice" in r.text
    assert "Placeholder shares" in c.get("/family").text


def test_health_reports_paper_and_db(tmp_path, monkeypatch):
    c = make_app(tmp_path, monkeypatch)
    r = c.get("/health")
    assert r.status_code == 200  # startup grace
    j = r.json()
    assert j["paper_only"] is True and j["db"] == "ok" and j["broker_endpoint"].startswith("https://paper-api.")


def test_views_show_trade_and_no_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "SUPERSECRETVALUE123")
    c = make_app(tmp_path, monkeypatch, with_trade=True)
    k = c.get("/karthik").text
    assert "AAPL" in k and "https://news.example.com/n1" in k
    for path in ("/", "/karthik", "/family", "/anand", "/health"):
        assert "SUPERSECRETVALUE123" not in c.get(path).text
    assert "F14" in c.get("/family?id=F14").text or "Family 14" in c.get("/family?id=F14").text


def test_report_preview_and_trades_csv(tmp_path, monkeypatch):
    client = make_app(tmp_path, monkeypatch, with_trade=True)
    r = client.get("/report?format=text")
    assert r.status_code == 200 and r.text.startswith("Subject: Anchorline pilot")
    assert client.get("/report").status_code == 200
    csv_text = client.get("/trades.csv").text
    header, row = csv_text.splitlines()[:2]
    assert header.startswith("trade_id,phase,status,ticker") and "AAPL" in row and "https://news.example.com" in row


def test_no_trade_reasons_group_provider_errors(tmp_path):
    from anchorline import queries as Q
    c = db.connect(tmp_path / "q.db")
    db.migrate(c)
    for i, why in enumerate(["classification invalid: quota_exhausted: every model is out of quota",
                             "classification invalid: api_error: gemini-3.5-flash: ClientError: 429 RESOURCE_EXHAUSTED. {'error': x}",
                             "classification invalid: api_error: gemini-3.7-flash: ServerError: 504 DEADLINE_EXCEEDED. {}"]):
        c.execute("INSERT INTO news_events(event_id, canonical_headline, first_published_at, symbols_json, source_ids_json,"
                  " status, skip_reason, created_at) VALUES (?,?,?,?,?,?,?,?)",
                  (f"e{i}", "h", "2026-12-11T15:00:00Z", "[]", "[]", "skipped", why, "2026-12-11T15:00:00Z"))
    got = dict(Q.no_trade_reasons(c, "2026-12-11", "2026-12-12"))
    assert got == {"LLM unavailable: free-tier quota used up": 2, "LLM unavailable: provider overloaded or timed out": 1}


def test_health_is_a_page_for_browsers_and_json_for_machines(tmp_path, monkeypatch):
    c = make_app(tmp_path, monkeypatch)
    page = c.get("/health", headers={"Accept": "text/html,application/xhtml+xml"})
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    assert "System health" in page.text and "Trading worker" in page.text and 'href="/karthik"' in page.text
    assert c.get("/health", headers={"Accept": "text/html"}, params={"format": "json"}).json()["db"] == "ok"
    assert c.get("/health", headers={"Accept": "*/*"}).json()["paper_only"] is True
