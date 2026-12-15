"""Nearest settled cases by shared numeric facts. Pure: no clock, no store, no prices invented."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from prior.core.models import LOSS_LABELS, Case
from prior.core.time import as_utc, format_utc

SIMILARITY_FLOOR = 0.5
DEFAULT_K = 3
RECALL_K = 12
SAME_MINT_K = 3
RECENCY_HALFLIFE_DAYS = 30.0


@dataclass(frozen=True)
class Neighbour:
    case: Case
    similarity: float
    same_mint: bool = False
    """True when the case traded this exact token: the closest precedent there is."""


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
    found: dict[str, float] = {}
    for key in numeric_facts(facts):
        try:
            value = float(facts[key])
        except (OverflowError, ValueError):
            continue
        if value == value and value not in (float("inf"), float("-inf")):
            found[key] = value
    return found


def _closeness(left: float, right: float) -> float:
    """1.0 for equal values, 0.0 when one side is zero or the signs differ."""
    scale = abs(left) + abs(right)
    if scale == 0.0:
        return 1.0
    return max(0.0, 1.0 - abs(left - right) / scale)


def similarity(facts: dict[str, Any], other: dict[str, Any], weights: dict[str, float] | None = None) -> float:
    """Shared non-price numeric facts, each weighted by how close its two values are.

    A fact the two cases share scores `1 - |a - b| / (|a| + |b|)`: 1.0 when the values
    agree, 0.0 when one is zero or the signs differ. Those per-fact scores are summed
    and divided by the union of numeric keys, so a fact only one side carries still
    dilutes the score, and two cases agreeing on every shared value score 1.0 as the
    plain Jaccard overlap did. Zero when either side has no numeric fact.

    `weights` (per-fact multipliers, e.g. learned from gate importance) scale both the
    numerator and the denominator, so unweighted callers keep the historical score exactly.
    """
    left = _numbers(facts)
    right = _numbers(other)
    if not left or not right:
        return 0.0
    shared = left.keys() & right.keys()
    if weights:
        closeness = sum(weights.get(key, 1.0) * _closeness(left[key], right[key]) for key in shared)
        union_mass = sum(weights.get(key, 1.0) for key in (left.keys() | right.keys()))
        return closeness / union_mass if union_mass > 0 else 0.0
    closeness = sum(_closeness(left[key], right[key]) for key in shared)
    return closeness / len(left.keys() | right.keys())


def fact_weights(cases: tuple[Case, ...], *, as_of: datetime) -> dict[str, float]:
    """Per-fact weights from how strongly each fact separated losses from wins in settled cases.

    For each numeric non-price fact, the absolute difference between its mean on settled
    losses and settled wins, scaled by the pooled spread, clamped to [0.25, 4]. Facts that
    never separated anything stay at 1.0; with fewer than two settled cases on either side
    every fact is 1.0. Pure function of the settled view — deterministic, no clock reads.
    """
    cutoff = as_utc(as_of)
    losses: dict[str, list[float]] = {}
    wins: dict[str, list[float]] = {}
    for case in cases:
        outcome = case.outcome
        if outcome is None or getattr(outcome, "status", None) != "settled":
            continue
        if as_utc(getattr(outcome, "known_at", case.known_at)) > cutoff:
            continue
        label = getattr(outcome, "label", None)
        # Buckets follow the decision, not the entry: a correct skip (`dump_avoided`,
        # positive excess) and a correct bet_no (`resolved_no`) are wins; a skip that
        # missed a runner (`runner_missed`) is a loss.
        bucket = (
            losses
            if label in ("loss", "rug", "runner_missed")
            else wins
            if label in ("win", "resolved_yes", "resolved_no", "dump_avoided")
            else None
        )
        if bucket is None:
            continue
        for key, value in _numbers(case.snapshot.facts).items():
            bucket.setdefault(key, []).append(value)
    if not losses or not wins:
        return {}
    weights: dict[str, float] = {}
    for key in sorted(set(losses) | set(wins)):
        lo, wi = losses.get(key, []), wins.get(key, [])
        if len(lo) < 2 or len(wi) < 2:
            continue
        mean_lo = sum(lo) / len(lo)
        mean_wi = sum(wi) / len(wi)
        pooled = (sum(abs(v - mean_lo) for v in lo) + sum(abs(v - mean_wi) for v in wi)) / (len(lo) + len(wi))
        scale = pooled if pooled > 0 else (abs(mean_lo) + abs(mean_wi)) / 2.0
        if scale <= 0:
            continue
        separation = abs(mean_lo - mean_wi) / scale
        weights[key] = min(4.0, max(0.25, 1.0 + separation))
    return weights


def _recency(case: Case, cutoff: datetime) -> float:
    """Exponential recency weight, halving every RECENCY_HALFLIFE_DAYS before the cutoff."""
    age_days = max(0.0, (cutoff - as_utc(case.decided_at)).total_seconds() / 86400.0)
    return 0.5 ** (age_days / RECENCY_HALFLIFE_DAYS)


def nearest(
    facts: dict[str, Any],
    cases: tuple[Case, ...],
    *,
    as_of: datetime,
    k: int = DEFAULT_K,
    mint: str | None = None,
    subject_id: str | None = None,
    exclude_ids: tuple[str, ...] = (),
    weights: dict[str, float] | None = None,
    recency: bool = False,
) -> tuple[Neighbour, ...]:
    """Cases knowable at as_of that share enough of facts. Deterministic order.

    With `recency`, ranking is by similarity discounted by a 30-day half-life on
    `decided_at`; the stored `similarity` stays the raw closeness either way. Callers
    that pass no weights and no recency keep the historical ranking byte for byte.
    """
    cutoff = as_utc(as_of)
    excluded = set(exclude_ids)
    found: list[tuple[datetime, Case]] = []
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
        score = similarity(facts, case.snapshot.facts, weights)
        if score < SIMILARITY_FLOOR:
            continue
        found.append(Neighbour(case=case, similarity=score))
    if recency:
        found.sort(key=lambda item: (-(item.similarity * _recency(item.case, cutoff)), -item.similarity, item.case.id))
    else:
        found.sort(key=lambda item: (-item.similarity, item.case.id))
    return tuple(found[: max(k, 0)])


def same_mint_cases(
    facts: dict[str, Any],
    cases: tuple[Case, ...],
    *,
    mint: str | None,
    as_of: datetime,
    subject_id: str | None = None,
    exclude_ids: tuple[str, ...] = (),
    weights: dict[str, float] | None = None,
    k: int = SAME_MINT_K,
    window: int = RECALL_K,
) -> tuple[Neighbour, ...]:
    """What this exact token did to this agent before, which the lookalike search cannot see.

    `nearest` drops same-mint cases so a case cannot cite itself, and that also hides the
    store's closest precedent. A settled case on the same mint is that precedent at full
    similarity — the token rugged us or it did not — while an open one is only cited when
    the facts themselves match, since it has no outcome to learn from yet. Scoring the
    whole mint would cost the check-in budget, so only the newest `window` cases knowable
    at as_of are considered.
    """

    if mint is None or k <= 0:
        return ()
    cutoff = as_utc(as_of)
    newest: list[tuple[datetime, Case]] = []
    for case in cases:
        if case.instrument.mint != mint or case.id in exclude_ids:
            continue
        if subject_id is not None and case.subject_id not in (None, subject_id):
            continue
        outcome = case.outcome
        known_at = as_utc(getattr(outcome, "known_at", None) or case.known_at)
        if known_at > cutoff or as_utc(case.decided_at) > cutoff:
            continue
        if len(newest) == window and known_at <= newest[-1][0]:
            continue
        newest.append((known_at, case))
        newest.sort(key=lambda item: item[0], reverse=True)
        del newest[window:]
    found: list[Neighbour] = []
    for _, case in newest:
        if getattr(case.outcome, "status", None) == "settled":
            found.append(Neighbour(case=case, similarity=1.0, same_mint=True))
            continue
        score = similarity(facts, case.snapshot.facts, weights)
        if score >= SIMILARITY_FLOOR:
            found.append(Neighbour(case=case, similarity=score, same_mint=True))
    found.sort(key=lambda item: (-(item.similarity * _recency(item.case, cutoff)), -item.similarity, item.case.id))
    return tuple(found[:k])


def summaries(neighbours: tuple[Neighbour, ...]) -> tuple[dict[str, Any], ...]:
    return tuple(_summary(item) for item in neighbours)


def _summary(neighbour: Neighbour) -> dict[str, Any]:
    case = neighbour.case
    outcome = case.outcome
    settled = outcome is not None and getattr(outcome, "status", None) == "settled"
    attribution = getattr(outcome, "attribution", None) if settled else None
    return {
        "id": case.id,
        "symbol": case.instrument.symbol,
        "label": getattr(outcome, "label", None) if settled else None,
        "pnl_pct": getattr(outcome, "pnl_pct", None) if settled else None,
        "similarity": neighbour.similarity,
        "known_at": format_utc(as_utc(getattr(outcome, "known_at", None) or case.known_at)),
        "excess_pct": getattr(attribution, "excess_return_pct", None) if attribution is not None else None,
        "decision_quality": getattr(attribution, "decision_quality", None) if attribution is not None else None,
        "decided_at": format_utc(as_utc(case.decided_at)),
    }
