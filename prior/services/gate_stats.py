"""Spec 5.2 gate statistics. The numbers a proposal has to clear, never a write.

`consolidate` learns from `train`, keeps a fixed quarter of the settled history,
drawn by case id, out of learning, and writes only what `Gate.accepted()`
passes: a cluster-weighted sample of at least `MIN_EFFECTIVE` independent
situations whose confidence interval stays off zero, a holdout whose edge
agrees in sign, a text that states the condition the JSON implements, and a
Benjamini-Hochberg q across every discovery candidate the run tried. The
correction can only make the gate stricter: a candidate that passed alone can
fail once it is in a family.

Membership is drawn by id rather than by knowledge time, which spec 5.2 step 0
words as the newest quarter. A split that one arriving case cannot move and a
split that is always the newest quarter cannot both hold without a boundary the
store keeps, and MIM-113 asked for the stable one: the same settled cases give
the same `train` and `holdout` on every tick.

A discovery candidate proposes a skip, so the number that justifies it is the
one a skip would have written down, not the one the entry wrote: `skipped_excess`
scores each fired case as holding nothing against the benchmark, which is the
convention `benchmark.attribute` already uses for a real skip. Screening the
entries' own excess cannot justify a skip at all when the policy bets the side
the benchmark holds, because that excess is zero by construction, win or lose.
A take-side playbook claims the opposite - that taking pays in the cases it
fires - so it is screened on `taken`, the realized excess of the entries, the
same number the skip statistic turns into its own sign. All three are kept on
the screen, so a report can say which one rejected.

A candidate whose fired set is most of the book is no hypothesis about this
book: it says the arm should behave one way everywhere. The blanket guard
rejects it, discovery candidate and loosening alike, and names the share in the
screen's reason so a report can print the candidate that got that close.

Every rejection is recorded with the reason it happened, so a run that proposes
nothing says which gate held it back.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from hashlib import sha256
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache
from math import comb, floor, log10
from random import Random
from typing import Any

from prior.core.conditions import matches
from prior.core.models import Case, RuleVersion
from prior.core.time import as_utc

MIN_EVIDENCE = 8
MIN_EFFECTIVE = 15
HOLDOUT_FRACTION = 0.25
HOLDOUT_MIN_EFFECTIVE = 10
_BUCKETS = 10_000
FDR_Q = 0.1
RESAMPLES = 1000
CONFIDENCE = 0.95
LUCK_WEIGHT = 0.5
REALIZED = "realized"
SKIPPED = "skipped"
TAKEN = "taken"
BRIER_EDGE = "brier_edge"
STATISTICS = (REALIZED, SKIPPED, TAKEN, BRIER_EDGE)
BLANKET_FRACTION = 0.8
LUCKY = ("good_decision_bad_outcome", "bad_decision_good_outcome")


@dataclass(frozen=True)
class Stats:
    """What a set of fired cases says, weighted by cluster and by luck.

    `n` counts the fired cases that carry a score; `n_effective` is their
    weight at situation size, so cases that repeat one situation are one sample
    and a lucky outcome is half of one. `mean_edge` and the interval are in
    percent, signed the way the candidate claims: a realized edge is support at
    or below zero for a skip, a skipped edge at or above zero, and a taken edge
    at or above zero for a playbook that takes. `crosses_zero` is the gate: an
    edge whose interval includes zero is not an edge.
    """

    n: int
    n_effective: float
    mean_edge: float | None
    ci_low: float | None
    ci_high: float | None
    fired: int
    saved: int
    missed: int
    hit_rate: float | None

    @property
    def crosses_zero(self) -> bool:
        if self.ci_low is None or self.ci_high is None:
            return True
        return self.ci_low <= 0 <= self.ci_high


@dataclass(frozen=True)
class Screen:
    """One candidate after validation, with every reason it was rejected."""

    handle: str
    condition: dict[str, Any]
    text: str
    evidence: tuple[Case, ...]
    stats: Stats
    holdout: Stats | None
    p_value: float | None
    q_value: float | None
    rejected: tuple[str, ...]
    statistic: str = REALIZED
    realized: Stats | None = None
    counterfactual: Stats | None = None
    tier: str = "validated"
    soft_rejected: tuple[str, ...] = ()
    """Reasons a provisional screen failed the full gate, kept for reporting.

    A provisional screen clears every hard reason but not every soft one, so
    `rejected` stays empty (it surfaces as size_down evidence, not a refusal)
    while these name what held it back from validated.
    """

    @property
    def accepted(self) -> bool:
        return not self.rejected and self.tier == "validated"


@dataclass(frozen=True)
class Candidate:
    handle: str
    condition: dict[str, Any]
    text: str
    evidence: tuple[Case, ...]
    fired: tuple[Case, ...]
    undoings: int
    family: bool
    statistic: str = REALIZED


def cluster_key(case: Case) -> tuple[Any, ...]:
    """The situation a case belongs to: its kind, action, and banded facts.

    Two cases share a cluster when they share every fact at the precision that
    makes them the same situation, so twelve copies of one setup count once.
    """

    facts = case.snapshot.facts
    return (case.kind, case.action, tuple(sorted((name, _band(value)) for name, value in facts.items())))


def weights(
    cases: Iterable[Case], *, key: Callable[[Case], tuple[Any, ...]] = cluster_key
) -> tuple[float, ...]:
    """One shared weight per cluster, halved when the outcome was luck.

    `key` is how a case names its cluster. It defaults to `cluster_key`, and a
    caller that has already keyed the same cases passes its own lookup so the
    banding runs once per case rather than once per statistic and per candidate.
    """

    cases = tuple(cases)
    keys = [key(case) for case in cases]
    sizes: dict[tuple[Any, ...], int] = {}
    for name in keys:
        sizes[name] = sizes.get(name, 0) + 1
    return tuple(
        (1.0 / sizes[name]) * (LUCK_WEIGHT if _luck(case) else 1.0) for case, name in zip(cases, keys)
    )


def effective(cases: Iterable[Case]) -> float:
    """Effective sample size: the cluster weights summed, never the raw count."""

    return sum(weights(cases))


def _in_holdout(case: Case, *, fraction: float) -> bool:
    """Which side a case falls on: a fixed hash of its id, never its arrival.

    Each case carries its own bucket, so a settled set partitions the same way
    on every call and a case that arrives later joins a side without moving any
    case that is already there.
    """

    digest = sha256(case.id.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % _BUCKETS < int(fraction * _BUCKETS)


def split(
    cases: Iterable[Case],
    *,
    holdout_fraction: float = HOLDOUT_FRACTION,
    holdout_min_effective: float = HOLDOUT_MIN_EFFECTIVE,
) -> tuple[tuple[Case, ...], tuple[Case, ...]]:
    """Split on a stable hash of the case id, one side per case for good.

    Membership is a function of the id alone, so the same settled cases give
    the same `train` and `holdout` on every tick, whatever order they settled
    in and however many times the split is taken. A holdout that carries fewer
    than `holdout_min_effective` samples cannot be leaned on, so the split
    reports no holdout rather than a fake one.
    """

    ordered = tuple(sorted(cases, key=lambda case: (_knowledge(case), case.id)))
    holdout = tuple(case for case in ordered if _in_holdout(case, fraction=holdout_fraction))
    train = tuple(case for case in ordered if not _in_holdout(case, fraction=holdout_fraction))
    if not train or not holdout or effective(holdout) < holdout_min_effective:
        return ordered, ()
    return train, holdout


def skipped_excess(case: Case) -> float | None:
    """What a skip in this case's place would have written down as excess.

    `benchmark.attribute` scores a skip as holding nothing (`held = 0.0`), so its
    excess is the negative of the benchmark's own return. Scored on a fired
    entry, that is the number a skip rule is judged by: what the substitution
    earns against the benchmark. The entry's own excess is zero whenever the
    decision took the side the benchmark held, so a demo whose policy bets the
    favourite leaves every skip candidate at a mean of exactly zero.
    """

    attribution = getattr(case.outcome, "attribution", None)
    if attribution is None:
        return None
    benchmark = attribution.benchmark_return_pct
    if benchmark is None:
        return None
    return -float(benchmark)


def _brier_value(case: Case) -> float | None:
    """The case's Brier score, from the outcome when kept, else from its stated probability."""
    outcome = case.outcome
    if outcome is None:
        return None
    kept = getattr(outcome, "brier", None)
    if isinstance(kept, (int, float)) and not isinstance(kept, bool):
        return float(kept)
    label = getattr(outcome, "label", None)
    if label not in ("resolved_yes", "resolved_no"):
        return None
    raw = case.size.probability if case.size is not None else None
    if raw is None:
        raw = case.snapshot.facts.get("implied_probability")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    probability = min(1.0, max(0.0, float(raw)))
    actual = 1.0 if label == "resolved_yes" else 0.0
    return (probability - actual) ** 2


