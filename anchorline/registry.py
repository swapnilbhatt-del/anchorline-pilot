"""Source registry + family share seeding, and trust updates persisted to SQLite."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import yaml

from anchorline.learning import trust as T

DEFAULT_PRIOR = 0.50


def seed_sources(conn, path: Path, now: datetime) -> None:
    for s in yaml.safe_load(Path(path).read_text())["sources"]:
        st = T.initial(float(s["prior_trust"]))
        conn.execute(
            "INSERT OR IGNORE INTO sources(source_id,name,type,url,prior_trust,alpha,beta,trust,status,notes,last_updated)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (s["source_id"], s["name"], s["type"], s.get("url"), st.prior, st.alpha, st.beta, st.trust, "active",
             s.get("notes"), now.isoformat()))


def register_source(conn, source_id: str, now: datetime) -> None:
    st = T.initial(DEFAULT_PRIOR)
    kind, _, name = source_id.partition(":")
    conn.execute(
        "INSERT OR IGNORE INTO sources(source_id,name,type,url,prior_trust,alpha,beta,trust,status,notes,last_updated)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (source_id, f"{name or source_id} via {kind}", "news_wire" if kind == "alpaca" else kind, None,
         st.prior, st.alpha, st.beta, st.trust, "active", "auto-registered on first item", now.isoformat()))


def known_sources(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT source_id FROM sources")}


def trusts(conn, source_ids: list[str], muted_overrides: dict | None = None) -> dict[str, float]:
    """Trust of each *active* source (muted ones are excluded)."""
    muted_overrides = muted_overrides or {}
    out = {}
    for sid in source_ids:
        r = conn.execute("SELECT trust, status FROM sources WHERE source_id=?", (sid,)).fetchone()
        if not r:
            continue
        status = muted_overrides.get(sid, r["status"])
        if status == "active":
            out[sid] = r["trust"]
    return out


def apply_outcome(conn, source_id: str, hit: bool, trade_id: str, now: datetime, reason: str) -> tuple[float, float]:
    r = conn.execute("SELECT prior_trust, alpha, beta, trials, hits, trust FROM sources WHERE source_id=?",
                     (source_id,)).fetchone()
    if not r:
        return (0.0, 0.0)
    s = T.TrustState(r["prior_trust"], r["alpha"], r["beta"], r["trials"], r["hits"])
    new = T.update(s, hit)
    conn.execute("UPDATE sources SET alpha=?, beta=?, trust=?, trials=?, hits=?, last_updated=? WHERE source_id=?",
                 (new.alpha, new.beta, new.trust, new.trials, new.hits, now.isoformat(), source_id))
    conn.execute("INSERT INTO source_trust_log(source_id, ts, old_trust, new_trust, trade_id, reason) VALUES (?,?,?,?,?,?)",
                 (source_id, now.isoformat(), r["trust"], new.trust, trade_id, reason))
    return r["trust"], new.trust


def seed_families(conn, path: Path, now: datetime) -> None:
    doc = yaml.safe_load(Path(path).read_text())
    placeholder = bool(doc.get("placeholder", True))
    for f in doc["families"]:
        conn.execute(
            "INSERT INTO family_shares(family_id,name,share,is_placeholder,updated_at) VALUES (?,?,?,?,?)"
            " ON CONFLICT(family_id) DO UPDATE SET name=excluded.name, share=excluded.share,"
            " is_placeholder=excluded.is_placeholder, updated_at=excluded.updated_at",
            (f["family_id"], f["name"], float(f["share"]), int(placeholder), now.isoformat()))


def sync_rules_versions(conn, versions: list[dict]) -> None:
    for v in versions:
        conn.execute(
            "INSERT OR IGNORE INTO rules_versions(version,effective_at,applied_at,author,email_message_id,original_text,diff_json)"
            " VALUES (?,?,?,?,?,?,?)",
            (v["version"], str(v["effective_at"]), str(v.get("applied_at", v["effective_at"])), v.get("author", ""),
             v.get("email_message_id"), v.get("original_text", ""), json.dumps(v.get("diff", {}))))
