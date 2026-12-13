"""Walk-forward eval. Five arms differ by the memory they are allowed to see."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from random import Random

from prior.core.models import ArmSummary, Case, EvalDaySeries, EvalSummary, RuleEffect, RuleVersion
from prior.core.time import as_utc
from prior.sdk.models import new_id
from prior.services.consolidate import MIN_EVIDENCE, consolidate
from prior.services.gate_stats import TAKEN
from prior.services.policy import PROCEED, SKIP, DecisionHint, decide, excess
from prior.services.similar import Neighbour, nearest, similarity
from prior.store.ports import CaseStore

ARMS = ("no_memory", "raw_notes", "rules_no_checkback", "prior", "shuffled")
BASELINE = "no_memory"
TREATMENT = "prior"
CONTROL_ARMS = ("raw_notes", "rules_no_checkback")
TREATMENT_ARMS = ("prior", "shuffled")
HOLDOUT_FRACTION = 0.2
RESAMPLES = 1000
CONFIDENCE = 0.95

Decisions = dict[str, tuple[DecisionHint, float | None]]


@dataclass
class _Memory:
    """One arm's own store. Consolidation reads and writes here, never the real store."""

    stored_cases: tuple[Case, ...] = ()
    stored_rules: tuple[RuleVersion, ...] = ()

    def cases(self, clock: datetime) -> tuple[Case, ...]:
        cutoff = as_utc(clock)
        return tuple(
            case for case in self.stored_cases if as_utc(case.decided_at) <= cutoff and as_utc(case.known_at) <= cutoff
        )

    def rule_versions(self, clock: datetime) -> tuple[RuleVersion, ...]:
        cutoff = as_utc(clock)
        return tuple(rule for rule in self.stored_rules if as_utc(rule.known_at) <= cutoff)

    def record_rule(self, rule: RuleVersion) -> RuleVersion:
        return rule