def _edge(case: Case, statistic: str) -> float | None:
    if statistic == SKIPPED:
        return skipped_excess(case)
    if statistic == BRIER_EDGE:
        brier = _brier_value(case)
        return None if brier is None else brier - 0.25
    return _excess(case)


def claims_edge(value: float | None, statistic: str) -> bool:
    """True when the value points the way this candidate claims an edge does.

    A skip and a take both claim the same sign on a number that means opposite
    things: skipping beats the benchmark above zero, taking beats it above zero.
    Only the counterfactual statistic flips, because its edge is what the skip
    forgoes.
    """

    if value is None:
        return False
    return value < 0 if statistic == REALIZED else value > 0


def stats(
    fired: Iterable[Case],
    *,
    statistic: str = REALIZED,
    seed: int = 0,
    resamples: int = RESAMPLES,
    confidence: float = CONFIDENCE,
    key: Callable[[Case], tuple[Any, ...]] = cluster_key,
) -> Stats:
    """Weight the fired cases by cluster and by luck, then interval the edge."""

    if statistic not in STATISTICS:
        raise ValueError(f"unknown statistic: {statistic}")
    cases = tuple(fired)
    scored = tuple(case for case in cases if _edge(case, statistic) is not None)
    weighted = weights(scored, key=key)
    total = sum(weighted)
    edges = tuple(float(_edge(case, statistic)) for case in scored)
    mean_edge = ci_low = ci_high = None
    if total > 0:
        mean_edge = sum(edge * weight for edge, weight in zip(edges, weighted)) / total
        ci_low, ci_high = _bootstrap(
            scored, edges, weighted, resamples=resamples, seed=seed, confidence=confidence, key=key
        )
    saved = missed = 0
    for case in cases:
        excess = _excess(case)
        if case.action != "skip" or excess is None:
            continue
        if excess < 0:
            missed += 1
        else:
            saved += 1
    decided = saved + missed
    return Stats(
        n=len(scored),
        n_effective=total,
        mean_edge=mean_edge,
        ci_low=ci_low,
        ci_high=ci_high,
        fired=len(cases),
        saved=saved,
        missed=missed,
        hit_rate=None if decided == 0 else saved / decided,
    )


