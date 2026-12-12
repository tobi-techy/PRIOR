"""What each arm did while it was deciding: the rules it adopted, what the gate refused, and the cases a rule changed."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterator

from prior.core.models import Case, EvalSummary, RuleVersion
from prior.core.time import as_utc
from prior.services.policy import SKIP, DecisionHint, decide as policy_decide, excess
from prior.services.similar import Neighbour
from prior.store.ports import CaseStore

import prior.services.evals as evals

BASELINE = evals.BASELINE
TREATMENT = evals.TREATMENT

LOSS_AVOIDED = "loss avoided"
RUNNER_MISSED = "runner missed"
FLAT = "flat"
UNPRICED = "unpriced"

BY_RULE = "rule"
BY_NEIGHBOURS = "neighbours"
BY_NOTHING = "nothing"


@dataclass(frozen=True, slots=True)
class Rule:
    """One rule version an arm had adopted by the last case it decided."""

    rule_id: str
    handle: str
    version: int
    condition: dict[str, Any]
    effect: str
    text: str
    evidence: tuple[str, ...]
    known_at: datetime

    @classmethod
    def of(cls, rule: RuleVersion) -> Rule:
        return cls(
            rule_id=rule.rule_id,
            handle=rule.handle,
            version=int(rule.version),
            condition=dict(rule.condition),
            effect=str(rule.effect.type),
            text=rule.text,
            evidence=tuple(rule.evidence),
            known_at=as_utc(rule.known_at),
        )


@dataclass(frozen=True, slots=True)
class Refusal:
    """A candidate condition the gate priced and never promoted, with every reason it gave."""

    handle: str
    condition: dict[str, Any]
    evidence: tuple[str, ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Arm:
    """One arm's search: what it priced, what it refused, and what it kept."""

    name: str
    adopted: tuple[Rule, ...]
    candidates: int
    refusals: tuple[Refusal, ...]
    reasons: tuple[tuple[str, int], ...]
    searches: int
    proposals: int
    skips_by_kind: tuple[tuple[str, int], ...]

    @property
    def rule_ids(self) -> tuple[str, ...]:
        return tuple(sorted({rule.rule_id for rule in self.adopted}))

    @property
    def versions(self) -> int:
        return len(self.adopted)


@dataclass(frozen=True, slots=True)
class Example:
    """One case where the memory changed the call, against what the same policy decided without it."""

    case_id: str
    decided_at: datetime
    subject_id: str
    excess_pct: float | None
    outcome: str
    source: str
    rule_id: str | None
    rule_version: str | None
    handle: str | None
    condition: dict[str, Any] | None
    evidence: tuple[str, ...]
    neighbours: tuple[str, ...]
    held_out: bool


@dataclass(frozen=True, slots=True)
class SkipRead:
    """One kind of refuser, and what the cases it refused then returned."""

    kind: str
    cases: int
    right: int
    wrong: int
    flat: int
    unpriced: int
    rules: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Skips:
    """Every skip one arm made, split by what refused it and by which side of the walk's cut it fell on."""

    by_kind: tuple[tuple[str, int], ...]
    train: tuple[SkipRead, ...]
    test: tuple[SkipRead, ...]
    train_cases: int
    test_cases: int
    test_skipped: int
    test_mean_excess: float | None


@dataclass(frozen=True, slots=True)
class Window:
    """One stretch of a walk read as the harness reads it: with minus without, a refusal earning zero.

    The baseline is the same policy with no memory at all, and a skipped case is a position never taken, so it
    carries zero rather than dropping out. That keeps the window honest when a rule stands down across it: the
    cost of standing down shows in the number instead of leaving it behind.
    """

    label: str
    cases: int
    first: datetime | None
    last: datetime | None
    delta: float | None
    ci_low: float | None
    ci_high: float | None
    refusals: int
    blocks: int


