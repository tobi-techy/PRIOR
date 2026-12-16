"""Recall: the advisory retrieval endpoint, JSON or SSE."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from fastapi.responses import JSONResponse

from prior import Prior
from prior.core.conditions import matches
from prior.core.errors import PriorError
from prior.core.models import Snapshot
from prior.core.time import as_utc
from prior.sdk.time import parse_cutoff

from prior.api.routes.common import Context, sse_response, step, wants_stream


def recall_endpoint(ctx: Context) -> JSONResponse | Any:
    body = ctx.body
    snapshot = body.get("snapshot")
    if not isinstance(snapshot, dict):
        raise PriorError("invalid_request", "snapshot is required", "snapshot")
    snapshot_model = Snapshot.model_validate(snapshot)
    cutoff = as_utc(parse_cutoff(body["as_of"])) if body.get("as_of") else datetime.now(timezone.utc)
    subject_id = body.get("subject_id") or (
        body.get("subject") if str(body.get("subject", "")).startswith("sub_") else None
    )
    mint = _mint(body)
    if wants_stream(ctx.query):
        return _recall_stream(ctx, snapshot_model, cutoff, subject_id, mint)
    result = Prior(ctx.store).recall(
        snapshot_model,
        cutoff,
        agent_id=ctx.agent_id,
        subject_id=subject_id,
        mint=mint,
    )
    dumped = result.model_dump(mode="json")
    dumped["degraded"] = result.degraded
    return JSONResponse(dumped)


def _mint(body: dict[str, Any]) -> str | None:
    """The recalled token: a top-level `mint`, else the trade instrument's."""
    mint = body.get("mint")
    if not isinstance(mint, str):
        instrument = body.get("instrument")
        mint = instrument.get("mint") if isinstance(instrument, dict) else None
    return mint if isinstance(mint, str) and mint else None


def _recall_stream(
    ctx: Context,
    snapshot: Snapshot,
    cutoff: datetime,
    subject_id: str | None,
    mint: str | None,
) -> Any:
    events: list[dict[str, Any]] = []
    origin = ctx.started
    events.append(step("auth", "ok", (time.perf_counter() - origin) * 1000, "key authenticated"))

    started = time.perf_counter()
    events.append(step("resolve_as_of", "ok", (time.perf_counter() - started) * 1000, cutoff.isoformat()))

    started = time.perf_counter()
    visible = ctx.store.visible_at(cutoff, agent_id=ctx.agent_id)
    own_rules = tuple(rule for rule in visible.rule_versions if rule.agent_id == ctx.agent_id)
    events.append(step("load_rules", "ok", (time.perf_counter() - started) * 1000, f"{len(own_rules)} rule versions"))

    started = time.perf_counter()
    scoped = [
        rule
        for rule in own_rules
        if rule.status == "current" and (rule.subject_id is None or rule.subject_id == subject_id)
    ]
    facts = sum(1 for rule in scoped if matches(rule.condition, snapshot.facts, cutoff))
    events.append(step("match_facts", "ok", (time.perf_counter() - started) * 1000, f"{facts} of {len(scoped)} rules matched"))

    started = time.perf_counter()
    result = Prior(ctx.store).recall(
        snapshot,
        cutoff,
        agent_id=ctx.agent_id,
        subject_id=subject_id,
        mint=mint,
    )
    events.append(
        step(
            "apply_rules",
            "ok",
            (time.perf_counter() - started) * 1000,
            f"decision_hint {result.decision_hint}",
        )
    )

    started = time.perf_counter()
    trace_id = result.trace_id
    events.append(step("build_trace", "ok", (time.perf_counter() - started) * 1000, trace_id))

    events.append(
        step(
            "return",
            "ok",
            (time.perf_counter() - origin) * 1000,
            f"{len(result.retrieved)} retrieved",
        )
    )
    headers = {"X-Prior-Trace-Id": trace_id}
    response = sse_response(events)
    response.headers.update(headers)
    return response


ROUTES = [
    ("/recall", "POST", "recall", recall_endpoint),
]
