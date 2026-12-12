"""Decision cycle: reconcile -> exits -> drift check -> entries. Plus ingestion and learning.

Every function here is driven by the scheduler (worker.py). The LLM is only consulted
for classification; the time exit, sizing and the risk gate are deterministic.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import json
import logging
import os
import re
import uuid
from dataclasses import asdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable

from anchorline import registry
from anchorline import tradingcal as tc
from anchorline.config import Settings
from anchorline.ingest import dedupe, feeds
from anchorline.learning import trust as T
from anchorline.llm import LLM, Classification, LLMResult, classify_batch, news_prompt, redact, sanitize_classification
from anchorline.risk import gate as G
from anchorline.rules.store import RulesStore
from anchorline.strategy import rules_classifier, scoring

log = logging.getLogger("anchorline.engine")
UTC = timezone.utc

MAX_CALLS_PER_CYCLE = 4          # LLM requests per decision cycle
MIN_CALLS_PER_CYCLE = 2          # front-load a little: news bunches up around the open
MAX_CALLS_PER_DAY = 400
LLM_CONCURRENCY = 4
GEMINI_CALLS_PER_MODEL_DAY = 18  # free tier allows 20 requests/model/day; keep 2 spare per model


def batch_size() -> int:
    """Events classified per LLM request."""
    return max(1, int(os.environ.get("LLM_BATCH_SIZE", "8")))


def llm_daily_budget(llm) -> int:
    """Daily LLM request allowance. Free-tier Gemini allows ~20 requests per model per day."""
    env = os.environ.get("LLM_DAILY_BUDGET")
    if env:
        return int(env)
    models = getattr(llm, "models", None) or []
    gemini = [m for m in models if str(m).startswith("gemini")]
    if getattr(llm, "provider", "") == "gemini":
        return GEMINI_CALLS_PER_MODEL_DAY * max(1, len(gemini))
    return MAX_CALLS_PER_DAY
ENTRY_ORDER_TTL = timedelta(minutes=5)
EXIT_ORDER_TTL = timedelta(minutes=3)
PENDING_NO_BROKER_TTL = timedelta(minutes=3)
COST_BPS_ROUND_TRIP = 10.0
MACRO_SOURCES = ("fed:", "bls:")

RECAP_PATTERNS = re.compile(
    r"(stocks? (moving|to watch)|movers|top (gainers|losers)|mid-?day|pre-?market (movers|update)|"
    r"earnings (scheduled|preview|calendar)|options activity|unusual options|whale|price target (raised|lowered)? ?roundup|"
    r"here'?s (why|what)|what'?s going on|why .* (is|are) (trading|moving)|week ahead|market wrap|recap|"
    r"\b\d+ stocks\b|analyst ratings? for|benzinga pro)", re.I)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _dt(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


class Engine:
    def __init__(self, conn, broker, rules_store: RulesStore, llm: LLM, settings: Settings,
                 now_fn: Callable[[], datetime] | None = None, edgar=None, rss_fetch=None, notifier=None):
        self.conn = conn
        self.broker = broker
        self.rules_store = rules_store
        self.llm = llm
        self.settings = settings
        self.now_fn = now_fn or (lambda: datetime.now(UTC))
        self.edgar = edgar
        self.rss_fetch = rss_fetch
        self.notifier = notifier  # callable(subject, text) for alerts

    # ------------------------------------------------------------------ utils
    def now(self) -> datetime:
        return self.now_fn()

    def rules(self) -> dict:
        return self.rules_store.current(self.now())

    def today_ny(self) -> date:
        return self.now().astimezone(tc.NY).date()

    def phase(self, d: date | None = None) -> str:
        d = d or self.today_ny()
        return "dry_run" if d < date.fromisoformat(self.rules()["pilot_start"]) else "pilot"

    def heartbeat(self, component: str = "worker", info: str = "") -> None:
        self.conn.execute("INSERT INTO heartbeats(component, ts, info) VALUES (?,?,?) ON CONFLICT(component)"
                          " DO UPDATE SET ts=excluded.ts, info=excluded.info", (component, _iso(self.now()), info))

    def record_cost(self, kind: str, usd: float, detail: str) -> None:
        self.conn.execute("INSERT INTO cost_ledger(day, ts, kind, detail, usd) VALUES (?,?,?,?,?)",
                          (self.today_ny().isoformat(), _iso(self.now()), kind, detail, usd))

    def snapshot(self) -> dict:
        a = self.broker.account()
        pos = self.broker.positions()
        self.conn.execute("INSERT OR REPLACE INTO portfolio_snapshots(ts, equity, cash, positions_json) VALUES (?,?,?,?)",
                          (_iso(self.now()), a["equity"], a["cash"], json.dumps(pos)))
        return {"account": a, "positions": pos}

    # -------------------------------------------------------------- ingestion
    def ingest(self) -> dict:
        now = self.now()
        known = registry.known_sources(self.conn)
        reg = lambda sid: registry.register_source(self.conn, sid, now)  # noqa: E731
        counts = {}
        # Alpaca news
        try:
            start = max(feeds.since_cursor(self.conn, "cursor:alpaca_news", feeds.lookback(now)), feeds.lookback(now))
            items = feeds.alpaca_items(self.broker.news(start - timedelta(minutes=2), now))
            counts["alpaca"] = feeds.store_items(self.conn, items, now, known, reg)
            feeds.set_cursor(self.conn, "cursor:alpaca_news", now)
        except Exception as e:
            log.warning("ingest alpaca failed: %s", e)
            counts["alpaca"] = f"error: {type(e).__name__}"
        # EDGAR
        if self.edgar is not None:
            for form in feeds.EDGAR_FORMS:
                try:
                    counts[f"edgar:{form}"] = feeds.store_items(self.conn, self.edgar.current(form), now, known, reg)
                except Exception as e:
                    log.warning("ingest edgar %s failed: %s", form, e)
                    counts[f"edgar:{form}"] = f"error: {type(e).__name__}"
        # Fed / BLS RSS (every 10 minutes is plenty)
        if self.rss_fetch is not None:
            last = feeds.since_cursor(self.conn, "cursor:rss", now - timedelta(days=1))
            if now - last >= timedelta(minutes=10):
                for url, sid in (("https://www.federalreserve.gov/feeds/press_all.xml", "fed:press"),
                                 ("https://www.bls.gov/feed/bls_latest.rss", "bls:releases")):
                    try:
                        counts[sid] = feeds.store_items(self.conn, self.rss_fetch(url, sid), now, known, reg)
                    except Exception as e:
                        log.warning("ingest %s failed: %s", sid, e)
                        counts[sid] = f"error: {type(e).__name__}"
                feeds.set_cursor(self.conn, "cursor:rss", now)
        counts["new_events"] = len(dedupe.cluster_new_items(self.conn, now))
        return counts

    # --------------------------------------------------------- account state
    def account_state(self) -> G.AccountState:
        a = self.broker.account()
        pos = {t: G.Position(p["qty"], p["market_value"]) for t, p in self.broker.positions().items()}
        oo = [G.OpenOrder(o["client_order_id"], o["symbol"], o["side"], o["qty"] - o["filled_qty"], o["limit_price"])
              for o in self.broker.open_orders()]
        day = self.today_ny()
        start = datetime.combine(day, time(0, 0), tzinfo=tc.NY)
        orders_today = self.conn.execute("SELECT COUNT(*) FROM orders WHERE submitted_at >= ?", (_iso(start),)).fetchone()[0]
        open_tickers = {r[0] for r in self.conn.execute(
            "SELECT ticker FROM trades WHERE status IN ('pending','open','closing')")}
        ev_tk = {(r[0], r[1]) for r in self.conn.execute("SELECT news_event_id, ticker FROM trades")}
        coids = {r[0] for r in self.conn.execute("SELECT client_order_id FROM orders")}
        coids |= {r[0] for r in self.conn.execute("SELECT entry_client_order_id FROM trades")}
        return G.AccountState(equity=a["equity"], cash=a["cash"], positions=pos, open_orders=oo,
                              orders_today=orders_today, open_trade_tickers=open_tickers,
                              traded_event_tickers=ev_tk, used_client_order_ids=coids)

    def gate_context(self, ticker: str, event_id: str | None, last_price: float | None) -> G.GateContext:
        now = self.now()
        r = self.rules()
        has_src = False
        if event_id:
            has_src = self.conn.execute(
                "SELECT 1 FROM raw_items WHERE event_id=? AND url IS NOT NULL AND url != '' AND published_at IS NOT NULL"
                " AND snippet IS NOT NULL AND snippet != '' LIMIT 1", (event_id,)).fetchone() is not None
        today = self.today_ny()
        window_ok = today <= date.fromisoformat(r["pilot_end"])
        return G.GateContext(base_url=self.settings.alpaca_base_url, paused=bool(r.get("paused")),
                             market_open=tc.is_market_open(now), minutes_to_close=tc.minutes_to_close(now),
                             asset=self.broker.asset(ticker), event_has_source=has_src,
                             entry_allowed_by_window=window_ok, last_price=last_price)

    def _log_gate(self, intent: G.OrderIntent, res: G.GateResult, acct: G.AccountState) -> None:
        snap = {"equity": acct.equity, "cash": acct.cash, "orders_today": acct.orders_today,
                "positions": {k: asdict(v) for k, v in acct.positions.items()}}
        self.conn.execute("INSERT INTO gate_decisions(ts, client_order_id, ticker, purpose, passed, failures_json, snapshot_json)"
                          " VALUES (?,?,?,?,?,?,?)", (_iso(self.now()), intent.client_order_id, intent.ticker,
                                                     intent.purpose, int(res.passed), json.dumps(res.failures), json.dumps(snap)))
        if not res.passed:
            log.info(json.dumps({"evt": "gate_reject", "coid": intent.client_order_id, "ticker": intent.ticker,
                                 "purpose": intent.purpose, "failures": res.failures}))

    def _record_order(self, o: dict, trade_id: str, kind: str) -> None:
        self.conn.execute(
            "INSERT INTO orders(client_order_id, alpaca_order_id, trade_id, side, type, ticker, qty, limit_price, status,"
            " filled_qty, filled_avg_price, submitted_at, updated_at, raw_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(client_order_id) DO UPDATE SET alpaca_order_id=excluded.alpaca_order_id, status=excluded.status,"
            " filled_qty=excluded.filled_qty, filled_avg_price=excluded.filled_avg_price, updated_at=excluded.updated_at,"
            " raw_json=excluded.raw_json",
            (o["client_order_id"], o.get("id"), trade_id, o["side"], kind, o["symbol"], o["qty"], o.get("limit_price"),
             o["status"], o.get("filled_qty", 0), o.get("filled_avg_price"), o.get("submitted_at") or _iso(self.now()),
             _iso(self.now()), json.dumps(o)))

    # ------------------------------------------------------------- reconcile
    def reconcile(self) -> dict:
        now = self.now()
        out = {"opened": 0, "closed": 0, "cancelled": 0, "orphans": []}
        r = self.rules()
        for t in self.conn.execute("SELECT * FROM trades WHERE status='pending'").fetchall():
            o = self.broker.order_by_client_id(t["entry_client_order_id"])
            created = _dt(t["created_at"])
            if o is None:
                if now - created > PENDING_NO_BROKER_TTL:
                    self._set(t["trade_id"], status="cancelled", exit_reason="entry order never reached broker")
                    out["cancelled"] += 1
                continue
            self._record_order(o, t["trade_id"], "entry")
            st = o["status"]
            if st == "filled":
                self._open_trade(t, o, r)
                out["opened"] += 1
            elif st in ("canceled", "expired", "rejected", "done_for_day"):
                if o["filled_qty"] > 0:
                    self._open_trade(t, o, r)
                    out["opened"] += 1
                else:
                    self._set(t["trade_id"], status="cancelled", exit_reason=f"entry {st}, nothing filled")
                    out["cancelled"] += 1
            elif now - (_dt(o["submitted_at"]) or created) > ENTRY_ORDER_TTL:
                self.broker.cancel(o["id"])  # next reconcile sees canceled (+ any partial fill)
        for t in self.conn.execute("SELECT * FROM trades WHERE status='closing'").fetchall():
            coid = t["exit_client_order_id"]
            o = self.broker.order_by_client_id(coid) if coid else None
            if o is None:
                continue
            self._record_order(o, t["trade_id"], "exit")
            st = o["status"]
            if st in ("filled", "canceled", "expired", "rejected", "done_for_day"):
                newly = o["filled_qty"]
                if newly > 0 and o.get("filled_avg_price"):
                    self.conn.execute("UPDATE trades SET exit_filled_qty=exit_filled_qty+?, exit_proceeds=exit_proceeds+?,"
                                      " exit_client_order_id=NULL WHERE trade_id=?",
                                      (newly, newly * o["filled_avg_price"], t["trade_id"]))
                else:
                    self.conn.execute("UPDATE trades SET exit_client_order_id=NULL WHERE trade_id=?", (t["trade_id"],))
                t2 = self.conn.execute("SELECT * FROM trades WHERE trade_id=?", (t["trade_id"],)).fetchone()
                if t2["exit_filled_qty"] >= t2["filled_qty"] - 1e-9:
                    self._close_trade(t2, o.get("filled_at") or _iso(now))
                    out["closed"] += 1
                # else: stays 'closing' with no live order -> exits() resubmits as market
            elif now - (_dt(o["submitted_at"]) or now) > EXIT_ORDER_TTL:
                self.broker.cancel(o["id"])
        # orphan positions: held at broker but not tracked by any live trade
        tracked = {x[0] for x in self.conn.execute("SELECT ticker FROM trades WHERE status IN ('pending','open','closing')")}
        for sym in self.broker.positions():
            if sym not in tracked:
                out["orphans"].append(sym)
        if out["orphans"]:
            log.warning(json.dumps({"evt": "orphan_positions", "tickers": out["orphans"]}))
        return out

    def _set(self, trade_id: str, **cols) -> None:
        cols["updated_at"] = _iso(self.now())
        keys = ", ".join(f"{k}=?" for k in cols)
        self.conn.execute(f"UPDATE trades SET {keys} WHERE trade_id=?", (*cols.values(), trade_id))

    def _open_trade(self, t, o: dict, r: dict) -> None:
        filled_at = _dt(o.get("filled_at")) or self.now()
        price = float(o["filled_avg_price"])
        reason = json.loads(t["reason_json"])
        deadline = tc.exit_deadline(filled_at, int(r["max_hold_trading_days"]))
        if r.get("flatten_on_window_end", True):
            end = date.fromisoformat(r["pilot_end"])
            if filled_at.astimezone(tc.NY).date() <= end:
                deadline = min(deadline, tc.exit_deadline(datetime.combine(end, time(10), tzinfo=tc.NY), 1))
        tp_pct, sl_pct = reason["exit_rule"]["take_profit_pct"], reason["exit_rule"]["stop_loss_pct"]
        self._set(t["trade_id"], status="open", filled_qty=o["filled_qty"], entry_price=price, entry_order_id=o["id"],
                  entry_ts=_iso(filled_at), entry_trading_day=filled_at.astimezone(tc.NY).date().isoformat(),
                  exit_deadline_ts=_iso(deadline), take_profit=round(price * (1 + tp_pct), 4),
                  stop_loss=round(price * (1 - sl_pct), 4))
        log.info(json.dumps({"evt": "trade_open", "trade": t["trade_id"], "ticker": t["ticker"], "qty": o["filled_qty"],
                             "price": price, "exit_deadline": deadline.isoformat()}))

    def _close_trade(self, t, exit_ts: str) -> None:
        now = self.now()
        qty = t["filled_qty"]
        exit_price = t["exit_proceeds"] / t["exit_filled_qty"]
        gross = (exit_price - t["entry_price"]) / t["entry_price"]
        net = gross - COST_BPS_ROUND_TRIP / 1e4
        tp_hit = t["exit_reason"] == "take_profit"
        hit = T.is_hit(net, tp_hit)
        self._set(t["trade_id"], status="closed", exit_price=exit_price, exit_ts=exit_ts, gross_return=gross,
                  net_return=net, pnl_usd=(exit_price - t["entry_price"]) * qty, hit=int(hit))
        reason = json.loads(t["reason_json"])
        for sid in reason.get("source_ids", []):
            old, new = registry.apply_outcome(self.conn, sid, hit, t["trade_id"], now,
                                              f"{t['ticker']} {t['exit_reason']} net {net:+.2%}")
            self.conn.execute("INSERT INTO lessons(ts, trade_id, source_id, text) VALUES (?,?,?,?)", (
                _iso(now), t["trade_id"], sid,
                f"{t['ticker']} ({reason.get('event_type')}) via {sid}: {'hit' if hit else 'miss'}, net {net:+.2%} "
                f"after {COST_BPS_ROUND_TRIP:.0f} bps cost, exit by {t['exit_reason']}; trust {old:.2f} -> {new:.2f}."))
        log.info(json.dumps({"evt": "trade_closed", "trade": t["trade_id"], "ticker": t["ticker"],
                             "net": round(net, 5), "hit": hit, "exit_reason": t["exit_reason"]}))

    # ----------------------------------------------------------------- exits
    def exits(self) -> dict:
        now = self.now()
        out = {"submitted": [], "skipped": []}
        if not tc.is_market_open(now):
            return out
        r = self.rules()
        for t in self.conn.execute("SELECT * FROM trades WHERE status IN ('open','closing')").fetchall():
            if t["status"] == "closing" and t["exit_client_order_id"]:
                continue  # live exit order working
            reason = None
            if t["status"] == "closing":
                reason = t["exit_reason"]  # previous attempt didn't finish -> retry as market
            elif now >= _dt(t["exit_deadline_ts"]):
                reason = "time_exit"
            else:
                try:
                    q = self.broker.quote(t["ticker"])
                except Exception as e:
                    out["skipped"].append((t["ticker"], f"quote failed: {e}"))
                    continue
                last = q.get("last")
                if last and t["take_profit"] and last >= t["take_profit"]:
                    reason = "take_profit"
                elif last and t["stop_loss"] and last <= t["stop_loss"]:
                    reason = "stop_loss"
            if reason:
                out["submitted"].append(self._submit_exit(t, reason, r))
        return out

    def _submit_exit(self, t, reason: str, r: dict) -> dict:
        now = self.now()
        attempt = int(t["exit_attempt"]) + 1
        remaining = int(round(t["filled_qty"] - t["exit_filled_qty"]))
        coid = f"{t['trade_id']}-x{attempt}"
        use_market = attempt >= 2 or now >= _dt(t["exit_deadline_ts"]) + timedelta(minutes=5)
        limit = None
        try:
            q = self.broker.quote(t["ticker"])
            ref = q.get("bid") or q.get("last")
            if ref and not use_market:
                limit = ref * (1 - r["limit_band_bps"] / 1e4)
        except Exception:
            use_market = True
        if limit is None:
            use_market = True
        intent = G.OrderIntent(coid, t["ticker"], "sell", remaining, limit, "exit")
        acct = self.account_state()
        res = G.check(intent, acct, G.Rules.from_dict(r), self.gate_context(t["ticker"], None, limit))
        self._log_gate(intent, res, acct)
        if not res.passed:
            return {"trade": t["trade_id"], "status": "gate_rejected", "why": res.reason()}
        self._set(t["trade_id"], status="closing", exit_reason=reason, exit_client_order_id=coid, exit_attempt=attempt)
        try:
            o = (self.broker.submit_market(t["ticker"], remaining, "sell", coid) if use_market
                 else self.broker.submit_limit(t["ticker"], remaining, "sell", limit, coid))
            self._set(t["trade_id"], exit_order_id=o["id"])
            self._record_order(o, t["trade_id"], "exit")
        except Exception as e:
            log.warning("exit submit failed for %s: %s", coid, e)
            self._set(t["trade_id"], submit_error=str(e)[:300])
        log.info(json.dumps({"evt": "exit_submitted", "trade": t["trade_id"], "ticker": t["ticker"], "reason": reason,
                             "qty": remaining, "market": use_market, "limit": limit, "coid": coid}))
        return {"trade": t["trade_id"], "status": "submitted", "reason": reason}

    # ----------------------------------------------------------------- drift
    def drift(self) -> list[dict]:
        acct = self.account_state()
        d = G.drift_report(acct, self.rules()["max_position_pct"])
        if d:
            log.warning(json.dumps({"evt": "drift_over_cap", "positions": d}))
        return d

    # --------------------------------------------------------------- entries
    def _items(self, event_id: str) -> list[dict]:
        return [dict(x) for x in self.conn.execute(
            "SELECT source_id, headline, url, published_at, snippet FROM raw_items WHERE event_id=? ORDER BY published_at",
            (event_id,))]

    def _skip(self, event_id: str, why: str) -> None:
        self.conn.execute("UPDATE news_events SET status='skipped', skip_reason=? WHERE event_id=?", (why, event_id))

    def _tradable(self, sym: str) -> bool:
        a = self.broker.asset(sym)
        return bool(a and a.asset_class == "us_equity" and a.tradable and a.status == "active"
                    and a.exchange.upper() in G.ALLOWED_EXCHANGES)

    def entries(self, cycle_id: str) -> dict:
        now = self.now()
        r = self.rules()
        out = {"classified": 0, "candidates": 0, "orders": 0, "why_none": []}
        if r.get("paused"):
            out["why_none"].append("PAUSED")
            return out
        if date.fromisoformat(r["pilot_end"]) < self.today_ny():
            out["why_none"].append("pilot window ended")
            return out
        mtc = tc.minutes_to_close(now)
        if mtc is None or mtc < r["no_entry_minutes_before_close"]:
            out["why_none"].append("market closed or too close to the close for new entries")
            return out
        max_age = timedelta(minutes=int(r["max_event_age_minutes"]))
        cutoff = _iso(now - max_age)
        stale = self.conn.execute("UPDATE news_events SET status='skipped', skip_reason='stale (older than max_event_age)'"
                                  " WHERE status='new' AND first_published_at < ?", (cutoff,)).rowcount
        calls_key = f"llm_calls:{self.today_ny().isoformat()}"
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (calls_key,)).fetchone()
        used_today = int(row[0]) if row else 0
        daily = llm_daily_budget(self.llm)
        bsize = batch_size()
        # Spread the daily request allowance over the cycles left today (scarce on free tiers).
        cycles_left = max(1, int((mtc - r["no_entry_minutes_before_close"]) // 10) + 1)
        remaining = max(0, daily - used_today)
        calls = min(remaining, MAX_CALLS_PER_CYCLE, max(MIN_CALLS_PER_CYCLE, -(-remaining // cycles_left)))
        budget = calls * bsize
        events = self.conn.execute("SELECT * FROM news_events WHERE status='new' ORDER BY first_published_at DESC").fetchall()
        muted = {k: v for k, v in (r.get("source_status") or {}).items()}
        proposals, pending = [], []
        for ev in events:
            srcs = json.loads(ev["source_ids_json"])
            is_macro = all(s.startswith(MACRO_SOURCES) for s in srcs)
            syms = json.loads(ev["symbols_json"])
            if is_macro:
                syms = list(feeds.MACRO_ETFS)
            active = registry.trusts(self.conn, srcs, muted)
            if not active:
                self._skip(ev["event_id"], "all contributing sources muted")
                continue
            if RECAP_PATTERNS.search(ev["canonical_headline"]):
                self._skip(ev["event_id"], "recap/listicle, not a specific event")
                continue
            tradable = [s for s in syms if s not in (r.get("blocked_tickers") or []) and self._tradable(s)]
            if not tradable:
                self._skip(ev["event_id"], "no US-listed tradable ticker")
                continue
            items = self._items(ev["event_id"])
            prompt = news_prompt({"event_id": ev["event_id"], "symbols": tradable}, items)
            rule = rules_classifier.classify(items, tradable, is_macro)
            pri = 1.0 if is_macro else rules_classifier.priority(items)
            pending.append((pri, (ev, is_macro, tradable, active, items, prompt), rule))
        # Strongest catalysts get the scarce LLM calls first (stable sort keeps newest-first within a tier).
        pending.sort(key=lambda x: x[0], reverse=True)
        queue = [p[1] for p in pending[:budget]]
        rules_for = {p[1][0]["event_id"]: p[2] for p in pending}
        rule_only = [p[1] for p in pending[budget:] if p[2] is not None]
        if len(pending) > budget:
            out["why_none"].append(f"LLM budget {calls} request(s) x {bsize} events this cycle ({daily} requests/day,"
                                   f" {used_today} used); {len(rule_only)} event(s) rule-classified,"
                                   f" {len(pending) - budget - len(rule_only)} left for later cycles")
        # Several events per request (free tiers cap requests). Requests run in parallel; DB writes stay here.
        batches = [queue[i:i + bsize] for i in range(0, len(queue), bsize)]
        with ThreadPoolExecutor(max_workers=LLM_CONCURRENCY) as pool:
            done = list(pool.map(lambda b: classify_batch(self.llm, [(q[0]["event_id"], q[5]) for q in b]), batches))
        if batches:
            self.conn.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                              (calls_key, str(used_today + len(batches))))
        by_event = {eid: res for d in done for eid, res in d.items()}
        results = [by_event[q[0]["event_id"]] for q in queue]
        work = list(zip(queue, results)) + [(q, None) for q in rule_only]
        for (ev, is_macro, tradable, active, items, prompt), res in work:
            rule = rules_for.get(ev["event_id"])
            if (res is None or (not res.ok and res.error and res.error.startswith(("api_error", "quota_exhausted"))
                                and rule is not None)) and rule is not None:
                res = LLMResult(True, rule, None, rules_classifier.MODEL_NAME, 0, 0, 0.0, redact(prompt),
                                rule.model_dump_json())
            out["classified"] += 1
            self.record_cost("llm", res.cost_usd, f"classify {ev['event_id']} {res.model} in={res.input_tokens} out={res.output_tokens}")
            self.conn.execute("INSERT INTO classifications(event_id, ts, model, prompt_redacted, output_json, valid, error,"
                              " input_tokens, output_tokens, cost_usd) VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (ev["event_id"], _iso(now), res.model, res.prompt_redacted, res.raw_json, int(res.ok),
                               res.error, res.input_tokens, res.output_tokens, res.cost_usd))
            if not res.ok:
                self._skip(ev["event_id"], f"classification invalid: {res.error}")
                continue
            c, notes = sanitize_classification(res.parsed, tradable, is_macro)
            self.conn.execute("UPDATE news_events SET status='classified', event_type=?, summary=? WHERE event_id=?",
                              (c.event_type, c.what_happened, ev["event_id"]))
            if not c.is_actionable:
                self._skip(ev["event_id"], "LLM: not actionable" + (f" ({'; '.join(notes)})" if notes else ""))
                continue
            if c.event_type not in (r.get("allowed_event_types") or []):
                self._skip(ev["event_id"], f"event type {c.event_type} not allowed by rules")
                continue
            age_min = (now - datetime.fromisoformat(ev["first_published_at"])).total_seconds() / 60
            for call in c.calls:
                s = scoring.score(call.confidence, list(active.values()), age_min)
                decision, why = "reject", None
                if call.direction == "down":
                    why = "bearish; shorting is disallowed"
                elif call.direction == "neutral":
                    why = "no directional view"
                elif s < r["min_score"]:
                    why = f"score {s:.2f} below threshold {r['min_score']:.2f}"
                else:
                    decision = "trade"
                self.conn.execute("INSERT INTO candidates(cycle_id, event_id, ticker, direction, confidence, trust, freshness,"
                                  " score, threshold, decision, reject_reason, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                                  (cycle_id, ev["event_id"], call.ticker, call.direction, call.confidence,
                                   scoring.combined_trust(list(active.values())), scoring.freshness(age_min), s,
                                   r["min_score"], decision, why, _iso(now)))
                out["candidates"] += 1
                if decision == "trade":
                    proposals.append((s, ev, c, call, active, items))
        proposals.sort(key=lambda p: p[0], reverse=True)
        for s, ev, c, call, active, items in proposals:
            res = self._place_entry(cycle_id, s, ev, c, call, active, items, r)
            if res.get("status") == "submitted":
                out["orders"] += 1
                self.conn.execute("UPDATE news_events SET status='traded' WHERE event_id=?", (ev["event_id"],))
            else:
                self.conn.execute("UPDATE candidates SET decision='reject', reject_reason=? WHERE event_id=? AND ticker=?"
                                  " AND cycle_id=?", (res.get("why"), ev["event_id"], call.ticker, cycle_id))
        if stale:
            out["stale_skipped"] = stale
        return out

    def _place_entry(self, cycle_id, s, ev, c: Classification, call, active: dict, items: list[dict], r: dict) -> dict:
        now = self.now()
        try:
            q = self.broker.quote(call.ticker)
        except Exception as e:
            return {"status": "error", "why": f"quote failed: {e}"}
        ref = q.get("ask") or q.get("last")
        if not ref:
            return {"status": "error", "why": "no IEX quote/trade price"}
        limit = round(ref * (1 + r["limit_band_bps"] / 1e4), 2)
        acct = self.account_state()
        weight = scoring.target_weight(s, r["min_score"], r["base_weight"], r["max_position_pct"])
        qty = scoring.shares_for(weight, acct.equity, limit)
        if qty < 1:
            return {"status": "rejected", "why": f"size rounds to 0 shares at ${limit}"}
        day = now.astimezone(tc.NY).strftime("%Y%m%d")
        coid = f"al-{ev['event_id'][3:11]}-{call.ticker}-{day}-e"
        intent = G.OrderIntent(coid, call.ticker, "buy", qty, limit, "entry", ev["event_id"])
        res = G.check(intent, acct, G.Rules.from_dict(r), self.gate_context(call.ticker, ev["event_id"], limit))
        self._log_gate(intent, res, acct)
        if not res.passed:
            return {"status": "gate_rejected", "why": res.reason()}
        tp_pct = min(max(call.expected_magnitude_pct / 100, 0.01), r["take_profit_pct"])
        deadline_preview = tc.exit_deadline(now, int(r["max_hold_trading_days"]))
        reason = {
            "news": [{"source_id": i["source_id"], "headline": i["headline"], "url": i["url"],
                      "published_at": i["published_at"], "snippet": i["snippet"]} for i in items],
            "source_ids": sorted(active.keys()),
            "event_type": c.event_type,
            "what_happened": c.what_happened,
            "why_it_moves_price": c.why_it_moves_price,
            "expected_direction": call.direction,
            "expected_magnitude_pct": call.expected_magnitude_pct,
            "confidence": call.confidence,
            "score": round(s, 4),
            "target_weight": round(weight, 4),
            "entry_rule": f"limit buy {qty} @ {limit} (ask/last {ref} + {r['limit_band_bps']} bps), DAY, cancel if unfilled after 5 min",
            "exit_rule": {"time_limit": f"sell by 15:45 ET on trading day {r['max_hold_trading_days']} (entry day = 1)",
                          "deadline_if_filled_now": deadline_preview.isoformat(),
                          "take_profit_pct": tp_pct, "stop_loss_pct": r["stop_loss_pct"]},
            "rules_version": max(v["version"] for v in self.rules_store.versions()),
        }
        trade_id = f"T{now.astimezone(tc.NY).strftime('%m%d')}-{call.ticker}-{uuid.uuid4().hex[:6]}"
        # Write the full reason BEFORE submitting.
        self.conn.execute(
            "INSERT INTO trades(trade_id, news_event_id, phase, ticker, side, qty, entry_client_order_id, entry_limit,"
            " reason_json, source_trust_snapshot_json, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (trade_id, ev["event_id"], self.phase(), call.ticker, "buy", qty, coid, limit, json.dumps(reason),
             json.dumps(active), "pending", _iso(now), _iso(now)))
        try:
            o = self.broker.submit_limit(call.ticker, qty, "buy", limit, coid)
            self._set(trade_id, entry_order_id=o["id"])
            self._record_order(o, trade_id, "entry")
        except Exception as e:
            # Leave 'pending': reconcile looks the order up by client_order_id and resolves it.
            self._set(trade_id, submit_error=str(e)[:300])
            log.warning("entry submit error %s: %s", coid, e)
        log.info(json.dumps({"evt": "entry_submitted", "trade": trade_id, "ticker": call.ticker, "qty": qty,
                             "limit": limit, "score": round(s, 3), "event": ev["event_id"], "coid": coid}))
        return {"status": "submitted", "trade": trade_id}

    # ----------------------------------------------------------------- cycle
    def decision_cycle(self) -> dict:
        cycle_id = "C" + self.now().astimezone(tc.NY).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
        started = _iso(self.now())
        summary = {}
        for name, fn in (("reconcile", self.reconcile), ("exits", self.exits), ("drift", self.drift),
                         ("entries", lambda: self.entries(cycle_id)), ("reconcile2", self.reconcile)):
            try:
                summary[name] = fn()
            except Exception as e:
                log.exception("cycle step %s failed", name)
                summary[name] = {"error": f"{type(e).__name__}: {e}"[:300]}
        try:
            snap = self.snapshot()
            summary["equity"], summary["cash"] = snap["account"]["equity"], snap["account"]["cash"]
        except Exception as e:
            summary["snapshot_error"] = str(e)[:200]
        self.conn.execute("INSERT INTO cycles(cycle_id, started_at, finished_at, summary_json) VALUES (?,?,?,?)",
                          (cycle_id, started, _iso(self.now()), json.dumps(summary, default=str)))
        self.heartbeat("worker", f"cycle {cycle_id}")
        e = summary.get("entries", {})
        log.info(f"cycle {cycle_id} classified={e.get('classified', 0)} candidates={e.get('candidates', 0)} "
                 f"orders={e.get('orders', 0)} exits={len((summary.get('exits') or {}).get('submitted', []))} "
                 f"equity={summary.get('equity')} paused={self.rules().get('paused')}")
        return summary

    def price_exit_check(self) -> dict:
        try:
            self.reconcile()
        except Exception:
            log.exception("reconcile in price check failed")
        return self.exits()

    def end_of_day(self) -> None:
        day = self.today_ny().isoformat()
        if not self.conn.execute("SELECT 1 FROM cost_ledger WHERE day=? AND kind='hosting'", (day,)).fetchone():
            self.record_cost("hosting", self.settings.hosting_usd_per_day, "Render Starter web service + 1 GB disk (pro-rated)")
            self.record_cost("data", 0.0, "Alpaca IEX feed + Alpaca News + EDGAR + Fed/BLS RSS: free")
        self.snapshot()
