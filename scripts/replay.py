"""Replay test: run the real pipeline (real Alpaca news, real LLM, real asset list) against one
historical trading day, with SIMULATED fills priced from historical IEX minute bars. No orders
reach Alpaca. Checks that every simulated trade has a news link and a written reason.

    python -m scripts.replay 2026-12-08 [--max-llm 60]
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

from anchorline import db, registry
from anchorline import tradingcal as tc
from anchorline.config import load_settings
from anchorline.engine import Engine
from anchorline.llm import LLM
from anchorline.rules.store import RulesStore
from tests.fakes import FakeBroker

ROOT = Path(__file__).resolve().parents[1]
UTC = timezone.utc


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class ReplayBroker(FakeBroker):
    """Fake order book; real assets, real news, historical bar prices."""

    def __init__(self, real, clock):
        super().__init__(clock, prices={})
        self.real, self.bars = real, {}

    def asset(self, symbol):
        return self.real.asset(symbol)

    def _load(self, sym):
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame
        start = self.now_fn() - timedelta(days=1)
        bars = self.real.data.get_stock_bars(StockBarsRequest(symbol_or_symbols=sym, timeframe=TimeFrame.Minute,
                                                              start=start, end=start + timedelta(days=8), feed=DataFeed.IEX))
        self.bars[sym] = [(b.timestamp, float(b.close)) for b in bars.data.get(sym, [])]

    def price(self, sym):
        if sym not in self.bars:
            self._load(sym)
        now = self.now_fn()
        px = None
        for ts, close in self.bars[sym]:
            if ts > now:
                break
            px = close
        if px is None:
            raise RuntimeError(f"no bar for {sym} before {now}")
        self.prices[sym] = px
        return px

    def quote(self, symbol):
        p = self.price(symbol)
        return {"bid": p * 0.9995, "ask": p * 1.0005, "last": p, "last_ts": self.now_fn().isoformat()}

    def refresh(self):
        for s in list(self.pos) + [o["symbol"] for o in self.orders.values()]:
            try:
                self.price(s)
            except Exception:
                pass

    def news(self, start, end):
        return self.real.news(start, end)


class CappedLLM(LLM):
    def __init__(self, model, cap):
        super().__init__(model)
        self.cap, self.used = cap, 0

    def run(self, *a, **k):
        if self.used >= self.cap:
            from anchorline.llm import LLMResult
            return LLMResult(False, None, "replay LLM cap reached", self.model, 0, 0, 0.0, "", None)
        self.used += 1
        return super().run(*a, **k)


def main():
    load_dotenv()
    day = date.fromisoformat(sys.argv[1])
    cap = int(sys.argv[sys.argv.index("--max-llm") + 1]) if "--max-llm" in sys.argv else 60
    s = load_settings()
    from anchorline.broker import AlpacaBroker
    real = AlpacaBroker(s)
    out = ROOT / "replay-data"
    out.mkdir(exist_ok=True)
    for f in ("replay.db", "rules.yaml"):
        (out / f).unlink(missing_ok=True)
    clock = Clock(datetime.combine(day, datetime.min.time(), tzinfo=tc.NY).replace(hour=9, minute=35))
    conn = db.connect(out / "replay.db")
    db.migrate(conn)
    registry.seed_sources(conn, ROOT / "config" / "sources.yaml", clock())
    # Replay copy of the seed rules, made effective before the replayed day (the real file is untouched).
    import yaml
    seed = yaml.safe_load((ROOT / "config" / "rules.yaml").read_text())
    v1 = seed["versions"][0]
    v1["effective_at"] = v1["applied_at"] = datetime.combine(day - timedelta(days=7), datetime.min.time(),
                                                             tzinfo=UTC).isoformat()
    (out / "seed_rules.yaml").write_text(yaml.safe_dump(seed, sort_keys=False))
    store = RulesStore(out / "rules.yaml", seed_path=out / "seed_rules.yaml")
    broker = ReplayBroker(real, clock)
    llm = CappedLLM(s.llm_model, cap)
    eng = Engine(conn, broker, store, llm, s, now_fn=clock)
    # entries on `day`, then 3 trading days of exits
    for d in [day] + [tc.nth_trading_day(day, i) for i in (2, 3)]:
        t = datetime.combine(d, datetime.min.time(), tzinfo=tc.NY).replace(hour=9, minute=35)
        while t.hour < 16:
            clock.t = t
            broker.refresh()
            if d == day:
                eng.ingest()
            eng.decision_cycle()
            broker.fill_all()
            eng.reconcile()
            t += timedelta(minutes=10)
    trades = [dict(r) for r in conn.execute("SELECT * FROM trades")]
    problems = []
    for t in trades:
        r = json.loads(t["reason_json"])
        if not r.get("news") or not all(n.get("url") for n in r["news"]):
            problems.append(f"{t['trade_id']}: missing news link")
        if not r.get("why_it_moves_price") or not r.get("what_happened"):
            problems.append(f"{t['trade_id']}: missing reason")
        if t["status"] not in ("closed", "cancelled"):
            problems.append(f"{t['trade_id']}: not closed after 3 trading days ({t['status']})")
    events = conn.execute("SELECT COUNT(*) FROM news_events").fetchone()[0]
    cost = conn.execute("SELECT COALESCE(SUM(usd),0) FROM cost_ledger WHERE kind='llm'").fetchone()[0]
    lines = [f"# Replay {day} (simulated fills from IEX minute bars; no orders sent)", "",
             f"- news events: {events}; LLM requests: {llm.used} (cap {cap}), events classified by LLM: "
             f"{conn.execute('SELECT COUNT(*) FROM classifications WHERE model != \'rules-v1\'').fetchone()[0]}; LLM cost ${cost:.2f}",
             f"- trades: {len(trades)}; problems: {len(problems)}", ""]
    for t in trades:
        r = json.loads(t["reason_json"])
        net = "n/a" if t["net_return"] is None else f"{t['net_return']:+.2%}"
        lines.append(f"- {t['ticker']} {t['status']} {t['exit_reason'] or ''} net {net}"
                     f" — {r['what_happened']} — {r['news'][0]['url']}")
    if not trades:
        reasons = conn.execute("SELECT skip_reason, COUNT(*) n FROM news_events WHERE status='skipped' GROUP BY skip_reason"
                               " ORDER BY n DESC LIMIT 6").fetchall()
        lines.append("Quiet replay day. Top skip reasons: " + "; ".join(f"{r[0]} ({r[1]})" for r in reasons))
    lines += [""] + [f"PROBLEM: {p}" for p in problems] + ["", "RESULT: " + ("PASS" if not problems else "FAIL")]
    (ROOT / "samples" / f"replay_{day}.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