def walk_forward(
    store: CaseStore,
    *,
    now: datetime,
    agent_id: str,
    seed: int = 0,
    report_id: str | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> EvalSummary:
    """Decide every case under every arm at its own cutoff. `progress` hears (done, total) as it goes."""

    clock = as_utc(now)
    cases = tuple(
        sorted(
            (
                case
                for case in store.cases(clock)
                if case.agent_id == agent_id and as_utc(case.decided_at) <= clock
            ),
            key=lambda case: (case.decided_at, case.id),
        )
    )
    pairing = _derangement([case.id for case in cases], seed)
    counted = [0]
    decisions: dict[str, Decisions] = {}
    for arm in ARMS:
        decisions[arm] = _run_arm(
            arm,
            cases,
            agent_id=agent_id,
            pairing=pairing,
            progress=_ticker(progress, counted, len(cases) * len(ARMS)),
        )
    report = EvalSummary(
        id=report_id or new_id("eval"),
        dataset=agent_id,
        mode="walk_forward",
        arms=tuple(ArmSummary(name=arm, metrics=_metrics(cases, decisions[arm])) for arm in ARMS),
        cases=len(cases),
        series=_series(cases, decisions) or None,
        holdout=_holdout(cases, decisions),
        deltas=_deltas(cases, decisions, seed=seed),
        disagreements=tuple(
            case.id for case in cases if len({decisions[arm][case.id][0] for arm in ARMS}) > 1
        ),
        known_at=clock,
        trace_id=new_id("tr"),
        synthetic=all(case.synthetic for case in cases) if cases else True,
    )
    return store.save_eval(report)


def _ticker(
    progress: Callable[[int, int], None] | None, counted: list[int], total: int
) -> Callable[[], None] | None:
    if progress is None:
        return None

    def tick() -> None:
        counted[0] += 1
        progress(counted[0], total)

    return tick


def _run_arm(
    name: str,
    cases: tuple[Case, ...],
    *,
    agent_id: str,
    pairing: dict[str, str],
    progress: Callable[[], None] | None = None,
) -> Decisions:
    floor = MIN_EVIDENCE if name in TREATMENT_ARMS else 1
    decisions: Decisions = {}
    stated: list[Case] = []
    adopted: dict[str, RuleVersion] = {}
    for case in cases:
        if progress is not None:
            progress()
        cutoff = as_utc(case.decided_at)
        if name == BASELINE:
            decisions[case.id] = (_checklist(case), None)
            continue
        hint, multiplier = decide(
            case.snapshot.facts,
            rules=tuple(adopted.values()),
            neighbours=_neighbours(name, case, cases, cutoff, pairing),
            cutoff=cutoff,
        )
        decisions[case.id] = (hint, multiplier)
        stated.append(case.model_copy(update={"action": SKIP if hint == SKIP else case.action}))
        memory = _Memory(
            stored_cases=_settled(stated, cutoff, checkbacks=name != "rules_no_checkback"),
            stored_rules=tuple(adopted.values()),
        )
        result = consolidate(memory, now=cutoff, agent_id=agent_id, min_evidence=floor)
        for proposal in result.proposed:
            adopted.setdefault(proposal.id, proposal.model_copy(update={"status": "current"}))
        # Adopt provisional screens too: the eval measures the shipped graded
        # policy (size_down), so a provisional skip must reach decide().
        for screen in result.screened:
            if screen.rejected:
                continue
            pid = f"prov-{screen.handle}"
            if pid in adopted:
                continue
            adopted[pid] = RuleVersion(
                id=pid,
                rule_id=f"rule-{screen.handle}",
                handle=screen.handle,
                agent_id=agent_id,
                kind="playbook" if screen.statistic == TAKEN else "rule",
                condition=screen.condition,
                effect=RuleEffect(type="prefer") if screen.statistic == TAKEN else RuleEffect(type="skip"),
                text=screen.text,
                evidence=tuple(c.id for c in screen.evidence),
                valid_from=cutoff,
                known_at=cutoff,
                status="current",
                synthetic=all(c.synthetic for c in screen.evidence) if screen.evidence else True,
                tier=getattr(screen, "tier", "validated"),
            )
    return decisions


def _neighbours(
    name: str, case: Case, cases: tuple[Case, ...], cutoff: datetime, pairing: dict[str, str]
) -> tuple[Neighbour, ...]:
    if name in CONTROL_ARMS:
        return ()
    pool = tuple(other for other in cases if other.id != case.id and as_utc(other.decided_at) <= cutoff)
    if name == TREATMENT:
        return nearest(
            case.snapshot.facts,
            pool,
            as_of=cutoff,
            mint=case.instrument.mint,
            subject_id=case.subject_id,
        )
    other = next((item for item in pool if item.id == pairing.get(case.id)), None)
    if other is None:
        return ()
    return (Neighbour(case=other, similarity=similarity(case.snapshot.facts, other.snapshot.facts)),)


def _settled(cases: list[Case], cutoff: datetime, *, checkbacks: bool) -> tuple[Case, ...]:
    kept: list[Case] = []
    for case in cases:
        outcome = case.outcome
        if outcome is None or getattr(outcome, "status", None) != "settled":
            continue
        if as_utc(outcome.known_at) > cutoff:
            continue
        if not checkbacks and str(getattr(outcome, "settled_by", "")).startswith("checkback:"):
            continue
        kept.append(case)
    return tuple(kept)


def _metrics(cases: tuple[Case, ...], decisions: Decisions) -> dict[str, float | int | None]:
    skipped = [case for case in cases if decisions[case.id][0] == SKIP]
    proceeds = [case for case in cases if decisions[case.id][0] != SKIP]
    values = [weighted for case in proceeds if (weighted := _taken(case, decisions[case.id])) is not None]
    avoided = [value for case in skipped if (value := excess(case)) is not None and value < 0]
    missed = [value for case in skipped if (value := excess(case)) is not None and value > 0]
    return {
        "skip_count": len(skipped),
        "cases": len(cases),
        "total_excess_pct": sum(values) if values else None,
        "mean_excess_when_proceed": _mean(values),
        "unpriced_proceed_count": len(proceeds) - len(values),
        "win_rate": (sum(1 for value in values if value > 0) / len(values)) if values else None,
        "losses_avoided_usd": _sum(
            _pnl(case) for case in skipped if (value := excess(case)) is not None and value < 0
        ),
        "losses_avoided_pct": _mean([-value for value in avoided]),
        "good_trades_missed_count": len(missed),
        "good_trades_missed_usd": _sum(
            _pnl(case) for case in skipped if (value := excess(case)) is not None and value > 0
        ),
    }


def _holdout(cases: tuple[Case, ...], decisions: dict[str, Decisions]) -> dict[str, dict[str, float | int | None]]:
    count = _holdout_count(len(cases))
    if count == 0:
        return {}
    tail = cases[-count:]
    return {arm: _metrics(tail, decisions[arm]) for arm in ARMS}


def _holdout_count(total: int) -> int:
    if total < 2:
        return 0
    return min(max(1, round(HOLDOUT_FRACTION * total)), total - 1)


def _series(cases: tuple[Case, ...], decisions: dict[str, Decisions]) -> tuple[EvalDaySeries, ...]:
    """Each arm's running total excess at the close of every decision day, so a render can plot the curve."""

    days = sorted({as_utc(case.decided_at).date() for case in cases})
    if not days:
        return ()
    by_day: dict[str, dict[date, float]] = {arm: {} for arm in ARMS}
    for case in cases:
        day = as_utc(case.decided_at).date()
        for arm in ARMS:
            value = _taken(case, decisions[arm][case.id])
            if value is not None:
                by_day[arm][day] = by_day[arm].get(day, 0.0) + value
    series: list[EvalDaySeries] = []
    for arm in ARMS:
        running = 0.0
        for day in days:
            running += by_day[arm].get(day, 0.0)
            series.append(EvalDaySeries(day=day.isoformat(), arm=arm, cumulative_excess_pct=running))
    return tuple(series)


def _deltas(
    cases: tuple[Case, ...], decisions: dict[str, Decisions], *, seed: int
) -> dict[str, dict[str, float | int | None]]:
    """The paired delta on the positions each arm took, with every pair it could not price counted."""

    pairs: list[tuple[Case, float, float]] = []
    for case in cases:
        base = _taken(case, decisions[BASELINE][case.id])
        treat = _taken(case, decisions[TREATMENT][case.id])
        if base is None or treat is None:
            continue
        pairs.append((case, base, treat))
    if not pairs:
        return {}
    base_mean = _mean([base for _, base, _ in pairs])
    treat_mean = _mean([treat for _, _, treat in pairs])
    if base_mean is None or treat_mean is None:
        return {}
    observed = treat_mean - base_mean
    low, high = _bootstrap(pairs, seed=seed)
    return {
        f"{TREATMENT} - {BASELINE}": {
            "mean_excess_pct": observed,
            "ci_low": low,
            "ci_high": high,
            "dropped_pair_count": len(cases) - len(pairs),
        }
    }


def _bootstrap(pairs: list[tuple[Case, float, float]], *, seed: int) -> tuple[float, float]:
    blocks: dict[date, list[tuple[float, float]]] = {}
    for case, base, treat in pairs:
        blocks.setdefault(as_utc(case.decided_at).date(), []).append((base, treat))
    groups = list(blocks.values())
    rng = Random(seed)
    samples: list[float] = []
    for _ in range(RESAMPLES):
        picked = [groups[rng.randrange(len(groups))] for _ in groups]
        base = [value for group in picked for value, _ in group]
        treat = [value for group in picked for _, value in group]
        samples.append(sum(treat) / len(treat) - sum(base) / len(base))
    samples.sort()
    low = _quantile(samples, (1.0 - CONFIDENCE) / 2.0)
    high = _quantile(samples, 1.0 - (1.0 - CONFIDENCE) / 2.0)
    return low, high


def _quantile(values: list[float], q: float) -> float:
    position = q * (len(values) - 1)
    lower = int(position)
    upper = min(lower + 1, len(values) - 1)
    weight = position - lower
    return values[lower] * (1.0 - weight) + values[upper] * weight


def _checklist(case: Case) -> DecisionHint:
    try:
        from prior.checklist.decision import decide as checklist_decide
        from prior.checklist.models import Context, Fact

        facts = {
            key: Fact(value=value, as_of=case.decided_at)
            for key, value in case.snapshot.facts.items()
            if not isinstance(value, (dict, list))
        }
        context = Context(
            mint=case.instrument.mint,
            synthetic=case.synthetic,
            decision_time=case.decided_at,
            facts=facts,
        )
        result = checklist_decide(context, [])
    except (TypeError, ValueError):
        return PROCEED
    return SKIP if result.action == "decline" else PROCEED


def _weighted(case: Case, decision: tuple[DecisionHint, float | None]) -> float | None:
    value = excess(case)
    if value is None:
        return None
    if decision[0] == SKIP:
        return 0.0
    multiplier = decision[1] if decision[1] is not None else 1.0
    return value * multiplier


def _taken(case: Case, decision: tuple[DecisionHint, float | None]) -> float | None:
    """The case's excess as a position this decision took. A recorded skip took none, so it carries no return."""

    if case.action == "skip":
        return None
    return _weighted(case, decision)


def _derangement(ids: list[str], seed: int) -> dict[str, str]:
    if len(ids) < 2:
        return {}
    shift = (seed % (len(ids) - 1)) + 1
    return {case_id: ids[(index + shift) % len(ids)] for index, case_id in enumerate(ids)}


def _pnl(case: Case) -> float | None:
    return getattr(getattr(case, "outcome", None), "pnl_usd", None)


def _sum(values: Iterable[float | None]) -> float | None:
    kept = [value for value in values if value is not None]
    return sum(kept) if kept else None


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None
