"""Cases: record, list, detail, lineage, replay, similar, trace."""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any, Mapping

from fastapi.responses import JSONResponse

from prior.core.errors import PriorError
from prior.core.models import Case, Execution, Instrument, OutcomePending, Size, Snapshot
from prior.core.time import as_utc, format_utc
from prior.replay import replay
from prior.sdk.models import new_id
from prior.sdk.time import parse_cutoff
from prior.services import similar
from prior.services.audit import audit_case

from prior.api.routes.common import (
    Context,
    as_of,
    case_out,
    case_summary,
    execution_out,
    keyset_page,
    limit,
    page,
    sse_response,
    step,
    wants_stream,
)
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

# Solana signatures are base58 and always 87 or 88 characters. A shorter string is not a signature.
SIGNATURE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{87,88}$")
EXECUTION_FIELDS = (
    "status",
    "fills",
    "filled_pct",
    "quote_price",
    "fill_price",
    "slippage_pct",
    "fees_usd",
    "recorded_by",
)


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
    found = ctx.store.get_case(case_id, as_of(ctx.query))
    if found is None or found.agent_id != ctx.agent_id:
        raise PriorError("not_found", f"no case {case_id}")
    return JSONResponse(case_out(found))


def similar_cases(ctx: Context, case_id: str) -> JSONResponse:
    cutoff = as_of(ctx.query)
    focal = ctx.store.get_case(case_id, cutoff)
    if focal is None or focal.agent_id != ctx.agent_id:
        raise PriorError("not_found", f"no case {case_id}")
    k = _similar_k(ctx.query)
    visible = ctx.store.visible_at(focal.decided_at)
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
    instrument = body.get("instrument")
    if not isinstance(instrument, dict) or not instrument.get("mint") or not instrument.get("symbol"):
        raise PriorError("invalid_request", "instrument.mint and instrument.symbol are required", "instrument")
    snapshot = body.get("snapshot")
    if not isinstance(snapshot, dict):
        raise PriorError("invalid_request", "snapshot is required", "snapshot")
    try:
        case = Case(
            id=str(body.get("id") or new_id("case")),
            agent_id=ctx.agent_id,
            subject_id=body.get("subject_id"),
            env=ctx.key.env,
            kind=body.get("kind") or "spot",
            action=body["action"],
            instrument=Instrument.model_validate({k: v for k, v in instrument.items() if v is not None}),
            decided_at=parse_cutoff(body["decided_at"]),
            snapshot=Snapshot.model_validate(snapshot),
            reasoning=body.get("reasoning"),
            recorded_at=parse_cutoff(body["recorded_at"]),
            known_at=parse_cutoff(body["known_at"]) if body.get("known_at") else parse_cutoff(body["decided_at"]),
            synthetic=bool(body["synthetic"]),
            size=Size.model_validate(body["size"]) if isinstance(body.get("size"), dict) else None,
        )
        stored = record_decision(ctx.store, case, horizons=_horizons(body))
    except PriorError:
        raise
    except (KeyError, ValueError, TypeError) as exc:
        raise PriorError("invalid_request", str(exc)) from exc
    audit_case(ctx.store, stored.id)
    return JSONResponse(case_out(stored), status_code=201)


def _horizons(body: dict[str, Any]) -> tuple[str, ...] | None:
    """The caller's cadence for this case. Absent means the kind's defaults."""

    stated = body.get("horizons")
    if stated is None:
        return None
    if not isinstance(stated, list) or not all(isinstance(name, str) for name in stated):
        raise PriorError("invalid_request", "horizons takes a list of horizon names", "horizons")
    return tuple(stated)


def record_execution(ctx: Context, case_id: str) -> JSONResponse:
    """Append one execution version. A repeated signature is the row already stored, not a new one."""
    record = ctx.store.decision_record(case_id)
    if record.agent_id != ctx.agent_id:
        raise PriorError("not_found", f"no case {case_id}")
    tx_sig = ctx.body.get("tx_sig")
    if tx_sig is not None:
        if not isinstance(tx_sig, str) or SIGNATURE.fullmatch(tx_sig) is None:
            raise PriorError(
                "invalid_signature",
                "tx_sig must be a base58 Solana signature of 87 or 88 characters",
                field="tx_sig",
            )
        stored = ctx.store.execution_by_sig(case_id, tx_sig)
        if stored is not None:
            return JSONResponse(execution_out(stored))
    latest = ctx.store.latest_execution(case_id)
    try:
        execution = Execution(
            case_id=case_id,
            version=1 if latest is None else latest.version + 1,
            known_at=datetime.now(timezone.utc),
            synthetic=ctx.key.synthetic,
            tx_sig=tx_sig,
            **{name: ctx.body[name] for name in EXECUTION_FIELDS if ctx.body.get(name) is not None},
        )
    except PriorError:
        raise
    except (KeyError, ValueError, TypeError) as exc:
        raise PriorError("invalid_request", str(exc)) from exc
    ctx.store.record_execution(execution)
    return JSONResponse(execution_out(execution), status_code=201)


def replay_case(ctx: Context, case_id: str) -> JSONResponse:
    record = ctx.store.decision_record(case_id)
    if record.agent_id != ctx.agent_id:
        raise PriorError("not_found", f"no case {case_id}")
    if wants_stream(ctx.query):
        return _replay_stream(ctx, case_id)
    audit = audit_case(ctx.store, case_id)
    dumped = audit.model_dump(mode="json")
    dumped["violations"] = [{"detail": item} for item in dumped.get("violations", [])]
    dumped["trace_id"] = f"tr_replay_{case_id}"
    return JSONResponse(dumped)


def _replay_stream(ctx: Context, case_id: str) -> Any:
    events: list[dict[str, Any]] = []
    origin = ctx.started

    events.append(step("auth", "ok", (time.perf_counter() - origin) * 1000, "key authenticated"))

    started = time.perf_counter()
    cutoff = as_utc(ctx.store.decision_record(case_id).decided_at)
    events.append(step("resolve_as_of", "ok", (time.perf_counter() - started) * 1000, cutoff.isoformat()))

    started = time.perf_counter()
    visible = ctx.store.visible_at(cutoff)
    events.append(step("load_rules", "ok", (time.perf_counter() - started) * 1000, f"{len(visible.rule_versions)} rule versions"))

    started = time.perf_counter()
    matched = sum(1 for rule in visible.rule_versions if rule.status == "current")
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
