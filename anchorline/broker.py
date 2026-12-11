"""Alpaca PAPER adapter. The only module that talks to the broker.

Normalises alpaca-py objects into plain dicts so the engine and tests can use a
fake broker with the same interface.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Protocol

from anchorline.config import PAPER_BASE_URL, PaperOnlyError, Settings, assert_paper
from anchorline.risk.gate import AssetInfo

log = logging.getLogger("anchorline.broker")


class Broker(Protocol):
    def account(self) -> dict: ...
    def positions(self) -> dict[str, dict]: ...
    def open_orders(self) -> list[dict]: ...
    def order_by_client_id(self, client_order_id: str) -> dict | None: ...
    def asset(self, symbol: str) -> AssetInfo | None: ...
    def quote(self, symbol: str) -> dict: ...
    def submit_limit(self, symbol: str, qty: int, side: str, limit_price: float, client_order_id: str) -> dict: ...
    def submit_market(self, symbol: str, qty: int, side: str, client_order_id: str) -> dict: ...
    def cancel(self, order_id: str) -> None: ...
    def news(self, start: datetime, end: datetime) -> list[dict]: ...


def _order_dict(o) -> dict:
    def f(x):
        return float(x) if x is not None else None
    return {
        "id": str(o.id),
        "client_order_id": o.client_order_id,
        "symbol": o.symbol,
        "side": str(getattr(o.side, "value", o.side)),
        "type": str(getattr(o.order_type, "value", o.order_type) or getattr(o.type, "value", o.type)),
        "qty": f(o.qty) or 0.0,
        "filled_qty": f(o.filled_qty) or 0.0,
        "filled_avg_price": f(o.filled_avg_price),
        "limit_price": f(o.limit_price),
        "status": str(getattr(o.status, "value", o.status)),
        "submitted_at": o.submitted_at.isoformat() if o.submitted_at else None,
        "filled_at": o.filled_at.isoformat() if o.filled_at else None,
    }


class AlpacaBroker:
    def __init__(self, settings: Settings):
        assert_paper(settings.alpaca_base_url)
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.historical.news import NewsClient
        from alpaca.trading.client import TradingClient

        self.trading = TradingClient(settings.alpaca_key_id, settings.alpaca_secret, paper=True)
        raw = getattr(self.trading, "_base_url", PAPER_BASE_URL)
        resolved = str(getattr(raw, "value", raw)).rstrip("/")
        if resolved != PAPER_BASE_URL:
            raise PaperOnlyError(f"TradingClient resolved to {resolved}; refusing to run")
        self.data = StockHistoricalDataClient(settings.alpaca_key_id, settings.alpaca_secret)
        self.newsc = NewsClient(settings.alpaca_key_id, settings.alpaca_secret)
        self._assets: dict[str, tuple[float, AssetInfo | None]] = {}

    # --- account -----------------------------------------------------------
    def account(self) -> dict:
        a = self.trading.get_account()
        return {"equity": float(a.equity), "cash": float(a.cash), "buying_power": float(a.buying_power),
                "status": str(a.status), "trading_blocked": bool(a.trading_blocked)}

    def positions(self) -> dict[str, dict]:
        out = {}
        for p in self.trading.get_all_positions():
            out[p.symbol] = {"qty": float(p.qty), "market_value": float(p.market_value),
                             "avg_entry_price": float(p.avg_entry_price),
                             "current_price": float(p.current_price) if p.current_price else None}
        return out

    def open_orders(self) -> list[dict]:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest
        return [_order_dict(o) for o in self.trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500))]

    def order_by_client_id(self, client_order_id: str) -> dict | None:
        from alpaca.common.exceptions import APIError
        try:
            return _order_dict(self.trading.get_order_by_client_id(client_order_id))
        except APIError as e:
            if getattr(e, "status_code", None) == 404 or "not found" in str(e).lower():
                return None
            raise

    def orders_today_count(self, since: datetime) -> int:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest
        return len(self.trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, after=since, limit=500)))

    # --- assets / prices ---------------------------------------------------
    def asset(self, symbol: str) -> AssetInfo | None:
        from alpaca.common.exceptions import APIError
        sym = symbol.upper()
        hit = self._assets.get(sym)
        if hit and time.time() - hit[0] < 6 * 3600:
            return hit[1]
        try:
            a = self.trading.get_asset(sym)
            info = AssetInfo(a.symbol, str(getattr(a.asset_class, "value", a.asset_class)),
                             str(getattr(a.exchange, "value", a.exchange)), bool(a.tradable),
                             str(getattr(a.status, "value", a.status)))
        except APIError:
            info = None
        self._assets[sym] = (time.time(), info)
        return info

    def quote(self, symbol: str) -> dict:
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockLatestQuoteRequest, StockLatestTradeRequest
        q = self.data.get_stock_latest_quote(StockLatestQuoteRequest(symbol_or_symbols=symbol, feed=DataFeed.IEX))[symbol]
        t = self.data.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=symbol, feed=DataFeed.IEX))[symbol]
        bid = float(q.bid_price) if q.bid_price else None
        ask = float(q.ask_price) if q.ask_price else None
        return {"bid": bid, "ask": ask, "last": float(t.price) if t.price else None,
                "last_ts": t.timestamp.isoformat() if t.timestamp else None}

    # --- orders ------------------------------------------------------------
    def _submit(self, req, client_order_id: str) -> dict:
        from alpaca.common.exceptions import APIError
        try:
            return _order_dict(self.trading.submit_order(req))
        except APIError as e:
            # Idempotent retry: a duplicate client_order_id means we already placed it.
            if "client_order_id" in str(e).lower() and ("unique" in str(e).lower() or "exist" in str(e).lower()):
                existing = self.order_by_client_id(client_order_id)
                if existing:
                    return existing
            raise

    def submit_limit(self, symbol, qty, side, limit_price, client_order_id) -> dict:
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import LimitOrderRequest
        req = LimitOrderRequest(symbol=symbol, qty=int(qty), side=OrderSide(side), time_in_force=TimeInForce.DAY,
                                limit_price=round(float(limit_price), 2 if limit_price >= 1 else 4),
                                client_order_id=client_order_id)
        return self._submit(req, client_order_id)

    def submit_market(self, symbol, qty, side, client_order_id) -> dict:
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest
        req = MarketOrderRequest(symbol=symbol, qty=int(qty), side=OrderSide(side), time_in_force=TimeInForce.DAY,
                                 client_order_id=client_order_id)
        return self._submit(req, client_order_id)

    def cancel(self, order_id: str) -> None:
        from alpaca.common.exceptions import APIError
        try:
            self.trading.cancel_order_by_id(order_id)
        except APIError as e:
            log.warning("cancel %s failed: %s", order_id, e)

    # --- news --------------------------------------------------------------
    def news(self, start: datetime, end: datetime) -> list[dict]:
        from alpaca.data.requests import NewsRequest
        out, token = [], None
        for _ in range(10):
            resp = self.newsc.get_news(NewsRequest(start=start, end=end, limit=50, sort="asc",
                                                   include_content=False, page_token=token))
            items = resp.data.get("news", []) if hasattr(resp, "data") else []
            for n in items:
                out.append({"id": str(n.id), "headline": n.headline, "summary": n.summary or "",
                            "url": n.url, "source": (n.source or "unknown").lower(),
                            "symbols": list(n.symbols or []), "created_at": n.created_at.isoformat(),
                            "author": n.author})
            token = getattr(resp, "next_page_token", None)
            if not token:
                break
        return out
