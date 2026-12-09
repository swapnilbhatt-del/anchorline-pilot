from datetime import datetime
from pathlib import Path

import pytest

from anchorline.rules.store import RulesStore, parse_safety_command, validate_change
from anchorline.tradingcal import IST

SEED = Path(__file__).resolve().parents[1] / "config" / "rules.yaml"


@pytest.fixture
def store(tmp_path):
    return RulesStore(tmp_path / "rules.yaml", seed_path=SEED)


def cur(store):
    return store.current(datetime(2026, 12, 10, 12, 0, tzinfo=IST))


# --- safety commands -------------------------------------------------------
@pytest.mark.parametrize("subject,body,expected", [
    ("PAUSE", "", "PAUSE"),
    ("re: stuff", "resume\n\nthanks", "RESUME"),
    ("Pause.", "", "PAUSE"),
    ("please pause trading for now", "", None),   # not exact -> goes to the parser path
    ("PAUSE", "RESUME", "AMBIGUOUS"),
    ("", "", None),
])
def test_safety_commands(subject, body, expected):
    assert parse_safety_command(subject, body) == expected


# --- validation ------------------------------------------------------------
def test_valid_change(store):
    r = validate_change({"min_score": 0.4, "blocked_tickers": ["tsla"]}, cur(store))
    assert r.ok
    assert r.diff["min_score"] == [0.30, 0.4]
    assert r.new_rules["blocked_tickers"] == ["TSLA"]


def test_raising_cap_above_10pct_is_hard_conflict(store):
    r = validate_change({"max_position_pct": 0.15}, cur(store))
    assert not r.ok and r.hard_rule_conflict


def test_lowering_cash_buffer_below_5pct_is_hard_conflict(store):
    r = validate_change({"cash_buffer_pct": 0.02}, cur(store))
    assert not r.ok and r.hard_rule_conflict


def test_longer_hold_is_hard_conflict(store):
    r = validate_change({"max_hold_trading_days": 5}, cur(store))
    assert not r.ok and r.hard_rule_conflict


@pytest.mark.parametrize("key", ["allow_short", "base_url", "margin", "live_trading"])
def test_hard_rule_keys_refused(store, key):
    r = validate_change({key: True}, cur(store))
    assert not r.ok and r.hard_rule_conflict


def test_unknown_key_refused(store):
    r = validate_change({"moon_phase": "full"}, cur(store))
    assert not r.ok and not r.hard_rule_conflict


def test_bad_type_refused(store):
    assert not validate_change({"max_orders_per_day": "lots"}, cur(store)).ok
    assert not validate_change({"paused": "yes"}, cur(store)).ok


def test_noop_change_refused(store):
    assert not validate_change({"min_score": 0.30}, cur(store)).ok


def test_empty_change_refused(store):
    assert not validate_change({}, cur(store)).ok


def test_mixed_valid_and_invalid_applies_nothing(store):
    r = validate_change({"min_score": 0.5, "max_position_pct": 0.2}, cur(store))
    assert not r.ok and r.new_rules is None


# --- versioning ------------------------------------------------------------
def test_apply_versions_and_effective_time(store):
    before = cur(store)
    r = validate_change({"min_score": 0.45}, before)
    eff = datetime(2026, 12, 14, 20, 40, tzinfo=IST)
    v = store.apply(r.new_rules, effective_at=eff, applied_at=datetime(2026, 12, 14, 20, 32, tzinfo=IST),
                    author="squad_1@pg27.mesaschool.co", original_text="raise min score to 0.45",
                    diff=r.diff, email_id="<m1>")
    assert v == 2
    # not retroactive: before the effective time the old rule still holds
    assert store.current(datetime(2026, 12, 14, 20, 39, tzinfo=IST))["min_score"] == 0.30
    assert store.current(datetime(2026, 12, 14, 20, 40, tzinfo=IST))["min_score"] == 0.45
    last = store.versions()[-1]
    assert last["original_text"] == "raise min score to 0.45" and last["diff"] == {"min_score": [0.30, 0.45]}
