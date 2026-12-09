"""News/filing/regulator ingestion. Every item becomes a raw_items row with a URL,
published timestamp and the raw snippet later shown to the LLM and humans."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import feedparser
import httpx

log = logging.getLogger("anchorline.ingest")
UTC = timezone.utc

EDGAR_FORMS = ("8-K", "6-K", "4", "10-Q", "10-K")
MACRO_ETFS = ["SPY", "QQQ", "TLT", "XLF", "IWM"]


def content_hash(headline: str, url: str | None) -> str:
    return hashlib.sha1(f"{headline.strip().lower()}|{url or ''}".encode()).hexdigest()


class _RateLimiter:
    """EDGAR asks for < 10 req/s; we stay at <= 4."""

    def __init__(self, per_second: float = 4.0):
        self.min_gap = 1.0 / per_second
        self.last = 0.0
        self.lock = threading.Lock()

    def wait(self):
        with self.lock:
            gap = time.monotonic() - self.last
            if gap < self.min_gap:
                time.sleep(self.min_gap - gap)
            self.last = time.monotonic()


class EdgarClient:
    TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
    CURRENT_URL = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type={form}"
                   "&company=&dateb=&owner=include&start=0&count=40&output=atom")

    def __init__(self, user_agent: str, http: httpx.Client | None = None):
        self.http = http or httpx.Client(timeout=20, headers={"User-Agent": user_agent,
                                                              "Accept-Encoding": "gzip, deflate"})
        self.rl = _RateLimiter()
        self._cik_to_ticker: dict[int, str] = {}
        self._loaded_at = 0.0

    def _get(self, url: str) -> httpx.Response:
        self.rl.wait()
        r = self.http.get(url)
        r.raise_for_status()
        return r

    def cik_map(self) -> dict[int, str]:
        if not self._cik_to_ticker or time.time() - self._loaded_at > 86400:
            data = self._get(self.TICKERS_URL).json()
            m = {}
            for row in data.values():
                m.setdefault(int(row["cik_str"]), row["ticker"].upper())
            self._cik_to_ticker, self._loaded_at = m, time.time()
        return self._cik_to_ticker

    def current(self, form: str) -> list[dict]:
        feed = feedparser.parse(self._get(self.CURRENT_URL.format(form=form)).text)
        ciks = self.cik_map()
        out = []
        for e in feed.entries:
            title = e.get("title", "")
            m = re.search(r"\((\d{6,10})\)", title)
            ticker = ciks.get(int(m.group(1))) if m else None
            summary = re.sub(r"<[^>]+>", " ", e.get("summary", ""))
            summary = re.sub(r"\s+", " ", summary).strip()
            published = e.get("updated") or e.get("published")
            out.append({
                "source_id": f"edgar:{form}",
                "external_id": e.get("id") or e.get("link"),
                "headline": title,
                "url": e.get("link"),
                "published_at": _iso(published),
                "snippet": summary[:1500],
                "symbols": [ticker] if ticker else [],
            })
        return out


def rss_items(url: str, source_id: str, user_agent: str, symbols: list[str], http: httpx.Client | None = None) -> list[dict]:
    client = http or httpx.Client(timeout=20, headers={"User-Agent": user_agent})
    r = client.get(url)
    r.raise_for_status()
    feed = feedparser.parse(r.text)
    out = []
    for e in feed.entries:
        summary = re.sub(r"<[^>]+>", " ", e.get("summary", "") or "")
        out.append({
            "source_id": source_id,
            "external_id": e.get("id") or e.get("link"),
            "headline": e.get("title", ""),
            "url": e.get("link"),
            "published_at": _iso(e.get("published") or e.get("updated")),
            "snippet": re.sub(r"\s+", " ", summary).strip()[:1500],
            "symbols": list(symbols),
        })
    return out


def alpaca_items(raw: list[dict]) -> list[dict]:
    return [{
        "source_id": f"alpaca:{n['source']}",
        "external_id": n["id"],
        "headline": n["headline"],
        "url": n["url"],
        "published_at": _iso(n["created_at"]),
        "snippet": (n.get("summary") or n["headline"])[:1500],
        "symbols": [s.upper() for s in n.get("symbols", [])],
    } for n in raw]


def _iso(v) -> str:
    if not v:
        return datetime.now(UTC).isoformat()
    if isinstance(v, datetime):
        dt = v
    else:
        s = str(v)
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            dt = parsedate_to_datetime(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def store_items(conn, items: list[dict], now: datetime, known_sources: set[str], register_source) -> int:
    """Insert new items; returns count inserted. Unknown outlets are auto-registered."""
    n = 0
    for it in items:
        if not it.get("headline") or not it.get("external_id"):
            continue
        if it["source_id"] not in known_sources:
            register_source(it["source_id"])
            known_sources.add(it["source_id"])
        cur = conn.execute(
            "INSERT OR IGNORE INTO raw_items(source_id, external_id, headline, url, published_at, fetched_at,"
            " snippet, symbols_json, content_hash) VALUES (?,?,?,?,?,?,?,?,?)",
            (it["source_id"], str(it["external_id"]), it["headline"][:500], it.get("url"), it["published_at"],
             now.astimezone(UTC).isoformat(), it.get("snippet"), json.dumps(sorted(set(it.get("symbols", [])))),
             content_hash(it["headline"], it.get("url"))))
        n += cur.rowcount
    return n


def since_cursor(conn, key: str, default: datetime) -> datetime:
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return datetime.fromisoformat(row[0]) if row else default


def set_cursor(conn, key: str, value: datetime) -> None:
    conn.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value.isoformat()))


def lookback(now: datetime, minutes: int = 120) -> datetime:
    return now.astimezone(UTC) - timedelta(minutes=minutes)
