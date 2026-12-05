"""Usage: authenticated API calls by day and key, sliced at as_of."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from fastapi.responses import JSONResponse

from prior.core.time import as_utc, format_utc

from prior.api.routes.common import Context, as_of, limit, page, plan_entry


def get_usage(ctx: Context) -> JSONResponse:
    cutoff = as_of(ctx.query)
    keys = {item.id: item for item in ctx.store.list_keys(cutoff) if item.agent_id == ctx.agent_id}
    rows: dict[tuple[date, str], dict[str, Any]] = {}
    for call in ctx.store.api_calls(cutoff, agent_id=ctx.agent_id):
        day = as_utc(call.known_at).date()
        key = (day, call.key_id)
        row = rows.setdefault(
            key,
            {
                "id": f"{day.isoformat()}:{call.key_id}",
                "day": day.isoformat(),
                "key_id": call.key_id,
                "key_name": keys[call.key_id].name if call.key_id in keys else None,
                "prefix": keys[call.key_id].prefix if call.key_id in keys else None,
                "calls": 0,
                "errors": 0,
            },
        )
        row["calls"] += 1
        if call.status >= 400:
            row["errors"] += 1
    found = [rows[key] for key in sorted(rows)]
    return page(found, limit(ctx.query), ctx.query.get("cursor"))


def get_usage_summary(ctx: Context) -> JSONResponse:
    cutoff = as_of(ctx.query)
    start = cutoff.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1)
    day = cutoff.replace(hour=0, minute=0, second=0, microsecond=0)
    cases, calls, errors = ctx.store.usage_counts(
        ctx.agent_id,
        start=start,
        end=min(end, cutoff),
        day_start=day,
        day_end=min(day + timedelta(days=1), cutoff),
    )
    return JSONResponse(
        {
            "period": {"start": format_utc(start), "end": format_utc(end)},
            "plan": plan_entry(),
            "used": {"cases": cases, "calls_today": calls, "errors_today": errors},
            "resets_at": format_utc(end),
        }
    )


ROUTES = [
    ("/usage", "GET", "read", get_usage),
    ("/usage/summary", "GET", "read", get_usage_summary),
]
