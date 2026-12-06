"""Rebuild memory from storage at the decision cutoff and audit it."""

from __future__ import annotations

from datetime import datetime

from prior.core.models import CaseWarning, LookaheadAudit, RetrievedItem, TouchedObject, warning_id
from prior.core.time import as_utc
from prior.sdk.time import utc_now
from prior.recall import recall
from prior.store import Store


def replay(store: Store, case_id: str, *, now: datetime | None = None) -> LookaheadAudit:
    record = store.decision_record(case_id)
    cutoff = as_utc(record.decided_at)
    violations: list[str] = []
    if record.recalled is not None and as_utc(record.recalled.cutoff) != cutoff:
        violations.append("recalled.cutoff is not decided_at")

    visible = store.visible_at(cutoff, decorated=False)
    rebuilt = recall(
        visible,
        record.snapshot,
        cutoff,
        agent_id=record.agent_id,
        subject_id=record.subject_id,
        trace_id=record.recalled.trace_id if record.recalled else None,
    )
    stored = () if record.recalled is None else record.recalled.retrieved
    replay_match = _same(stored, rebuilt.retrieved)
    if not replay_match:
        violations.append("retrieval set does not match the stored decision record")

    touched = [TouchedObject(type="case", id=record.id, known_at=record.known_at)]
    for rule in visible.rule_versions:
        if rule.agent_id != record.agent_id or rule.status != "current":
            continue
        if rule.subject_id is not None and rule.subject_id != record.subject_id:
            continue
        touched.append(TouchedObject(type=rule.kind, id=rule.id, known_at=rule.known_at))
    case_view = store.get_case(record.id, cutoff)
    outcome = None if case_view is None else case_view.outcome
    if outcome is not None and outcome.status != "pending":
        touched.append(
            TouchedObject(
                type="outcome",
                id=f"{record.id}#v{outcome.version}",
                known_at=outcome.known_at,
            )
        )

    for obj in touched:
        if obj.known_at > cutoff:
            violations.append(f"{obj.type} {obj.id} known_at is after cutoff")
    violations.extend(_claimed_future(store, stored, cutoff))

    known = [obj.known_at for obj in touched]
    max_known = max(known) if known else None
    if max_known is not None and max_known > cutoff:
        violations.append("max_known_at is after cutoff")

    excluded = visible.excluded_as_future
    passed = replay_match and not violations and (max_known is None or max_known <= cutoff)
    if not passed:
        _warn(store, record.id, violations, now)
    return LookaheadAudit(
        case_id=record.id,
        cutoff=cutoff,
        replay_match=replay_match,
        objects_touched=len(touched),
        objects=tuple(touched),
        max_known_at=max_known,
        violations=tuple(violations),
        excluded_as_future={
            "outcomes": excluded.outcomes,
            "rule_versions": excluded.rule_versions,
            "cases": excluded.cases,
        },
        passed=passed,
    )


def _warn(store: Store, case_id: str, violations: list[str], now: datetime | None) -> None:
    """Persist the replay-stage warning only when the store offers append_warning."""
    append = getattr(store, "append_warning", None)
    if append is None:
        return
    text = "; ".join(violations) if violations else "replay_match is false"
    append(
        CaseWarning(
            id=warning_id(case_id, "replay", text),
            case_id=case_id,
            stage="replay",
            text=text,
            known_at=as_utc(now) if now is not None else utc_now(),
            synthetic=store.decision_record(case_id).synthetic,
        )
    )


def _same(stored: tuple[RetrievedItem, ...], rebuilt: tuple[RetrievedItem, ...]) -> bool:
    def key(items: tuple[RetrievedItem, ...]) -> tuple[tuple[object, ...], ...]:
        return tuple(sorted((item.type, item.id, item.known_at, item.matched, item.score) for item in items))

    return key(stored) == key(rebuilt)


def _claimed_future(store: Store, stored: tuple[RetrievedItem, ...], cutoff: datetime) -> list[str]:
    found: list[str] = []
    for item in stored:
        known = store.known_at(item.id)
        if known is None:
            found.append(f"stored retrieval {item.type} {item.id} is not in storage")
        elif known > cutoff:
            found.append(f"stored retrieval {item.type} {item.id} has known_at after cutoff")
    return found
