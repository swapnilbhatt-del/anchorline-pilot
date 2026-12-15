from datetime import datetime, timezone
from pathlib import Path

from anchorline.rules.store import RulesStore, apply_owner_changes

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def _store(tmp_path):
    return RulesStore(tmp_path / "rules.yaml", seed_path=ROOT / "config" / "rules.yaml")


def test_committed_change_applies_once_from_now(tmp_path):
    s = _store(tmp_path)
    before = s.current(NOW)["min_score"]
    out = apply_owner_changes(s, ROOT / "config" / "owner_changes.yaml", NOW)
    assert [o["ok"] for o in out] == [True]
    v = s.versions()[-1]
    assert v["author"] == "owner" and v["owner_change_id"] == "owner-2026-12-15-min-score-0.25"
    assert v["diff"] == {"min_score": [before, 0.25]} or tuple(v["diff"]["min_score"]) == (before, 0.25)
    assert s.current(NOW)["min_score"] == 0.25
    assert s.current(datetime(2026, 12, 15, 11, 59, tzinfo=timezone.utc))["min_score"] == before  # not retroactive
    assert apply_owner_changes(s, ROOT / "config" / "owner_changes.yaml", NOW) == []            # once only
    assert len(s.versions()) == 2


def test_owner_change_cannot_touch_hard_rules(tmp_path):
    s = _store(tmp_path)
    f = tmp_path / "oc.yaml"
    f.write_text("changes:\n  - id: x\n    change:\n      max_position_pct: 0.5\n")
    out = apply_owner_changes(s, f, NOW)
    assert out[0]["ok"] is False and len(s.versions()) == 1


def test_missing_file_is_fine(tmp_path):
    assert apply_owner_changes(_store(tmp_path), tmp_path / "none.yaml", NOW) == []
