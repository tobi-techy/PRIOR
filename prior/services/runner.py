"""Run due check-backs. known_at is the clock after the read, never due_at.

A check-back that cannot settle yet is `deferred`, never `failed`; `failed` is a read that broke.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Protocol
from uuid import uuid4

from prior.core.errors import PriorError
from prior.core.models import CheckBack, CheckBackReading
from prior.core.time import as_utc
from prior.services.benchmark import SOL_MINT
from prior.services.checkback import MAX_ATTEMPTS, RETRY_BACKOFF, refusal_at
from prior.services.killswitch import pause_failing, resume_passing
from prior.services.settle import NotSettleable, _primary_name, settle_from_readings
from prior.store.ports import CaseStore


class SpotQuote(Protocol):
    price_usd: float | None
    liquidity_usd: float | None
    dead: bool
    source: str


class SpotPriceSource(Protocol):
    def fetch_spot_price(self, *, chain: str, mint: str) -> SpotQuote: ...


class ResolutionQuote(Protocol):
    resolved: bool
    outcome: str | None
    source: str
    resolve_at: datetime | None


class ResolutionSource(Protocol):
    def fetch_resolution(self, *, market_id: str) -> ResolutionQuote: ...


Outcome = Literal["settled", "deferred", "failed", "expired"]

DEFERRED = "market is not resolved"
EXPIRED = "expired; the window closed before the worker read it"
"""A measurement the worker arrived too late for. Terminal, and not a failure: the instant is gone."""

EXPIRY_BATCH = 200
"""Check-backs one pass may close as expired. The rest wait for the next pass."""

DEFER_BACKOFF = (
    timedelta(hours=1),
    timedelta(hours=2),
    timedelta(hours=4),
    timedelta(hours=8),
    timedelta(hours=24),
)
"""A deferred row is re-polled on a widening ladder, so a market that never resolves stops
arriving every hour: a pass re-reads the same prediction check-back once a day at worst."""

BUDGET = 50
"""Check-backs one pass reads, freshest due first.

A pass that read every due check-back stayed open for hours on a backlog and was killed
before it could write a heartbeat, so nothing it read was ever reported. Under freshest-first
the rows a pass does not reach are the oldest ones, and the next pass prefers the fresh edge
again, so the tail only moves when the budget outruns the feed's own arrival rate.

