"""Adapt prior.Prior.local. This module does not open a database of its own."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from prior.sdk.errors import PriorValidationError, SpineUnavailable
from prior.sdk.models import new_id
from prior.sdk.ports import as_dict
from prior.sdk.time import format_utc, parse_cutoff, utc_now


class SpinePort:
    """Call the store owner's Prior. Methods take spec JSON and return dicts."""

    def __init__(self, spine: Any) -> None:
        self._spine = spine

    def close(self) -> None:
        self._spine.close()

    def record(self, body: dict[str, Any]) -> dict[str, Any]:
        from prior.core.models import Case, Instrument, Recalled, Snapshot

        instrument = body.get("instrument")
        if not isinstance(instrument, dict) or not instrument.get("mint") or not instrument.get("symbol"):
            raise PriorValidationError("instrument.mint and instrument.symbol are required")
        if "synthetic" not in body:
            raise PriorValidationError("synthetic is required")
        if not body.get("agent_id"):
            raise PriorValidationError("agent_id is required")
        decided = _when(body["decided_at"])
        recorded = _when(body["recorded_at"])
        known = _when(body["known_at"]) if body.get("known_at") else decided
        snapshot = Snapshot.model_validate(body["snapshot"])
        case = Case(
            id=body["id"],
            agent_id=body["agent_id"],
            subject_id=_subject_id(self._spine, body, decided),
            action=body["action"],
            instrument=Instrument.model_validate(_present(instrument)),
            decided_at=decided,
            snapshot=snapshot,
            reasoning=body.get("reasoning"),
            recalled=_recalled(body["recalled"]) if body.get("recalled") else None,
            recorded_at=recorded,
            known_at=known,
            synthetic=bool(body["synthetic"]),
            warnings=tuple(body.get("warnings") or ()),
            **({"kind": body["kind"]} if body.get("kind") else {}),
            **({"arm": body["arm"]} if body.get("arm") else {}),
        )
        stored = self._spine.record(case)
        dumped = stored.model_dump(mode="json")
        trace_id = stored.recalled.trace_id if stored.recalled is not None else body["id"]
        dumped["trace_id"] = trace_id
        return dumped

    def recall(self, body: dict[str, Any]) -> dict[str, Any]:
        from prior.core.models import Snapshot

        agent_id = body.get("agent_id")
        if not agent_id:
            raise PriorValidationError("agent_id is required")
        cutoff = _when(body["as_of"])
        snapshot = Snapshot.model_validate(body["snapshot"])
        result = self._spine.recall(
            snapshot,
            cutoff,
            agent_id=agent_id,
            subject_id=_subject_id(self._spine, body, cutoff),
            mint=_mint(body),
        )
        return _recall_dict(result)

    def list_cases(self, query: dict[str, Any]) -> dict[str, Any]:
        cutoff = _when(query["as_of"]) if query.get("as_of") else utc_now()
        rows = [row.model_dump(mode="json") for row in self._spine.cases(cutoff) if _listed(row, query)]
        for row in rows:
            _stamp_trace(row)
        # Optional pagination: ?limit=N&cursor=<offset>. Absent limit returns all rows
        # (historical behaviour); a cursor past the end returns an empty page.
        limit_raw = query.get("limit")
        if limit_raw is None:
            return {"trace_id": new_id("tr"), "cases": rows, "next_cursor": None}
        try:
            limit = max(0, int(limit_raw))
        except (TypeError, ValueError):
            raise PriorValidationError("limit must be an integer")
        cursor_raw = query.get("cursor")
        offset = 0
        if cursor_raw not in (None, ""):
            try:
                offset = max(0, int(cursor_raw))
            except (TypeError, ValueError):
                raise PriorValidationError("cursor must be an integer offset")
        page = rows[offset : offset + limit] if limit else rows[offset:]
        next_offset = offset + len(page)
        next_cursor = str(next_offset) if limit and next_offset < len(rows) else None
        return {"trace_id": new_id("tr"), "cases": page, "next_cursor": next_cursor, "total": len(rows)}

    def get_case(self, case_id: str, query: dict[str, Any]) -> dict[str, Any]:
        cutoff = _when(query["as_of"]) if query.get("as_of") else utc_now()
        for row in self._spine.cases(cutoff):
            if row.id == case_id:
                dumped = row.model_dump(mode="json")
                _stamp_trace(dumped)
                return dumped
        raise PriorValidationError("case not found")

    def record_execution(self, case_id: str, body: dict[str, Any]) -> dict[str, Any]:
        agent_id = body.get("agent_id")
        if not agent_id:
            raise PriorValidationError("agent_id is required")
        payload = {
            key: value
            for key, value in body.items()
            if key not in {"agent_id", "synthetic"} and value is not None
        }
        return as_dict(
            self._spine.record_execution(case_id, agent_id=agent_id, body=payload),
            what="record_execution",
        )

    def replay(self, case_id: str) -> dict[str, Any]:
        from prior.api.routes.common import replay_payload

        return replay_payload(self._spine.replay(case_id))

    def leak_test(self) -> dict[str, Any]:
        return honesty_report(self._spine)


