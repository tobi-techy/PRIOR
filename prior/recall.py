"""Advisory recall. A matched skip rule hints skip. Otherwise proceed."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from prior.core.conditions import matches
from prior.core.errors import PriorError
from prior.core.models import Case, RecallResult, RuleVersion, Snapshot
from prior.core.retrieval import retrieval_items
from prior.core.time import VisibleAt, as_utc
from prior.services import similar
from prior.services.policy import decide
from prior.services.similar import Neighbour


@dataclass(frozen=True)
class Retrieval:
    """One recall, and what each of its steps cost.

    The decision path needs the neighbours it scored and the time each stage took for its
    trace; handing them back here is what keeps a decision from running the retrieval twice.
    """

    result: RecallResult
    neighbours: tuple[Neighbour, ...]
    rules_ms: float
    similar_ms: float
    decide_ms: float


def recall(
    visible: VisibleAt,
    snapshot: Snapshot,
    as_of: datetime,
    *,
    agent_id: str,
    subject_id: str | None = None,
    trace_id: str | None = None,
    exclude_case_ids: tuple[str, ...] = (),
    mint: str | None = None,
) -> RecallResult:
    return retrieve(
        visible,
        snapshot,
        as_of,
        agent_id=agent_id,
        subject_id=subject_id,
        trace_id=trace_id,
        exclude_case_ids=exclude_case_ids,
        mint=mint,
    ).result


def retrieve(
    visible: VisibleAt,
    snapshot: Snapshot,
    as_of: datetime,
    *,
    agent_id: str,
    subject_id: str | None = None,
    trace_id: str | None = None,
    exclude_case_ids: tuple[str, ...] = (),
    mint: str | None = None,
) -> Retrieval:
    """Recall once, timing the rule match, the neighbour search and the decision separately."""
    started = time.perf_counter()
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
    # The caller's instrument wins: live snapshots carry market facts, not the token id, so
    # the mint arrives beside the snapshot and a stored fact of that name is the fallback.
    if mint is None:
        fact_mint = snapshot.facts.get("mint")
        mint = fact_mint if isinstance(fact_mint, str) else None
    rules_done = time.perf_counter()
    # Neighbours are this agent's cases. A caller that already scoped visible_at is unchanged;
    # one that did not must not retrieve, or persist, another agent's case.
    own_cases = tuple(
        case for case in visible.cases if case.agent_id == agent_id and case.id not in exclude_case_ids
    )
    weights = similar.fact_weights(own_cases, as_of=cutoff)
    neighbours = closest_cases(
        snapshot.facts,
        own_cases,
        as_of=cutoff,
        mint=mint,
        subject_id=subject_id,
        exclude_ids=exclude_case_ids,
        weights=weights or None,
    )
    similar_done = time.perf_counter()
    hint, multiplier = decide(
        snapshot.facts,
        rules=scoped,
        neighbours=neighbours,
        cutoff=cutoff,
    )
    decide_done = time.perf_counter()
    similar_cases = similar.summaries(neighbours)
    retrieved = retrieval_items(rules=rules, playbooks=playbooks, similar_cases=similar_cases)
    known = [item.known_at for item in retrieved]
    result = RecallResult(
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
    similar_ms = (similar_done - rules_done) * 1000
    decide_ms = (decide_done - similar_done) * 1000
    # `rules` keeps the rest of the retrieval, as the trace has always reported it: what is left
    # once the neighbour search and the decision are taken out of the call.
    rules_ms = (decide_done - started) * 1000 - similar_ms - decide_ms
    return Retrieval(
        result=result,
        neighbours=neighbours,
        rules_ms=max(rules_ms, 0.0),
        similar_ms=max(similar_ms, 0.0),
        decide_ms=max(decide_ms, 0.0),
    )


def closest_cases(
    facts: dict[str, Any],
    cases: tuple[Case, ...],
    *,
    as_of: datetime,
    mint: str | None,
    subject_id: str | None = None,
    exclude_ids: tuple[str, ...] = (),
    weights: dict[str, float] | None = None,
) -> tuple[Neighbour, ...]:
    """This mint's own precedent first, then the lookalikes: the retrieval every caller shares.

    The eval measures the policy as shipped, so it runs this step rather than its own copy of
    the parameters; a change here reaches both the decision path and the numbers.
    """

    return _closest(
        similar.same_mint_cases(
            facts,
            cases,
            mint=mint,
            as_of=as_of,
            subject_id=subject_id,
            exclude_ids=exclude_ids,
            weights=weights,
        ),
        similar.nearest(
            facts,
            cases,
            as_of=as_of,
            k=similar.RECALL_K,
            mint=mint,
            subject_id=subject_id,
            exclude_ids=exclude_ids,
            weights=weights,
            recency=True,
        ),
        k=similar.RECALL_K,
    )


def _closest(*groups: tuple[Neighbour, ...], k: int) -> tuple[Neighbour, ...]:
    """Neighbours in precedence order: this mint's own losses first, then lookalikes."""

    seen: set[str] = set()
    ordered: list[Neighbour] = []
    for group in groups:
        for item in group:
            if item.case.id in seen:
                continue
            seen.add(item.case.id)
            ordered.append(item)
    return tuple(ordered[: max(k, 0)])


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
        "tier": getattr(version, "tier", "validated"),
        "regime_tags": list(getattr(version, "regime_tags", ()) or ()),
        "screen": version.screen.model_dump(mode="json") if version.screen is not None else None,
        "evidence_n": len(version.evidence),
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