def benjamini_hochberg_q(p_values: list[float]) -> list[float]:
    """Benjamini-Hochberg q-values in the order the p-values came in."""

    indexed = sorted(enumerate(p_values), key=lambda item: item[1])
    q_values = [1.0] * len(p_values)
    running = 1.0
    count = len(p_values)
    for rank, (index, p_value) in enumerate(reversed(indexed), start=1):
        position = count - rank + 1
        running = min(running, p_value * count / position)
        q_values[index] = running
    return q_values


def text_contradicts(text: str, condition: dict[str, Any]) -> bool:
    """True when the prose states a condition the JSON does not implement.

    Only claims shaped `fact op number` count, so a draft that explains the
    change without restating a threshold ("injected", "loosened") never
    contradicts: the check rejects a specific disagreement about which fact,
    which operator, or which value, and a stated number is read at the
    precision the text gives it.
    """

    claims = _claims(text)
    if not claims:
        return False
    leaves = _leaves(condition)
    for fact, op, raw in claims:
        stated = [leaf for leaf in leaves if leaf.get("fact") == fact]
        if not stated:
            return True
        numeric = [leaf for leaf in stated if _number(leaf.get("value")) is not None]
        if not any(leaf.get("op") == op and _same_value(raw, float(_number(leaf.get("value")))) for leaf in numeric):
            return True
    return False