def open_local(path: str) -> SpinePort:
    """Import Prior.local and open path. A failed import does not create a database."""
    try:
        from prior import PriorStore
    except ImportError as exc:
        raise SpineUnavailable(
            "prior.PriorStore is not importable; pass port= to Prior.local until the store is on this branch"
        ) from exc
    opener = getattr(PriorStore, "local", None)
    if opener is None:
        raise SpineUnavailable("prior.PriorStore has no local")
    return SpinePort(opener(path))


def honesty_report(spine: Any) -> dict[str, Any]:
    """Check the store's snapshot at every cutoff. Does not seed cases and does not open another database."""
    now = utc_now()
    view = spine.visible_at(now)
    held = view.cases
    if not held:
        return {
            "trace_id": new_id("tr"),
            "passed": False,
            "cutoffs_checked": 0,
            "violations": [
                {
                    "as_of": format_utc(now),
                    "kind": "empty",
                    "object_id": "-",
                    "detail": "no cases in the store",
                }
            ],
        }
    rows = _snapshot_rows(view)
    violations: list[dict[str, Any]] = []
    earliest = min(case.decided_at for case in held)
    cutoffs = [earliest - timedelta(microseconds=1), *[case.decided_at for case in held], now]
    agents = {case.agent_id for case in held}
    _check_snapshot(rows, now, violations)
    for cutoff in cutoffs:
        _check_cutoff(rows, cutoff, agents, violations)
    for cutoff in (cutoffs[0], earliest, now):
        _check_store_reads(spine, rows, cutoff, violations)
    return {
        "trace_id": new_id("tr"),
        "passed": not violations,
        "cutoffs_checked": len(cutoffs),
        "violations": violations,
    }


def _snapshot_rows(view: Any) -> dict[str, tuple[Any, ...]]:
    """The rows the store filtered at one instant, ready to be partitioned at any cutoff."""
    return {
        "cases": view.cases,
        "outcomes": view.outcomes,
        "rule_versions": view.rule_versions + view.closed_rule_versions,
        "subjects": view.subjects,
    }


def _check_snapshot(rows: dict[str, tuple[Any, ...]], now: datetime, violations: list[dict[str, Any]]) -> None:
    for case in rows["cases"]:
        if case.decided_at > now or case.known_at > now:
            violations.append(_violation(now, "case", case.id, "visible after cutoff"))
    for outcome in rows["outcomes"]:
        if outcome.known_at > now or outcome.settled_at > now:
            violations.append(_violation(now, "outcome", outcome.case_id, "outcome visible after cutoff"))
    for rule in rows["rule_versions"]:
        if rule.known_at > now or rule.valid_from > now:
            violations.append(_violation(now, "rule", rule.id, "rule visible after cutoff"))


def _check_cutoff(
    rows: dict[str, tuple[Any, ...]],
    cutoff: datetime,
    agents: set[str],
    violations: list[dict[str, Any]],
) -> None:
    from prior.core.time import visible_at

    visible = visible_at(rows, cutoff)
    for case in visible.cases:
        if case.decided_at > cutoff or case.known_at > cutoff:
            violations.append(_violation(cutoff, "case", case.id, "visible after cutoff"))
        outcome = case.outcome
        if outcome is not None and getattr(outcome, "status", None) != "pending":
            if outcome.known_at > cutoff or outcome.settled_at > cutoff:
                violations.append(_violation(cutoff, "outcome", case.id, "outcome visible after cutoff"))
    for outcome in visible.outcomes:
        if outcome.known_at > cutoff or outcome.settled_at > cutoff:
            violations.append(_violation(cutoff, "outcome", outcome.case_id, "outcome visible after cutoff"))
    for rule in visible.rule_versions:
        if rule.known_at > cutoff or rule.valid_from > cutoff:
            violations.append(_violation(cutoff, "rule", rule.id, "rule visible after cutoff"))
        if rule.valid_to is not None and not cutoff < rule.valid_to:
            violations.append(_violation(cutoff, "rule", rule.id, "rule valid_to is not after cutoff"))
    _recall_closed(visible, cutoff, agents, violations)


def _check_store_reads(
    spine: Any,
    rows: dict[str, tuple[Any, ...]],
    cutoff: datetime,
    violations: list[dict[str, Any]],
) -> None:
    """The store's own read against the partition of the one snapshot, at the boundary cutoffs."""
    from prior.core.time import visible_at

    expected = visible_at(rows, cutoff)
    if [case.id for case in spine.cases(cutoff)] != [case.id for case in expected.cases]:
        violations.append(_violation(cutoff, "cases", "-", "cases() disagrees with visible_at"))
    if _outcome_keys(spine.outcomes(cutoff)) != _outcome_keys(expected.outcomes):
        violations.append(_violation(cutoff, "outcomes", "-", "outcomes() disagrees with visible_at"))
    if [rule.id for rule in spine.rule_versions(cutoff)] != [rule.id for rule in expected.rule_versions]:
        violations.append(_violation(cutoff, "rule_versions", "-", "rule_versions() disagrees with visible_at"))


