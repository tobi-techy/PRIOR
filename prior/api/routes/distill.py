"""Run the distillation gate on demand, the way the worker runs it every interval."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi.responses import JSONResponse

from prior.core.time import format_utc

from prior.api.routes.common import Context


def run_distill(ctx: Context) -> JSONResponse:
    """Screen the gate over this agent's settled cases and write the rules it accepts.

    The worker runs this same pass every `PRIOR_DISTILL_INTERVAL`, so an admin key has a way
    to see what it would write now instead of waiting for the next one; the live smoke calls
    it on the case it just recorded. It screens a snapshot, so a pass that is running in the
    worker at the same time cannot change what this one reads.
    """

    from prior.services.worker import distill_stage

    now = datetime.now(timezone.utc)
    result = distill_stage()(ctx.store, now, ctx.agent_id)
    return JSONResponse(
        {
            "agent_id": ctx.agent_id,
            "known_at": format_utc(now),
            "considered": len(result.screens),
            "candidates_tried": result.candidates_tried,
            "family": result.family,
            "written": [version.id for version in result.written],
            "proposed": [item.version.id for item in result.proposals],
            "errors": list(result.errors),
            "violations": list(result.violations),
        }
    )


ROUTES = [
    ("/distill/run", "POST", "admin", run_distill),
]
