"""Free-tier counting for hosted checks. The row is written by the HTTP layer, so this counts what it wrote."""

from __future__ import annotations

from datetime import datetime, time, timezone

from prior.core.errors import PriorError
from prior.core.models import ApiKey
from prior.core.time import as_utc
from prior.store import Store

FREE_TIER_CHECKS = 500
CHECK_PATH = "/mcp/prior_check"

__all__ = ["CHECK_PATH", "FREE_TIER_CHECKS", "enforce", "spent"]


def spent(store: Store, *, key_id: str, now: datetime) -> int:
    """Successful checks this key made since 00:00 UTC. A failed call is not a check."""
    clock = as_utc(now)
    day_start = datetime.combine(clock.date(), time.min, tzinfo=timezone.utc)
    return store.count_api_calls(
        key_id=key_id, path=CHECK_PATH, status_below=400, start=day_start, end=clock
    )


def enforce(store: Store, *, key: ApiKey, now: datetime) -> int:
    """Refuse when this key has spent its day. Returns the checks left after this one."""
    used = spent(store, key_id=key.id, now=now)
    if used >= FREE_TIER_CHECKS:
        raise PriorError("quota_exceeded", f"the free tier is {FREE_TIER_CHECKS} checks a UTC day")
    return FREE_TIER_CHECKS - used - 1