def fired_by(rule: RuleVersion, cases: Iterable[Case]) -> tuple[Case, ...]:
    """The cases whose own retrieval log recorded this rule firing on them."""

    found: list[Case] = []
    for case in cases:
        recalled = case.recalled
        if recalled is None:
            continue
        if any(item.id == rule.id and item.matched for item in recalled.retrieved):
            found.append(case)
    return tuple(found)


class Gate:
    """Every candidate one consolidation run tried, validated together.

    `train` and `holdout` are the same cases split by a stable hash of each id,
    so a settled set partitions identically on every tick and a case that
    settles later joins a side without moving any case already there. A
    candidate clears the holdout only when the split could make one. The
    Benjamini-Hochberg family is the discovery candidates alone: a loosening is
    judged by its own missed-versus-saved rule (spec 5.2 step 5), so correcting
    it here would reject a rule the run is meant to widen, while a discovery
    candidate is exactly what the correction is owed.
    """

    def __init__(
        self,
        cases: Iterable[Case],
        *,
        now: datetime,
        seed: int = 0,
        min_evidence: int = MIN_EVIDENCE,
        min_effective: float = MIN_EFFECTIVE,
        fdr_q: float = FDR_Q,
        holdout_fraction: float = HOLDOUT_FRACTION,
        holdout_min_effective: float = HOLDOUT_MIN_EFFECTIVE,
        resamples: int = RESAMPLES,
    ) -> None:
        self._cases = tuple(cases)
        self.train, self.holdout = split(
            self._cases, holdout_fraction=holdout_fraction, holdout_min_effective=holdout_min_effective
        )
        self.now = as_utc(now)
        self.seed = seed
        self.min_evidence = min_evidence
        self.min_effective = min_effective
        self.fdr_q = fdr_q
        self.resamples = resamples
        self._holdout_ids = {case.id for case in self.holdout}
        self._candidates: list[Candidate] = []
        self._screens: tuple[Screen, ...] | None = None
        self._priced: dict[tuple[tuple[str, ...], str], Stats] = {}
        self._observed: dict[str, int] = {}
        self._keys: dict[str, tuple[Any, ...]] = {}

    @property
    def candidates_tried(self) -> int:
        return len(self._candidates)

    def consider(
        self,
        condition: dict[str, Any],
        *,
        text: str,
        evidence: Iterable[Case],
        handle: str,
        fired: Iterable[Case] | None = None,
        undoings: int | None = None,
        family: bool = True,
        statistic: str = REALIZED,
    ) -> None:
        """Record a candidate. Its validation waits for `screened()`.

        A discovery candidate derives `fired` and `undoings` from the condition
        over the considered cases that are observations of the rule; a
        loosening passes what its rule's own retrieval log recorded, because
        the loosened condition is not the one the cases ran under.

        An observation is a non-skip case with a known excess. A skip carries
        the benchmark's return into the ledger rather than an observation of
        the rule, so on the discovery path a skip can neither induce a proposal
        nor help one pass its gate, and it neither pads the sample nor reaches
        the interval. A loosening is judged on the skips its own rule fired on,
        the record that made it too cautious; that path stays outside the
        interval gate and out of the family, so its screen carries the rule's
        skip statistics rather than observations of it.

        `statistic` names what the fired cases are scored on. A discovery
        candidate proposes a skip, so it is scored on `skipped` and an undoing
        is a case where holding nothing beat the benchmark; the default,
        `realized`, scores the excess the entry itself recorded.
        """

        if self._screens is not None:
            raise RuntimeError("consider() after screened(): a run's candidates are fixed before the correction")
        if statistic not in STATISTICS:
            raise ValueError(f"unknown statistic: {statistic}")
        cases = (
            tuple(fired)
            if fired is not None
            else tuple(
                case
                for case in self._cases
                if case.action != "skip"
                and _edge(case, statistic) is not None
                and matches(condition, case.snapshot.facts, case.decided_at)
            )
        )
        if undoings is None:
            undoings = sum(1 for case in cases if claims_edge(_edge(case, statistic), statistic))
        self._candidates.append(
            Candidate(
                handle=handle,
                condition=condition,
                text=text,
                evidence=tuple(evidence),
                fired=cases,
                undoings=undoings,
                family=family,
                statistic=statistic,
            )
        )

    def screened(self) -> tuple[Screen, ...]:
        """Every candidate with its statistics and the reasons it failed."""

        if self._screens is None:
            self._screens = self._screen_all()
        return self._screens

    def accepted(self) -> tuple[Screen, ...]:
        return tuple(screen for screen in self.screened() if screen.accepted)

    def provisional(self) -> tuple[Screen, ...]:
        """Screens cleared for provisional (size_down) surfacing, soft reasons kept."""
        return tuple(
            screen
            for screen in self.screened()
            if screen.tier == "provisional" and not screen.rejected
        )

    def _screen_all(self) -> tuple[Screen, ...]:
        screens = [self._validate(candidate) for candidate in self._candidates]
        family = [
            index
            for index, candidate in enumerate(self._candidates)
            if candidate.family and screens[index].p_value is not None
        ]
        if family:
            q_values = benjamini_hochberg_q([screens[index].p_value for index in family])
            for index, q_value in zip(family, q_values):
                screen = screens[index]
                if q_value > self.fdr_q:
                    # FDR failure is hard: a provisional candidate that fails the
                    # correction becomes rejected outright (tier back to validated
                    # semantics so accepted() stays False and no provisional leaks).
                    screens[index] = replace(screen, q_value=q_value, rejected=screen.rejected + ("fdr",), tier="validated")
                else:
                    screens[index] = replace(screen, q_value=q_value)
        return tuple(screens)

    def _observations(self, statistic: str) -> int:
        """How many cases a discovery candidate can fire: the observations of the rule.

        A skip carries the benchmark's return rather than an observation of the
        rule, so it never enters a discovery candidate's fired set. The blanket
        share is measured against the same set, or an arm that has skipped much
        of the book would let a rule covering every remaining case read as a
        hypothesis about the book.
        """

        count = self._observed.get(statistic)
        if count is None:
            count = sum(1 for case in self._cases if case.action != "skip" and _edge(case, statistic) is not None)
            self._observed[statistic] = count
        return count

    def _key(self, case: Case) -> tuple[Any, ...]:
        """A case's cluster, banded once for this run and reused by every candidate.

        The same case is priced under many candidates, and banding its facts is
        the run's whole cost at a few thousand cases, so the key is kept here
        rather than recomputed for each candidate that fires it.
        """

        name = self._keys.get(case.id)
        if name is None:
            name = self._keys[case.id] = cluster_key(case)
        return name

    def _priced_stats(self, fired: tuple[Case, ...], statistic: str) -> Stats:
        """One statistic over one fired set, priced once however many conditions fire it.

        A grid of thresholds fires the same set of cases from many conditions,
        and the bootstrap is the run's whole cost, so two candidates that fire
        the same cases read the same interval rather than paying for it twice.
        """

        key = (tuple(sorted(case.id for case in fired)), statistic)
        priced = self._priced.get(key)
        if priced is None:
            priced = stats(fired, statistic=statistic, seed=self.seed, resamples=self.resamples, key=self._key)
            self._priced[key] = priced
        return priced

    def _validate(self, candidate: Candidate) -> Screen:
        fired = candidate.fired
        statistic = candidate.statistic
        found = self._priced_stats(fired, statistic)
        realized = found if statistic == REALIZED else self._priced_stats(fired, REALIZED)
        counterfactual = found if statistic == SKIPPED else self._priced_stats(fired, SKIPPED)
        in_holdout = None
        if self.holdout:
            held = tuple(case for case in fired if case.id in self._holdout_ids)
            in_holdout = self._priced_stats(held, statistic)
        rejected: list[str] = []
        if fired:
            book = self._observations(statistic) if candidate.family else len(self._cases)
            if len(fired) > BLANKET_FRACTION * book:
                rejected.append(f"blanket:{len(fired)}/{book}")
        if text_contradicts(candidate.text, candidate.condition):
            rejected.append("text")
        if candidate.undoings < 1:
            rejected.append("undoing")
        p_value = None if candidate.undoings < 1 or not fired else _binomial_tail(candidate.undoings, len(fired))
        if candidate.family:
            if len(candidate.evidence) < self.min_evidence:
                rejected.append("evidence")
            if not self.holdout:
                rejected.append("no_holdout")
            if not claims_edge(found.mean_edge, statistic) or found.crosses_zero:
                rejected.append("interval")
            if self.holdout and found.n_effective < self.min_effective:
                rejected.append("n_effective")
            if in_holdout is not None and in_holdout.mean_edge is None:
                rejected.append("holdout_coverage")
            if (
                in_holdout is not None
                and in_holdout.mean_edge is not None
                and found.mean_edge is not None
                and claims_edge(in_holdout.mean_edge, statistic) != claims_edge(found.mean_edge, statistic)
            ):
                rejected.append("holdout_sign")
        # Tiered promotion: a family candidate failing ONLY soft statistical reasons
        # (n_effective / holdout_sign) is surfaced provisional (advises size_down)
        # instead of vanishing. Every other reason (blanket, evidence, undoing,
        # text, interval, no_holdout, holdout_coverage) stays a hard rejection,
        # and FDR in _screen_all applies on top. Hard reasons stay rejected.
        soft_reasons = ("n_effective", "holdout_sign")
        tier = "validated"
        soft_rejected: tuple[str, ...] = ()
        if candidate.family and rejected and all(reason in soft_reasons for reason in rejected):
            tier = "provisional"
            soft_rejected = tuple(rejected)
            rejected = []
        return Screen(
            handle=candidate.handle,
            condition=candidate.condition,
            text=candidate.text,
            evidence=candidate.evidence,
            stats=found,
            holdout=in_holdout,
            p_value=p_value,
            q_value=None,
            rejected=tuple(rejected),
            statistic=statistic,
            realized=realized,
            counterfactual=counterfactual,
            tier=tier,
            soft_rejected=soft_rejected,
        )


