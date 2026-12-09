"""Collapse the same story from several outlets into one news_event."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta

STOP = set("""a an the of to in on for and or with by at from as is are was were be been it its this that
inc corp co ltd plc llc company shares stock stocks says said announces announced reports reported
update updates new after amid over its their than more""".split())
WINDOW = timedelta(hours=6)
JACCARD_MIN = 0.6


def tokens(headline: str) -> set[str]:
    words = re.findall(r"[a-z0-9$%.]+", headline.lower())
    return {w.strip(".") for w in words if w.strip(".") and w.strip(".") not in STOP and len(w.strip(".")) > 1}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def same_story(h1: str, s1: set[str], h2: str, s2: set[str]) -> bool:
    if s1 and s2 and not (s1 & s2):
        return False
    if bool(s1) != bool(s2):
        return False
    return jaccard(tokens(h1), tokens(h2)) >= JACCARD_MIN


def event_id_for(source_id: str, external_id: str) -> str:
    return "ev_" + hashlib.sha1(f"{source_id}|{external_id}".encode()).hexdigest()[:12]


def cluster_new_items(conn, now: datetime) -> list[str]:
    """Assign every unclustered raw item to an existing or new event. Returns new event ids."""
    rows = conn.execute(
        "SELECT id, source_id, external_id, headline, url, published_at, symbols_json, content_hash"
        " FROM raw_items WHERE event_id IS NULL ORDER BY published_at").fetchall()
    new_ids = []
    for r in rows:
        syms = set(json.loads(r["symbols_json"]))
        pub = datetime.fromisoformat(r["published_at"])
        lo, hi = (pub - WINDOW).isoformat(), (pub + WINDOW).isoformat()
        match = None
        # exact duplicate (same url or same headline hash) first
        dup = conn.execute(
            "SELECT event_id FROM raw_items WHERE event_id IS NOT NULL AND (content_hash=? OR (url IS NOT NULL AND url=?))"
            " LIMIT 1", (r["content_hash"], r["url"])).fetchone()
        if dup:
            match = dup[0]
        else:
            for ev in conn.execute(
                    "SELECT event_id, canonical_headline, symbols_json FROM news_events"
                    " WHERE first_published_at BETWEEN ? AND ?", (lo, hi)).fetchall():
                if same_story(r["headline"], syms, ev["canonical_headline"], set(json.loads(ev["symbols_json"]))):
                    match = ev["event_id"]
                    break
        if match:
            ev = conn.execute("SELECT source_ids_json, symbols_json FROM news_events WHERE event_id=?", (match,)).fetchone()
            srcs = sorted(set(json.loads(ev["source_ids_json"])) | {r["source_id"]})
            allsyms = sorted(set(json.loads(ev["symbols_json"])) | syms)
            conn.execute("UPDATE news_events SET source_ids_json=?, symbols_json=? WHERE event_id=?",
                         (json.dumps(srcs), json.dumps(allsyms), match))
        else:
            match = event_id_for(r["source_id"], r["external_id"])
            conn.execute(
                "INSERT OR IGNORE INTO news_events(event_id, canonical_headline, first_published_at, symbols_json,"
                " source_ids_json, status, created_at) VALUES (?,?,?,?,?,'new',?)",
                (match, r["headline"], r["published_at"], json.dumps(sorted(syms)), json.dumps([r["source_id"]]),
                 now.isoformat()))
            new_ids.append(match)
        conn.execute("UPDATE raw_items SET event_id=? WHERE id=?", (match, r["id"]))
    return new_ids
