"""The decision path: recall at the decision time, keep what it cost, store the case and its trace."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from collections.abc import Sequence
from typing import Any

from prior.core.models import Case, Recalled
from prior.core.time import as_utc, format_utc
from prior.recall import recall
from prior.services import similar
from prior.services.policy import decide
from prior.store.sqlite import Store


def record_decision(store: Store, case: Case, horizons: Sequence[str] | None = None) -> Case:
    """Recall, store the case, store its timeline: one call for every path that decides."""
    recalled, trace = traced_recall(store, case)
    return store.record_case(recalled, horizons=horizons, trace=trace)


def traced_recall(store: Store, case: Case) -> tuple[Case, dict[str, Any]]:
    """Recall at the case's decision time and return the case with it plus its timeline.

    One retrieval answers what the agent knew, so its rules and hint are what the trace
    reports. `visible_at` and `similar` are timed as they run; `decide` is timed on
    the retrieval's own rules and neighbours, and `rules` keeps the remainder of the
    retrieval's wall time so the four steps account for what the decision cost. Neighbours
    whose outcome was settled after the decision are dropped from the `similar` step and
    named in it, so the trace lists the cases the panel lists.
    """
    cutoff = as_utc(case.decided_at)
    events: list[dict[str, Any]] = []

    started = time.perf_counter()
    visible = store.visible_at(cutoff)
    events.append(
        _event(
            "visible_at",
            _ms(started),
            f"{len(visible.cases)} cases, {len(visible.rule_versions)} rule versions known",
        )
    )

    started = time.perf_counter()
    result = recall(
        visible,
        case.snapshot,
        cutoff,
        agent_id=case.agent_id,
        subject_id=case.subject_id,
    )
    retrieval_ms = _ms(started)

    scoped = tuple(version for version in visible.rule_versions if version.id in {item.id for item in result.retrieved})
    mint = case.snapshot.facts.get("mint")
    known_pool = tuple(
        item for item in visible.cases if item.id not in visible.pending_outcome_case_ids
    )

    started = time.perf_counter()
    neighbours = similar.nearest(
        case.snapshot.facts,
        known_pool,
        as_of=cutoff,
        mint=mint if isinstance(mint, str) else None,
        subject_id=case.subject_id,
    )
    similar_ms = _ms(started)

    started = time.perf_counter()
    decide(case.snapshot.facts, rules=scoped, neighbours=neighbours, cutoff=cutoff)
    decide_ms = _ms(started)

    matched = sum(1 for item in result.retrieved if item.matched)
    size = result.size_multiplier if result.size_multiplier is not None else 1.0
    events.append(_event("rules", retrieval_ms - similar_ms - decide_ms, f"{len(result.retrieved)} checked, {matched} matched"))
    kept = {neighbour.case.id for neighbour in neighbours}
    dropped = sum(1 for item in result.similar_cases if item["id"] not in kept)
    events.append(_event("similar", similar_ms, _similar_detail(len(neighbours), dropped)))
    events.append(_event("decide", decide_ms, f"hint {result.decision_hint}, size x{size:g}"))

    recalled = Recalled(
        trace_id=result.trace_id,
        cutoff=cutoff,
        retrieved=result.retrieved,
        max_known_at=result.max_known_at,
    )
    return case.model_copy(update={"recalled": recalled}), {"trace_id": result.trace_id, "steps": events}


def _similar_detail(kept: int, dropped: int) -> str:
    """Neighbours the panel would show, and why a later-settled one is not among them."""
    detail = f"{kept} {'neighbour' if kept == 1 else 'neighbours'}"
    if dropped:
        detail += f", {dropped} settled after the decision"
    return detail


def _ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000


def _event(name: str, ms: float, detail: str) -> dict[str, Any]:
    return {
        "at": format_utc(datetime.now(timezone.utc)),
        "step": name,
        "ms": round(max(ms, 0.0), 3),
        "detail": detail,
    }
