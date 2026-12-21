"""Cases: record, list, detail, lineage, replay, similar, trace."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Mapping

from fastapi.responses import JSONResponse

from prior.core.errors import PriorError
from prior.core.models import Case, Instrument, OutcomePending, Size, Snapshot
from prior.core.secrets import reject_secrets
from prior.core.time import as_utc, format_utc
from prior.replay import replay
from prior.sdk.models import new_id
from prior.sdk.time import parse_cutoff
from prior.services import similar
from prior.services.audit import audit_case
from prior.services.execution_quality import measure_case, quality_out
from prior.services.executions import append_execution

from prior.api.routes.common import (
    Context,
    as_of,
    audit_out,
    case_out,
    case_summary,
    execution_out,
    keyset_page,
    limit,
    page,
    replay_payload,
    sse_response,
    step,
    stored_replay,
    wants_stream,
)
from prior.api.routes.market import market_at_decision
from prior.services.decisions import record_decision


SORTS: dict[str, tuple[str, bool]] = {
    "decided_at_desc": ("decided_at", True),
    "decided_at_asc": ("decided_at", False),
    "pnl_desc": ("pnl", True),
    "pnl_asc": ("pnl", False),
    "excess_desc": ("excess", True),
    "excess_asc": ("excess", False),
}

SEARCH_LIMIT = 100
SIMILAR_DEFAULT = 5
SIMILAR_MAX = 20


def list_cases(ctx: Context) -> JSONResponse:
    cutoff = as_of(ctx.query)
    query = ctx.query
    if query.get("decision") and not query.get("action"):
        query = dict(query)
        query["action"] = query["decision"]
    sort = query.get("sort") or "decided_at_desc"
    if sort not in SORTS:
        raise PriorError(
            "invalid_request",
            f"sort must be one of {', '.join(SORTS)}",
            field="sort",
        )
    fields = query.get("fields")
    if fields not in (None, "summary"):
        raise PriorError("invalid_request", "fields must be summary", field="fields")
    needle = _needle(query.get("q"))
    matched = [
        found
        for found in ctx.store.cases(cutoff)
        if found.agent_id == ctx.agent_id
        and found.env == ctx.key.env
        and _case_matches(found, query)
        and (needle is None or needle in _haystack(found))
    ]
    field, descending = SORTS[sort]
    ordered = _ordered(matched, field, descending)
    return keyset_page(
        ordered,
        limit(query),
        query.get("cursor"),
        sort_value=lambda found: _sort_value(found, field),
        id_of=lambda found: found.id,
        render=case_summary if fields == "summary" else case_out,
        descending=descending,
        total=len(ordered),
    )


def _needle(query: str | None) -> str | None:
    if query is None:
        return None
    text = query.strip()
    if not text:
        return None
    if len(text) > SEARCH_LIMIT:
        raise PriorError("invalid_request", f"q must be at most {SEARCH_LIMIT} characters", field="q")
    return text.lower().lstrip("$")


def _haystack(case: Case) -> str:
    return " ".join(
        (
            case.id,
            case.instrument.symbol,
            case.instrument.mint,
            case.subject_id or "",
            case.reasoning or "",
        )
    ).lower()


def _ordered(cases: list[Case], field: str, descending: bool) -> list[Case]:
    """Sort by value, then break ties on id ascending, nulls last in either direction."""
    present = [found for found in cases if _sort_value(found, field) is not None]
    missing = [found for found in cases if _sort_value(found, field) is None]
    present.sort(key=lambda found: found.id)
    present.sort(key=lambda found: _sort_value(found, field), reverse=descending)
    missing.sort(key=lambda found: found.id)
    return present + missing


def _sort_value(case: Case, field: str) -> float | None:
    if field == "decided_at":
        return as_utc(case.decided_at).timestamp()
    outcome = case.outcome
    if outcome is None or isinstance(outcome, OutcomePending):
        return None
    if field == "excess":
        attribution = outcome.attribution
        return None if attribution is None else attribution.excess_return_pct
    return _pnl(case)


def _pnl(case: Case) -> float | None:
    outcome = case.outcome
    if outcome is None or isinstance(outcome, OutcomePending):
        return None
    if outcome.pnl_usd is not None:
        return outcome.pnl_usd
    if outcome.pnl_pct is not None and case.size is not None:
        return outcome.pnl_pct * case.size.quote_amount / 100
    if outcome.label in {"dump_avoided", "runner_missed"}:
        return outcome.counterfactual_pnl_usd
    return None


def get_case(ctx: Context, case_id: str) -> JSONResponse:
    cutoff = as_of(ctx.query)
    found = ctx.store.get_case(case_id, cutoff)
    if found is None or found.agent_id != ctx.agent_id:
        raise PriorError("not_found", f"no case {case_id}")
    payload = case_out(
        found, audit=audit_out(ctx.store, found.id), replay=stored_replay(ctx.store, found.id)
    )
    payload["market"] = market_at_decision(found)
    # Filled against CoinGecko's price for the fill minute: null with no fill, pending until measured.
    payload["execution_quality"] = quality_out(ctx.store, found, cutoff=cutoff)
    return JSONResponse(payload)


def similar_cases(ctx: Context, case_id: str) -> JSONResponse:
    cutoff = as_of(ctx.query)
    focal = ctx.store.get_case(case_id, cutoff)
    if focal is None or focal.agent_id != ctx.agent_id:
        raise PriorError("not_found", f"no case {case_id}")
    k = _similar_k(ctx.query)
    visible = ctx.store.visible_at(focal.decided_at, agent_id=ctx.agent_id)
    later = visible.pending_outcome_case_ids
    pool = tuple(
        item for item in visible.cases if item.agent_id == ctx.agent_id and item.id not in later
    )
    neighbours = similar.nearest(
        focal.snapshot.facts,
        pool,
        as_of=focal.decided_at,
        k=max(len(pool), 1),
        subject_id=focal.subject_id,
        exclude_ids=(focal.id,),
    )
    return JSONResponse(
        {
            "items": [_similar_row(neighbour) for neighbour in neighbours[:k]],
            "next_cursor": None,
            "trace_id": new_id("tr"),
            "total": len(neighbours),
        }
    )


def get_trace(ctx: Context, case_id: str) -> JSONResponse:
    cutoff = as_of(ctx.query)
    found = ctx.store.get_case(case_id, cutoff)
    if found is None or found.agent_id != ctx.agent_id:
        raise PriorError("not_found", f"no case {case_id}")
    trace = ctx.store.recall_trace(case_id, cutoff)
    if trace is None:
        raise PriorError("not_found", f"no trace was stored for {case_id}")
    return JSONResponse(trace)


def _similar_k(query: Mapping[str, str]) -> int:
    raw = query.get("k")
    if raw is None:
        return SIMILAR_DEFAULT
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise PriorError("invalid_request", "k must be an integer", field="k") from exc
    if parsed < 1:
        raise PriorError("invalid_request", "k must be positive", field="k")
    if parsed > SIMILAR_MAX:
        raise PriorError("invalid_request", f"k must be at most {SIMILAR_MAX}", field="k")
    return parsed


def _similar_row(neighbour: similar.Neighbour) -> dict[str, Any]:
    case = neighbour.case
    outcome = case.outcome
    settled = outcome is not None and getattr(outcome, "status", None) == "settled"
    attribution = getattr(outcome, "attribution", None) if settled else None
    return {
        "case_id": case.id,
        "symbol": case.instrument.symbol,
        "similarity": round(neighbour.similarity, 4),
        "action": case.action,
        "label": getattr(outcome, "label", None) if settled else None,
        "excess_return_pct": getattr(attribution, "excess_return_pct", None),
        "settled_at": format_utc(as_utc(outcome.settled_at)) if settled else None,
    }


def get_lineage(ctx: Context, case_id: str) -> JSONResponse:
    cutoff = as_of(ctx.query)
    found = ctx.store.get_case(case_id, cutoff)
    if found is None or found.agent_id != ctx.agent_id:
        raise PriorError("not_found", f"no case {case_id}")
    audit = replay(ctx.store, case_id)
    items = [obj.model_dump(mode="json") for obj in audit.objects if obj.known_at <= cutoff]
    return page(items, 50, None)


def record_case(ctx: Context) -> JSONResponse:
    body = ctx.body
    if body.get("agent_id") and body["agent_id"] != ctx.agent_id:
        raise PriorError("forbidden_scope", "agent_id does not match the key", "agent_id")
    if "synthetic" not in body:
        raise PriorError("invalid_request", "synthetic is required", "synthetic")
    if not isinstance(body["synthetic"], bool):
        raise PriorError("invalid_request", "synthetic must be a boolean", "synthetic")
    instrument = body.get("instrument")
    if not isinstance(instrument, dict) or not instrument.get("mint") or not instrument.get("symbol"):
        raise PriorError("invalid_request", "instrument.mint and instrument.symbol are required", "instrument")
    snapshot = body.get("snapshot")
    if not isinstance(snapshot, dict):
        raise PriorError("invalid_request", "snapshot is required", "snapshot")
    reject_secrets(snapshot, "snapshot")
    reject_secrets(instrument, "instrument")
    decided_at = _decided_at(body)
    try:
        case = Case(
            id=str(body.get("id") or new_id("case")),
            agent_id=ctx.agent_id,
            subject_id=body.get("subject_id"),
            env=ctx.key.env,
            kind=body.get("kind") or "spot",
            action=body["action"],
            instrument=Instrument.model_validate({k: v for k, v in instrument.items() if v is not None}),
            decided_at=decided_at,
            snapshot=Snapshot.model_validate(snapshot),
            reasoning=body.get("reasoning"),
            recorded_at=parse_cutoff(body["recorded_at"]),
            known_at=parse_cutoff(body["known_at"]) if body.get("known_at") else decided_at,
            synthetic=body["synthetic"],
            size=Size.model_validate(body["size"]) if isinstance(body.get("size"), dict) else None,
        )
        stored = record_decision(ctx.store, case, horizons=_horizons(body))
    except PriorError:
        raise
    except (KeyError, ValueError, TypeError) as exc:
        raise PriorError("invalid_request", str(exc)) from exc
    return JSONResponse(case_out(stored, audit=audit_out(ctx.store, stored.id)), status_code=201)


def _decided_at(body: dict[str, Any]) -> Any:
    """The decision time: the body's, or the attached recall's cutoff.

    A decision recorded with the recall it was made from is made at that recall's
    cutoff. The route defaults decided_at to it and refuses a body that names a
    different time, so the stored decision and its retrieval cannot disagree.
    """
    recalled = body.get("recalled")
    cutoff = None
    if isinstance(recalled, dict) and recalled.get("cutoff") is not None:
        try:
            cutoff = parse_cutoff(recalled["cutoff"])
        except (TypeError, ValueError) as exc:
            raise PriorError("invalid_request", "recalled.cutoff is not a timestamp", "recalled.cutoff") from exc
    stated = body.get("decided_at")
    if stated is None:
        if cutoff is None:
            raise PriorError("invalid_request", "decided_at is required", "decided_at")
        return cutoff
    decided = parse_cutoff(stated)
    if cutoff is not None and decided != cutoff:
        raise PriorError(
            "invalid_request",
            "decided_at must equal the recall cutoff when recall is attached",
            "decided_at",
        )
    return decided


def _horizons(body: dict[str, Any]) -> tuple[str, ...] | None:
    """The caller's cadence for this case. Absent means the kind's defaults."""

    stated = body.get("horizons")
    if stated is None:
        return None
    if not isinstance(stated, list) or not all(isinstance(name, str) for name in stated):
        raise PriorError("invalid_request", "horizons takes a list of horizon names", "horizons")
    return tuple(stated)


def record_execution(ctx: Context, case_id: str) -> JSONResponse:
    """Append one execution version. A repeated signature is the row already stored, not a new one.

    The fill is measured against its CoinGecko minute candle straight away when this deployment
    holds a key. A failed read never fails the write: the row is stored `not_measured` with the
    reason, and a later read or the backfill appends the measurement.
    """
    execution, appended = append_execution(
        ctx.store,
        case_id=case_id,
        agent_id=ctx.agent_id,
        body=ctx.body,
        synthetic=ctx.key.synthetic,
    )
    if appended and ctx.prices is not None:
        case = ctx.store.get_case(case_id, datetime.now(timezone.utc))
        if case is not None:
            measure_case(ctx.store, case, prices=ctx.prices)
    return JSONResponse(execution_out(execution), status_code=201 if appended else 200)


def replay_case(ctx: Context, case_id: str) -> JSONResponse:
    record = ctx.store.decision_record(case_id)
    if record.agent_id != ctx.agent_id:
        raise PriorError("not_found", f"no case {case_id}")
    if wants_stream(ctx.query):
        return _replay_stream(ctx, case_id)
    return JSONResponse(replay_payload(audit_case(ctx.store, case_id)))


def _replay_stream(ctx: Context, case_id: str) -> Any:
    events: list[dict[str, Any]] = []
    origin = ctx.started

    events.append(step("auth", "ok", (time.perf_counter() - origin) * 1000, "key authenticated"))

    started = time.perf_counter()
    cutoff = as_utc(ctx.store.decision_record(case_id).decided_at)
    events.append(step("resolve_as_of", "ok", (time.perf_counter() - started) * 1000, cutoff.isoformat()))

    started = time.perf_counter()
    visible = ctx.store.visible_at(cutoff, agent_id=ctx.agent_id)
    own_rules = tuple(rule for rule in visible.rule_versions if rule.agent_id == ctx.agent_id)
    events.append(step("load_rules", "ok", (time.perf_counter() - started) * 1000, f"{len(own_rules)} rule versions"))

    started = time.perf_counter()
    matched = sum(1 for rule in own_rules if rule.status == "current")
    events.append(step("match_facts", "ok", (time.perf_counter() - started) * 1000, f"{matched} current rules"))

    started = time.perf_counter()
    audit = audit_case(ctx.store, case_id)
    events.append(
        step(
            "apply_rules",
            "ok",
            (time.perf_counter() - started) * 1000,
            "replay passed" if audit.passed else f"{len(audit.violations)} violations",
        )
    )

    started = time.perf_counter()
    trace_id = f"tr_replay_{case_id}"
    events.append(step("build_trace", "ok", (time.perf_counter() - started) * 1000, trace_id))

    events.append(step("return", "ok", (time.perf_counter() - origin) * 1000, f"{audit.objects_touched} objects"))
    return sse_response(events, headers={"X-Prior-Trace-Id": trace_id})


def _case_matches(case: Case, query: Mapping[str, str]) -> bool:
    checks = {
        "kind": case.kind,
        "action": case.action,
        "symbol": case.instrument.symbol,
        "mint": case.instrument.mint,
        "subject": case.subject_id,
    }
    for name, value in checks.items():
        if query.get(name) and query.get(name) != value:
            return False
    label = None if case.outcome is None or case.outcome.status == "pending" else case.outcome.label
    if query.get("outcome") and query.get("outcome") != label:
        return False
    if query.get("label") and query.get("label") != label:
        return False
    if query.get("from") and case.decided_at < parse_cutoff(query.get("from")):
        return False
    if query.get("to") and case.decided_at > parse_cutoff(query.get("to")):
        return False
    if query.get("since") and case.decided_at < parse_cutoff(query.get("since")):
        return False
    review = query.get("needs_review")
    if review is not None:
        if review not in {"true", "false"}:
            raise PriorError("invalid_request", "needs_review must be true or false", field="needs_review")
        pending = (
            case.outcome is None
            or case.outcome.status == "pending"
            or getattr(case.outcome, "disputed", False)
        )
        if (review == "true") != pending:
            return False
    return True


ROUTES = [
    ("/cases", "GET", "read", list_cases),
    ("/cases", "POST", "record", record_case),
    ("/cases/{case_id}", "GET", "read", get_case),
    ("/cases/{case_id}/execution", "POST", "record", record_execution),
    ("/cases/{case_id}/lineage", "GET", "read", get_lineage),
    ("/cases/{case_id}/similar", "GET", "read", similar_cases),
    ("/cases/{case_id}/trace", "GET", "read", get_trace),
    ("/cases/{case_id}/replay", "POST", "read", replay_case),
]
