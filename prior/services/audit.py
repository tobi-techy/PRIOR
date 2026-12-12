"""Replay audits kept as rows, so overview reads a count instead of replaying the store."""

from __future__ import annotations

import time
from datetime import datetime, timezone

from prior.core.models import LookaheadAudit
from prior.replay import replay
from prior.store.sqlite import Store

AUDIT_BATCH = 50
AUDIT_BUDGET_SECONDS = 20.0


def audit_case(store: Store, case_id: str, *, now: datetime | None = None) -> LookaheadAudit:
    audit = replay(store, case_id, now=now)
    store.record_replay_audit(
        case_id=case_id,
        passed=audit.passed,
        replay_match=audit.replay_match,
        violations=len(audit.violations),
        known_at=now or datetime.now(timezone.utc),
        body=audit.model_dump(mode="json"),
    )
    return audit


def audit_missing(
    store: Store,
    *,
    now: datetime,
    limit: int = AUDIT_BATCH,
    budget_seconds: float = AUDIT_BUDGET_SECONDS,
) -> int:
    """Audit unaudited cases until the batch or the wall-clock budget runs out.

    A replay reads the whole corpus, so an unbounded catch-up holds the tick — and with it the
    heartbeat — for minutes on a large store. The budget keeps one tick finite and leaves the rest
    of the backlog to the next one.
    """
    audited = 0
    deadline = time.monotonic() + budget_seconds
    for case_id in store.unaudited_case_ids(limit):
        if audited and time.monotonic() >= deadline:
            break
        audit_case(store, case_id, now=now)
        audited += 1
    return audited