@dataclass(frozen=True, slots=True)
class Blame:
    """One skipped case, named to the layer that refused it and carrying that layer's own evidence.

    The name and the evidence come from `refusal_for`, the same derivation the runner writes into the settled
    attribution at decision time, so a reader can go from a case id to the rule handle and the case ids it cited
    without trusting the report's prose. `counterfactual_pct` is the return the case went on to make, which is what
    the refusal avoided or missed: the attribution's own figure, not a second reading of the outcome.
    """

    case_id: str
    decided_at: datetime
    kind: str
    held_out: bool
    excess_pct: float | None
    counterfactual_pct: float | None
    refused_by: str | None
    evidence: tuple[str, ...]
    screen_margins: dict[str, tuple[float, float]]


@dataclass(frozen=True, slots=True)
class Activity:
    summary: EvalSummary
    arms: tuple[Arm, ...]
    examples: tuple[Example, ...]
    skips: Skips
    windows: tuple[Window, ...]
    blames: tuple[Blame, ...]

    def arm(self, name: str) -> Arm:
        return next(arm for arm in self.arms if arm.name == name)


@dataclass(frozen=True, slots=True)
class _Call:
    cutoff: datetime
    facts: dict[str, Any]
    rules: tuple[RuleVersion, ...]
    neighbours: tuple[Neighbour, ...]
    hint: DecisionHint
    multiplier: float | None


@dataclass
class _Ledger:
    """Everything the patched eval hands back, in the order the eval produced it."""

    calls: dict[str, list[_Call]]
    priced: dict[str, set[tuple[str, str]]]
    refusals: dict[str, dict[tuple[str, str], Refusal]]
    adopted: dict[str, dict[str, RuleVersion]]
    searches: dict[str, int]
    proposals: dict[str, int]


def observe(store: CaseStore, *, agent_id: str, clock: datetime, seed: int = 0) -> Activity:
    """Run the walk-forward eval once and keep what it decided along the way."""

    at = as_utc(clock)
    cases = tuple(
        sorted(
            (case for case in store.cases(at) if case.agent_id == agent_id and as_utc(case.decided_at) <= at),
            key=lambda case: (case.decided_at, case.id),
        )
    )
    with _watched() as ledger:
        summary = evals.walk_forward(store, now=at, agent_id=agent_id, seed=seed)
    decided = {case.id: case for case in cases}
    held = frozenset(case.id for case in cases[len(cases) - evals._holdout_count(len(cases)) :])
    skips = {name: _skips(ledger.calls.get(name, []), cases, decided, held) for name in evals.ARMS}
    arms = tuple(_arm(name, ledger, skips[name]) for name in evals.ARMS)
    return Activity(
        summary=summary,
        arms=arms,
        examples=_examples(skips[TREATMENT]),
        skips=_refusals(skips[TREATMENT], len(cases), len(held)),
        windows=_windows(cases, ledger, seed=seed),
        blames=_blames(cases, ledger.calls.get(TREATMENT, []), held),
    )


def _blames(cases: tuple[Case, ...], calls: list[_Call], held: frozenset[str]) -> tuple[Blame, ...]:
    """Every case the memory arm refused, named to the layer that refused it in that layer's own vocabulary.

    A replay case is recorded as what the agent did on the day, so the blame is derived here the way the runner
    derives it at settle: the rule whose evidence first turns the call into a skip, else the neighbour losses that
    did, else nothing. The name is `<kind>:<name>` and the evidence is what that layer cited, which is the same
    shape `refusal_for` writes into a live store's attribution.
    """

    rows: list[Blame] = []
    for case, call in zip(cases, calls, strict=False):
        if call.hint != SKIP:
            continue
        source, rule = _source(call)
        attribution = getattr(getattr(case, "outcome", None), "attribution", None)
        benchmark = getattr(attribution, "benchmark_return_pct", None)
        if rule is not None:
            refused_by: str | None = f"rule:{rule.handle}"
            evidence = (rule.id, *rule.evidence)
        elif source == BY_NEIGHBOURS:
            losing = tuple(
                neighbour.case.id
                for neighbour in call.neighbours
                if getattr(getattr(neighbour.case, "outcome", None), "label", None) == "loss"
            )
            refused_by, evidence = "neighbour:loss", losing
        else:
            refused_by, evidence = None, ()
        rows.append(
            Blame(
                case_id=case.id,
                decided_at=as_utc(case.decided_at),
                kind=case.kind,
                held_out=case.id in held,
                excess_pct=excess(case),
                counterfactual_pct=None if benchmark is None else -float(benchmark),
                refused_by=refused_by,
                evidence=evidence,
                screen_margins={},
            )
        )
    return tuple(rows)