@lru_cache(maxsize=8)
def _draw_indices(count: int, *, resamples: int, seed: int) -> tuple[int, ...]:
    """Which cluster each resample draws, replayed for every candidate of that shape.

    A bootstrap starts a fresh `Random(seed)` and draws the same sequence
    whenever the cluster count matches, so the indices are a pure function of
    `(count, resamples, seed)`: a grid of thresholds that fires clusters of one
    size pays for its draws once and reads the identical resamples.
    """

    rng = Random(seed)
    return tuple(rng.randrange(count) for _ in range(resamples * count))


def _bootstrap(
    cases: tuple[Case, ...],
    edges: tuple[float, ...],
    weighted: tuple[float, ...],
    *,
    resamples: int,
    seed: int,
    confidence: float,
    key: Callable[[Case], tuple[Any, ...]] = cluster_key,
) -> tuple[float | None, float | None]:
    """Resample whole clusters, so one crowded situation cannot fake precision."""

    blocks: dict[tuple[Any, ...], tuple[float, float]] = {}
    for case, edge, weight in zip(cases, edges, weighted):
        name = key(case)
        total, mass = blocks.get(name, (0.0, 0.0))
        blocks[name] = (total + edge * weight, mass + weight)
    keys = sorted(blocks, key=repr)
    if not keys:
        return None, None
    blocks_by_key = [blocks[key] for key in keys]
    indices = _draw_indices(len(keys), resamples=max(1, resamples), seed=seed)
    blocks_resampled = [blocks_by_key[index][0] for index in indices]
    masses_resampled = [blocks_by_key[index][1] for index in indices]
    draws: list[float] = []
    for start in range(0, len(indices), len(keys)):
        total = sum(blocks_resampled[start : start + len(keys)])
        weight_sum = sum(masses_resampled[start : start + len(keys)])
        if weight_sum > 0:
            draws.append(total / weight_sum)
    if not draws:
        return None, None
    draws.sort()
    low = draws[int((1.0 - confidence) / 2.0 * (len(draws) - 1))]
    high = draws[int((1.0 + confidence) / 2.0 * (len(draws) - 1))]
    return low, high


