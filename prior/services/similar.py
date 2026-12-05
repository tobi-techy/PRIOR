"""Nearest settled cases by shared numeric facts. Pure: no clock, no store, no prices invented."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from prior.core.models import Case
from prior.core.time import as_utc, format_utc

SIMILARITY_FLOOR = 0.5


@dataclass(frozen=True)
class Neighbour:
    case: Case
    similarity: float


def is_price(fact: str) -> bool:
    return "price" in fact.lower()


def numeric_facts(facts: dict[str, Any]) -> frozenset[str]:
    """Keys that carry a number. Bools and prices do not count toward similarity."""
    return frozenset(
        key
        for key, value in facts.items()
        if not isinstance(value, bool) and isinstance(value, (int, float)) and not is_price(key)
    )


def shares_fact(case: Case, other: Case) -> bool:
    return bool(numeric_facts(case.snapshot.facts) & numeric_facts(other.snapshot.facts))


def _numbers(facts: dict[str, Any]) -> dict[str, float]:
    return {key: float(facts[key]) for key in numeric_facts(facts)}


def _closeness(left: float, right: float) -> float:
    """1.0 for equal values, 0.0 when one side is zero or the signs differ."""
    scale = abs(left) + abs(right)
    if scale == 0.0:
        return 1.0
    return max(0.0, 1.0 - abs(left - right) / scale)


def similarity(facts: dict[str, Any], other: dict[str, Any]) -> float:
    """Shared non-price numeric facts, each weighted by how close its two values are.

    A fact the two cases share scores `1 - |a - b| / (|a| + |b|)`: 1.0 when the values
    agree, 0.0 when one is zero or the signs differ. Those per-fact scores are summed
    and divided by the union of numeric keys, so a fact only one side carries still
    dilutes the score, and two cases agreeing on every shared value score 1.0 as the
    plain Jaccard overlap did. Zero when either side has no numeric fact.
    """
    left = _numbers(facts)
    right = _numbers(other)
    if not left or not right:
        return 0.0
    shared = left.keys() & right.keys()
    closeness = sum(_closeness(left[key], right[key]) for key in shared)
    return closeness / len(left.keys() | right.keys())


def nearest(
    facts: dict[str, Any],
    cases: tuple[Case, ...],
    *,
    as_of: datetime,
    k: int = 3,
    mint: str | None = None,
    subject_id: str | None = None,
    exclude_ids: tuple[str, ...] = (),
) -> tuple[Neighbour, ...]:
    """Cases knowable at as_of that share enough of facts. Deterministic order."""
    cutoff = as_utc(as_of)
    excluded = set(exclude_ids)
    found: list[Neighbour] = []
    for case in cases:
        if case.id in excluded:
            continue
        if as_utc(case.decided_at) > cutoff or as_utc(case.known_at) > cutoff:
            continue
        outcome = case.outcome
        if outcome is not None and getattr(outcome, "known_at", None) is not None:
            if as_utc(outcome.known_at) > cutoff:
                continue
        if mint is not None and case.instrument.mint == mint:
            continue
        if subject_id is not None and case.subject_id not in (None, subject_id):
            continue
        score = similarity(facts, case.snapshot.facts)
        if score < SIMILARITY_FLOOR:
            continue
        found.append(Neighbour(case=case, similarity=score))
    found.sort(key=lambda item: (-item.similarity, item.case.id))
    return tuple(found[: max(k, 0)])


def summaries(neighbours: tuple[Neighbour, ...]) -> tuple[dict[str, Any], ...]:
    return tuple(_summary(item) for item in neighbours)


def _summary(neighbour: Neighbour) -> dict[str, Any]:
    case = neighbour.case
    outcome = case.outcome
    settled = outcome is not None and getattr(outcome, "status", None) == "settled"
    return {
        "id": case.id,
        "symbol": case.instrument.symbol,
        "label": getattr(outcome, "label", None) if settled else None,
        "pnl_pct": getattr(outcome, "pnl_pct", None) if settled else None,
        "similarity": neighbour.similarity,
        "known_at": format_utc(as_utc(getattr(outcome, "known_at", None) or case.known_at)),
    }