def _windows(cases: tuple[Case, ...], ledger: _Ledger, *, seed: int) -> tuple[Window, ...]:
    """The whole walk, its tuning weeks and its held-out weeks, each read as the harness reads the whole set."""

    treat = ledger.calls.get(TREATMENT, [])
    held = evals._holdout_count(len(cases))
    bounds = (
        ("whole set", 0, len(cases)),
        ("tuning weeks", 0, len(cases) - held),
        ("held-out weeks", len(cases) - held, len(cases)),
    )
    reads: list[Window] = []
    for label, start, stop in bounds:
        span = cases[start:stop]
        pairs = [
            pair
            for index in range(start, min(stop, len(cases), len(treat)))
            if (pair := _pair(cases[index], treat[index])) is not None
        ]
        delta, low, high = _paired(pairs, seed=seed)
        reads.append(
            Window(
                label=label,
                cases=len(span),
                first=as_utc(span[0].decided_at) if span else None,
                last=as_utc(span[-1].decided_at) if span else None,
                delta=delta,
                ci_low=low,
                ci_high=high,
                refusals=sum(1 for pair in pairs if pair[3]),
                blocks=len({as_utc(pair[0].decided_at).date() for pair in pairs}),
            )
        )
    return tuple(reads)


def _pair(case: Case, treat: _Call) -> tuple[Case, float | None, float | None, bool] | None:
    """One case as the baseline's position and the memory arm's, a refusal earning zero on either side."""

    base = evals._taken(case, (evals._checklist(case), None))
    taken = evals._taken(case, (treat.hint, treat.multiplier))
    if base is None or taken is None:
        return None
    return (case, base, taken, treat.hint == SKIP)


def _paired(
    pairs: list[tuple[Case, float | None, float | None, bool]], *, seed: int
) -> tuple[float | None, float | None, float | None]:
    """Mean treatment minus mean baseline over these cases, with the shipped harness's block bootstrap interval."""

    usable = [(case, base, treat) for case, base, treat, _ in pairs if base is not None and treat is not None]
    if not usable:
        return (None, None, None)
    base_mean = sum(base for _, base, _ in usable) / len(usable)
    treat_mean = sum(treat for _, _, treat in usable) / len(usable)
    low, high = evals._bootstrap(usable, seed=seed)
    return (treat_mean - base_mean, low, high)


def _arm(name: str, ledger: _Ledger, skips: tuple[Example, ...]) -> Arm:
    adopted = tuple(
        Rule.of(rule)
        for _, rule in sorted(ledger.adopted.get(name, {}).items(), key=lambda item: (item[1].known_at, item[1].rule_id))
    )
    kept = {(rule.handle, repr(rule.condition)) for rule in adopted}
    refusals = tuple(
        sorted(
            (refusal for key, refusal in ledger.refusals.get(name, {}).items() if key not in kept),
            key=lambda refusal: (refusal.handle, repr(refusal.condition)),
        )
    )
    reasons = Counter(reason for refusal in refusals for reason in refusal.reasons)
    return Arm(
        name=name,
        adopted=adopted,
        candidates=len(ledger.priced.get(name, set())),
        refusals=refusals,
        reasons=tuple(sorted(reasons.items())),
        searches=ledger.searches.get(name, 0),
        proposals=ledger.proposals.get(name, 0),
        skips_by_kind=_kinds(skips),
    )


