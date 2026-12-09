"""NYSE trading calendar helpers (America/New_York). Never hard-codes UTC/IST offsets."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

NY = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")
UTC = ZoneInfo("UTC")

DEFAULT_EXIT_TIME = time(15, 45)
EXIT_BUFFER_BEFORE_CLOSE = timedelta(minutes=15)


@lru_cache(maxsize=1)
def _cal():
    return xcals.get_calendar("XNYS", start="2025-01-01", end="2027-12-31")


def is_trading_day(d: date) -> bool:
    return bool(_cal().is_session(pd.Timestamp(d)))


def session_open(d: date) -> datetime:
    return _cal().session_open(pd.Timestamp(d)).to_pydatetime().astimezone(NY)


def session_close(d: date) -> datetime:
    return _cal().session_close(pd.Timestamp(d)).to_pydatetime().astimezone(NY)


def is_market_open(ts: datetime) -> bool:
    ny = ts.astimezone(NY)
    d = ny.date()
    return is_trading_day(d) and session_open(d) <= ny < session_close(d)


def minutes_to_close(ts: datetime) -> float | None:
    ny = ts.astimezone(NY)
    if not is_market_open(ny):
        return None
    return (session_close(ny.date()) - ny).total_seconds() / 60.0


def next_trading_day(d: date) -> date:
    cur = d + timedelta(days=1)
    while not is_trading_day(cur):
        cur += timedelta(days=1)
    return cur


def nth_trading_day(start: date, n: int) -> date:
    """Day 1 is `start` itself if it is a trading day, else the next trading day."""
    if n < 1:
        raise ValueError("n must be >= 1")
    cur = start if is_trading_day(start) else next_trading_day(start)
    for _ in range(n - 1):
        cur = next_trading_day(cur)
    return cur


def trading_days_between(a: date, b: date) -> list[date]:
    """Inclusive list of trading days from a to b."""
    out, cur = [], a
    while cur <= b:
        if is_trading_day(cur):
            out.append(cur)
        cur += timedelta(days=1)
    return out


def exit_deadline(entry_ts: datetime, hold_days: int, exit_time: time = DEFAULT_EXIT_TIME) -> datetime:
    """Latest moment the time exit must fire.

    Entry session = day 1. Deadline = exit_time ET on trading day `hold_days`,
    pulled earlier on early-close days to (close - 15 min).
    """
    entry_ny = entry_ts.astimezone(NY)
    exit_day = nth_trading_day(entry_ny.date(), hold_days)
    nominal = datetime.combine(exit_day, exit_time, tzinfo=NY)
    latest = session_close(exit_day) - EXIT_BUFFER_BEFORE_CLOSE
    return min(nominal, latest)


def trading_day_index(entry_day: date, today: date) -> int:
    """1-based count of trading days from entry_day through today."""
    return len(trading_days_between(entry_day, today))
