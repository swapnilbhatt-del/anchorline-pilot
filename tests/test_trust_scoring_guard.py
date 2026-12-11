import re
from pathlib import Path

import pytest

from anchorline import db
from anchorline.config import PAPER_BASE_URL, PaperOnlyError, assert_paper, load_settings
from anchorline.learning import trust
from anchorline.strategy import scoring

ROOT = Path(__file__).resolve().parents[1]


# --- trust update ----------------------------------------------------------
def test_initial_trust_equals_prior():
    assert trust.initial(0.6).trust == pytest.approx(0.6)


def test_losses_lower_trust_and_wins_raise_it():
    s = trust.initial(0.6)
    down = trust.update(s, hit=False)
    up = trust.update(s, hit=True)
    assert down.trust < s.trust < up.trust
    assert down.trials == 1 and up.hits == 1


def test_repeated_losses_drive_trust_down_but_never_to_zero():
    s = trust.initial(0.6)
    for _ in range(100):
        s = trust.update(s, hit=False)
    assert trust.TRUST_FLOOR <= s.trust < 0.2


def test_floor_clamp_applies_for_weak_prior():
    s = trust.initial(0.25)
    for _ in range(100):
        s = trust.update(s, hit=False)
    assert s.trust == trust.TRUST_FLOOR


def test_repeated_wins_bounded_by_ceiling():
    s = trust.initial(0.6)
    for _ in range(100):
        s = trust.update(s, hit=True)
    assert 0.85 < s.trust <= trust.TRUST_CEIL
    s = trust.initial(0.85)
    for _ in range(100):
        s = trust.update(s, hit=True)
    assert s.trust == trust.TRUST_CEIL


def test_decay_makes_old_results_count_less():
    # loss then win should end higher than win then loss (recent result weighs more)
    a = trust.update(trust.update(trust.initial(0.5), False), True)
    b = trust.update(trust.update(trust.initial(0.5), True), False)
    assert a.trust > b.trust


def test_recovery_possible_after_floor():
    s = trust.initial(0.6)
    for _ in range(30):
        s = trust.update(s, False)
    for _ in range(5):
        s = trust.update(s, True)
    assert s.trust > trust.TRUST_FLOOR


def test_hit_definition():
    assert trust.is_hit(0.001) and not trust.is_hit(-0.001) and trust.is_hit(-0.01, take_profit_hit=True)


# --- scoring / sizing ------------------------------------------------------
def test_trust_shifts_size():
    hi = scoring.score(0.8, [0.7], 5)
    lo = scoring.score(0.8, [0.35], 5)
    w_hi = scoring.target_weight(hi, 0.3, 0.03, 0.10)
    w_lo = scoring.target_weight(lo, 0.3, 0.03, 0.10)
    assert w_hi > w_lo
    assert scoring.target_weight(scoring.score(0.8, [0.2], 5), 0.3, 0.03, 0.10) == 0.0  # below threshold


def test_size_never_exceeds_hard_cap():
    assert scoring.target_weight(1.0, 0.05, 0.10, 0.50) == 0.10


def test_freshness_decays():
    assert scoring.freshness(0) == 1.0 and scoring.freshness(90) < scoring.freshness(10)


# --- paper guard -----------------------------------------------------------
@pytest.mark.parametrize("url", [PAPER_BASE_URL, PAPER_BASE_URL + "/"])
def test_paper_url_accepted(url):
    assert assert_paper(url) == PAPER_BASE_URL


@pytest.mark.parametrize("url", [None, "", "https://api.alpaca.markets", "http://paper-api.alpaca.markets",
                                 "https://paper-api.alpaca.markets.evil.com"])
def test_non_paper_url_refused(url):
    with pytest.raises(PaperOnlyError):
        assert_paper(url)


def test_settings_refuse_live_url():
    with pytest.raises(PaperOnlyError):
        load_settings({"ALPACA_BASE_URL": "https://api.alpaca.markets"}, require_broker=False)


def test_no_live_endpoint_in_source():
    live = re.compile(r"(?<!paper-)api\.alpaca\.markets")
    offenders = []
    for p in list((ROOT / "anchorline").rglob("*.py")) + list((ROOT / "config").rglob("*")):
        if p.is_file() and live.search(p.read_text(errors="ignore")):
            offenders.append(str(p))
    assert offenders == []


# --- migrations ------------------------------------------------------------
def test_migrations_apply_once(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    assert db.migrate(conn) >= 1
    assert db.migrate(conn) == 0
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"trades", "sources", "news_events", "gate_decisions", "rules_versions", "cost_ledger"} <= tables


def test_alpaca_broker_accepts_real_paper_client(tmp_path):
    """Regression: alpaca-py stores _base_url as an enum; the guard must still accept paper."""
    from dataclasses import replace

    from anchorline.broker import AlpacaBroker
    from tests.fakes import settings

    s = replace(settings(tmp_path), alpaca_key_id="PKTEST", alpaca_secret="secret")
    AlpacaBroker(s)  # constructs offline; raises PaperOnlyError if the guard misreads the URL
