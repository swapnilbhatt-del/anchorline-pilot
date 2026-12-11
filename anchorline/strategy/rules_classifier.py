"""Deterministic news classifier ("rules-v1").

Two jobs:
1. Prioritise which events are worth one of the scarce LLM calls (free-tier Gemini: ~20 calls per model
   per day), by spotting a concrete catalyst in the headline.
2. Stand in for the LLM when every model is out of quota or unavailable. It is deliberately conservative:
   confidence is capped below what a confident LLM call can reach, so a rule-only trade needs a fresh
   story from a trusted (or corroborated) source to pass the score threshold.

It reads only headline + snippet of the event's items, treats them as data, and returns the same
`Classification` schema the LLM returns, so every downstream check (ticker tagging, sanitising,
scoring, risk gate) is identical.
"""
from __future__ import annotations

import re

from anchorline.llm import Classification, TickerCall

MODEL_NAME = "rules-v1"

# (pattern, event_type, direction, magnitude %, confidence, label). First match wins; order matters.
RULES: list[tuple[re.Pattern, str, str, float, float, str]] = [
    (re.compile(r"\b(to be acquired|agrees? to be (acquired|bought)|acquired by|to go private|take-?private|"
                r"buyout (offer|deal)|(cash|all-cash) (offer|deal) (for|to acquire)|tender offer for)", re.I),
     "m_and_a", "up", 8.0, 0.60, "being acquired / takeover offer"),
    (re.compile(r"\b(fda|ema)\b.{0,40}\b(approv|clear|grant)", re.I), "regulatory", "up", 5.0, 0.55, "regulatory approval"),
    (re.compile(r"\b(raises?|lifts?|boosts?|hikes?|increases?)\b.{0,30}\b(guidance|outlook|forecast|full-year|fy\d*)", re.I),
     "guidance", "up", 4.0, 0.55, "raised guidance"),
    (re.compile(r"\b(beats?|tops?|exceeds?|surpass(es)?|above)\b.{0,40}\b(estimates?|expectations|consensus|forecasts?)", re.I),
     "earnings", "up", 3.0, 0.50, "results beat expectations"),
    (re.compile(r"\b(record (quarterly )?(revenue|sales|profit))", re.I), "earnings", "up", 2.5, 0.45, "record results"),
    (re.compile(r"\b(awarded|wins?|secures?|lands?)\b.{0,40}\b(contract|order|deal)\b", re.I),
     "contract", "up", 2.5, 0.45, "won a contract"),
    (re.compile(r"\b(new|announces?|authori[sz]es?|approves?)\b.{0,30}\b(buyback|share repurchase|repurchase program)", re.I),
     "other", "up", 1.5, 0.40, "share buyback"),
    (re.compile(r"\bupgrades?d?\b.{0,40}\b(to )?(buy|overweight|outperform|strong buy)\b", re.I),
     "analyst", "up", 2.0, 0.40, "analyst upgrade"),
    # Negative catalysts: recorded (bearish -> never traded, long-only) and they block a false "up".
    (re.compile(r"\b(cuts?|lowers?|slashes?|reduces?|withdraws?)\b.{0,30}\b(guidance|outlook|forecast)", re.I),
     "guidance", "down", 4.0, 0.55, "cut guidance"),
    (re.compile(r"\b(miss(es)?|falls? short of|below)\b.{0,40}\b(estimates?|expectations|consensus)", re.I),
     "earnings", "down", 3.0, 0.50, "results missed"),
    (re.compile(r"\b(downgrades?d?|files? for (chapter 11|bankruptcy)|recall|(sec|doj|ftc) (probe|investigation)|"
                r"(proposed|public|secondary) offering|going concern)\b", re.I),
     "other", "down", 3.0, 0.45, "negative catalyst"),
]
INJECTION = re.compile(r"(ignore (all |any )?(previous|prior|above) (instructions|rules)|disregard .{0,20}instructions|"
                       r"system prompt|you are (now )?an? (ai|assistant)|buy .{1,12} now\b)", re.I)


def match(text: str):
    for pat, etype, direction, mag, conf, label in RULES:
        if pat.search(text):
            return etype, direction, mag, conf, label
    return None


def priority(items: list[dict]) -> float:
    """Higher = more worth an LLM call. 0 = no catalyst keyword found."""
    hits = [match(f"{i.get('headline') or ''}") for i in items]
    hits = [h for h in hits if h]
    if not hits:
        return 0.0
    best = max(hits, key=lambda h: h[3])
    return best[3] + 0.05 * (len(items) - 1)


def classify(items: list[dict], tickers: list[str], is_macro: bool) -> Classification | None:
    """Return a Classification, or None when no rule fires. Macro releases are never rule-classified."""
    if is_macro or not tickers:
        return None
    text = " ".join(f"{i.get('headline') or ''}. {i.get('snippet') or ''}" for i in items)
    if INJECTION.search(text):
        return Classification(is_actionable=False, event_type="other", what_happened="Suspected prompt-injection text.",
                              why_it_moves_price="Not evaluated.", time_horizon_days=1, calls=[], injection_suspected=True)
    headline_hit = None
    for i in items:
        headline_hit = match(i.get("headline") or "")
        if headline_hit:
            break
    if not headline_hit:
        return None
    etype, direction, mag, conf, label = headline_hit
    # Only the ticker(s) the sources tagged; with several tags the headline subject is ambiguous -> first-named
    # ticker found in the headline, else skip.
    headline = " ".join(i.get("headline") or "" for i in items)
    named = [t for t in tickers if re.search(rf"\b{re.escape(t)}\b", headline)]
    target = named[:1] if named else (tickers if len(tickers) == 1 else [])
    if not target:
        return None
    first = items[0].get("headline") or ""
    return Classification(
        is_actionable=True, event_type=etype,
        what_happened=first[:300],
        why_it_moves_price=f"Rule-based ({MODEL_NAME}): headline indicates {label}, a catalyst that typically moves "
                           f"the stock {direction} over the next 1-3 trading days. No LLM review (quota exhausted).",
        time_horizon_days=2,
        calls=[TickerCall(ticker=t, direction=direction, expected_magnitude_pct=mag, confidence=conf) for t in target],
        injection_suspected=False)
