"""Rebuild the replay store from the frozen set, in decision order, through record_case's own rules."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Iterable

from evals.set import ReplayItem, ReplaySetError, Source
from prior.core.models import Case, Recalled
from prior.core.time import as_utc
from prior.recall import recall
from prior.services.checkback import checkback_id
from prior.services.settle import NotSettleable, settle_from_readings
from prior.store import Store

SIDECARS = ("", "-wal", "-shm", ".spill.jsonl")


def recalled_at(store: Store, case: Case) -> Recalled:
    """What memory held at this case's own cutoff, read through the point-in-time filter."""

    cutoff = as_utc(case.decided_at)
    result = recall(
        store.visible_at(cutoff, agent_id=case.agent_id),
        case.snapshot,
        cutoff,
        agent_id=case.agent_id,
        subject_id=case.subject_id,
    )
    return Recalled(
        trace_id=result.trace_id,
        cutoff=cutoff,
        retrieved=result.retrieved,
        max_known_at=result.max_known_at,
    )


def build(items: Iterable[ReplayItem], path: str | Path, *, force: bool = False) -> Path:
    """Write each case, its execution, its readings, and its settled outcome at path.

    Cases land in (decided_at, id) order and record_case persists the execution with the
    case. A case with no recall is recalled here, so the store is written exactly as the
    recorder would have written it on the day.
    """

    target = Path(path)
    if target.exists() and not force:
        raise FileExistsError(f"{target} already exists; pass force to rebuild it")
    for suffix in SIDECARS:
        sidecar = Path(f"{target}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
    store = Store(target)
    try:
        for item in sorted(items, key=lambda row: (as_utc(row.case.decided_at), row.case.id)):
            _record(store, item)
    finally:
        store.close()
    return target


def _record(store: Store, item: ReplayItem) -> None:
    case = item.case
    if case.recalled is None:
        case = case.model_copy(update={"recalled": recalled_at(store, case)})
    case = case.model_copy(update={"check_backs": (), "outcome": None, "warnings": ()})
    store.record_case(case)
    stored = store.decision_record(case.id)
    due = {row.horizon: row.id for row in store.case_checkbacks(case.id)}
    for reading in item.readings:
        expected = due.get(reading.horizon)
        if expected is None:
            raise ReplaySetError(f"{case.id} has no {reading.horizon} check-back in the store")
        if reading.checkback_id != expected:
            raise ReplaySetError(f"{case.id} {reading.horizon} reading is not on the stored check-back")
        store.append_checkback_reading(reading)
    readings = tuple(
        row for horizon in due for row in store.checkback_readings(due[horizon])
    )
    try:
        outcome = settle_from_readings(stored, readings, previous=None)
    except NotSettleable as exc:
        raise ReplaySetError(f"{case.id} cannot settle from its readings: {exc}") from exc
    if outcome is None:
        raise ReplaySetError(f"{case.id} has no settled reading, so it cannot enter the set")
    store.record_outcome(outcome)


def provenance(items: Iterable[ReplayItem]) -> dict[str, int]:
    """The set's own shape: how many cases, and of each kind, carry a decision and an outcome source."""

    counts: dict[str, int] = {}
    for item in items:
        counts[item.case.kind] = counts.get(item.case.kind, 0) + 1
        counts["decision_sources"] = counts.get("decision_sources", 0) + sum(
            1 for source in item.sources if source.used_for == "decision"
        )
        counts["outcome_sources"] = counts.get("outcome_sources", 0) + sum(
            1 for source in item.sources if source.used_for == "outcome"
        )
    counts["cases"] = sum(counts.get(kind, 0) for kind in ("spot", "prediction", "perp"))
    return counts


def source_times(sources: Iterable[Source]) -> tuple[datetime, datetime]:
    rows = tuple(sources)
    return (
        min(as_utc(source.observed_at) for source in rows),
        max(as_utc(source.observed_at) for source in rows),
    )
