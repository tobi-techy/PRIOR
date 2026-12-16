"""Rebuild memory from storage at the decision cutoff and audit it."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from prior.core.models import AuditRule, CaseWarning, LookaheadAudit, RetrievedItem, TouchedObject, warning_id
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

    visible = store.visible_at(cutoff, decorated=False, agent_id=record.agent_id)
    rebuilt = recall(
        visible,
        record.snapshot,
        cutoff,
        agent_id=record.agent_id,
        subject_id=record.subject_id,
        trace_id=record.recalled.trace_id if record.recalled else None,
        exclude_case_ids=(record.id,),
        # The mint the stored recall ran on, never the snapshot's: a facts-only retrieval
        # would then rebuild a different neighbour set than the one it recorded.
        mint=record.recalled.mint if record.recalled is not None else None,
    )
    stored, notes = _resolve_legacy(
        visible,
        () if record.recalled is None else record.recalled.retrieved,
        agent_id=record.agent_id,
    )
    replay_match = _same(stored, rebuilt.retrieved)
    notes += _extra_cases(stored, rebuilt.retrieved)
    if not replay_match:
        violations.append("retrieval set does not match the stored decision record")

    touched: list[TouchedObject] = []
    seen: set[tuple[str, str]] = set()

    def add(type: str, object_id: str, known_at: datetime) -> None:
        if (type, object_id) in seen:
            return
        seen.add((type, object_id))
        touched.append(TouchedObject(type=type, id=object_id, known_at=known_at))

    add("case", record.id, record.known_at)
    for rule in visible.rule_versions:
        if rule.agent_id != record.agent_id or rule.status != "current":
            continue
        if rule.subject_id is not None and rule.subject_id != record.subject_id:
            continue
        add(rule.kind, rule.id, rule.known_at)
    for item in stored:
        add(item.type, item.id, item.known_at)
    case_view = store.get_case(record.id, cutoff)
    outcome = None if case_view is None else case_view.outcome
    if outcome is not None and outcome.status != "pending":
        add("outcome", f"{record.id}#v{outcome.version}", outcome.known_at)

    for obj in touched:
        if obj.known_at > cutoff:
            violations.append(f"{obj.type} {obj.id} known_at is after cutoff")
    violations.extend(_claimed_future(store, stored, cutoff))

    known = [obj.known_at for obj in touched]
    max_known = max(known) if known else None
    if max_known is not None and max_known > cutoff:
        violations.append("max_known_at is after cutoff")

    excluded = visible.excluded_as_future
    kept, hidden = _rule_lists(store, record, cutoff)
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
        notes=notes,
        visible=kept,
        excluded=hidden,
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


def _resolve_legacy(
    visible: Any,
    stored: tuple[RetrievedItem, ...],
    *,
    agent_id: str | None = None,
) -> tuple[tuple[RetrievedItem, ...], tuple[str, ...]]:
    """Point stored handle ids at the version that was current at the cutoff.

    Older clients stored a rule's handle where the audit set now carries the version
    id. The case is left exactly as it was recorded; replay only resolves the id it
    reads, and says so, so a decision the client could not otherwise replay still
    audits against the rules it names.

    A handle is derived from the condition, so two agents can share one. The map is
    this agent's versions only; a foreign version id must not come back in the notes
    or the objects the lineage lists.
    """
    current: dict[str, Any] = {}
    for version in visible.rule_versions:
        if version.status != "current":
            continue
        if agent_id is not None and version.agent_id != agent_id:
            continue
        seen = current.get(version.handle)
        if seen is None or version.version > seen.version:
            current[version.handle] = version
    known = {case.id for case in visible.cases} | {version.id for version in visible.rule_versions}
    resolved: list[RetrievedItem] = []
    notes: list[str] = []
    for item in stored:
        version = current.get(item.id) if item.type != "case" and item.id not in known else None
        if version is None:
            resolved.append(item)
            continue
        resolved.append(
            item.model_copy(
                update={"id": version.id, "handle": item.handle or item.id, "known_at": version.known_at}
            )
        )
        notes.append(f"legacy handle {item.id} resolved to {version.id}")
    return tuple(resolved), tuple(notes)


def _same(stored: tuple[RetrievedItem, ...], rebuilt: tuple[RetrievedItem, ...]) -> bool:
    """Rules and playbooks must match exactly; a similar case only if the record names it.

    The decision's evidence is the rule set, so a rule the rebuild sees and the record
    does not is a mismatch. A neighbour case the decision was not shown is not evidence
    of lookahead, and a record written before the audit set carried cases cannot name
    one, so the rebuilt set may carry similar cases the record does not. Every case the
    record does name must still be in the rebuilt set, with the same fields.
    """
    if _key(stored, "rule", "playbook") != _key(rebuilt, "rule", "playbook"):
        return False
    rebuilt_cases = {item.id: item for item in rebuilt if item.type == "case"}
    for item in stored:
        if item.type != "case":
            continue
        seen = rebuilt_cases.get(item.id)
        if seen is None or _item(seen) != _item(item):
            return False
    return True


def _extra_cases(stored: tuple[RetrievedItem, ...], rebuilt: tuple[RetrievedItem, ...]) -> tuple[str, ...]:
    named = {item.id for item in stored if item.type == "case"}
    extra = sorted(item.id for item in rebuilt if item.type == "case" and item.id not in named)
    if not extra:
        return ()
    return (f"rebuilt recall carries {len(extra)} similar case(s) the record does not name: {', '.join(extra)}",)


def _key(items: tuple[RetrievedItem, ...], *types: str) -> tuple[tuple[object, ...], ...]:
    return tuple(sorted(_item(item) for item in items if item.type in types))


def _item(item: RetrievedItem) -> tuple[object, ...]:
    return (item.type, item.id, item.known_at, item.matched, item.score)


def _rule_lists(store: Store, record: Any, cutoff: datetime) -> tuple[tuple[AuditRule, ...], tuple[AuditRule, ...]]:
    """Rules this agent could see at the cutoff, and the ones known only later.

    `visible_at` is the gate. A rule whose known_at is after the cutoff is excluded, never listed
    as visible. Future rows come from the decode that gate already read, not a second walk.
    """
    seen = store.visible_at(cutoff, decorated=False, agent_id=record.agent_id)
    visible_ids = {rule.id for rule in seen.rule_versions}

    def listed(rule: Any) -> AuditRule:
        return AuditRule(
            kind=rule.kind,
            id=rule.id,
            handle=rule.handle,
            known_at=rule.known_at,
            text=rule.text,
        )

    def own(rule: Any) -> bool:
        if rule.agent_id != record.agent_id:
            return False
        return rule.subject_id is None or rule.subject_id == record.subject_id

    kept = tuple(listed(rule) for rule in seen.rule_versions if own(rule) and rule.status == "current")
    hidden = tuple(
        listed(rule)
        for rule in store.rule_rows()
        if own(rule) and rule.id not in visible_ids and rule.known_at > cutoff
    )
    return kept, hidden


def _claimed_future(store: Store, stored: tuple[RetrievedItem, ...], cutoff: datetime) -> list[str]:
    found: list[str] = []
    for item in stored:
        known = store.known_at(item.id)
        if known is None:
            found.append(f"stored retrieval {item.type} {item.id} is not in storage")
        elif known > cutoff:
            found.append(f"stored retrieval {item.type} {item.id} has known_at after cutoff")
    return found
