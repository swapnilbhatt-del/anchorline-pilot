"""In-memory stand-ins for Alpaca and the LLM, used by tests and the offline replay."""
from __future__ import annotations

import itertools
from datetime import datetime, timezone
from types import SimpleNamespace

from anchorline.config import PAPER_BASE_URL, Settings
from anchorline.risk.gate import AssetInfo

UTC = timezone.utc


def settings(tmp_path) -> Settings:
    return Settings(alpaca_key_id="k", alpaca_secret="s", alpaca_base_url=PAPER_BASE_URL, anthropic_api_key=None,
                    llm_model="claude-opus-5-5", sender_email="bot@example.com", sender_app_password=None,
                    imap_host="imap.example.com", smtp_host="smtp.example.com", smtp_port=465,
                    report_to="squad_1@pg27.mesaschool.co", command_from="squad_1@pg27.mesaschool.co",
                    edgar_user_agent="test", data_dir=tmp_path, rules_path=tmp_path / "rules.yaml",
                    hosting_usd_per_day=0.25)


class FakeBroker:
    def __init__(self, now_fn, cash=100_000.0, prices=None, fill_mode="immediate"):
        self.now_fn = now_fn
        self.cash = cash
        self.prices = dict(prices or {"AAPL": 200.0, "MSFT": 400.0, "SPY": 600.0})
        self.pos: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}   # by client_order_id
        self.fill_mode = fill_mode
        self.submits = 0
        self._ids = itertools.count(1)
        self.news_items: list[dict] = []
        self.non_tradable = {"OTCX"}

    # helpers
    def _fill(self, o):
        px = o["limit_price"] if o["limit_price"] else self.prices[o["symbol"]]
        if o["side"] == "buy":
            px = min(px, self.prices[o["symbol"]] * 1.001)
            self.cash -= px * o["qty"]
            p = self.pos.setdefault(o["symbol"], {"qty": 0.0, "avg_entry_price": px})
            p["qty"] += o["qty"]
        else:
            px = self.prices[o["symbol"]] * 0.999 if not o["limit_price"] else max(o["limit_price"], self.prices[o["symbol"]] * 0.999)
            self.cash += px * o["qty"]
            self.pos[o["symbol"]]["qty"] -= o["qty"]
            if self.pos[o["symbol"]]["qty"] <= 0:
                del self.pos[o["symbol"]]
        o.update(status="filled", filled_qty=o["qty"], filled_avg_price=px, filled_at=self.now_fn().isoformat())

    def fill_all(self):
        for o in self.orders.values():
            if o["status"] in ("new", "accepted"):
                self._fill(o)

    # Broker protocol
    def account(self):
        mv = sum(p["qty"] * self.prices[s] for s, p in self.pos.items())
        return {"equity": self.cash + mv, "cash": self.cash, "buying_power": self.cash, "status": "ACTIVE",
                "trading_blocked": False}

    def positions(self):
        return {s: {"qty": p["qty"], "market_value": p["qty"] * self.prices[s], "avg_entry_price": p["avg_entry_price"],
                    "current_price": self.prices[s]} for s, p in self.pos.items()}

    def open_orders(self):
        return [dict(o) for o in self.orders.values() if o["status"] in ("new", "accepted", "partially_filled")]

    def order_by_client_id(self, coid):
        o = self.orders.get(coid)
        return dict(o) if o else None

    def asset(self, symbol):
        if symbol in self.non_tradable:
            return AssetInfo(symbol, "us_equity", "OTC", False, "inactive")
        if symbol not in self.prices:
            return None
        return AssetInfo(symbol, "us_equity", "NASDAQ", True, "active")

    def quote(self, symbol):
        p = self.prices[symbol]
        return {"bid": p * 0.9995, "ask": p * 1.0005, "last": p, "last_ts": self.now_fn().isoformat()}

    def _new(self, symbol, qty, side, limit, coid, typ):
        if coid in self.orders:
            return dict(self.orders[coid])   # idempotent like Alpaca's duplicate check
        self.submits += 1
        o = {"id": f"ord{next(self._ids)}", "client_order_id": coid, "symbol": symbol, "side": side, "type": typ,
             "qty": float(qty), "filled_qty": 0.0, "filled_avg_price": None, "limit_price": limit, "status": "new",
             "submitted_at": self.now_fn().isoformat(), "filled_at": None}
        self.orders[coid] = o
        if self.fill_mode == "immediate":
            self._fill(o)
        return dict(o)

    def submit_limit(self, symbol, qty, side, limit_price, client_order_id):
        return self._new(symbol, qty, side, limit_price, client_order_id, "limit")

    def submit_market(self, symbol, qty, side, client_order_id):
        return self._new(symbol, qty, side, None, client_order_id, "market")

    def cancel(self, order_id):
        for o in self.orders.values():
            if o["id"] == order_id and o["status"] in ("new", "accepted", "partially_filled"):
                o["status"] = "canceled"

    def news(self, start, end):
        return [n for n in self.news_items if start <= datetime.fromisoformat(n["created_at"]) <= end]


class FakeLLM:
    """Returns a canned Classification for each prompt via a function of the prompt."""

    def __init__(self, responder):
        self.responder = responder
        self.calls = 0

    def __call__(self, system, prompt, schema):
        self.calls += 1
        from anchorline.llm import BatchClassification, BatchItem, Classification
        if schema is BatchClassification:   # batched request: answer each event block separately
            chunks = ["Event id: " + c for c in prompt.split("Event id: ")[1:]]
            items = []
            for ch in chunks:
                c = self.responder(ch, Classification)
                if c is not None:
                    items.append(BatchItem(event_id=ch.split(".", 1)[0].removeprefix("Event id: ").strip(),
                                           classification=c))
            parsed = BatchClassification(results=items)
        else:
            parsed = self.responder(prompt, schema)
        usage = SimpleNamespace(input_tokens=1200, output_tokens=300, cache_read_input_tokens=0,
                                cache_creation_input_tokens=0)
        return SimpleNamespace(model="claude-opus-5-5", usage=usage, stop_reason="end_turn", parsed_output=parsed,
                               content=[])
