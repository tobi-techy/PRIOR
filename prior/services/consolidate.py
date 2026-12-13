"""Propose rule versions from settled cases. Promotion is a separate write.

A proposal's condition is built from a fact the evidence shares. It is never
`price_usd > 0`, which matches every token. A condition that matches every
priced token cannot be promoted.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from prior.core.conditions import matches
from prior.core.models import Case, RuleEffect, RuleScreen, RuleVersion
from prior.core.time import as_utc
from prior.services.gate_stats import (
    BRIER_EDGE,
    FDR_Q,
    MIN_EVIDENCE,
    SKIPPED,
    TAKEN,
    Gate,
    Screen,
    benjamini_hochberg_q,
    fired_by,
)
from prior.store.ports import CaseStore

__all__ = (
    "FDR_Q",
    "MIN_EVIDENCE",
    "ConsolidationResult",
    "benjamini_hochberg_q",
    "consolidate",
    "promotable",
)

_PRICE_ORDINARY = (0.01, 0.5, 1.0, 100.0)
_FACT_ORDINARY = (0, 1, 10, 40, 70, 100)
_UNDER = "under"
_OVER = "over"
Draft = Callable[[dict[str, Any], tuple[Case, ...]], str]


@dataclass(frozen=True)
class _Hypothesis:
    """One condition the derivation built, and the side of the book it claims.

    `under` claims a skip: the cases it fires lost money. `over` claims a take:
    the cases it fires made money and the playbook says the position is worth
    preferring when the condition holds.
    """

    condition: dict[str, Any]
    side: str


@dataclass(frozen=True)
class ConsolidationResult:
    """What a run searched, and what survived the correction.

    `candidates_tried` counts every candidate the gate saw, a loosening
    included. `family` counts the discovery candidates alone, the family
    Benjamini-Hochberg prices: a report reads it as how many conditions the
    search paid for, which is what makes the run's one surviving condition
    mean something.
    """

    considered: tuple[Case, ...]
    proposed: tuple[RuleVersion, ...]
    known_at: datetime
    candidates_tried: int
    family: int = 0
    screened: tuple[Screen, ...] = ()


def promotable(condition: dict[str, Any], as_of: datetime) -> bool:
    """False when every ordinary value of a cited fact matches.

    no_price_usd >= 0 is the same bug as price_usd > 0: any normal market
    that simply has the fact is skipped.
    """

    cited = _cited_facts(condition)
    if not cited:
        return False
    for fact in cited:
        ordinary = _PRICE_ORDINARY if _is_price(fact) else _FACT_ORDINARY
        if all(matches(condition, {fact: value}, as_of) for value in ordinary):
            return False
    priced = ({"price_usd": price} for price in _PRICE_ORDINARY)
    return not all(matches(condition, facts, as_of) for facts in priced)


def consolidate(
    store: CaseStore,
    *,
    now: datetime,
    agent_id: str,
    min_evidence: int = MIN_EVIDENCE,
    draft: Draft | None = None,
) -> ConsolidationResult:
    clock = as_utc(now)
    writer = draft or _draft
    considered = tuple(
        case
        for case in store.cases(clock)
        if case.agent_id == agent_id
        and case.outcome is not None
        and getattr(case.outcome, "status", None) == "settled"
        and getattr(case.outcome, "attribution", None) is not None
    )
    proposed: list[RuleVersion] = []
    gate = Gate(considered, now=clock, min_evidence=min_evidence)
    under = tuple(case for case in gate.train if _lost_money(case))
    over = tuple(case for case in gate.train if _made_money(case))
    family = 0
    for hypothesis in _conditions(
        under if len(under) >= min_evidence else (),
        over if len(over) >= min_evidence else (),
        considered,
        min_evidence=min_evidence,
    ):
        if not promotable(hypothesis.condition, clock):
            continue
        side = under if hypothesis.side == _UNDER else over
        evidence = tuple(
            case
            for case in side
            if matches(hypothesis.condition, case.snapshot.facts, case.decided_at)
        )
        statistic = SKIPPED if hypothesis.side == _UNDER else TAKEN
        if statistic == SKIPPED and evidence and all(c.kind == "prediction" for c in evidence):
            from prior.services.gate_stats import _brier_value as _bv, skipped_excess as _se
            if all((_se(c) or 0.0) == 0.0 for c in evidence) and any(_bv(c) is not None for c in evidence):
                statistic = BRIER_EDGE
        family += 1
        gate.consider(
            hypothesis.condition,
            text=writer(hypothesis.condition, evidence)
            if draft is not None
            else _draft(hypothesis.condition, evidence, statistic),
            evidence=evidence,
            handle=_handle(hypothesis.condition, playbook=statistic == TAKEN),
            statistic=statistic,
        )
    for rule in store.rule_versions(clock):
        if rule.agent_id != agent_id or rule.status != "current" or rule.effect.type != "skip":
            continue
        loosened = _too_cautious(rule, gate.train, clock)
        if loosened is None or not promotable(loosened, clock):
            continue
        fired_set = tuple(case for case in fired_by(rule, gate.train) if case.action == "skip")
        evidence = tuple(case for case in fired_set if _would_have_won(case))
        if not evidence:
            continue
        gate.consider(
            loosened,
            text=writer(loosened, evidence),
            evidence=evidence,
            handle=f"{rule.handle}-loose",
            fired=fired_set,
            undoings=len(evidence),
            family=False,
        )
    for screen in gate.accepted():
        proposed.append(_write(store, screen, clock, agent_id))
    # Provisional screens are written too (tier + review/expiry pinned in _write):
    # they surface as size_down evidence in the live policy, not as hard skips.
    for screen in gate.provisional():
        proposed.append(_write(store, screen, clock, agent_id))
    return ConsolidationResult(
        considered=considered,
        proposed=tuple(proposed),
        known_at=clock,
        candidates_tried=gate.candidates_tried,
        family=family,
        screened=gate.screened(),
    )


def _condition_key(condition: dict[str, Any], kind: str) -> tuple[Any, ...]:
    leaves = tuple(sorted(
        (str(leaf.get("fact")), str(leaf.get("op")), repr(leaf.get("value")))
        for leaf in _cited_leaves(condition)
    ))
    return (kind, leaves)


def _cited_leaves(condition: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    found: list[dict[str, Any]] = []
    def walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        if "fact" in node:
            found.append(node)
        for key in ("all", "any"):
            parts = node.get(key)
            if isinstance(parts, list):
                for part in parts:
                    walk(part)
        if isinstance(node.get("not"), dict):
            walk(node["not"])
    walk(condition)
    return tuple(found)


def _regime_tags(evidence: tuple[Case, ...]) -> tuple[str, ...]:
    """Regime tags every evidence case carried — the intersection, not the union.

    A tag that only some of the evidence cases stood in is not the regime the
    rule was learned under, and tagging the rule with it would soften the rule
    (via `policy.regime_mismatched`) on facts it genuinely covers. Only tags
    present on every evidence case describe the rule; a case with no regime
    facts contributes no tags, so the intersection is empty and the rule is
    regime-agnostic, exactly as a rule learned from untagged cases was.
    """

    if not evidence:
        return ()
    common: set[str] | None = None
    for case in evidence:
        facts = case.snapshot.facts
        carried = facts.get("regime_tags")
        if isinstance(carried, (list, tuple)):
            tags = {tag for tag in carried if isinstance(tag, str)}
        else:
            tags = {
                name[7:]
                for name, value in facts.items()
                if name.startswith("regime_") and (value is True or value == 1)
            }
        common = tags if common is None else common & tags
        if not common:
            break
    return tuple(sorted(common or ()))


def _write(store: CaseStore, screen: Screen, clock: datetime, agent_id: str) -> RuleVersion:
    evidence = tuple(case.id for case in screen.evidence)
    tier = getattr(screen, "tier", "validated")
    provisional = tier == "provisional"
    takes = screen.statistic == TAKEN
    version = RuleVersion(
        id=f"rv_{screen.handle}_{clock.strftime('%Y%m%dT%H%M%S%f')}",
        rule_id=f"playbook_{screen.handle}" if takes else f"rule_{screen.handle}",
        handle=screen.handle,
        agent_id=agent_id,
        kind="playbook" if takes else "rule",
        condition=screen.condition,
        effect=RuleEffect(type="prefer") if takes else RuleEffect(type="skip"),
        text=screen.text,
        evidence=evidence,
        valid_from=clock,
        known_at=clock,
        status="proposed",
        inputs=evidence,
        synthetic=all(case.synthetic for case in screen.evidence),
        screen=RuleScreen.of(screen),
        tier=tier,  # type: ignore[arg-type]
        review_at=clock + timedelta(days=30) if provisional else None,
        expires_at=clock + timedelta(days=90) if provisional else None,
        regime_tags=_regime_tags(screen.evidence),
        inputs_versions=tuple(
            f"{case.id}#{getattr(case.outcome, 'version', 1)}" for case in screen.evidence
        ),
    )
    store.record_rule(version)
    return version


def _conditions(
    under: tuple[Case, ...],
    over: tuple[Case, ...],
    considered: tuple[Case, ...],
    *,
    min_evidence: int = MIN_EVIDENCE,
) -> tuple[_Hypothesis, ...]:
    """Every condition the derivation evaluates, from both sides of the book.

    The loser threshold is the condition this module has always built: one per
    numeric fact every losing case answers, at the tightest value that still
    covers them all. That covers the losses, which is why it also fires the
    whole book whenever the losses are the book.

    A second condition per fact comes from the other side. A take-side playbook
    needs a band of the book the winners own, so the derivation cuts the fact at
    the midpoint between adjacent values the tuning book holds and keeps the cut
    whose fired cases are most the winners'. Every threshold is read off case
    facts; none is hand-seeded. When no cut fires a majority of winners - the
    usual shape of a fact the winners do not separate on - the second condition
    is the narrowest cut the losers do own instead, which is what rescues a fact
    whose whole-book skip the blanket guard would refuse.

    A boundary is priced only if it would clear the evidence floor on its own
    side, so the family counts hypotheses that could become a proposal rather
    than every cut a threshold grid offers. Two conditions that fire the same
    cases are one hypothesis: only the first is registered. Every count here is
    a match count, over the tuning window for the side a candidate claims and
    over every considered case for the share the blanket guard measures.
    """

    tuning = under + over
    if not tuning:
        return ()
    sides = {case.id: True for case in under} | {case.id: False for case in over}
    hypotheses: list[_Hypothesis] = []
    fired_sets: set[frozenset[str]] = set()

    def register(condition: dict[str, Any], side: str) -> None:
        fired = frozenset(
            case.id
            for case in considered
            if matches(condition, case.snapshot.facts, case.decided_at)
        )
        if not fired or fired in fired_sets:
            return
        fired_sets.add(fired)
        hypotheses.append(_Hypothesis(condition=condition, side=side))

    for fact in _numeric_facts(tuning, min_evidence=min_evidence):
        levels: dict[float, tuple[int, int]] = {}
        for case in tuning:
            value = _number(case.snapshot.facts.get(fact))
            if value is None:
                continue
            losers, winners = levels.get(value, (0, 0))
            levels[value] = (losers + 1, winners) if sides.get(case.id) else (losers, winners + 1)
        ordered = sorted(levels)
        losing = [value for value in ordered if levels[value][0]]
        if losing:
            register({"all": [{"fact": fact, "op": ">=", "value": min(losing)}]}, _UNDER)
        cut = _best_cut(levels, ordered, side=_OVER, min_evidence=min_evidence)
        if cut is not None:
            register({"all": [{"fact": fact, "op": cut[1], "value": cut[0]}]}, _OVER)
            continue
        cut = _best_cut(levels, ordered, side=_UNDER, min_evidence=min_evidence)
        if cut is not None:
            register({"all": [{"fact": fact, "op": cut[1], "value": cut[0]}]}, _UNDER)
    _bool_candidates(tuning, considered, sides, register, fired_sets, min_evidence)
    _conjunctions(tuning, considered, sides, hypotheses, fired_sets, register, min_evidence)
    return tuple(hypotheses)


def _best_cut(
    levels: dict[float, tuple[int, int]],
    ordered: list[float],
    *,
    side: str,
    min_evidence: int,
) -> tuple[float, str] | None:
    """The adjacent-value midpoint whose fired cases most belong to `side`.

    A `>=` cut at the midpoint of two adjacent values fires every case above the
    lower one, and a `<=` cut fires every case at or below it, so both cut
    shapes are scored: whichever leaves the highest share of one side fires
    most. The winner must fire at least `min_evidence` cases of its own side and
    a strict majority of the fired cases, or the fact does not separate and the
    cut is no hypothesis. Ties go to the higher count and then to the lower
    threshold, so the choice is the same on every tick.
    """

    if len(ordered) < 2:
        return None
    index = 0 if side == _UNDER else 1
    best: tuple[tuple[int, int, float], float, str] | None = None
    for position in range(len(ordered) - 1):
        threshold = (ordered[position] + ordered[position + 1]) / 2.0
        for op, fired in ((">=", ordered[position + 1 :]), ("<=", ordered[: position + 1])):
            counts = [sum(levels[value][index] for value in fired) for index in (0, 1)]
            dominant, other = counts[0], counts[1]
            if side == _OVER:
                dominant, other = other, dominant
            if dominant < min_evidence or dominant <= other:
                continue
            score = (dominant - other, dominant, -threshold)
            if best is None or score > best[0]:
                best = (score, threshold, op)
    if best is None:
        return None
    return best[1], best[2]


def _numeric_facts(book: tuple[Case, ...], min_evidence: int = MIN_EVIDENCE) -> tuple[str, ...]:
    """Facts answered with a number by at least 80% of the tuning book (and >= min_evidence cases).

    On a fully-covered book this is exactly the historical intersection. Cases missing the
    fact simply do not match the leaf, so no case is fabricated into evidence.
    """

    if not book:
        return ()
    names: set[str] = set()
    for case in book:
        names |= set(case.snapshot.facts)
    floor = max(min_evidence, int(0.8 * len(book) + 0.999))
    found = []
    for name in names:
        count = sum(1 for case in book if _number(case.snapshot.facts.get(name)) is not None)
        if count >= floor:
            found.append(name)
    return tuple(sorted(found))


def _bool_candidates(tuning, considered, sides, register, fired_sets, min_evidence) -> None:
    """Bool/regime facts (`regime_low_liquidity == true`) whose fired set is majority one side.

    Only registered when fired cases reach min_evidence over `considered` and a strict
    majority belong to one side and the fired set is new (register dedupes). On books
    with no bool/regime facts this adds nothing, preserving historical families.
    """

    names: set[str] = set()
    for case in tuning:
        for name, value in case.snapshot.facts.items():
            if isinstance(value, bool) or name.startswith("regime_"):
                names.add(name)
    for name in sorted(names):
        for wanted, op in ((True, "=="), (False, "==")):
            fired = [c for c in considered if c.snapshot.facts.get(name) is wanted or c.snapshot.facts.get(name) == wanted]
            tuning_fired = [c for c in fired if c.id in sides]
            if len(tuning_fired) < min_evidence:
                continue
            under_n = sum(1 for c in tuning_fired if sides.get(c.id))
            over_n = len(tuning_fired) - under_n
            if max(under_n, over_n) <= min(under_n, over_n):
                continue
            fired_ids = frozenset(c.id for c in fired)
            # Skip a bool/regime cut that is 80% contained in an already-registered
            # numeric cut: regime tags are derived from those same numbers, so such
            # a candidate restates a hypothesis rather than adding one.
            if any(len(fired_ids & existing) >= 0.8 * min(len(fired_ids), len(existing)) for existing in fired_sets):
                continue
            side = _UNDER if under_n > over_n else _OVER
            truthy = name.startswith("regime_") or isinstance(fired[0].snapshot.facts.get(name), bool)
            value: Any = wanted if truthy else wanted
            register({"all": [{"fact": name, "op": op, "value": value}]}, side)


def _conjunctions(tuning, considered, sides, hypotheses, fired_sets, register, min_evidence) -> None:
    """Depth-2 `all` of two registered single-fact leaves, only when strictly purer.

    A conjunction is registered only if its fired set is a strict subset of at least
    one parent's and its majority side share strictly exceeds both parents' shares,
    so existing single-leaf families (and their exact counts) are untouched when no
    strictly-purer conjunction exists.
    """

    def share(ids: frozenset) -> tuple[str, float, int]:
        # Majority is counted over tuning cases only: held-out/unclassified cases in
        # `considered` must not be counted as winners of the side they subtract to.
        # The third element is the claimed side's own count, which the gate's
        # evidence floor is measured against.
        under_n = sum(1 for i in ids if sides.get(i) is True)
        over_n = sum(1 for i in ids if sides.get(i) is False)
        if under_n + over_n == 0:
            return ("", 0.0, 0)
        share_under = under_n / (under_n + over_n)
        if share_under >= 0.5:
            return (_UNDER, share_under, under_n)
        return (_OVER, 1.0 - share_under, over_n)

    singles = list(hypotheses)
    leaves: list[tuple[dict, str, frozenset]] = []
    for hyp in singles:
        leaf = _leaf(hyp.condition)
        if leaf is None:
            continue
        fired = frozenset(c.id for c in considered if matches(hyp.condition, c.snapshot.facts, c.decided_at))
        leaves.append((leaf, hyp.side, fired))
    for i in range(len(leaves)):
        for j in range(i + 1, len(leaves)):
            leaf_a, _, fired_a = leaves[i]
            leaf_b, _, fired_b = leaves[j]
            if leaf_a.get("fact") == leaf_b.get("fact"):
                continue
            both = fired_a & fired_b
            if len(both) < min_evidence or both in fired_sets or not both:
                continue
            if both == fired_a or both == fired_b:
                continue
            side_both, share_both, claimed_both = share(both)
            _, share_a, _ = share(fired_a)
            _, share_b, _ = share(fired_b)
            if not share_both > max(share_a, share_b):
                continue
            # Evidence-qualified on its claimed side (the floor the gate measures):
            # both parents are supersets of the intersection on that side, so a
            # parent-count floor would discard every conjunction that could pass.
            # Admission rests on the intersection being strictly purer than either
            # parent (above) with enough of its own side to be priced honestly.
            if claimed_both < min_evidence:
                continue
            register({"all": [dict(leaf_a), dict(leaf_b)]}, side_both)


def _handle(condition: dict[str, Any], *, playbook: bool = False) -> str:
    """A rule handle naming the condition, so a run's id says what it searched.

    A skip rule carries an `R-` prefix and a take-side playbook a `P-`, so a
    report can tell which side of the book a proposal came from by its handle
    alone.
    """

    leaf = _leaf(condition) or {}
    fact = str(leaf.get("fact"))
    op = {"<=": "le", ">=": "ge", "==": "eq", "!=": "ne", "<": "lt", ">": "gt"}.get(str(leaf.get("op")), "op")
    value = leaf.get("value")
    shown = f"{value:.6g}" if isinstance(value, (int, float)) and not isinstance(value, bool) else str(value)
    slug = "".join(character if character.isalnum() or character in "._-" else "_" for character in f"{fact}-{op}-{shown}")
    return f"{'P' if playbook else 'R'}-{slug}"


def _would_have_won(case: Case) -> bool:
    """True when the trade a rule refused would have beaten the benchmark.

    A skip is scored as holding nothing, so its excess is the negative of the
    benchmark's own return: a negative excess is a trade that would have won.
    The label said the same thing only at its 2x and half-entry thresholds, which
    a refusal between them never reached.
    """

    excess = _excess(case)
    return excess is not None and excess < 0


def _refused_by(rule: RuleVersion, case: Case) -> bool:
    """True when this rule is the refuser the skip recorded, or the one it matched.

    A store written before the blame was kept carries no refuser, so the retrieval
    log is the fallback: the same match test the recall made at decision time.
    """

    attribution = getattr(case.outcome, "attribution", None)
    refused_by = getattr(attribution, "refused_by", None) if attribution is not None else None
    if refused_by is not None:
        return refused_by in {f"rule:{rule.handle}", f"rule:{rule.id}"}
    return case.recalled is not None and any(
        item.id == rule.id and item.matched for item in case.recalled.retrieved
    )


def _too_cautious(rule: RuleVersion, cases: tuple[Case, ...], clock: datetime) -> dict[str, Any] | None:
    missed = saved = 0
    for case in cases:
        if case.action != "skip" or not _refused_by(rule, case):
            continue
        excess = _excess(case)
        if excess is None:
            continue
        if excess < 0:
            missed += 1
        else:
            saved += 1
    if missed <= saved:
        return None
    leaf = _leaf(rule.condition)
    if leaf is None or not isinstance(leaf.get("value"), (int, float)):
        return None
    loosened = dict(leaf)
    loosened["value"] = float(leaf["value"]) * 1.25
    condition = {"all": [loosened]}
    if matches(condition, {}, clock):
        return None
    return condition


def _is_price(fact: str) -> bool:
    return "price" in fact.lower()


def _cited_facts(condition: dict[str, Any]) -> tuple[str, ...]:
    found: list[str] = []

    def walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        fact = node.get("fact")
        if isinstance(fact, str):
            found.append(fact)
        for key in ("all", "any"):
            parts = node.get(key)
            if isinstance(parts, list):
                for part in parts:
                    walk(part)
        if isinstance(node.get("not"), dict):
            walk(node["not"])

    walk(condition)
    return tuple(dict.fromkeys(found))


def _leaf(condition: dict[str, Any]) -> dict[str, Any] | None:
    parts = condition.get("all")
    if isinstance(parts, list) and parts and isinstance(parts[0], dict) and "fact" in parts[0]:
        return dict(parts[0])
    if "fact" in condition:
        return dict(condition)
    return None


def _draft(condition: dict[str, Any], cases: tuple[Case, ...], statistic: str = SKIPPED) -> str:
    leaf = _leaf(condition) or {}
    claim = "playbook" if statistic == TAKEN else "skip"
    return (
        f"Proposed {claim} when {leaf.get('fact')} {leaf.get('op')} {leaf.get('value')}. "
        f"Evidence: {len(cases)} settled cases. Not promoted."
    )


def _label(case: Case) -> str | None:
    outcome = case.outcome
    if outcome is None or getattr(outcome, "status", None) == "pending":
        return None
    return getattr(outcome, "label", None)


def _excess(case: Case) -> float | None:
    attribution = getattr(case.outcome, "attribution", None)
    if attribution is None:
        return None
    return attribution.excess_return_pct


def _lost_money(case: Case) -> bool:
    """True when the decision a settled case recorded lost money.

    Evidence is the realized return, not the excess. A favourite bet is priced
    at the benchmark's own price, so its excess is zero by construction, win or
    lose, and an excess filter hides every prediction case from proposal. The
    gate screens each candidate on what a skip in its fired cases would have
    earned, so admitting a case here can only add a hypothesis, never promote
    one. A skip is not a decision that lost: it takes no position, and its
    decision return is a counterfactual.
    """

    if case.action == "skip":
        return False
    attribution = getattr(case.outcome, "attribution", None)
    if attribution is None:
        return False
    realized = attribution.decision_return_pct
    return realized is not None and realized < 0


def _made_money(case: Case) -> bool:
    """True when the decision a settled case recorded made money.

    The mirror of `_lost_money`, on the same number, so the take side of the
    book is the cases a skip hypothesis would have to explain away. It reads the
    realized return and never the excess, because a favourite bet is priced at
    the benchmark and carries no excess either way.
    """

    if case.action == "skip":
        return False
    attribution = getattr(case.outcome, "attribution", None)
    if attribution is None:
        return False
    realized = attribution.decision_return_pct
    return realized is not None and realized > 0


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)
