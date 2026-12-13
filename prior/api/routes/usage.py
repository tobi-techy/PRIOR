"""Usage: authenticated API calls by day and key, sliced at as_of."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from fastapi.responses import JSONResponse

from prior.core.models import ApiKey
from prior.core.time import as_utc, format_utc

from prior.api.routes.common import Context, as_of, limit, page, plan_entry


def get_usage(ctx: Context) -> JSONResponse:
    cutoff = as_of(ctx.query)
    keys = {item.id: item for item in ctx.store.list_keys(cutoff) if item.agent_id == ctx.agent_id}
    rows: dict[tuple[date, str], dict[str, Any]] = {}
    for call in ctx.store.api_calls(cutoff, agent_id=ctx.agent_id):
        day = as_utc(call.known_at).date()
        key = (day, call.key_id)
        held = keys.get(call.key_id)
        row = rows.setdefault(
            key,
            {
                "id": f"{day.isoformat()}:{call.key_id}",
                "day": day.isoformat(),
                "key_id": call.key_id,
                "key_name": _label(held),
                "prefix": None if held is None or _guest(held) else held.prefix,
                "calls": 0,
                "errors": 0,
            },
        )
        row["calls"] += 1
        if call.status >= 400:
            row["errors"] += 1
    found = [rows[key] for key in sorted(rows)]
    return page(found, limit(ctx.query), ctx.query.get("cursor"))


def _guest(key: ApiKey | None) -> bool:
    return key is not None and key.key_kind == "guest"


def _label(key: ApiKey | None) -> str | None:
    """Guest traffic counts under "guest", whatever the key it arrived on is named."""
    if key is None:
        return None
    return "guest" if _guest(key) else key.name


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
    recalls = ctx.store.recall_count(ctx.agent_id, start=start, end=min(end, cutoff))
    # A rule is active when its newest visible version is current. A proposed or paused
    # version is not counted, so the number matches what recall can fire.
    active = {
        rule.rule_id
        for rule in ctx.store.memory_versions(cutoff)
        if rule.agent_id == ctx.agent_id and rule.status == "current"
    }
    return JSONResponse(
        {
            "period": {"start": format_utc(start), "end": format_utc(end)},
            "plan": plan_entry(),
            "used": {
                "cases": cases,
                "recalls": recalls,
                "active_rules": len(active),
                "calls_today": calls,
                "errors_today": errors,
            },
            "resets_at": format_utc(end),
        }
    )


ROUTES = [
    ("/usage", "GET", "read", get_usage),
    ("/usage/summary", "GET", "read", get_usage_summary),
]
