"""Advisory recall. A matched skip rule hints skip. Otherwise proceed."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import uuid4

from prior.core.conditions import matches
from prior.core.errors import PriorError
from prior.core.models import RecallResult, RuleVersion, Snapshot
from prior.core.retrieval import retrieval_items
from prior.core.time import VisibleAt, as_utc
from prior.services import similar
from prior.services.policy import decide


def recall(
    visible: VisibleAt,
    snapshot: Snapshot,
    as_of: datetime,
    *,
    agent_id: str,
    subject_id: str | None = None,
    trace_id: str | None = None,
    exclude_case_ids: tuple[str, ...] = (),
) -> RecallResult:
    cutoff = as_utc(as_of)
    if snapshot.seen_at > cutoff:
        raise PriorError(
            "time_order_violation",
            "snapshot.seen_at must be at or before the recall cutoff",
            field="snapshot.seen_at",
        )
    if visible.as_of != cutoff:
        raise ValueError("recall must use the visible_at result for the same cutoff")
    scoped = _in_scope(
        visible.rule_versions,
        agent_id,
        subject_id,
        closed=visible.closed_rule_versions,
    )
    rules: list[dict[str, Any]] = []
    playbooks: list[dict[str, Any]] = []
    for version in scoped:
        matched = matches(version.condition, snapshot.facts, cutoff)
        view = _view(version, matched)
        if version.kind == "playbook":
            playbooks.append(view)
        else:
            rules.append(view)
    mint = snapshot.facts.get("mint")
    neighbours = similar.nearest(
        snapshot.facts,
        visible.cases,
        as_of=cutoff,
        mint=mint if isinstance(mint, str) else None,
        subject_id=subject_id,
        exclude_ids=exclude_case_ids,
    )
    similar_cases = similar.summaries(neighbours)
    hint, multiplier = decide(
        snapshot.facts,
        rules=scoped,
        neighbours=neighbours,
        cutoff=cutoff,
    )
    retrieved = retrieval_items(rules=rules, playbooks=playbooks, similar_cases=similar_cases)
    known = [item.known_at for item in retrieved]
    return RecallResult(
        trace_id=trace_id or f"tr_{uuid4().hex}",
        as_of=cutoff,
        decision_hint=hint,
        size_multiplier=multiplier,
        rules=tuple(rules),
        playbooks=tuple(playbooks),
        similar_cases=similar_cases,
        retrieved=tuple(retrieved),
        max_known_at=max(known) if known else None,
    )


def _view(version: RuleVersion, matched: bool) -> dict[str, Any]:
    return {
        "id": version.id,
        "handle": version.handle,
        "version": version.version,
        "kind": version.kind,
        "condition": version.condition,
        "scope": "subject" if version.subject_id is not None else "agent",
        "effect": version.effect.model_dump(mode="json"),
        "text": version.text,
        "matched": matched,
        "known_at": version.known_at,
        "subject_id": version.subject_id,
    }


def _in_scope(
    versions: tuple[RuleVersion, ...],
    agent_id: str,
    subject_id: str | None,
    *,
    closed: tuple[RuleVersion, ...] = (),
) -> tuple[RuleVersion, ...]:
    """Current versions for this agent. A subject version overrides its agent twin.

    A closed subject version still suppresses the twin: pausing a subject rule must not
    hand the subject back to the agent rule it overrode.
    """

    scoped = [version for version in versions if version.agent_id == agent_id]
    current = [version for version in scoped if version.status == "current"]
    subjects = {
        version.handle
        for version in (*scoped, *(item for item in closed if item.agent_id == agent_id))
        if subject_id is not None and version.subject_id == subject_id
    }
    found: list[RuleVersion] = []
    for version in current:
        if version.subject_id is None:
            if version.handle not in subjects:
                found.append(version)
        elif version.subject_id == subject_id:
            found.append(version)
    return tuple(found)
