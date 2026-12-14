"""Overview: the console's first screen, every number sliced at as_of."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Iterable

from fastapi.responses import JSONResponse

from prior.core.models import Case, Outcome, RuleChange, RuleVersion
from prior.core.time import as_utc, format_utc
from prior.services.execution_quality import window_summary
from prior.services.runner import DEFERRED

from prior.api.routes.common import (
    POSITIVE_LABELS,
    Context,
    as_of,
    case_out,
    outcomes_by_case,
    saved_usd,
    window,
)


def get_overview(ctx: Context) -> JSONResponse:
    cutoff = as_of(ctx.query)
    name, span = window(ctx.query)
    view = ctx.store.visible_at(cutoff, agent_id=ctx.agent_id)
    cases = [case for case in view.cases if case.agent_id == ctx.agent_id]
    owned = {case.id for case in cases}
    outcomes = {case_id: outcome for case_id, outcome in outcomes_by_case(ctx.store, cutoff).items() if case_id in owned}
    rules = [rule for rule in ctx.store.memory_versions(cutoff) if rule.agent_id == ctx.agent_id]
    own_versions = {rule.id for rule in rules}
    changes = [change for change in ctx.store.rule_changes(cutoff) if change.rule_version_id in own_versions]
    checkbacks = _checkbacks(cases)

    current = _between(cases, cutoff - span, cutoff)
    previous = _between(cases, cutoff - span - span, cutoff - span)
    metrics = {
        "trades_taken": _metric(
            _taken(current),
            _taken(previous),
        ),
        "trades_skipped": _metric(
            _skipped(current),
            _skipped(previous),
        ),
        "win_rate": _metric(
            _win_rate(current, outcomes),
            _win_rate(previous, outcomes),
            digits=1,
        ),
        "losses_avoided_usd": _metric(
            _avoided(current, outcomes),
            _avoided(previous, outcomes),
            digits=2,
        ),
    }

    return JSONResponse(
        {
            "as_of": format_utc(cutoff),
            "window": name,
            "metrics": metrics,
            "daily_saved": _daily_saved(current, outcomes),
            "execution_quality": window_summary(ctx.store, current, name=name, cutoff=cutoff),
            "memory_health": _memory_health(ctx, rules, checkbacks, cutoff),
            "needs_input": _needs_input(rules, cases, outcomes, checkbacks, cutoff),
            "changes": _changes(changes, rules, cutoff - span, cutoff),
            "recent_decisions": [
                case_out(case)
                for case in sorted(current, key=lambda item: (item.decided_at, item.id), reverse=True)[:6]
            ],
        }
    )


def _metric(value: float | int, previous: float | int, *, digits: int = 0) -> dict[str, Any]:
    delta = value - previous
    return {
        "value": round(value, digits) if digits else int(value),
        "previous": round(previous, digits) if digits else int(previous),
        "delta": round(delta, digits) if digits else int(delta),
    }


def _between(cases: Iterable[Case], start: datetime, end: datetime) -> list[Case]:
    low = as_utc(start)
    high = as_utc(end)
    return [case for case in cases if low < as_utc(case.decided_at) <= high]


def _taken(cases: Iterable[Case]) -> int:
    return sum(1 for case in cases if case.action != "skip")


def _skipped(cases: Iterable[Case]) -> int:
    return sum(1 for case in cases if case.action == "skip")


def _win_rate(cases: Iterable[Case], outcomes: dict[str, Outcome]) -> float:
    settled = [outcomes[case.id] for case in cases if case.id in outcomes and outcomes[case.id].status != "pending"]
    if not settled:
        return 0.0
    wins = sum(1 for outcome in settled if outcome.label in POSITIVE_LABELS)
    return 100.0 * wins / len(settled)


def _avoided(cases: Iterable[Case], outcomes: dict[str, Outcome]) -> float:
    return sum(saved_usd(outcomes.get(case.id)) for case in cases if case.action == "skip")


def _daily_saved(cases: Iterable[Case], outcomes: dict[str, Outcome]) -> list[dict[str, Any]]:
    days: dict[date, float] = {}
    for case in cases:
        if case.action != "skip":
            continue
        outcome = outcomes.get(case.id)
        amount = saved_usd(outcome)
        if outcome is None or amount <= 0:
            continue
        day = as_utc(outcome.settled_at).date()
        days[day] = days.get(day, 0.0) + amount
    return [
        {"day": day.isoformat(), "saved_usd": round(amount, 2)}
        for day, amount in sorted(days.items())
    ]


def _checkbacks(cases: Iterable[Case]) -> list[tuple[str, str, datetime]]:
    """The visible view already carries each case's check-backs with their latest reading."""
    return [
        (item.id, _checkback_state(item), as_utc(item.due_at))
        for case in cases
        for item in case.check_backs
    ]


