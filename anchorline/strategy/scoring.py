"""Candidate scoring and position sizing (pure functions)."""
from __future__ import annotations

import math

from anchorline.config import HARD_LIMITS

CORROBORATION_BONUS = 0.05   # per extra independent source
CORROBORATION_CAP = 0.10


def freshness(age_minutes: float, tau: float = 45.0) -> float:
    return math.exp(-max(age_minutes, 0.0) / tau)


def combined_trust(trusts: list[float]) -> float:
    if not trusts:
        return 0.0
    bonus = min(CORROBORATION_BONUS * (len(trusts) - 1), CORROBORATION_CAP)
    return min(1.0, max(trusts) + bonus)


def score(confidence: float, trusts: list[float], age_minutes: float, tau: float = 45.0) -> float:
    return max(0.0, min(1.0, confidence)) * combined_trust(trusts) * freshness(age_minutes, tau)


def target_weight(s: float, min_score: float, base_weight: float, max_position_pct: float) -> float:
    if s < min_score or min_score <= 0:
        return 0.0
    cap = min(max_position_pct, HARD_LIMITS["max_position_pct"])
    return min(cap, base_weight * s / min_score)


def shares_for(weight: float, equity: float, price: float) -> int:
    if weight <= 0 or price <= 0 or equity <= 0:
        return 0
    return int(math.floor(weight * equity / price))
