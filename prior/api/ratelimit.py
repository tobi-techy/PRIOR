"""Per-key rate limits: a guest key gets 60 requests a minute, 20 of them recall.

The window is a sliding one over the clock the app was built with, so a test can move time
instead of sleeping. Only guest keys are metered; a user key is unmetered here.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from prior.core.errors import PriorError
from prior.core.models import ApiKey

REQUESTS_PER_MINUTE = 60
RECALLS_PER_MINUTE = 20
WINDOW_SECONDS = 60.0
RECALL_ROUTE = "/recall"

Clock = Callable[[], float]


class KeyRateLimiter:
    """One in-memory window per key, per bucket. A per-process view is the unit of metering."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or time.monotonic
        self._hits: dict[tuple[str, str], list[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: ApiKey, *, recall: bool) -> None:
        if key.key_kind != "guest":
            return
        now = self._clock()
        with self._lock:
            recent = self._prune((key.id, "all"), now)
            if len(recent) >= REQUESTS_PER_MINUTE:
                raise PriorError(
                    "rate_limited",
                    f"at most {REQUESTS_PER_MINUTE} requests a minute per guest key",
                )
            if recall:
                recalls = self._prune((key.id, "recall"), now)
                if len(recalls) >= RECALLS_PER_MINUTE:
                    raise PriorError(
                        "rate_limited",
                        f"at most {RECALLS_PER_MINUTE} recalls a minute per guest key",
                    )
                recalls.append(now)
            recent.append(now)

    def _prune(self, bucket: tuple[str, str], now: float) -> list[float]:
        kept = [at for at in self._hits.get(bucket, ()) if now - at < WINDOW_SECONDS]
        self._hits[bucket] = kept
        return kept