def _outcome_keys(outcomes: Any) -> list[tuple[str, int]]:
    return [(outcome.case_id, outcome.version) for outcome in outcomes]


def _recall_closed(visible: Any, cutoff: datetime, agents: set[str], violations: list[dict[str, Any]]) -> None:
    from prior.core.models import Snapshot
    from prior.recall import recall

    for agent_id in agents:
        try:
            recalled = recall(visible, Snapshot(seen_at=cutoff, facts={}), cutoff, agent_id=agent_id)
        except Exception as exc:
            error_type = getattr(exc, "type", None)
            if error_type == "time_order_violation":
                continue
            violations.append(_violation(cutoff, "recall", agent_id, error_type or type(exc).__name__))
            continue
        for item in recalled.retrieved:
            if item.known_at > cutoff:
                violations.append(_violation(cutoff, "recall", item.id, "retrieved known_at is after cutoff"))


def _recall_dict(result: Any) -> dict[str, Any]:
    rules = []
    playbooks = []
    ignored = []
    for item in result.rules:
        hit = dict(item)
        if hit.get("matched") is True:
            rules.append(hit)
        else:
            ignored.append({"type": "rule", "id": hit.get("id"), "reason": "not_matched"})
    for item in result.playbooks:
        hit = dict(item)
        if hit.get("matched") is True:
            playbooks.append(hit)
        else:
            ignored.append({"type": "playbook", "id": hit.get("id"), "reason": "not_matched"})
    return {
        "trace_id": result.trace_id,
        "decision_hint": result.decision_hint,
        "rules": rules,
        "playbooks": playbooks,
        "similar_cases": [dict(item) for item in result.similar_cases],
        "ignored": ignored,
        "degraded": False,
        "cutoff": format_utc(result.as_of),
    }


def _recalled(block: dict[str, Any]):
    """The client block carries display fields the stored record does not keep."""
    from prior.core.models import Recalled

    return Recalled.model_validate({key: value for key, value in block.items() if key in Recalled.model_fields})


def _mint(body: dict[str, Any]) -> str | None:
    """The recalled token: a top-level `mint`, else the trade instrument's."""
    mint = body.get("mint")
    if not isinstance(mint, str):
        instrument = body.get("instrument")
        mint = instrument.get("mint") if isinstance(instrument, dict) else None
    return mint if isinstance(mint, str) and mint else None


def _subject_id(spine: Any, body: dict[str, Any], as_of: datetime) -> str | None:
    subject_id = body.get("subject_id")
    subject = body.get("subject")
    if subject_id:
        return str(subject_id)
    if not subject:
        return None
    if str(subject).startswith("sub_"):
        return str(subject)
    for item in spine.subjects(as_of):
        if item.external_id == subject and item.agent_id == body.get("agent_id", item.agent_id):
            return item.id
    raise PriorValidationError(f"unknown subject: {subject}")


def _listed(case: Any, query: dict[str, Any]) -> bool:
    if query.get("outcome") and _outcome_label(case) != query["outcome"]:
        return False
    if query.get("subject") and case.subject_id != query["subject"]:
        return False
    if query.get("kind") and case.kind != query["kind"]:
        return False
    if query.get("action") and case.action != query["action"]:
        return False
    if query.get("mint") and case.instrument.mint != query["mint"]:
        return False
    if query.get("symbol") and case.instrument.symbol != query["symbol"]:
        return False
    if query.get("label") and _outcome_label(case) != query["label"]:
        return False
    if query.get("from") and case.decided_at < _when(query["from"]):
        return False
    return True


def _outcome_label(case: Any) -> str | None:
    outcome = case.outcome
    if outcome is None or getattr(outcome, "status", None) == "pending":
        return None
    return getattr(outcome, "label", None)


def _stamp_trace(row: dict[str, Any]) -> None:
    recalled = row.get("recalled")
    if isinstance(recalled, dict) and recalled.get("trace_id"):
        row["trace_id"] = recalled["trace_id"]
    else:
        row["trace_id"] = f"tr_{row['id']}"


def _present(instrument: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in instrument.items() if value is not None}


def _when(value: datetime | str) -> datetime:
    return value if isinstance(value, datetime) else parse_cutoff(value)


def _violation(cutoff: datetime, kind: str, object_id: str, detail: str) -> dict[str, Any]:
    return {"as_of": format_utc(cutoff), "kind": kind, "object_id": object_id, "detail": detail}
