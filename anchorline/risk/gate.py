"""Deterministic risk gate. The LLM proposes; the gate disposes.

`check()` is a pure function: same inputs, same verdict. Every check runs
(no short-circuit) so a rejection log lists every rule that failed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from anchorline.config import HARD_LIMITS, PAPER_BASE_URL

ALLOWED_EXCHANGES = {"NYSE", "NASDAQ", "ARCA", "AMEX", "BATS", "NYSEARCA"}


@dataclass(frozen=True)
class OrderIntent:
    client_order_id: str
    ticker: str
    side: Literal["buy", "sell"]
    qty: int
    limit_price: float | None
    purpose: Literal["entry", "exit"]
    news_event_id: str | None = None


@dataclass(frozen=True)
class OpenOrder:
    client_order_id: str
    ticker: str
    side: str
    qty: float
    limit_price: float | None


@dataclass(frozen=True)
class Position:
    qty: float
    market_value: float


@dataclass(frozen=True)
class AssetInfo:
    symbol: str
    asset_class: str
    exchange: str
    tradable: bool
    status: str


@dataclass
class AccountState:
    equity: float
    cash: float
    positions: dict[str, Position] = field(default_factory=dict)
    open_orders: list[OpenOrder] = field(default_factory=list)
    orders_today: int = 0
    open_trade_tickers: set[str] = field(default_factory=set)
    traded_event_tickers: set[tuple[str, str]] = field(default_factory=set)
    used_client_order_ids: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class GateContext:
    base_url: str
    paused: bool
    market_open: bool
    minutes_to_close: float | None
    asset: AssetInfo | None
    event_has_source: bool          # event exists and has >=1 item with url+published_at+snippet
    entry_allowed_by_window: bool   # pilot window / last-entry-day rule
    last_price: float | None = None


@dataclass(frozen=True)
class Rules:
    max_position_pct: float = 0.10
    cash_buffer_pct: float = 0.05
    max_orders_per_day: int = 20
    no_entry_minutes_before_close: int = 30

    @classmethod
    def from_dict(cls, d: dict) -> "Rules":
        # Clamp to hard limits no matter what the YAML says.
        return cls(
            max_position_pct=min(float(d.get("max_position_pct", 0.10)), HARD_LIMITS["max_position_pct"]),
            cash_buffer_pct=max(float(d.get("cash_buffer_pct", 0.05)), HARD_LIMITS["min_cash_buffer_pct"]),
            max_orders_per_day=int(d.get("max_orders_per_day", 20)),
            no_entry_minutes_before_close=int(d.get("no_entry_minutes_before_close", 30)),
        )


@dataclass
class GateResult:
    passed: bool
    failures: list[tuple[str, str]]

    def reason(self) -> str:
        return "; ".join(f"{c}: {m}" for c, m in self.failures) or "passed"


def _price(intent: OrderIntent, ctx: GateContext) -> float | None:
    return intent.limit_price or ctx.last_price


def check(intent: OrderIntent, acct: AccountState, rules: Rules, ctx: GateContext) -> GateResult:
    f: list[tuple[str, str]] = []
    rules = Rules.from_dict(rules.__dict__)  # re-clamp defensively
    ticker = intent.ticker.upper()

    # G1 paper only
    if ctx.base_url.rstrip("/") != PAPER_BASE_URL:
        f.append(("G1_PAPER_ONLY", f"base url {ctx.base_url!r} is not the paper endpoint"))

    # G3 basic order sanity / no shorting
    if intent.qty <= 0 or int(intent.qty) != intent.qty:
        f.append(("G3_QTY", f"qty must be a positive whole number, got {intent.qty}"))
    held = acct.positions.get(ticker, Position(0, 0)).qty
    if intent.purpose == "entry" and intent.side != "buy":
        f.append(("G3_LONG_ONLY", "entries must be buys; shorting is disallowed"))
    if intent.side == "sell":
        pending_sells = sum(o.qty for o in acct.open_orders if o.ticker == ticker and o.side == "sell")
        if intent.qty + pending_sells > held:
            f.append(("G3_NO_SHORT", f"sell {intent.qty} (+{pending_sells} pending) exceeds held {held}"))
    if intent.purpose == "exit" and intent.side != "sell":
        f.append(("G3_EXIT_SIDE", "exits must be sells of a held long position"))

    # G6 tradable US asset
    a = ctx.asset
    if a is None:
        f.append(("G6_ASSET", f"{ticker} not found on Alpaca"))
    else:
        if a.asset_class != "us_equity":
            f.append(("G6_ASSET", f"{ticker} asset class {a.asset_class} is not us_equity"))
        if not a.tradable or a.status != "active":
            f.append(("G6_ASSET", f"{ticker} not tradable/active on Alpaca"))
        if a.exchange.upper() not in ALLOWED_EXCHANGES:
            f.append(("G6_ASSET", f"{ticker} exchange {a.exchange} not a US listing venue"))

    # G7 duplicates (both purposes)
    if intent.client_order_id in acct.used_client_order_ids:
        f.append(("G7_DUPLICATE", f"client_order_id {intent.client_order_id} already used"))
    same_side_open = [o for o in acct.open_orders if o.ticker == ticker and o.side == intent.side]
    if same_side_open:
        f.append(("G7_DUPLICATE", f"open {intent.side} order already exists for {ticker}"))

    if intent.purpose == "entry":
        # G2 news provenance
        if not intent.news_event_id:
            f.append(("G2_NEWS", "no news_event_id"))
        elif not ctx.event_has_source:
            f.append(("G2_NEWS", f"event {intent.news_event_id} has no stored source record"))

        if ticker in acct.open_trade_tickers or held > 0:
            f.append(("G7_DUPLICATE", f"already holding/opening {ticker}"))
        if intent.news_event_id and (intent.news_event_id, ticker) in acct.traded_event_tickers:
            f.append(("G7_DUPLICATE", f"event {intent.news_event_id} already traded for {ticker}"))

        # G8 order count
        if acct.orders_today >= rules.max_orders_per_day:
            f.append(("G8_ORDER_LIMIT", f"{acct.orders_today} orders today >= limit {rules.max_orders_per_day}"))

        # G9 timing / pause
        if ctx.paused:
            f.append(("G9_PAUSED", "system is PAUSED; entries disabled"))
        if not ctx.market_open:
            f.append(("G9_MARKET", "market closed"))
        elif ctx.minutes_to_close is not None and ctx.minutes_to_close < rules.no_entry_minutes_before_close:
            f.append(("G9_MARKET", f"{ctx.minutes_to_close:.0f} min to close < {rules.no_entry_minutes_before_close}"))
        if not ctx.entry_allowed_by_window:
            f.append(("G10_WINDOW", "entry not allowed on this date by pilot window rules"))

        price = _price(intent, ctx)
        if price is None or price <= 0:
            f.append(("G4_PRICE", "no valid price to size against"))
        elif acct.equity <= 0:
            f.append(("G4_EQUITY", "equity is not positive"))
        else:
            notional = intent.qty * price
            # G4 position cap at entry (existing + pending buys + this order)
            existing = acct.positions.get(ticker, Position(0, 0)).market_value
            pending_buys = sum(
                o.qty * (o.limit_price or price) for o in acct.open_orders if o.ticker == ticker and o.side == "buy"
            )
            post_weight = (existing + pending_buys + notional) / acct.equity
            if post_weight > rules.max_position_pct + 1e-9:
                f.append(("G4_POSITION_CAP", f"{ticker} would be {post_weight:.2%} > {rules.max_position_pct:.0%}"))
            # G5 cash floor, counting cash reserved by all open buys
            reserved = sum(o.qty * (o.limit_price or price) for o in acct.open_orders if o.side == "buy")
            post_cash = acct.cash - reserved - notional
            floor = rules.cash_buffer_pct * acct.equity
            if post_cash < 0:
                f.append(("G5_CASH", f"post-trade cash {post_cash:,.2f} < 0"))
            elif post_cash < floor:
                f.append(("G5_CASH", f"post-trade cash {post_cash:,.2f} < buffer {floor:,.2f}"))
        if acct.cash < 0:
            f.append(("G5_CASH", "account cash already negative (margin in use)"))

    return GateResult(passed=not f, failures=f)


def drift_report(acct: AccountState, max_position_pct: float) -> list[dict]:
    """Positions above the cap, with shares to trim back to the cap."""
    out = []
    cap = min(max_position_pct, HARD_LIMITS["max_position_pct"])
    for t, p in acct.positions.items():
        if acct.equity <= 0 or p.qty <= 0:
            continue
        w = p.market_value / acct.equity
        if w > cap + 1e-9:
            px = p.market_value / p.qty
            excess = p.market_value - cap * acct.equity
            out.append({"ticker": t, "weight": w, "trim_shares": int(-(-excess // px))})
    return out
