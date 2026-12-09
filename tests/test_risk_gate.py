from anchorline.config import PAPER_BASE_URL
from anchorline.risk.gate import (
    AccountState, AssetInfo, GateContext, OpenOrder, OrderIntent, Position, Rules, check, drift_report,
)

ASSET = AssetInfo("AAPL", "us_equity", "NASDAQ", True, "active")


def ctx(**kw):
    base = dict(base_url=PAPER_BASE_URL, paused=False, market_open=True, minutes_to_close=200,
                asset=ASSET, event_has_source=True, entry_allowed_by_window=True, last_price=100.0)
    base.update(kw)
    return GateContext(**base)


def entry(qty=50, price=100.0, coid="al-e1-AAPL-20261214-e", event="evt1", ticker="AAPL"):
    return OrderIntent(coid, ticker, "buy", qty, price, "entry", event)


def acct(**kw):
    base = dict(equity=100_000.0, cash=100_000.0)
    base.update(kw)
    return AccountState(**base)


def codes(r):
    return {c for c, _ in r.failures}


def test_clean_entry_passes():
    r = check(entry(), acct(), Rules(), ctx())
    assert r.passed, r.reason()


# --- 10% cap ---------------------------------------------------------------
def test_position_cap_exactly_10pct_passes():
    assert check(entry(qty=100), acct(), Rules(), ctx()).passed  # $10,000 of $100,000


def test_position_cap_over_10pct_rejected():
    r = check(entry(qty=101), acct(), Rules(), ctx())
    assert "G4_POSITION_CAP" in codes(r)


def test_position_cap_counts_pending_buys_and_existing():
    a = acct(open_orders=[OpenOrder("x", "MSFT", "buy", 10, 100.0)],
             positions={"MSFT": Position(0, 0)})
    # different ticker pending does not count toward AAPL cap
    assert check(entry(qty=100), a, Rules(), ctx()).passed


def test_rules_cannot_loosen_cap_above_hard_limit():
    r = check(entry(qty=150), acct(), Rules(max_position_pct=0.5), ctx())
    assert "G4_POSITION_CAP" in codes(r)


def test_tighter_cap_from_rules_applies():
    r = check(entry(qty=60), acct(), Rules(max_position_pct=0.05), ctx())
    assert "G4_POSITION_CAP" in codes(r)


# --- cash floor -------------------------------------------------------------
def test_cash_buffer_rejects_order_that_breaches_5pct():
    a = acct(cash=12_000.0)  # after $10k buy only $2k left < $5k buffer
    r = check(entry(qty=100), a, Rules(), ctx())
    assert "G5_CASH" in codes(r)


def test_cash_counts_reserved_open_buys():
    a = acct(cash=20_000.0, open_orders=[OpenOrder("o1", "MSFT", "buy", 60, 100.0)])  # $6k reserved
    r = check(entry(qty=100), a, Rules(), ctx())  # 20k - 6k - 10k = 4k < 5k
    assert "G5_CASH" in codes(r)


def test_negative_cash_never_allowed():
    r = check(entry(qty=1), acct(cash=-1.0), Rules(), ctx())
    assert "G5_CASH" in codes(r)


def test_cash_buffer_cannot_go_below_hard_floor():
    a = acct(cash=12_000.0)
    r = check(entry(qty=100), a, Rules(cash_buffer_pct=0.0), ctx())
    assert "G5_CASH" in codes(r)


# --- duplicates -------------------------------------------------------------
def test_duplicate_client_order_id_rejected():
    a = acct(used_client_order_ids={"al-e1-AAPL-20261214-e"})
    assert "G7_DUPLICATE" in codes(check(entry(), a, Rules(), ctx()))


def test_duplicate_open_order_same_ticker_rejected():
    a = acct(open_orders=[OpenOrder("other", "AAPL", "buy", 5, 100.0)])
    assert "G7_DUPLICATE" in codes(check(entry(coid="new"), a, Rules(), ctx()))


def test_duplicate_event_ticker_rejected():
    a = acct(traded_event_tickers={("evt1", "AAPL")})
    assert "G7_DUPLICATE" in codes(check(entry(), a, Rules(), ctx()))


def test_already_holding_rejected():
    a = acct(positions={"AAPL": Position(10, 1000.0)})
    assert "G7_DUPLICATE" in codes(check(entry(), a, Rules(), ctx()))


# --- other rules ------------------------------------------------------------
def test_live_url_rejected():
    r = check(entry(), acct(), Rules(), ctx(base_url="https://example.com"))
    assert "G1_PAPER_ONLY" in codes(r)


def test_entry_without_news_rejected():
    r = check(entry(event=None), acct(), Rules(), ctx())
    assert "G2_NEWS" in codes(r)
    r = check(entry(), acct(), Rules(), ctx(event_has_source=False))
    assert "G2_NEWS" in codes(r)


def test_short_entry_rejected():
    intent = OrderIntent("c", "AAPL", "sell", 10, 100.0, "entry", "evt1")
    assert {"G3_LONG_ONLY", "G3_NO_SHORT"} <= codes(check(intent, acct(), Rules(), ctx()))


def test_non_tradable_or_foreign_asset_rejected():
    r = check(entry(), acct(), Rules(), ctx(asset=AssetInfo("X", "us_equity", "OTC", True, "active")))
    assert "G6_ASSET" in codes(r)
    r = check(entry(), acct(), Rules(), ctx(asset=None))
    assert "G6_ASSET" in codes(r)


def test_daily_order_limit():
    r = check(entry(), acct(orders_today=20), Rules(max_orders_per_day=20), ctx())
    assert "G8_ORDER_LIMIT" in codes(r)


def test_paused_blocks_entries_not_exits():
    r = check(entry(), acct(), Rules(), ctx(paused=True))
    assert "G9_PAUSED" in codes(r)
    exit_intent = OrderIntent("x1", "AAPL", "sell", 10, 99.0, "exit")
    a = acct(positions={"AAPL": Position(10, 1000.0)}, orders_today=99)
    assert check(exit_intent, a, Rules(), ctx(paused=True, market_open=True)).passed


def test_exit_cannot_oversell():
    exit_intent = OrderIntent("x1", "AAPL", "sell", 11, 99.0, "exit")
    a = acct(positions={"AAPL": Position(10, 1000.0)})
    assert "G3_NO_SHORT" in codes(check(exit_intent, a, Rules(), ctx()))


def test_no_entries_near_close():
    r = check(entry(), acct(), Rules(no_entry_minutes_before_close=30), ctx(minutes_to_close=10))
    assert "G9_MARKET" in codes(r)


def test_all_failures_reported_together():
    r = check(entry(qty=500, event=None), acct(cash=1000.0), Rules(), ctx(paused=True))
    assert {"G2_NEWS", "G4_POSITION_CAP", "G5_CASH", "G9_PAUSED"} <= codes(r)


def test_drift_report_flags_over_cap():
    a = acct(equity=100_000.0, positions={"AAPL": Position(120, 12_000.0), "MSFT": Position(10, 5_000.0)})
    d = drift_report(a, 0.10)
    assert [x["ticker"] for x in d] == ["AAPL"]
    assert d[0]["trim_shares"] == 20