The deployment runs `PRIOR_WORKER_INTERVAL=600` (against the 60 s default), and the demo feed
makes about 46 check-backs due in that window, so a budget of 25 lost ground every pass and the
live edge slid behind the backlog.
"""

BUDGET_SECONDS = 120.0
"""How long one pass may spend reading, whatever the count: a slow feed must not hold a pass
open either. The check-back it stops before is read by the next pass."""


def reading_outcome(reading: CheckBackReading) -> Outcome:
    if reading.status == "settled":
        return "settled"
    if reading.status == "expired":
        return "expired"
    if reading.error == DEFERRED:
        return "deferred"
    return "failed"


@dataclass(frozen=True)
class RunResult:
    ran: int
    settled: int
    deferred: int
    failed: int
    skipped: int
    expired: int = 0

    def report(self) -> str:
        return (
            f"ran\t{self.ran}\nsettled\t{self.settled}\ndeferred\t{self.deferred}"
            f"\nfailed\t{self.failed}\nexpired\t{self.expired}\nskipped\t{self.skipped}"
        )


def run_due(
    store: CaseStore,
    *,
    now: datetime,
    spot: SpotPriceSource | None = None,
    resolution: ResolutionSource | None = None,
    clock=None,
    limit: int | None = BUDGET,
    seconds: float | None = BUDGET_SECONDS,
) -> RunResult:
    started = as_utc(now)
    read_clock = clock or (lambda: started)
    deadline = None if seconds is None else time.monotonic() + seconds
    ran = settled = deferred = failed = skipped = expired = 0
    due = store.due_checkbacks(started)
    selected, missed = _one_horizon_each(store, due)
    # The rows a case cannot have measured are closed a batch at a time, not all in one pass: a
    # backlog of thousands written one row at a time held a pass open for half an hour and starved
    # the API it shares a box with.
    spent = 0
    for checkback in missed:
        if spent >= EXPIRY_BATCH:
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        _expire(store, checkback, _sample(read_clock, checkback))
        spent += 1
        expired += 1
    # Freshest due first: a check-back is a measurement taken at its own instant, so one read
    # after a long backlog is no longer that measurement. A pass covers the live edge first and
    # spends whatever budget is left on the backlog behind it.
    ordered = sorted(selected, key=lambda item: item.id)
    ordered.sort(key=lambda item: _due_instant(store, item), reverse=True)
    for checkback in ordered:
        if limit is not None and ran + skipped >= limit:
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        case = store.decision_record(checkback.case_id)
        if case.kind == "spot" and spot is not None:
            outcome = _read_spot(store, case_id=case.id, checkback=checkback, spot=spot, clock=read_clock)
        elif case.kind == "prediction" and resolution is not None and case.instrument.market_id:
            outcome = _read_resolution(store, case, checkback, resolution, read_clock)
        else:
            skipped += 1
            continue
        ran += 1
        if outcome == "settled":
            settled += 1
        elif outcome == "deferred":
            deferred += 1
        elif outcome == "expired":
            expired += 1
        else:
            failed += 1
    if settled:
        pause_failing(store, now=read_clock())
        resume_passing(store, now=read_clock())
    return RunResult(
        ran=ran, settled=settled, deferred=deferred, failed=failed, skipped=skipped, expired=expired
    )


def _one_horizon_each(store: CaseStore, due: tuple[CheckBack, ...]) -> tuple[list[CheckBack], list[CheckBack]]:
    grouped: dict[str, list[CheckBack]] = {}
    for item in due:
        grouped.setdefault(item.case_id, []).append(item)
    selected: list[CheckBack] = []
    missed: list[CheckBack] = []
    for case_id, items in grouped.items():
        if len(items) == 1:
            selected.append(items[0])
            continue
        case = store.decision_record(case_id)
        # The kept horizon is the one settlement labels at (`_primary_name`), not a
        # locally recomputed rule: expiring the settlement primary in favour of the
        # latest due reading would strand the case partially_settled forever.
        primary = _primary_name(case)
        keep = next((item for item in items if item.horizon == primary), max(items, key=lambda item: item.due_at))
        selected.append(keep)
        missed.extend(item for item in items if item.id != keep.id)
    return selected, missed


def _read_spot(store: CaseStore, *, case_id: str, checkback: CheckBack, spot: SpotPriceSource, clock) -> Outcome:
    """Settle a spot horizon, or defer it when a live price is not there yet.

    A source that says the mint is gone (`dead`: it left the payload or its pool
    drained) on an on-time read settles at zero, which is the rug the decision has to
    learn from. A late read still needs a candle at due_at: a token that died after the
    horizon says nothing about the price at the horizon.
    """

    case = store.decision_record(case_id)
    try:
        quote = spot.fetch_spot_price(chain=case.instrument.chain, mint=case.instrument.mint)
        sol = spot.fetch_spot_price(chain="solana", mint=SOL_MINT)
    except Exception as exc:
        _fail(store, checkback, _sample(clock, checkback), str(exc) or type(exc).__name__)
        return "failed"
    read_at = _sample(clock, checkback)
    price = quote.price_usd
    late = read_at > as_utc(checkback.due_at) + timedelta(seconds=60)
    if late:
        fetch_candle = getattr(spot, "fetch_candle", None)
        candle = None
        if fetch_candle is not None:
            candle = fetch_candle(
                chain=case.instrument.chain,
                mint=case.instrument.mint,
                due_at=checkback.due_at,
                horizon=checkback.horizon,
            )
        if candle is None:
            return _expire(store, checkback, read_at)
        price = candle
    if price is None and not late and getattr(quote, "dead", False):
        _succeed(
            store,
            checkback,
            read_at,
            price_usd=0.0,
            liquidity_usd=0.0,
            sol_price_usd=sol.price_usd,
            source=quote.source,
        )
        return "settled"
    if price is None:
        _fail(store, checkback, read_at, "price source returned no price")
        return "failed"
    _succeed(
        store,
        checkback,
        read_at,
        price_usd=price,
        liquidity_usd=quote.liquidity_usd,
        sol_price_usd=sol.price_usd,
        source=quote.source,
    )
    return "settled"


def _read_resolution(store: CaseStore, case, checkback: CheckBack, resolution: ResolutionSource, clock) -> Outcome:
    try:
        quote = resolution.fetch_resolution(market_id=case.instrument.market_id or "")
    except Exception as exc:
        _fail(store, checkback, _sample(clock, checkback), str(exc) or type(exc).__name__)
        return "failed"
    read_at = _sample(clock, checkback)
    if not quote.resolved or quote.outcome not in {"yes", "no"}:
        if checkback.event_at is not None and read_at >= as_utc(checkback.event_at):
            _fail(store, checkback, read_at, "resolution window ended", terminal=True)
            return "failed"
        _defer(store, checkback, read_at)
        return "deferred"
    _succeed(
        store,
        checkback,
        read_at,
        resolution=quote.outcome,
        resolve_at=getattr(quote, "resolve_at", None),
        source=quote.source,
    )
    return "settled"


def _sample(clock, checkback: CheckBack) -> datetime:
    read_at = as_utc(clock())
    if read_at < as_utc(checkback.due_at):
        raise PriorError("time_order_violation", "check-back read is before due_at", field="known_at")
    return read_at


def _succeed(
    store: CaseStore,
    checkback: CheckBack,
    read_at: datetime,
    *,
    price_usd: float | None = None,
    liquidity_usd: float | None = None,
    sol_price_usd: float | None = None,
    resolution: str | None = None,
    resolve_at: datetime | None = None,
    source: str | None = None,
) -> None:
    previous = store.checkback_readings(checkback.id)
    attempts = len(previous) + 1
    reading = CheckBackReading(
        id=f"cbr_{uuid4().hex}",
        checkback_id=checkback.id,
        case_id=checkback.case_id,
        horizon=checkback.horizon,
        due_at=checkback.due_at,
        status="settled",
        known_at=read_at,
        attempts=attempts,
        price_usd=price_usd,
        liquidity_usd=liquidity_usd,
        sol_price_usd=sol_price_usd,
        resolution=resolution,  # type: ignore[arg-type]
        resolve_at=resolve_at,
        source=source,
        synthetic=checkback.synthetic,
        late=read_at > _window_end(checkback),
    )
    store.append_checkback_reading(reading)
    try:
        _append_outcome(store, checkback.case_id, read_at)
    except Exception:
        return


def _window_end(checkback: CheckBack) -> datetime:
    if checkback.event_at is not None:
        return as_utc(checkback.event_at)
    return as_utc(checkback.due_at) + timedelta(seconds=60)


def _due_instant(store: CaseStore, checkback: CheckBack) -> datetime:
    """When this row became due for this read: its own instant, or when a deferred one may retry.

    A prediction check-back keeps `due_at` at its decision for life, so sorting on that alone
    sends every row a pass deferred to the back of the queue behind the fresh edge — and a row
    that falls behind it is never polled again. The retry instant is what the store gates on.
    """

    readings = store.checkback_readings(checkback.id)
    retry = readings[-1].next_retry_at if readings else None
    return checkback.due_at if retry is None else max(checkback.due_at, retry)


def _defer(store: CaseStore, checkback: CheckBack, read_at: datetime) -> None:
    attempts = len(store.checkback_readings(checkback.id)) + 1
    reading = CheckBackReading(
        id=f"cbr_{uuid4().hex}",
        checkback_id=checkback.id,
        case_id=checkback.case_id,
        horizon=checkback.horizon,
        due_at=checkback.due_at,
        status="failed",
        known_at=read_at,
        attempts=attempts,
        error=DEFERRED,
        next_retry_at=read_at + DEFER_BACKOFF[min(attempts - 1, len(DEFER_BACKOFF) - 1)],
        synthetic=checkback.synthetic,
    )
    store.append_checkback_reading(reading)


def _expire(store: CaseStore, checkback: CheckBack, read_at: datetime) -> Outcome:
    """Close a check-back that can no longer be measured, without calling it a failure."""
    reading = CheckBackReading(
        id=f"cbr_{uuid4().hex}",
        checkback_id=checkback.id,
        case_id=checkback.case_id,
        horizon=checkback.horizon,
        due_at=checkback.due_at,
        status="expired",
        known_at=read_at,
        attempts=MAX_ATTEMPTS,
        error=EXPIRED,
        synthetic=checkback.synthetic,
    )
    store.append_checkback_reading(reading)
    return "expired"


def _fail(store: CaseStore, checkback: CheckBack, read_at: datetime, error: str, *, terminal: bool = False) -> None:
    previous = store.checkback_readings(checkback.id)
    attempts = MAX_ATTEMPTS if terminal else len(previous) + 1
    retry = None
    if attempts < MAX_ATTEMPTS:
        retry = read_at + RETRY_BACKOFF[min(attempts - 1, len(RETRY_BACKOFF) - 1)]
    reading = CheckBackReading(
        id=f"cbr_{uuid4().hex}",
        checkback_id=checkback.id,
        case_id=checkback.case_id,
        horizon=checkback.horizon,
        due_at=checkback.due_at,
        status="failed",
        known_at=read_at,
        attempts=attempts,
        error=error,
        next_retry_at=retry,
        late=error.startswith("late"),
        synthetic=checkback.synthetic,
    )
    store.append_checkback_reading(reading)


def _settlement_case(store: CaseStore, case_id: str, as_of: datetime):
    for case in store.cases(as_of):
        if case.id == case_id:
            return case
    return store.decision_record(case_id)


def _append_outcome(store: CaseStore, case_id: str, read_at: datetime | None = None) -> None:
    case = _settlement_case(store, case_id, read_at) if read_at is not None else store.decision_record(case_id)
    readings = tuple(
        row
        for checkback in store.case_checkbacks(case_id)
        for row in store.checkback_readings(checkback.id)
        if row.status == "settled"
    )
    previous = store.latest_outcome(case_id)
    try:
        outcome = settle_from_readings(
            case, readings, previous=previous, refusal=refusal_at(store, case)
        )
    except NotSettleable:
        return
    if outcome is None:
        return
    if previous is not None and previous.version == outcome.version:
        return
    store.record_outcome(outcome)
