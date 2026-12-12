"""Read-only queries shared by the daily report and the dashboard."""
from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone

from anchorline import tradingcal as tc

UTC = timezone.utc
STARTING_EQUITY = 100_000.0
TARGET_CLOSED = 20


def day_bounds(d: date) -> tuple[str, str]:
    lo = datetime.combine(d, time(0), tzinfo=tc.NY).astimezone(UTC).isoformat()
    hi = datetime.combine(d + timedelta(days=1), time(0), tzinfo=tc.NY).astimezone(UTC).isoformat()
    return lo, hi


def latest_snapshot(conn) -> dict | None:
    r = conn.execute("SELECT * FROM portfolio_snapshots ORDER BY ts DESC LIMIT 1").fetchone()
    return dict(r) if r else None


def equity_history(conn, limit: int = 2000) -> list[dict]:
    rows = conn.execute("SELECT ts, equity, cash FROM portfolio_snapshots ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in reversed(rows)]


def closed_counts(conn) -> dict:
    r = conn.execute("SELECT phase, COUNT(*) n, SUM(hit) wins, SUM(pnl_usd) pnl FROM trades WHERE status='closed'"
                     " GROUP BY phase").fetchall()
    d = {x["phase"]: {"n": x["n"], "wins": x["wins"] or 0, "pnl": x["pnl"] or 0.0} for x in r}
    pilot = d.get("pilot", {"n": 0, "wins": 0, "pnl": 0.0})
    dry = d.get("dry_run", {"n": 0, "wins": 0, "pnl": 0.0})
    allc = pilot["n"] + dry["n"]
    return {"pilot": pilot, "dry_run": dry, "target": TARGET_CLOSED,
            "win_rate_all": ((pilot["wins"] + dry["wins"]) / allc) if allc else None,
            "win_rate_pilot": (pilot["wins"] / pilot["n"]) if pilot["n"] else None}


def trades(conn, where: str = "1=1", params: tuple = ()) -> list[dict]:
    out = []
    for r in conn.execute(f"SELECT * FROM trades WHERE {where} ORDER BY created_at DESC", params).fetchall():
        d = dict(r)
        d["reason"] = json.loads(d.pop("reason_json"))
        d["trust_snapshot"] = json.loads(d.pop("source_trust_snapshot_json"))
        out.append(d)
    return out


def sources(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM sources ORDER BY trust DESC, source_id")]


def trust_changes(conn, lo: str, hi: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM source_trust_log WHERE ts >= ? AND ts < ? ORDER BY ts", (lo, hi))]


def lessons(conn, lo: str | None = None, hi: str | None = None, limit: int = 50) -> list[dict]:
    if lo:
        q = conn.execute("SELECT * FROM lessons WHERE ts >= ? AND ts < ? ORDER BY ts DESC LIMIT ?", (lo, hi, limit))
    else:
        q = conn.execute("SELECT * FROM lessons ORDER BY ts DESC LIMIT ?", (limit,))
    return [dict(r) for r in q]


def rule_versions(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM rules_versions ORDER BY version DESC")]


def emails(conn, limit: int = 50) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM emails ORDER BY received_at DESC LIMIT ?", (limit,))]


def cost_by_day(conn) -> list[dict]:
    rows = conn.execute("SELECT day, kind, SUM(usd) usd FROM cost_ledger GROUP BY day, kind ORDER BY day").fetchall()
    days: dict[str, dict] = {}
    for r in rows:
        d = days.setdefault(r["day"], {"day": r["day"], "llm": 0.0, "hosting": 0.0, "data": 0.0})
        d[r["kind"]] = r["usd"]
    for d in days.values():
        d["total"] = d["llm"] + d["hosting"] + d["data"]
    return list(days.values())


def llm_calls_by_day(conn) -> dict[str, dict]:
    out = {}
    for r in conn.execute("SELECT day, COUNT(*) n FROM cost_ledger WHERE kind='llm' GROUP BY day"):
        out[r["day"]] = r["n"]
    return out


def no_trade_reasons(conn, lo: str, hi: str) -> list[tuple[str, int]]:
    c: Counter = Counter()
    for r in conn.execute("SELECT skip_reason FROM news_events WHERE created_at >= ? AND created_at < ? AND status='skipped'",
                          (lo, hi)):
        reason = (r[0] or "unspecified").split(" (")[0]
        if reason.startswith("LLM: not actionable"):
            reason = "LLM judged not actionable"
        elif reason.startswith("classification invalid:"):
            # Provider errors are long JSON blobs; group them by kind for the report.
            low = reason.lower()
            reason = ("LLM unavailable: free-tier quota used up" if ("quota" in low or "429" in low) else
                      "LLM unavailable: provider overloaded or timed out" if any(x in low for x in ("503", "504", "overload", "deadline")) else
                      "LLM output invalid")
        c[reason] += 1
    for r in conn.execute("SELECT reject_reason FROM candidates WHERE ts >= ? AND ts < ? AND decision='reject'", (lo, hi)):
        reason = (r[0] or "rejected").split(":")[0]
        if reason.startswith("score"):
            reason = "score below threshold"
        c[f"candidate: {reason}"] += 1
    for r in conn.execute("SELECT failures_json FROM gate_decisions WHERE ts >= ? AND ts < ? AND passed=0", (lo, hi)):
        for code, _ in json.loads(r[0]):
            c[f"risk gate: {code}"] += 1
    return c.most_common(8)


def status(conn, now: datetime, rules: dict) -> dict:
    hb = conn.execute("SELECT ts, info FROM heartbeats WHERE component='worker'").fetchone()
    last_cycle = conn.execute("SELECT cycle_id, finished_at FROM cycles ORDER BY finished_at DESC LIMIT 1").fetchone()
    age = max(0.0, (now - datetime.fromisoformat(hb["ts"])).total_seconds()) if hb else None
    return {"paused": bool(rules.get("paused")), "heartbeat_ts": hb["ts"] if hb else None,
            "heartbeat_age_s": age, "last_cycle": dict(last_cycle) if last_cycle else None,
            "state": "PAUSED" if rules.get("paused") else ("RUNNING" if age is not None and age < 300 else "STALE")}


def top_bottom_sources(conn, n: int = 3) -> tuple[list[dict], list[dict]]:
    s = [x for x in sources(conn)]
    tried = [x for x in s if x["trials"] > 0] or s
    tried.sort(key=lambda x: x["trust"], reverse=True)
    return tried[:n], list(reversed(tried[-n:]))


TRADE_CSV_COLUMNS = ["trade_id", "phase", "status", "ticker", "qty", "entry_ts", "entry_price", "exit_ts", "exit_price",
                     "exit_reason", "net_return", "news_event_id", "news_url", "what_happened", "why_it_moves_price",
                     "confidence", "score", "entry_order", "exit_order"]


def trades_csv(conn, header_note: str | None = None) -> str:
    """Trade log with the written reason and news link for every trade (oldest first)."""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    if header_note:
        w.writerow([header_note])
    w.writerow(TRADE_CSV_COLUMNS)
    for r in conn.execute("SELECT * FROM trades ORDER BY created_at"):
        rs = json.loads(r["reason_json"] or "{}")
        news = rs.get("news") or [{}]
        w.writerow([r["trade_id"], r["phase"], r["status"], r["ticker"], r["filled_qty"], r["entry_ts"], r["entry_price"],
                    r["exit_ts"], r["exit_price"], r["exit_reason"], r["net_return"], r["news_event_id"],
                    news[0].get("url"), rs.get("what_happened"), rs.get("why_it_moves_price"), rs.get("confidence"), rs.get("score"),
                    r["entry_client_order_id"], r["exit_order_id"]])
    return buf.getvalue()
