"""The decision path: recall at the decision time, keep what it cost, store the case and its trace."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from collections.abc import Sequence
from typing import Any

from prior.core.models import Case, Recalled
from prior.core.regime import with_regime
from prior.core.time import as_utc, format_utc
from prior.recall import retrieve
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
    # Derive the same regime tags the store will write, before retrieval, so a rule that
    # gates on a regime can fire on the decision that establishes it.
    enriched = with_regime(case.snapshot.facts)
    if enriched != case.snapshot.facts:
        case = case.model_copy(
            update={"snapshot": case.snapshot.model_copy(update={"facts": enriched})}
        )
    events: list[dict[str, Any]] = []

    started = time.perf_counter()
    # Undecorated: recall reads decisions, outcomes and rules, never the check-backs,
    # executions and warnings a decoration copies onto every case in the corpus.
    visible = store.visible_at(cutoff, decorated=False, agent_id=case.agent_id)
    events.append(
        _event(
            "visible_at",
            _ms(started),
            f"{len(visible.cases)} cases, {len(visible.rule_versions)} rule versions known",
        )
    )

    retrieval = retrieve(
        visible,
        case.snapshot,
        cutoff,
        agent_id=case.agent_id,
        subject_id=case.subject_id,
        mint=case.instrument.mint,
    )
    result = retrieval.result
    matched = sum(1 for item in result.retrieved if item.matched)
    size = result.size_multiplier if result.size_multiplier is not None else 1.0
    events.append(_event("rules", retrieval.rules_ms, f"{len(result.retrieved)} checked, {matched} matched"))
    kept = {
        neighbour.case.id
        for neighbour in retrieval.neighbours
        if neighbour.case.id not in visible.pending_outcome_case_ids
    }
    dropped = sum(1 for item in result.similar_cases if item["id"] not in kept)
    events.append(_event("similar", retrieval.similar_ms, _similar_detail(len(kept), dropped)))
    events.append(_event("decide", retrieval.decide_ms, f"hint {result.decision_hint}, size x{size:g}"))

    recalled = Recalled(
        trace_id=result.trace_id,
        cutoff=cutoff,
        retrieved=result.retrieved,
        max_known_at=result.max_known_at,
        mint=case.instrument.mint,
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
