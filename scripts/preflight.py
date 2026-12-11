"""Check every external dependency before a dry run or deploy. Prints PASS/FAIL per check;
never prints secret values.

    python -m scripts.preflight            # read-only checks
    python -m scripts.preflight --send     # also email a test message to the sender's own inbox
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

UTC = timezone.utc
results: list[tuple[str, bool, str]] = []


def check(name):
    def deco(fn):
        try:
            detail = fn() or ""
            results.append((name, True, detail))
        except Exception as e:
            results.append((name, False, f"{type(e).__name__}: {str(e)[:200]}"))
        return fn
    return deco


def main() -> int:
    load_dotenv()
    send = "--send" in sys.argv
    from anchorline.config import load_settings
    s = load_settings(require_broker=False)

    @check("env: required variables present")
    def _():
        missing = [k for k, v in {"ALPACA_API_KEY_ID": s.alpaca_key_id, "ALPACA_API_SECRET_KEY": s.alpaca_secret,
                                  "SENDER_EMAIL": s.sender_email,
                                  "SENDER_APP_PASSWORD": s.sender_app_password}.items() if not v]
        import os
        llm_key = "GEMINI_API_KEY" if s.llm_model.startswith("gemini") else "ANTHROPIC_API_KEY"
        if not os.environ.get(llm_key) or os.environ[llm_key].startswith("your-"):
            missing.append(llm_key)
        if missing:
            raise RuntimeError("missing: " + ", ".join(missing))
        if "contact@example.com" in s.edgar_user_agent or "@" not in s.edgar_user_agent:
            raise RuntimeError("EDGAR_USER_AGENT needs a real contact email (SEC policy)")
        return f"all set (model {s.llm_model})"

    @check("alpaca: paper account reachable")
    def _():
        from anchorline.broker import AlpacaBroker
        b = AlpacaBroker(s)
        a = b.account()
        if a["trading_blocked"]:
            raise RuntimeError("account trading_blocked")
        return f"equity ${a['equity']:,.2f}, cash ${a['cash']:,.2f}, {len(b.positions())} positions, {len(b.open_orders())} open orders"

    @check("alpaca: IEX quote + news")
    def _():
        from anchorline.broker import AlpacaBroker
        b = AlpacaBroker(s)
        q = b.quote("SPY")
        n = b.news(datetime.now(UTC) - timedelta(hours=24), datetime.now(UTC))
        return f"SPY last {q['last']}, {len(n)} news items in 24h"

    @check("sec edgar: current 8-K feed")
    def _():
        from anchorline.ingest.feeds import EdgarClient
        items = EdgarClient(s.edgar_user_agent).current("8-K")
        return f"{len(items)} items, {sum(1 for i in items if i['symbols'])} mapped to tickers"

    @check("fed + bls rss")
    def _():
        from anchorline.ingest.feeds import rss_items
        a = rss_items("https://www.federalreserve.gov/feeds/press_all.xml", "fed:press", s.edgar_user_agent, [])
        try:
            b = len(rss_items("https://www.bls.gov/feed/bls_latest.rss", "bls:releases", s.edgar_user_agent, []))
        except Exception as e:
            b = f"unavailable ({type(e).__name__}) - system continues without it"
        return f"fed {len(a)} items, bls {b}"

    @check("llm: structured classification call")
    def _():
        from anchorline.llm import CLASSIFY_SYSTEM, LLM, Classification, news_prompt
        r = LLM(s.llm_model).run(CLASSIFY_SYSTEM, news_prompt({"event_id": "ev_preflight", "symbols": ["AAPL"]}, [{
            "source_id": "test", "headline": "Apple schedules its regular quarterly dividend payment",
            "url": "https://example.com", "published_at": datetime.now(UTC).isoformat(),
            "snippet": "Routine dividend, unchanged from last quarter."}]), Classification)
        if not r.ok:
            raise RuntimeError(r.error)
        return f"model {r.model}, actionable={r.parsed.is_actionable}, cost ${r.cost_usd:.4f}"

    @check("imap: login + inbox select")
    def _():
        import imaplib
        import ssl
        with imaplib.IMAP4_SSL(s.imap_host, 993, ssl_context=ssl.create_default_context()) as m:
            m.login(s.sender_email, s.sender_app_password)
            typ, data = m.select("INBOX", readonly=True)
            return f"{typ}, {data[0].decode()} messages"

    if send:
        @check("smtp: send test email to sender's own inbox")
        def _():
            from anchorline.mail.client import MailClient
            MailClient(s, lambda k: None, lambda k, v: None).send(
                s.sender_email, "[Anchorline preflight] SMTP test", "SMTP works. No action needed.")
            return f"sent to {s.sender_email}"

    width = max(len(n) for n, _, _ in results)
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<{width}}  {detail}")
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
