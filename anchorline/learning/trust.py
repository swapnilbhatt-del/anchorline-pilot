"""Source trust: Beta posterior on hit rate with decay toward the prior, clamped."""
from __future__ import annotations

from dataclasses import dataclass

PRIOR_STRENGTH = 4.0   # pseudo-observations behind prior_trust
DECAY = 0.9            # weight kept on evidence each update (older results count less)
TRUST_FLOOR = 0.15
TRUST_CEIL = 0.90


@dataclass(frozen=True)
class TrustState:
    prior: float
    alpha: float
    beta: float
    trials: int = 0
    hits: int = 0

    @property
    def trust(self) -> float:
        return clamp(self.alpha / (self.alpha + self.beta))


def clamp(x: float, lo: float = TRUST_FLOOR, hi: float = TRUST_CEIL) -> float:
    return max(lo, min(hi, x))


def initial(prior: float) -> TrustState:
    p = clamp(prior)
    return TrustState(prior=p, alpha=p * PRIOR_STRENGTH, beta=(1 - p) * PRIOR_STRENGTH)


def update(s: TrustState, hit: bool, decay: float = DECAY) -> TrustState:
    a0, b0 = s.prior * PRIOR_STRENGTH, (1 - s.prior) * PRIOR_STRENGTH
    a = a0 + decay * (s.alpha - a0) + (1.0 if hit else 0.0)
    b = b0 + decay * (s.beta - b0) + (0.0 if hit else 1.0)
    return TrustState(prior=s.prior, alpha=a, beta=b, trials=s.trials + 1, hits=s.hits + int(hit))


def is_hit(net_return: float, take_profit_hit: bool = False) -> bool:
    return take_profit_hit or net_return > 0
