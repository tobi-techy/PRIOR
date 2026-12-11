"""Adapters: read surface derived from visible check-back readings."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi.responses import JSONResponse

from prior.core.time import as_utc, format_utc

from prior.api.routes.common import Context, as_of, limit, page


def list_adapters(ctx: Context) -> JSONResponse:
    cutoff = as_of(ctx.query)
    rows: dict[str, dict[str, Any]] = {}
    latest: dict[str, datetime] = {}
    for case in ctx.store.visible_at(cutoff, agent_id=ctx.agent_id).cases:
        if case.agent_id != ctx.agent_id:
            continue
        for item in ctx.store.case_checkbacks(case.id):
            if as_utc(item.known_at) > cutoff:
                continue
            for reading in ctx.store.checkback_readings(item.id):
                if as_utc(reading.known_at) > cutoff or not reading.source:
                    continue
                row = rows.setdefault(
                    reading.source,
                    {
                        "id": reading.source,
                        "name": reading.source,
                        "status": reading.status,
                        "last_status": reading.status,
                        "last_sync": None,
                        "readings": 0,
                        "failed": 0,
                    },
                )
                row["readings"] += 1
                if reading.status == "failed":
                    row["failed"] += 1
                known = as_utc(reading.known_at)
                if reading.source not in latest or known >= latest[reading.source]:
                    latest[reading.source] = known
                    row["last_sync"] = format_utc(known)
                    row["status"] = reading.status
                    row["last_status"] = reading.status
    found = [rows[name] for name in sorted(rows)]
    return page(found, limit(ctx.query), ctx.query.get("cursor"))


ROUTES = [
    ("/adapters", "GET", "read", list_adapters),
]
