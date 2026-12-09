"""Daily evening report (HTML + plain text), sent ~19:30 IST before the US open."""
from __future__ import annotations

import html as H
from datetime import date, datetime, timedelta

from anchorline import queries as Q
from anchorline import tradingcal as tc

DISCLAIMER = "Learning exercise on an Alpaca paper account with real prices and no real money. Not investment advice."


def report_session(now: datetime) -> date:
    """Most recent US trading session that has closed by `now`."""
    d = now.astimezone(tc.NY).date()
    while True:
        if tc.is_trading_day(d) and tc.session_close(d) <= now:
            return d
        d -= timedelta(days=1)


def build(conn, now: datetime, rules: dict, account: dict | None, dashboard_url: str = "") -> tuple[str, str, str]:
    sess = report_session(now)
    lo, hi = Q.day_bounds(sess)
    st = Q.status(conn, now, rules)
    placed = Q.trades(conn, "entry_ts >= ? AND entry_ts < ?", (lo, hi))
    closed = Q.trades(conn, "status='closed' AND exit_ts >= ? AND exit_ts < ?", (lo, hi))
    open_now = Q.trades(conn, "status IN ('open','closing')")
    counts = Q.closed_counts(conn)
    tchg = Q.trust_changes(conn, lo, hi)
    les = Q.lessons(conn, lo, hi, 8)
    since = (now - timedelta(hours=24)).astimezone(tc.UTC).isoformat()
    rules_chg = [r for r in Q.rule_versions(conn) if r["applied_at"] >= since and r["version"] > 1]
    pending = [e for e in Q.emails(conn, 50) if e["direction"] == "in" and e["status"] == "clarify" and e["received_at"] >= since]
    cost = next((c for c in Q.cost_by_day(conn) if c["day"] == sess.isoformat()), {"llm": 0, "hosting": 0, "data": 0, "total": 0})
    equity = account["equity"] if account else (Q.latest_snapshot(conn) or {}).get("equity", Q.STARTING_EQUITY)
    cash = account["cash"] if account else (Q.latest_snapshot(conn) or {}).get("cash", Q.STARTING_EQUITY)
    pnl = equity - Q.STARTING_EQUITY
    phase = "dry run" if sess < date.fromisoformat(rules["pilot_start"]) else "pilot"
    quiet = not placed
    reasons = Q.no_trade_reasons(conn, lo, hi) if quiet else []
    n_pilot = counts["pilot"]["n"]

    subject = (f"Anchorline pilot — {sess:%a %d %b} US session — "
               + ("No trade placed" if quiet else f"{len(placed)} placed, {len(closed)} closed")
               + f" — {n_pilot}/{Q.TARGET_CLOSED} closed")

    # ---------------- plain text
    t = []
    t.append(f"ANCHORLINE NEWS-DRIVEN PILOT ({phase}) — report for US session {sess:%a %d %b %Y}")
    t.append(f"Sent {now.astimezone(tc.IST):%a %d %b %H:%M IST}. Status: {st['state']}"
             + (f", last cycle {st['last_cycle']['finished_at'][:16]}Z" if st["last_cycle"] else ""))
    t.append(f"Portfolio ${equity:,.2f} | cash ${cash:,.2f} | P&L since start ${pnl:+,.2f} ({pnl / Q.STARTING_EQUITY:+.2%})")
    t.append(f"Closed trades (pilot): {n_pilot}/{Q.TARGET_CLOSED}" + (f"  [+{counts['dry_run']['n']} dry-run, not counted]" if counts['dry_run']['n'] else "")
             + ("" if n_pilot >= Q.TARGET_CLOSED else f" — {Q.TARGET_CLOSED - n_pilot} short of target; only news-backed trades count."))
    t.append("")
    if quiet:
        t.append("NO TRADE PLACED TODAY.")
        if rules.get("paused"):
            t.append("Reason: system PAUSED by email; exits and reports continued.")
        if reasons:
            t.append("Why no candidate passed: " + "; ".join(f"{r} ({n})" for r, n in reasons))
        elif not rules.get("paused"):
            t.append("Reason: no fresh, specific, tradable news event reached the classifier.")
    else:
        t.append("TRADES PLACED")
        for x in placed:
            n0 = x["reason"]["news"][0]
            t.append(f"- BUY {x['filled_qty']:g} {x['ticker']} @ {x['entry_price']:.2f} — {x['reason']['what_happened']} "
                     f"Why: {x['reason']['why_it_moves_price']} News: {n0['url']}")
    if closed:
        t.append("")
        t.append("TRADES CLOSED / OUTCOMES")
        for x in closed:
            t.append(f"- SELL {x['filled_qty']:g} {x['ticker']} @ {x['exit_price']:.2f} ({x['exit_reason']}): "
                     f"net {x['net_return']:+.2%} (${x['pnl_usd']:+,.2f}), {'hit' if x['hit'] else 'miss'}. "
                     f"Thesis: {x['reason']['why_it_moves_price']}")
    if open_now:
        t.append("")
        t.append("OPEN: " + ", ".join(f"{x['ticker']} (exit by {x['exit_deadline_ts'][:16]}Z)" for x in open_now))
    t.append("")
    t.append("SOURCE TRUST CHANGES: " + ("; ".join(f"{c['source_id']} {c['old_trust']:.2f}->{c['new_trust']:.2f}" for c in tchg) or "none"))
    if les:
        t.append("LESSONS: " + " | ".join(l["text"] for l in les[:4]))
    t.append("RULE CHANGES (24h): " + ("; ".join(f"v{r['version']} effective {r['effective_at']}" for r in rules_chg) or "none")
             + ("; PENDING CLARIFICATION: " + "; ".join((e["subject"] or "")[:60] for e in pending) if pending else ""))
    t.append(f"SYSTEM COST {sess:%d %b}: ${cost['total']:.2f} (LLM ${cost['llm']:.2f}, hosting ${cost['hosting']:.2f}, data ${cost['data']:.2f})")
    if dashboard_url:
        t.append(f"Dashboard: {dashboard_url}")
    t.append("Net returns subtract a 10 bps round-trip spread assumption; paper fills ignore real slippage and costs.")
    t.append(DISCLAIMER)
    text = "\n".join(t)

    # ---------------- HTML (one screen)
    e = H.escape

    def row(cells):
        return "<tr>" + "".join(f"<td style='padding:3px 8px;border-bottom:1px solid #eee'>{c}</td>" for c in cells) + "</tr>"

    h = [f"<div style='font-family:-apple-system,Segoe UI,Arial,sans-serif;max-width:720px;color:#1a1a1a;font-size:14px'>",
         f"<h2 style='margin:0 0 4px'>Anchorline pilot — {sess:%a %d %b %Y} <span style='font-weight:400;color:#666'>({phase})</span></h2>",
         f"<div style='color:#555'>Status <b>{st['state']}</b> · sent {now.astimezone(tc.IST):%H:%M IST %d %b}</div>",
         f"<p style='font-size:16px;margin:10px 0'>Value <b>${equity:,.0f}</b> · cash ${cash:,.0f} · P&amp;L "
         f"<b style='color:{'#0a7d32' if pnl >= 0 else '#b3261e'}'>${pnl:+,.0f} ({pnl / Q.STARTING_EQUITY:+.2%})</b> · "
         f"closed <b>{n_pilot}/{Q.TARGET_CLOSED}</b></p>"]
    if quiet:
        h.append("<p style='background:#fff7e0;padding:8px'><b>No trade placed today.</b> "
                 + ("System PAUSED. " if rules.get("paused") else "")
                 + e("; ".join(f"{r} ({n})" for r, n in reasons) or "No fresh, specific, tradable news event reached the classifier.")
                 + "</p>")
    else:
        h.append("<b>Placed</b><table style='border-collapse:collapse;width:100%'>")
        for x in placed:
            n0 = x["reason"]["news"][0]
            h.append(row([f"BUY {x['filled_qty']:g} <b>{e(x['ticker'])}</b> @ {x['entry_price']:.2f}",
                          e(x["reason"]["why_it_moves_price"]), f"<a href='{e(n0['url'])}'>news</a>"]))
        h.append("</table>")
    if closed:
        h.append("<b>Closed</b><table style='border-collapse:collapse;width:100%'>")
        for x in closed:
            h.append(row([f"<b>{e(x['ticker'])}</b> {e(x['exit_reason'])}",
                          f"<span style='color:{'#0a7d32' if x['net_return'] >= 0 else '#b3261e'}'>{x['net_return']:+.2%}</span>",
                          e(x["reason"]["what_happened"])]))
        h.append("</table>")
    h.append("<p style='margin:8px 0'><b>Trust changes:</b> " + e("; ".join(f"{c['source_id']} {c['old_trust']:.2f}→{c['new_trust']:.2f}" for c in tchg) or "none")
             + "<br><b>Lessons:</b> " + e(" | ".join(l["text"] for l in les[:3]) or "none yet")
             + "<br><b>Rule changes:</b> " + e("; ".join(f"v{r['version']} from {r['effective_at']}" for r in rules_chg) or "none")
             + (" · <b>Awaiting clarification:</b> " + e("; ".join((x["subject"] or "")[:50] for x in pending)) if pending else "")
             + f"<br><b>Cost {sess:%d %b}:</b> ${cost['total']:.2f} (LLM ${cost['llm']:.2f})</p>")
    if dashboard_url:
        h.append(f"<p><a href='{e(dashboard_url)}'>Open dashboard</a></p>")
    h.append(f"<p style='color:#777;font-size:12px'>Net returns include a 10 bps spread assumption. {DISCLAIMER}</p></div>")
    return subject, text, "".join(h)
