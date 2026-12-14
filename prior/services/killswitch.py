"""Pause a current rule when its rolling 30-day edge turns negative. Append-only, never backdates."""

from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256

from prior.core.models import Case, RuleChange, RuleVersion
from prior.core.time import as_utc
from prior.services.policy import excess
from prior.store.ports import CaseStore

WINDOW = timedelta(days=30)
MIN_FIRES = 10


def pause_failing(
    store: CaseStore,
    *,
    now: datetime,
    agent_id: str | None = None,
    window: timedelta = WINDOW,
    min_fires: int = MIN_FIRES,
) -> tuple[RuleChange, ...]:
    """Pause every current rule whose fired outcomes average a loss over the window."""
    clock = as_utc(now)
    start = clock - window
    rules = tuple(
        rule
        for rule in store.rule_versions(clock)
        if rule.status == "current" and (agent_id is None or rule.agent_id == agent_id)
    )
    if not rules:
        return ()
    cases = tuple(
        case
        for case in store.cases(clock)
        if agent_id is None or case.agent_id == agent_id
    )
    changes: list[RuleChange] = []
    for rule in rules:
        values = [
            value
            for case in cases
            if _fired(case, rule) and (value := _edge(case, start=start, clock=clock)) is not None
        ]
        if len(values) < min_fires or sum(values) / len(values) >= 0:
            continue
        changes.append(
            store.record_rule_change(
                RuleChange(
                    id=change_id(rule.id, "paused", start),
                    rule_version_id=rule.id,
                    change="paused",
                    at=clock,
                    known_at=clock,
                    synthetic=rule.synthetic,
                )
            )
        )
    return tuple(changes)


def change_id(rule_version_id: str, change: str, start: datetime) -> str:
    digest = sha256(f"{rule_version_id}:{change}:{as_utc(start).isoformat()}".encode()).hexdigest()[:20]
    return f"rc_{digest}"


def _fired(case: Case, rule: RuleVersion) -> bool:
    recalled = case.recalled
    if recalled is None:
        return False
    return any(
        item.type == "rule" and item.id == rule.id and item.matched is True
        for item in recalled.retrieved
    )


def _edge(case: Case, *, start: datetime, clock: datetime) -> float | None:
    outcome = case.outcome
    if outcome is None or getattr(outcome, "status", None) != "settled":
        return None
    known = as_utc(outcome.known_at)
    if known < start or known > clock:
        return None
    return excess(case)


def resume_passing(
    store: CaseStore,
    *,
    now: datetime,
    agent_id: str | None = None,
    window: timedelta = WINDOW,
    min_fires: int = MIN_FIRES,
) -> tuple[RuleChange, ...]:
    """Resume a paused rule whose rolling edge has turned non-negative again.

    Paused rules are read from the closed view (`status == "paused"`); a later
    `resumed` change reopens the version in `_closed_rules` (latest change wins).
    Requires the same `min_fires` observations in-window at a non-negative mean,
    so a resume is evidence-based, not a timer.

    Two versions are never resumed. A version superseded by a newer *live* one
    (`current`/`paused` in the closed view) stays closed even if its own fires
    pass — resuming it would put two live versions of one rule in front of the
    policy. A merely *proposed* newer version does not supersede: consolidation
    re-proposes the same handle at version 1, and the paused version is still
    the one the policy ran under, with the only fires `_fired` can match. And a
    version *written* as `paused` (the API/console pause, which stores a new
    paused payload) is a human decision: the kill-switch only ever pauses by
    change, so the stored payload of a kill-switch pause still reads `current`,
    and only those are eligible. A human pause is undone by a human, never by a
    tick.
    """
    clock = as_utc(now)
    start = clock - window
    # Paused versions leave the live view (valid_to set); read the closed view.
    reader = getattr(store, "memory_versions", None) or store.rule_versions
    known = tuple(reader(clock))
    # Newest *live* version per rule_id: proposed versions never supersede (see
    # docstring). Ordering mirrors `_newest` in the API rules route.
    newest_live: dict[str, RuleVersion] = {}
    for rule in known:
        if rule.status not in ("current", "paused"):
            continue
        current = newest_live.get(rule.rule_id)
        if current is None or (rule.version, rule.known_at, rule.id) > (
            current.version,
            current.known_at,
            current.id,
        ):
            newest_live[rule.rule_id] = rule
    # Stored payload statuses, when the store exposes them: a payload written
    # `paused` is a human pause; a kill-switch pause is a change on a `current`
    # payload. Stores without raw rows (evals) carry no human pauses.
    raw_status: dict[str, str] = {}
    rows = getattr(store, "rule_rows", None)
    if rows is not None:
        raw_status = {row.id: row.status for row in rows()}
    paused = tuple(
        rule
        for rule in known
        if rule.status == "paused"
        and newest_live.get(rule.rule_id) is rule
        and raw_status.get(rule.id) != "paused"
        and (agent_id is None or rule.agent_id == agent_id)
    )
    if not paused:
        return ()
    cases = tuple(
        case for case in store.cases(clock) if agent_id is None or case.agent_id == agent_id
    )
    changes: list[RuleChange] = []
    for rule in paused:
        values = [
            value
            for case in cases
            if _fired(case, rule) and (value := _edge(case, start=start, clock=clock)) is not None
        ]
        if len(values) < min_fires or sum(values) / len(values) < 0:
            continue
        changes.append(
            store.record_rule_change(
                RuleChange(
                    id=change_id(rule.id, "resumed", start),
                    rule_version_id=rule.id,
                    change="resumed",
                    at=clock,
                    known_at=clock,
                    synthetic=rule.synthetic,
                )
            )
        )
    return tuple(changes)
