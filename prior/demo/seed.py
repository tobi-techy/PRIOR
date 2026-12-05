"""Prepare the canonical demo agent: replayed cases, recorded cases, a replay eval, demo rules.

The replay set and the memecoin fixture are the only inputs. Nothing here is recorded live and
nothing is invented: every case is a real decision that was recorded once, and the demo rules
are marked synthetic because no gate measured them.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from prior.core.conditions import matches
from prior.core.errors import PriorError
from prior.core.models import Agent, Case, RuleEffect, RuleVersion
from prior.core.time import as_utc
from prior.services.evals import walk_forward
from prior.services.settle import settle_from_readings
from prior.store.sqlite import Store, apply_reading

DEMO_AGENT = "ag_demo"
DEMO_NAME = "Prior demo"
DEMO_DATASET = Path("evals/dataset.json")
DEMO_FIXTURE = Path("scripts/demo/fixtures/memecoin-bb84.json")

TEMPLATES = ("full", "lite")
DEMO_LITE_CASES = 48
LITE_RULES = 12
LITE_CURRENT = 10

# The facts the lite template writes rules over, and the side of the line each one guards.
_LITE_FACTS: tuple[tuple[str, str], ...] = (
    ("volume_usd", "<"),
    ("market_cap_usd", "<"),
    ("return_7d_pct", "<="),
    ("return_24h_pct", "<="),
    ("sol_return_24h_pct", "<="),
    ("return_1h_pct", "<="),
)
_LITE_LABELS = {
    "volume_usd": "24h volume in dollars",
    "market_cap_usd": "market cap in dollars",
    "return_7d_pct": "7-day return, in percent",
    "return_24h_pct": "24-hour return, in percent",
    "sol_return_24h_pct": "SOL's 24-hour return, in percent",
    "return_1h_pct": "1-hour return, in percent",
}
_LITE_RANKS = (0.1, 0.25, 0.5)


@dataclass(frozen=True, slots=True)
class DemoRule:
    """A rule the demo agent carries, written without a screen because no gate ran on it."""

    handle: str
    status: str
    condition: dict[str, Any]
    effect: RuleEffect
    text: str


DEMO_RULES: tuple[DemoRule, ...] = (
    DemoRule(
        handle="R-volume_usd-lt-250000",
        status="current",
        condition={"all": [{"fact": "volume_usd", "op": "<", "value": 250000.0}]},
        effect=RuleEffect(type="skip"),
        text="Skip a token whose 24h volume is under $250,000: at that depth the fill is mostly slippage.",
    ),
    DemoRule(
        handle="R-return_7d_pct-le--20",
        status="proposed",
        condition={"all": [{"fact": "return_7d_pct", "op": "<=", "value": -20.0}]},
        effect=RuleEffect(type="size_multiplier", value=0.5),
        text=(
            "Halve the size when a token is down more than 20% over seven days: "
            "the trend and the entry fight each other."
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class SeedReport:
    """What the seed wrote, in the order the console reads it."""

    agent: str
    replay_cases: int
    recorded_cases: int
    outcomes: int
    pending_check_backs: int
    rules: tuple[str, ...]
    eval_id: str
    eval_cases: int
    template: str = "full"

    def as_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "replay_cases": self.replay_cases,
            "recorded_cases": self.recorded_cases,
            "outcomes": self.outcomes,
            "pending_check_backs": self.pending_check_backs,
            "rules": list(self.rules),
            "eval_id": self.eval_id,
            "eval_cases": self.eval_cases,
            "template": self.template,
        }


def seed(
    store: Store,
    *,
    agent: str = DEMO_AGENT,
    now: datetime | None = None,
    dataset: str | Path = DEMO_DATASET,
    fixture: str | Path = DEMO_FIXTURE,
    template: str = "full",
) -> SeedReport:
    """Write the demo agent into `store`. Refuses an agent that already holds cases."""

    if template not in TEMPLATES:
        raise PriorError(
            "invalid_request", f"template must be one of {', '.join(TEMPLATES)}", field="template"
        )
    clock = as_utc(now or datetime.now(timezone.utc))
    held = [case for case in store.cases(clock) if case.agent_id == agent]
    if held:
        raise PriorError(
            "conflict",
            f"agent {agent} already holds {len(held)} cases; seed a fresh database",
            field="agent",
        )
    store.record_agent(Agent(id=agent, name=DEMO_NAME, created_at=clock))
    replay = _replay_cases(Path(dataset))
    if template == "lite":
        replay = replay[-DEMO_LITE_CASES:]
    recorded = _recorded_cases(Path(fixture))
    outcomes = 0
    for case, readings in replay:
        outcomes += _write_replay_case(store, case, readings, agent=agent)
    for case in recorded:
        store.record_case(case.model_copy(update={"agent_id": agent}))
    rules = _write_rules(store, agent=agent, clock=clock, template=template)
    report = walk_forward(store, now=clock, agent_id=agent)
    cases = tuple(
        case for case in store.cases(clock) if case.agent_id == agent
    )
    return SeedReport(
        agent=agent,
        replay_cases=len(replay),
        recorded_cases=len(recorded),
        outcomes=outcomes,
        pending_check_backs=sum(
            1
            for case in cases
            for checkback in store.case_checkbacks(case.id)
            if _open(store, checkback)
        ),
        rules=tuple(rules),
        eval_id=report.id,
        eval_cases=report.cases or 0,
        template=template,
    )


def _open(store: Store, checkback: Any) -> bool:
    """A check-back is still open when no reading has closed it, whatever its recorded row says."""
    readings = store.checkback_readings(checkback.id)
    latest = readings[-1] if readings else None
    return apply_reading(checkback, latest).status == "pending"


def _replay_cases(path: Path) -> list[tuple[Case, tuple[Any, ...]]]:
    """The frozen replay set, sorted the way the replay store orders it."""
    load = _replay_loader(path)
    if not path.exists():
        raise PriorError("not_found", f"no replay set at {path}", field="dataset")
    items = sorted(load(path).items, key=lambda item: (as_utc(item.case.decided_at), item.case.id))
    return [(item.case, tuple(item.readings)) for item in items]


def _replay_loader(path: Path) -> Any:
    """`evals` ships with the checkout, not with the wheel, so the dataset names its own root."""
    try:
        from evals.set import load
    except ModuleNotFoundError:
        root = next(
            (parent for parent in path.resolve().parents if (parent / "evals" / "set.py").exists()),
            None,
        )
        if root is None or str(root) in sys.path:
            raise PriorError(
                "not_found",
                f"the replay set needs the repository that holds evals/set.py: {path}",
                field="dataset",
            )
        sys.path.insert(0, str(root))
        from evals.set import load

    return load


def _recorded_cases(path: Path) -> list[Case]:
    """The recorded fixture, which carries the one real token the demo shows end to end."""
    if not path.exists():
        raise PriorError("not_found", f"no recorded fixture at {path}", field="fixture")
    import json

    payload = json.loads(path.read_text())
    return [Case.model_validate(case) for case in payload["cases"]]


def _write_replay_case(store: Store, case: Case, readings: tuple[Any, ...], *, agent: str) -> int:
    """Record one replayed decision with its readings, and settle it when the readings settle."""
    written = case.model_copy(update={"agent_id": agent, "check_backs": (), "outcome": None, "warnings": ()})
    store.record_case(written)
    due = {checkback.horizon: checkback.id for checkback in store.case_checkbacks(written.id)}
    for reading in readings:
        expected = due.get(reading.horizon)
        if expected is None:
            raise PriorError(
                "invalid_request",
                f"{written.id} has no {reading.horizon} check-back to attach a reading to",
                field="dataset",
            )
        store.append_checkback_reading(reading.model_copy(update={"checkback_id": expected, "case_id": written.id}))
    found = tuple(reading for horizon in due for reading in store.checkback_readings(due[horizon]))
    outcome = settle_from_readings(store.decision_record(written.id), found, previous=None)
    if outcome is None:
        return 0
    store.record_outcome(outcome)
    return 1


def _write_rules(store: Store, *, agent: str, clock: datetime, template: str = "full") -> list[str]:
    """The demo rules, each citing the seeded cases its condition actually matches."""
    cases = tuple(case for case in store.cases(clock) if case.agent_id == agent)
    chosen = _lite_rules(cases) if template == "lite" else DEMO_RULES
    written: list[str] = []
    for rule in chosen:
        evidence = tuple(
            case.id for case in cases if matches(rule.condition, case.snapshot.facts, case.decided_at)
        )
        if not evidence:
            raise PriorError(
                "invalid_request",
                f"{rule.handle} matches none of the seeded cases, so it cannot cite evidence",
                field="condition",
            )
        store.record_rule(
            RuleVersion(
                id=f"rv_{rule.handle}_{clock.strftime('%Y%m%dT%H%M%S%f')}",
                rule_id=f"rule_{rule.handle}",
                handle=rule.handle,
                agent_id=agent,
                condition=rule.condition,
                effect=rule.effect,
                text=rule.text,
                evidence=evidence,
                valid_from=clock,
                known_at=clock,
                status=rule.status,
                inputs=evidence,
                synthetic=True,
            )
        )
        written.append(f"{rule.handle} ({rule.status}, {len(evidence)} evidence)")
    return written


def _lite_rules(cases: tuple[Case, ...]) -> tuple[DemoRule, ...]:
    """Rules drawn from the lite book's own facts: one per threshold a real share of it crosses.

    Nothing here is invented: each threshold is a value one of the seeded cases carries, each
    rule cites the cases it matches, and its text says how many of them it covers. The rules
    with the most evidence are current and the weakest few stay proposed.
    """
    total = len(cases)
    found: dict[str, tuple[int, DemoRule]] = {}
    for fact, op in _LITE_FACTS:
        values = sorted(
            value
            for case in cases
            for value in (case.snapshot.facts.get(fact),)
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        )
        if len(values) < 4:
            continue
        for rank in _LITE_RANKS:
            value = _rounded(values[min(len(values) - 1, int(rank * len(values)))])
            condition = {"all": [{"fact": fact, "op": op, "value": value}]}
            matched = sum(1 for case in cases if matches(condition, case.snapshot.facts, case.decided_at))
            if matched < 2 or matched * 10 < total:
                continue
            handle = _lite_handle(fact, op, value)
            found[handle] = (
                matched,
                DemoRule(
                    handle=handle,
                    status="current",
                    condition=condition,
                    effect=RuleEffect(type="skip") if op == "<" else RuleEffect(type="size_multiplier", value=0.5),
                    text=_lite_text(fact, op, value, matched, total),
                ),
            )
    ranked = sorted(found.items(), key=lambda item: (-item[1][0], item[0]))[:LITE_RULES]
    return tuple(
        replace(rule, status="current" if index < LITE_CURRENT else "proposed")
        for index, (_handle, (_count, rule)) in enumerate(ranked)
    )


def _lite_handle(fact: str, op: str, value: float) -> str:
    return f"R-{fact}-{'lt' if op == '<' else 'le'}-{_number(value).replace(',', '').replace('.', '_')}"


def _lite_text(fact: str, op: str, value: float, matched: int, total: int) -> str:
    label = _LITE_LABELS[fact]
    number = _number(value)
    if op == "<":
        return f"Skip a token whose {label} is under {number}: {matched} of {total} demo cases sit below that line."
    return f"Halve the size when {label} is {number} or lower: {matched} of {total} demo cases sit at or below that line."


def _rounded(value: float) -> float:
    return float(f"{value:.6g}")


def _number(value: float) -> str:
    return f"{value:,.2f}".rstrip("0").rstrip(".")