def _binomial_tail(hits: int, matched: int) -> float:
    """P(X >= hits) for X ~ Binomial(matched, 0.5): a loss count against a coin."""

    if hits < 1 or matched < hits:
        return 1.0
    return sum(comb(matched, k) for k in range(hits, matched + 1)) / 2**matched


def _claims(text: str) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for match in _SYMBOLIC_CLAIM.finditer(text):
        found.append((match.group("fact").lower(), match.group("op"), match.group("value")))
    for match in _WORD_CLAIM.finditer(text):
        found.append((match.group("fact").lower(), _WORD_OPS[match.group("op").lower()], match.group("value")))
    return found


def _leaves(condition: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if not isinstance(condition, dict):
        return found
    if "fact" in condition:
        found.append(condition)
    for key in ("all", "any"):
        parts = condition.get(key)
        if isinstance(parts, list):
            for part in parts:
                found.extend(_leaves(part))
    if isinstance(condition.get("not"), dict):
        found.extend(_leaves(condition["not"]))
    return found


def _same_value(raw: str, value: float) -> bool:
    """Read a stated number at its own precision: `70` is 69.6, `69.5` is not."""

    places = len(raw.split(".", 1)[1]) if "." in raw else 0
    return abs(float(raw) - value) <= 0.5 * 10.0**-places + 1e-9


def _band(value: Any) -> Any:
    """A fact at situation size: an integer under ten, else one significant figure."""

    if isinstance(value, dict) and "value" in value:
        value = value["value"]
    number = _number(value)
    if number is None:
        return value if isinstance(value, (str, bool)) else repr(value)
    if number == 0:
        return 0.0
    if abs(number) < 10:
        return float(round(number))
    return float(round(number, -int(floor(log10(abs(number))))))


def _knowledge(case: Case) -> datetime:
    """When the outcome became knowable; the split orders the cases by it."""

    outcome = case.outcome
    known = getattr(outcome, "known_at", None)
    return as_utc(known if isinstance(known, datetime) else case.known_at)


def _luck(case: Case) -> bool:
    attribution = getattr(case.outcome, "attribution", None)
    return getattr(attribution, "luck_flag", None) in LUCKY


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


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


_WORD_OPS = {
    "at least": ">=",
    "at most": "<=",
    "more than": ">",
    "greater than": ">",
    "less than": "<",
    "fewer than": "<",
    "above": ">",
    "below": "<",
    "over": ">",
    "under": "<",
    "equals": "==",
    "equal to": "==",
}
_SYMBOLIC_CLAIM = re.compile(
    r"\b(?P<fact>[a-z][a-z0-9_]*)\s*(?:(?:is|are|was|were)\s+)?(?P<op>>=|<=|==|!=|>|<)"
    r"\s*(?P<value>-?\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_WORD_CLAIM = re.compile(
    r"\b(?P<fact>[a-z][a-z0-9_]*)\s*(?:(?:is|are|was|were)\s+)?(?P<op>"
    + "|".join(sorted(_WORD_OPS, key=len, reverse=True))
    + r")\s+(?P<value>-?\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