def _skips(
    calls: list[_Call], cases: tuple[Case, ...], decided: dict[str, Case], held: frozenset[str]
) -> tuple[Example, ...]:
    """Every case this arm refused, with what refused it and what the case went on to return."""

    found: list[Example] = []
    seen: set[str] = set()
    for index, call in enumerate(calls):
        if call.hint != SKIP or index >= len(cases):
            continue
        without = policy_decide(call.facts, rules=(), neighbours=(), cutoff=call.cutoff)[0]
        if without == SKIP:
            continue
        case = decided[cases[index].id]
        if case.id in seen:
            continue
        seen.add(case.id)
        source, rule = _source(call)
        value = excess(case)
        outcome = UNPRICED if value is None else LOSS_AVOIDED if value < 0 else RUNNER_MISSED if value > 0 else FLAT
        found.append(
            Example(
                case_id=case.id,
                decided_at=as_utc(case.decided_at),
                subject_id=case.subject_id,
                excess_pct=value,
                outcome=outcome,
                source=source,
                rule_id=rule.rule_id if rule else None,
                rule_version=rule.id if rule else None,
                handle=rule.handle if rule else None,
                condition=dict(rule.condition) if rule else None,
                evidence=tuple(rule.evidence) if rule else tuple(neighbour.case.id for neighbour in call.neighbours),
                neighbours=tuple(neighbour.case.id for neighbour in call.neighbours),
                held_out=case.id in held,
            )
        )
    return tuple(found)


def _kinds(skips: tuple[Example, ...]) -> tuple[tuple[str, int], ...]:
    return tuple(sorted(Counter(example.source for example in skips).items()))


def _refusals(skips: tuple[Example, ...], cases: int, held: int) -> Skips:
    """Split one arm's skips by refuser and by the side of the walk's own cut they fell on."""

    refused = [example for example in skips if example.held_out]
    priced = [example.excess_pct for example in refused if example.excess_pct is not None]
    return Skips(
        by_kind=_kinds(skips),
        train=_reads([example for example in skips if not example.held_out]),
        test=_reads(refused),
        train_cases=cases - held,
        test_cases=held,
        test_skipped=len(refused),
        test_mean_excess=None if not priced else sum(priced) / len(priced),
    )


def _reads(examples: list[Example]) -> tuple[SkipRead, ...]:
    """One read per kind of refuser: how many it refused and whether the case then paid or cost."""

    reads: list[SkipRead] = []
    for kind in sorted({example.source for example in examples}):
        group = [example for example in examples if example.source == kind]
        values = [example.excess_pct for example in group]
        reads.append(
            SkipRead(
                kind=kind,
                cases=len(group),
                right=sum(1 for value in values if value is not None and value < 0),
                wrong=sum(1 for value in values if value is not None and value > 0),
                flat=sum(1 for value in values if value == 0),
                unpriced=sum(1 for value in values if value is None),
                rules=tuple(sorted({example.rule_id for example in group if example.rule_id}))[:3],
            )
        )
    return tuple(reads)


def _examples(skips: tuple[Example, ...]) -> tuple[Example, ...]:
    """The first skips by decision date that named a rule and avoided a loss, then the first that missed a runner.

    The pick is by date, not by outcome size, so it is the same three every run of the same store. A skip
    that only the neighbours carried is used when no rule names it, and says so in `source`.
    """

    named = [example for example in skips if example.source == BY_RULE]
    picked = _spread(named, LOSS_AVOIDED, 2) + _spread(named, RUNNER_MISSED, 1)
    if not picked:
        picked = _spread(list(skips), LOSS_AVOIDED, 2) + _spread(list(skips), RUNNER_MISSED, 1)
    if len(picked) < 3:
        rest = [example for example in named if example not in picked][: 3 - len(picked)]
        rest += [example for example in skips if example not in picked and example not in rest][: 3 - len(picked) - len(rest)]
        picked = sorted(picked + rest, key=lambda example: example.decided_at)
    return tuple(picked)


