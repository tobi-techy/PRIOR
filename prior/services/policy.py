"""The decision layer. Deterministic given (context, retrieved memory): no clock, no LLM."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from prior.core.conditions import matches
from prior.core.models import LOSS_LABELS, Case, RuleVersion
from prior.core.time import as_utc
from prior.services.gate_stats import BLANKET_FRACTION
from prior.services.similar import Neighbour

DecisionHint = Literal["skip", "size_down", "proceed"]
SKIP: DecisionHint = "skip"
SIZE_DOWN: DecisionHint = "size_down"
PROCEED: DecisionHint = "proceed"


def excess(case: Case) -> float | None:
    attribution = getattr(getattr(case, "outcome", None), "attribution", None)
    if attribution is None:
        return None
    return attribution.excess_return_pct


def decide(
    facts: dict[str, Any],
    *,
    rules: tuple[RuleVersion, ...],
    neighbours: tuple[Neighbour, ...],
    cutoff: datetime,
) -> tuple[DecisionHint, float | None]:
    """Skip beats size down beats proceed. A book of losses is skip evidence.

    A single losing lookalike is not: with three neighbours retrieved, one loss
    beside two prices that went the other way says the situation is mixed, and
    refusing on it costs the trades it wins. The neighbour layer refuses only
    when losses are at the blanket share of the settled neighbours it can price,
    and never on fewer than two of them.

    A playbook that prefers taking in this situation overrides the neighbour
    evidence, because its cases are the ones where a lookalike settled at a loss
    and the decision still paid. It never overrides an explicit skip rule: a
    rule names a situation a human or the learner refused, and what a playbook
    learned from the winners of an earlier book cannot revoke that.
    """

    clock = as_utc(cutoff)
    multiplier: float | None = None
    preferred = False
    provisional_skip = False
    for rule in rules:
        if not _usable(rule, clock) or not matches(rule.condition, facts, clock):
            continue
        if rule.effect.type == "skip":
            if getattr(rule, "tier", "validated") == "provisional" or regime_mismatched(rule, facts):
                provisional_skip = True
                continue
            return SKIP, None
        if rule.effect.type == "prefer":
            preferred = True
        if rule.effect.type == "size_multiplier" and rule.effect.value is not None:
            value = min(max(float(rule.effect.value), 0.0), 1.0)
            multiplier = value if multiplier is None else min(multiplier, value)
    if not preferred and _lost(neighbours, clock):
        return SKIP, None
    if multiplier is not None and multiplier < 1.0:
        if provisional_skip:
            return SIZE_DOWN, min(multiplier, 0.5)
        return SIZE_DOWN, multiplier
    if provisional_skip:
        # A provisional or regime-mismatched skip is evidence, not a refusal: halve the
        # size and let the caller see the matched rule in the evidence payload.
        return SIZE_DOWN, 0.5
    return PROCEED, None


def _lost(neighbours: tuple[Neighbour, ...], clock: datetime) -> bool:
    """Settled neighbours that lost money, a rug counting without a measured excess.

    A rug is settled at zero: the exit is gone, so the trade lost what it put in even
    when the benchmark makes an excess percentage unavailable.
    """
    settled = 0
    losses = 0
    for neighbour in neighbours:
        outcome = neighbour.case.outcome
        if outcome is None or getattr(outcome, "status", None) != "settled":
            continue
        if as_utc(getattr(outcome, "known_at")) > clock:
            continue
        label = getattr(outcome, "label", None)
        if label in LOSS_LABELS and neighbour.same_mint:
            # This exact token already took the money: one precedent is the whole lesson,
            # so it does not wait for the settled-neighbour quorum lookalikes need.
            return True
        measured = excess(neighbour.case)
        if measured is None and label != "rug":
            continue
        settled += 1
        if label in LOSS_LABELS and (label == "rug" or (measured or 0.0) < 0):
            losses += 1
    if settled < 2:
        return False
    return losses / settled >= BLANKET_FRACTION


def _usable(rule: RuleVersion, clock: datetime) -> bool:
    if rule.status != "current" or rule.known_at > clock or rule.valid_from > clock:
        return False
    if rule.valid_to is not None and not clock < rule.valid_to:
        return False
    if getattr(rule, "expires_at", None) is not None and clock >= rule.expires_at:
        return False
    # review_at is a surfacing prompt for a human, not a hard stop: the rule keeps
    # working until expires_at retires it, so the 90d expiry branch can fire.
    return True


def regime_mismatched(rule: RuleVersion, facts: dict[str, Any]) -> bool:
    """True when the rule was learned under regimes the current facts do not carry.

    A rule with no regime tags matches every regime (historical behaviour). A tagged
    rule is mismatched only when the current facts carry regime tags and none of
    them are the rule's: facts with no `regime_tags` at all describe an unknown
    regime, not a different one, so they cannot demote the rule. Malformed current
    tags (non-string entries) still mismatch, since a present-but-unreadable
    regime is a regime we cannot claim to match.
    """
    tags = getattr(rule, "regime_tags", ()) or ()
    if not tags:
        return False
    current = facts.get("regime_tags")
    if current is None or (isinstance(current, (list, tuple)) and not current):
        return False
    if not isinstance(current, (list, tuple)):
        return True
    if any(not isinstance(item, str) for item in current):
        return True
    wanted = {tag for tag in tags if isinstance(tag, str)}
    return not (wanted & set(current))
