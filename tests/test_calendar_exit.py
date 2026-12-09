from datetime import date, datetime, time

from anchorline import tradingcal as tc

NY = tc.NY


def test_pilot_window_has_no_holidays():
    days = tc.trading_days_between(date(2026, 12, 14), date(2026, 12, 18))
    assert days == [date(2026, 12, d) for d in range(14, 19)]
    for d in days:  # full sessions, no early close
        assert tc.session_close(d).time() == time(16, 0)
        assert tc.session_open(d).time() == time(9, 30)


def test_christmas_2026_is_closed_and_24th_is_early_close():
    assert not tc.is_trading_day(date(2026, 12, 25))
    assert tc.session_close(date(2026, 12, 24)).time() == time(13, 0)


def test_exit_deadline_counts_trading_days_entry_is_day_one():
    entry = datetime(2026, 12, 14, 10, 5, tzinfo=NY)  # Monday
    assert tc.exit_deadline(entry, 3) == datetime(2026, 12, 16, 15, 45, tzinfo=NY)  # Wednesday


def test_exit_deadline_skips_weekend():
    entry = datetime(2026, 12, 17, 11, 0, tzinfo=NY)  # Thursday
    assert tc.exit_deadline(entry, 3) == datetime(2026, 12, 21, 15, 45, tzinfo=NY)  # Mon after Thu, Fri


def test_exit_deadline_skips_holiday_and_respects_early_close():
    entry = datetime(2026, 12, 22, 10, 0, tzinfo=NY)  # Tue; Wed 23, Thu 24 (early close)
    assert tc.exit_deadline(entry, 3) == datetime(2026, 12, 24, 12, 45, tzinfo=NY)
    entry = datetime(2026, 12, 23, 10, 0, tzinfo=NY)  # Wed; Thu 24, (Fri 25 closed), Mon 28
    assert tc.exit_deadline(entry, 3) == datetime(2026, 12, 28, 15, 45, tzinfo=NY)


def test_entry_timestamp_given_in_ist_is_converted():
    entry_ist = datetime(2026, 12, 14, 20, 35, tzinfo=tc.IST)  # = 10:05 ET Monday
    assert tc.exit_deadline(entry_ist, 3).date() == date(2026, 12, 16)


def test_market_open_detection_uses_timezones():
    assert tc.is_market_open(datetime(2026, 12, 14, 20, 0, tzinfo=tc.IST))      # 09:30 ET
    assert not tc.is_market_open(datetime(2026, 12, 14, 19, 59, tzinfo=tc.IST))
    assert not tc.is_market_open(datetime(2026, 12, 19, 22, 0, tzinfo=tc.IST))  # Saturday


def test_trading_day_index():
    assert tc.trading_day_index(date(2026, 12, 17), date(2026, 12, 21)) == 3
