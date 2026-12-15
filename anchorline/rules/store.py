"""Versioned rules (config/rules.yaml) and the deterministic change validator.

Email text never edits rules directly. The LLM (or the keyword matcher) produces
a structured change; `validate_change` decides; `RulesStore.apply` appends a new
version with timestamp, effective time and the original email text.
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yaml

from anchorline.config import HARD_LIMITS

# key -> (type, min, max). Bounds already respect HARD_LIMITS.
ALLOWED_KEYS: dict[str, tuple[type, float | None, float | None]] = {
    "paused": (bool, None, None),
    "max_position_pct": (float, 0.01, HARD_LIMITS["max_position_pct"]),
    "cash_buffer_pct": (float, HARD_LIMITS["min_cash_buffer_pct"], 0.90),
    "max_orders_per_day": (int, 0, 50),
    "min_score": (float, 0.05, 0.95),
    "base_weight": (float, 0.005, HARD_LIMITS["max_position_pct"]),
    "max_hold_trading_days": (int, 1, HARD_LIMITS["max_hold_trading_days"]),
    "take_profit_pct": (float, 0.005, 0.50),
    "stop_loss_pct": (float, 0.005, 0.50),
    "limit_band_bps": (int, 0, 200),
    "no_entry_minutes_before_close": (int, 0, 390),
    "max_event_age_minutes": (int, 5, 1440),
    "flatten_on_window_end": (bool, None, None),
    "blocked_tickers": (list, None, None),
    "allowed_event_types": (list, None, None),
    "source_status": (dict, None, None),   # {source_id: active|muted}
}

# Phrases/keys that target the non-negotiable rules. Any change touching these is refused.
HARD_RULE_KEYS = {
    "base_url", "alpaca_base_url", "live", "live_trading", "paper", "allow_short", "short", "shorting",
    "allow_margin", "margin", "leverage", "require_news", "news_required", "report_to", "command_from",
}


@dataclass
class ValidationResult:
    ok: bool
    errors: list[str]
    hard_rule_conflict: bool
    new_rules: dict | None
    diff: dict  # key -> [old, new]


def validate_change(change: dict, current: dict) -> ValidationResult:
    errors: list[str] = []
    hard = False
    if not isinstance(change, dict) or not change:
        return ValidationResult(False, ["no recognisable rule change"], False, None, {})
    new = copy.deepcopy(current)
    diff: dict = {}
    for key, val in change.items():
        k = str(key).strip().lower()
        if k in HARD_RULE_KEYS:
            hard = True
            errors.append(f"'{k}' is a hard rule and cannot be changed by email")
            continue
        if k not in ALLOWED_KEYS:
            errors.append(f"'{k}' is not a changeable setting")
            continue
        typ, lo, hi = ALLOWED_KEYS[k]
        try:
            if typ is bool:
                if not isinstance(val, bool):
                    raise TypeError
                v = val
            elif typ is int:
                if isinstance(val, bool) or float(val) != int(float(val)):
                    raise TypeError
                v = int(float(val))
            elif typ is float:
                if isinstance(val, bool):
                    raise TypeError
                v = float(val)
            elif typ is list:
                if not isinstance(val, list):
                    raise TypeError
                v = [str(x).strip().upper() if k == "blocked_tickers" else str(x).strip() for x in val]
            elif typ is dict:
                if not isinstance(val, dict) or any(s not in ("active", "muted") for s in val.values()):
                    raise TypeError
                v = {**current.get(k, {}), **{str(a): str(b) for a, b in val.items()}}
            else:
                raise TypeError
        except (TypeError, ValueError):
            errors.append(f"'{k}' has an invalid value {val!r}")
            continue
        if lo is not None and v < lo or hi is not None and v > hi:
            if k == "max_position_pct" and v > HARD_LIMITS["max_position_pct"]:
                hard = True
                errors.append(f"max_position_pct {v} exceeds the 10% hard cap")
            elif k == "cash_buffer_pct" and v < HARD_LIMITS["min_cash_buffer_pct"]:
                hard = True
                errors.append(f"cash_buffer_pct {v} is below the 5% hard floor")
            elif k == "max_hold_trading_days" and v > HARD_LIMITS["max_hold_trading_days"]:
                hard = True
                errors.append(f"max_hold_trading_days {v} exceeds the 3-day hard limit")
            else:
                errors.append(f"'{k}'={v} outside allowed range [{lo}, {hi}]")
            continue
        if current.get(k) != v:
            diff[k] = [current.get(k), v]
        new[k] = v
    if errors:
        return ValidationResult(False, errors, hard, None, {})
    if not diff:
        return ValidationResult(False, ["change matches current rules; nothing to apply"], False, None, {})
    return ValidationResult(True, [], False, new, diff)


_CMD = re.compile(r"^\s*(pause|resume)\s*[.!]?\s*$", re.IGNORECASE)


def parse_safety_command(subject: str, body: str) -> str | None:
    """PAUSE/RESUME without the LLM. Returns 'PAUSE', 'RESUME', 'AMBIGUOUS' or None.

    Matches when the subject, or the first non-empty body line, is exactly the word.
    """
    found = set()
    for text in (subject or "", next((ln for ln in (body or "").splitlines() if ln.strip()), "")):
        m = _CMD.match(text)
        if m:
            found.add(m.group(1).upper())
    if len(found) > 1:
        return "AMBIGUOUS"
    return found.pop() if found else None


class RulesStore:
    def __init__(self, path: Path, seed_path: Path | None = None):
        self.path = Path(path)
        if not self.path.exists():
            if seed_path is None or not Path(seed_path).exists():
                raise FileNotFoundError(f"rules file {self.path} missing and no seed given")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(Path(seed_path).read_text())

    def load(self) -> dict:
        return yaml.safe_load(self.path.read_text())

    def versions(self) -> list[dict]:
        return self.load()["versions"]

    def current(self, at: datetime) -> dict:
        """Rules in force at `at`: the latest version whose effective_at <= at."""
        live = [v for v in self.versions() if _dt(v["effective_at"]) <= at]
        if not live:
            raise RuntimeError("no rules version effective yet")
        return copy.deepcopy(max(live, key=lambda v: (_dt(v["effective_at"]), v["version"]))["rules"])

    def apply(self, new_rules: dict, *, effective_at: datetime, applied_at: datetime,
              author: str, original_text: str, diff: dict, email_id: str | None = None,
              extra: dict | None = None) -> int:
        doc = self.load()
        version = max(v["version"] for v in doc["versions"]) + 1
        doc["versions"].append({
            "version": version,
            "effective_at": effective_at.isoformat(),
            "applied_at": applied_at.isoformat(),
            "author": author,
            "email_message_id": email_id,
            "original_text": original_text,
            "diff": diff,
            "rules": new_rules,
            **(extra or {}),
        })
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
        tmp.replace(self.path)
        return version


def apply_owner_changes(store: RulesStore, path: Path, now: datetime) -> list[dict]:
    """Apply owner rule changes committed in config/owner_changes.yaml, once each.

    Each entry is applied as a new version effective from `now` (or its own later effective_at), never earlier,
    with the same validation as email changes, so hard rules stay out of reach. Applied ids are recorded on the
    version (`owner_change_id`) and skipped on later starts."""
    path = Path(path)
    if not path.exists():
        return []
    entries = (yaml.safe_load(path.read_text()) or {}).get("changes") or []
    done = {v.get("owner_change_id") for v in store.versions()}
    out = []
    for e in entries:
        cid = str(e.get("id") or "").strip()
        if not cid or cid in done:
            continue
        eff = max(now, _dt(e["effective_at"])) if e.get("effective_at") else now
        v = validate_change(e.get("change") or {}, store.current(now))
        if not v.ok:
            out.append({"id": cid, "ok": False, "errors": v.errors})
            continue
        version = store.apply(v.new_rules, effective_at=eff, applied_at=now, author="owner",
                              original_text=str(e.get("reason") or "")[:4000], diff=v.diff,
                              extra={"owner_change_id": cid})
        out.append({"id": cid, "ok": True, "version": version, "diff": v.diff, "effective_at": eff})
    return out


def _dt(v) -> datetime:
    return v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