def _spread(
    examples: list[Example], outcome: str, count: int, *, used: tuple[str, ...] = ()
) -> list[Example]:
    """The earliest cases of one outcome that bring a rule id the pick does not already carry."""

    picked: list[Example] = []
    seen = set(used)
    for example in examples:
        if len(picked) == count:
            break
        if example.outcome != outcome:
            continue
        rule_id = example.rule_id or example.case_id
        if rule_id in seen:
            continue
        seen.add(rule_id)
        picked.append(example)
    return picked


def _source(call: _Call) -> tuple[str, RuleVersion | None]:
    """The rule whose prefix first turns this call into a skip, else the neighbours, else nothing."""

    for length in range(1, len(call.rules) + 1):
        if policy_decide(call.facts, rules=call.rules[:length], neighbours=(), cutoff=call.cutoff)[0] == SKIP:
            return BY_RULE, call.rules[length - 1]
    if call.neighbours and policy_decide(call.facts, rules=(), neighbours=call.neighbours, cutoff=call.cutoff)[0] == SKIP:
        return BY_NEIGHBOURS, None
    return BY_NOTHING, None


@contextmanager
def _watched() -> Iterator[_Ledger]:
    """Patch the eval's own decide and consolidate for the length of one walk, then put them back."""

    ledger = _Ledger(calls={}, priced={}, refusals={}, adopted={}, searches={}, proposals={})
    running = {"arm": ""}
    decide, consolidate, run_arm = evals.decide, evals.consolidate, evals._run_arm

    def watched_decide(
        facts: dict[str, Any],
        *,
        rules: tuple[RuleVersion, ...],
        neighbours: tuple[Neighbour, ...],
        cutoff: datetime,
    ) -> tuple[DecisionHint, float | None]:
        hint, multiplier = decide(facts, rules=rules, neighbours=neighbours, cutoff=cutoff)
        if running["arm"]:
            ledger.calls.setdefault(running["arm"], []).append(
                _Call(
                    cutoff=cutoff,
                    facts=dict(facts),
                    rules=tuple(rules),
                    neighbours=tuple(neighbours),
                    hint=hint,
                    multiplier=multiplier,
                )
            )
        return hint, multiplier

    def watched_consolidate(store: CaseStore, **kwargs: Any) -> Any:
        result = consolidate(store, **kwargs)
        if running["arm"]:
            ledger.searches[running["arm"]] = ledger.searches.get(running["arm"], 0) + 1
            ledger.proposals[running["arm"]] = ledger.proposals.get(running["arm"], 0) + len(result.proposed)
            _keep(ledger, running["arm"], result)
        return result

    def watched_run_arm(
        name: str,
        cases: tuple[Case, ...],
        *,
        agent_id: str,
        pairing: dict[str, str],
        progress: Callable[[int, int], None] | None = None,
    ) -> Any:
        running["arm"] = name
        try:
            return run_arm(name, cases, agent_id=agent_id, pairing=pairing, progress=progress)
        finally:
            running["arm"] = ""

    evals.decide, evals.consolidate, evals._run_arm = watched_decide, watched_consolidate, watched_run_arm
    try:
        yield ledger
    finally:
        evals.decide, evals.consolidate, evals._run_arm = decide, consolidate, run_arm


def _keep(ledger: _Ledger, arm: str, result: Any) -> None:
    """Count each condition once per arm, whatever the gate said about it on each case."""

    priced = ledger.priced.setdefault(arm, set())
    refused = ledger.refusals.setdefault(arm, {})
    held = ledger.adopted.setdefault(arm, {})
    for rule in result.proposed:
        held.setdefault(rule.id, rule)
    for screen in result.screened:
        key = (screen.handle, repr(screen.condition))
        priced.add(key)
        reasons = sorted({*refused[key].reasons, *screen.rejected} if key in refused else set(screen.rejected))
        refused[key] = Refusal(
            handle=screen.handle,
            condition=dict(screen.condition),
            evidence=tuple(case.id for case in screen.evidence),
            reasons=tuple(reasons),
        )
