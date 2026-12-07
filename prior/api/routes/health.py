"""Health: unauthenticated liveness for the console and load balancers.

The worker's heartbeat rides here so a deploy says whether the loop is alive and
what its last pass measured. Before any heartbeat every one of those fields is null.

`cases_recorded` and `cases_settled` are the counts the worker took on its last pass, so a
deploy can watch the loop grow without a key the console needs and a write burst never parks
this endpoint behind the case table. A case counts as settled when its newest outcome did.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

from fastapi.responses import JSONResponse

from prior.api.routes.common import Context
from prior.core.models import Heartbeat
from prior.core.time import as_utc, format_utc
from prior.store.sqlite import Store

INTERVAL_ENV = "PRIOR_WORKER_INTERVAL"
DEFAULT_INTERVAL = 60.0
FLOOR_STALE_SECONDS = 180.0


def get_health(ctx: Context) -> JSONResponse:
    now = datetime.now(timezone.utc)
    beat = ctx.store.heartbeat() or Heartbeat()
    cycle = _last_cycle(beat)
    recorded, settled = _counts(ctx.store, now)
    return JSONResponse(
        {
            "status": "ok",
            "version": "0.2.0",
            "as_of": format_utc(now),
            "worker_alive": None if cycle is None else _within(cycle, now),
            "last_cycle_at": _stamp(cycle),
            "stale_after_seconds": int(stale_after()),
            "cases_recorded": recorded,
            "cases_settled": settled,
            "last_checkback_at": _stamp(beat.last_checkback_at),
            "last_distill_at": _stamp(beat.last_distill_at),
            "due": beat.due,
            "deferred": beat.deferred,
            "failed": beat.failed,
            "expired": beat.expired,
        }
    )


def stale_after() -> float:
    """Three missed passes, floored at three minutes. The worker polls every `PRIOR_WORKER_INTERVAL`."""
    try:
        interval = float(os.environ.get(INTERVAL_ENV, DEFAULT_INTERVAL))
    except ValueError:
        interval = DEFAULT_INTERVAL
    if interval <= 0:
        interval = DEFAULT_INTERVAL
    return max(3.0 * interval, FLOOR_STALE_SECONDS)


def _last_cycle(beat: Heartbeat) -> datetime | None:
    stamps = [stamp for stamp in (beat.last_checkback_at, beat.last_distill_at) if stamp is not None]
    return max(stamps) if stamps else None


def _within(cycle: datetime, now: datetime) -> bool:
    return (now - as_utc(cycle)).total_seconds() <= stale_after()


def _counts(store: Store, now: datetime) -> tuple[int, int]:
    """The worker's last count, so health reads one small row instead of every case.

    A store no worker has passed over yet has no snapshot: the cold path counts once in SQL,
    which reads no payload and is only ever reached before the first pass.
    """
    counts = store.counts()
    if counts is not None:
        return counts.recorded, counts.settled
    return store.case_counts(now)


def _stamp(value: datetime | None) -> str | None:
    return None if value is None else format_utc(value)


ROUTES = [
    ("/health", "GET", "public", get_health),
]