def _checkback_state(item) -> str:
    if item.status == "settled":
        return "settled"
    if item.status == "expired":
        return "expired"
    if item.status == "failed":
        return "deferred" if item.error == DEFERRED else "failed"
    return "pending"


def _memory_health(
    ctx: Context,
    rules: list[RuleVersion],
    checkbacks: list[tuple[str, str, datetime]],
    cutoff: datetime,
) -> dict[str, Any]:
    passed, total = ctx.store.replay_audit_counts(ctx.agent_id, cutoff)
    learned = max((as_utc(rule.known_at) for rule in rules), default=None)
    failed = sum(1 for _, state, _ in checkbacks if state == "failed")
    deferred = sum(1 for _, state, _ in checkbacks if state == "deferred")
    overdue = sum(1 for _, state, due in checkbacks if state == "pending" and due < cutoff)
    expired = sum(1 for _, state, _ in checkbacks if state == "expired")
    return {
        "rules_active": sum(1 for rule in rules if rule.status == "current"),
        "rules_waiting": sum(1 for rule in rules if rule.status == "proposed"),
        "last_rule_learned": format_utc(learned) if learned is not None else None,
        "replay": {"passed": passed, "total": total},
        "late_checkbacks": failed + overdue,
        "deferred_checkbacks": deferred,
        "expired_checkbacks": expired,
    }


def _needs_input(
    rules: list[RuleVersion],
    cases: list[Case],
    outcomes: dict[str, Outcome],
    checkbacks: list[tuple[str, str, datetime]],
    cutoff: datetime,
) -> list[str]:
    proposed = sum(1 for rule in rules if rule.status == "proposed")
    disputed = sum(1 for outcome in outcomes.values() if getattr(outcome, "disputed", False))
    failed = sum(1 for _, state, _ in checkbacks if state == "failed")
    deferred = sum(1 for _, state, _ in checkbacks if state == "deferred")
    overdue = sum(1 for _, state, due in checkbacks if state == "pending" and due < cutoff)
    found: list[str] = []
    if proposed:
        found.append(f"{proposed} rule version{'s' if proposed != 1 else ''} await approval.")
    if disputed:
        found.append(f"{disputed} outcome{'s' if disputed != 1 else ''} disputed.")
    if failed or deferred:
        found.append(f"{failed} check-back{'s' if failed != 1 else ''} failed, {deferred} deferred.")
    if overdue:
        found.append(f"{overdue} check-back{'s' if overdue != 1 else ''} past due.")
    return found


def _changes(
    changes: list[RuleChange],
    rules: list[RuleVersion],
    start: datetime,
    end: datetime,
) -> list[str]:
    low = as_utc(start)
    high = as_utc(end)
    known = {rule.id: rule for rule in rules}
    recent = [
        change
        for change in changes
        if low < as_utc(change.at) <= high and change.rule_version_id in known
    ]
    recent.sort(key=lambda change: (as_utc(change.at), change.id), reverse=True)
    found: list[str] = []
    for change in recent[:10]:
        rule = known[change.rule_version_id]
        found.append(f"{rule.handle} v{rule.version} was {change.change}.")
    return found


ROUTES = [
    ("/overview", "GET", "read", get_overview),
]
