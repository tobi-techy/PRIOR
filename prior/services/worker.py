"""The worker: settle and distill on a cadence, and leave a heartbeat the API can read.

Two jobs, both from spec section 5: read the check-backs that are due (`run_due`)
and run the consolidation gate over what settled, writing the rule versions it
accepted (`distill`). The cadence is a 15-minute poll, not a model wake every
minute, so the worker is a plain loop.

Every pass leaves one heartbeat row, refreshed as soon as the check-backs are
read and again when the pass ends: a distill screens the whole book and can
outlast the staleness window on its own, so the liveness a pass reports cannot
wait for the stage after the one that just ran. A field the pass did not measure
keeps the last value it did measure, and a store that has never been ticked
reads null.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import time
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from prior.core.errors import PriorError
from prior.core.models import Heartbeat
from prior.core.time import as_utc, format_utc
from prior.services.audit import audit_missing
from prior.services.runner import RunResult, run_due
from prior.store.sqlite import Store, StoreCounts

CHECKBACK_INTERVAL = 60
DISTILL_INTERVAL = 900
CHECKBACK_ENV = "COINGECKO_API_KEY"
TIER_ENV = "COINGECKO_TIER"
TIERS = ("pro", "demo")

Ping = Callable[[str, str], int]

CheckbackStage = Callable[[Store, datetime], RunResult]
DistillStage = Callable[[Store, datetime, str], Any]


@dataclass(frozen=True)
class Stages:
    """The two jobs. `checkbacks` reads what came due; `distill` gates what settled."""
    checkbacks: CheckbackStage | None = None
    distill: DistillStage | None = None


@dataclass(frozen=True)
class TickOutcome:
    at: datetime
    checkbacks: RunResult | None
    distilled: tuple[str, ...]
    heartbeat: Heartbeat
    audited: int = 0

    def report(self) -> str:
        beat = self.heartbeat
        lines = [f"at\t{format_utc(self.at)}"]
        if self.checkbacks is not None:
            lines.append(self.checkbacks.report())
        else:
            lines.append("ran\t0")
        lines.append(f"distilled\t{','.join(self.distilled) if self.distilled else '-'}")
        lines.append(f"last_checkback_at\t{_stamp(beat.last_checkback_at)}")
        lines.append(f"last_distill_at\t{_stamp(beat.last_distill_at)}")
        lines.append(f"audited\t{self.audited}")
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        run = self.checkbacks
        return {
            "at": format_utc(self.at),
            "ran": None if run is None else run.ran,
            "settled": None if run is None else run.settled,
            "deferred": None if run is None else run.deferred,
            "failed": None if run is None else run.failed,
            "skipped": None if run is None else run.skipped,
            "expired": None if run is None else run.expired,
            "distilled": list(self.distilled),
            "last_checkback_at": _stamp(self.heartbeat.last_checkback_at),
            "last_distill_at": _stamp(self.heartbeat.last_distill_at),
            "audited": self.audited,
        }


def _beat(previous: Heartbeat, run: RunResult | None, at: datetime, *, distilled: bool) -> Heartbeat:
    """What a pass has measured so far, keeping every field it has not reached."""

    return Heartbeat(
        last_checkback_at=at if run is not None else previous.last_checkback_at,
        last_distill_at=at if distilled else previous.last_distill_at,
        due=previous.due if run is None else run.ran + run.skipped,
        deferred=previous.deferred if run is None else run.deferred,
        failed=previous.failed if run is None else run.failed,
        expired=previous.expired if run is None else run.expired,
    )


def run_once(store: Store, *, now: datetime, stages: Stages) -> TickOutcome:
    """One pass: read due check-backs, distill per agent, write the heartbeat.

    A pass that both stages run writes the heartbeat twice. The first write
    lands as soon as the check-backs are read, because the distill that follows
    screens every settled case and takes longer than the staleness window a
    health check allows: a worker inside that screen is alive, and the beat it
    leaves is the check-back it just read rather than the pass it has not
    finished.
    """

    at = as_utc(now)
    previous = store.heartbeat() or Heartbeat()
    run = stages.checkbacks(store, at) if stages.checkbacks is not None else None
    if run is not None and stages.distill is not None:
        store.write_heartbeat(_beat(previous, run, at, distilled=False), now=at)
    distilled: list[str] = []
    if stages.distill is not None:
        for agent_id in _agents(store, at, since=previous.last_distill_at):
            stages.distill(store, at, agent_id)
            distilled.append(agent_id)
    audited = audit_missing(store, now=at)
    beat = _beat(previous, run, at, distilled=stages.distill is not None)
    recorded, settled = store.case_counts(at)
    store.write_counts(StoreCounts(recorded=recorded, settled=settled, known_at=at))
    return TickOutcome(
        at=at,
        checkbacks=run,
        distilled=tuple(distilled),
        heartbeat=store.write_heartbeat(beat, now=at),
        audited=audited,
    )


def watch(
    store: Store,
    *,
    stages: Stages,
    interval: int = CHECKBACK_INTERVAL,
    distill_interval: int = DISTILL_INTERVAL,
    clock: Callable[[], datetime] | None = None,
    sleep: Callable[[float], None] | None = None,
    limit: int | None = None,
    on_tick: Callable[[TickOutcome], None] | None = None,
) -> tuple[TickOutcome, ...]:
    """Run passes until `limit` passes or forever. Check-backs every `interval`, distill every `distill_interval`.

    A bounded run keeps its outcomes; an unbounded one returns nothing and holds nothing, so
    a worker that runs for weeks keeps a flat footprint instead of one outcome per minute.
    """
    read_clock = clock or (lambda: datetime.now(timezone.utc))
    pause = sleep or time.sleep
    ticks: list[TickOutcome] = []
    next_distill = 0.0
    while limit is None or len(ticks) < limit:
        now = read_clock()
        distill_due = stages.distill is not None and now.timestamp() >= next_distill
        try:
            outcome = run_once(
                store,
                now=now,
                stages=Stages(
                    checkbacks=stages.checkbacks,
                    distill=stages.distill if distill_due else None,
                ),
            )
        except Exception:
            # A forever worker must outlive one bad pass (a feed error, a locked write).
            # Log it and try again next interval; a bounded run still raises.
            if limit is not None:
                raise
            print(f"worker pass failed at {format_utc(now)}:", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            sys.stderr.flush()
            pause(max(interval, 1))
            continue
        if distill_due:
            next_distill = now.timestamp() + distill_interval
        if limit is not None:
            ticks.append(outcome)
        if on_tick is not None:
            on_tick(outcome)
        if limit is not None and len(ticks) >= limit:
            break
        pause(max(interval, 1))
    return tuple(ticks)


def price_tier(*, environ: Mapping[str, str] | None = None, ping: Ping | None = None) -> str:
    """The CoinGecko tier to run at, checked against the key once at start.

    The tier lives in the environment, never in the image: a key is refused with a 401 by the
    host of the other tier, and that refusal is indistinguishable in a pass from a feed that
    answered nothing. So this pings both hosts once, prints the tier that answered, and raises
    when the configured tier is not the one the key belongs to.
    """

    source = os.environ if environ is None else environ
    api_key = (source.get(CHECKBACK_ENV) or "").strip()
    if not api_key:
        raise PriorError(
            "invalid_request",
            f"{CHECKBACK_ENV} is not set; this worker does not invent a price",
            field=CHECKBACK_ENV,
        )
    configured = (source.get(TIER_ENV) or "").strip()
    if configured not in TIERS:
        raise PriorError(
            "invalid_request",
            f"set {TIER_ENV} to pro or demo; a Pro key against the demo base answers 400 (error_code 10010)"
            " and the read would report no price",
            field=TIER_ENV,
        )
    probe = ping or _coingecko_ping
    working = _tier_that_answers(api_key, configured, probe)
    if working is None:
        # The host refused both, or neither one answered. A pass will say so in its own line;
        # the worker still starts, because a network that is not up yet is not a tier mistake.
        print(json.dumps({"price_tier": configured, "tier_probe": "unanswered"}), flush=True)
        return configured
    if working != configured:
        raise PriorError(
            "invalid_request",
            f"{TIER_ENV}={configured} is refused by CoinGecko with this key, which answers on {working}."
            f" Set {TIER_ENV}={working}",
            field=TIER_ENV,
        )
    print(json.dumps({"price_tier": working, "tier_probe": "ok"}), flush=True)
    return working


def _tier_that_answers(api_key: str, configured: str, probe: Ping) -> str | None:
    for candidate in (configured, *(tier for tier in TIERS if tier != configured)):
        try:
            if probe(api_key, candidate) == 200:
                return candidate
        except Exception:
            return None
    return None


def _coingecko_ping(api_key: str, tier: str) -> int:
    from prior.adapters.prices.coingecko import ping

    return ping(api_key, tier)


def coingecko_stage(*, environ: Mapping[str, str] | None = None, ping: Ping | None = None) -> CheckbackStage:
    """Read due check-backs against the live CoinGecko onchain price and Jupiter Predict resolutions."""
    from prior.adapters.jupiter_predict import JupiterClient, UrlTransport, parse_market
    from prior.adapters.prices.coingecko import CoinGeckoOnchainPrice

    source = os.environ if environ is None else environ
    tier = price_tier(environ=source, ping=ping)
    api_key = (source.get(CHECKBACK_ENV) or "").strip()
    spot = CoinGeckoOnchainPrice(api_key, tier=tier)
    jupiter = JupiterClient(UrlTransport(), lambda: datetime.now(timezone.utc))

    class Resolution:
        def fetch_resolution(self, *, market_id: str):
            payload, _ = jupiter.market(market_id)
            market = parse_market(payload)
            outcome = None if market is None or market.market_id != market_id else market.result
            return _Resolved(outcome in {"yes", "no"}, outcome if outcome in {"yes", "no"} else None)

    resolution = Resolution()

    def stage(store: Store, now: datetime) -> RunResult:
        return run_due(
            store,
            now=now,
            spot=spot,
            resolution=resolution,
            clock=lambda: datetime.now(timezone.utc),
        )

    return stage


@dataclass(frozen=True)
class _Resolved:
    resolved: bool
    outcome: str | None
    source: str = "jupiter_predict"
    resolve_at: datetime | None = None


def demo_live_stage(*, db_path: str | Path, transport: str = "in-process") -> CheckbackStage:
    """One live tick of the demo feed: record the pair, then run the check-backs it makes due."""

    def stage(store: Store, now: datetime) -> RunResult:
        loop = _demo("scripts.demo.loop")
        tick = loop.run_tick(Path(db_path), transport=transport, cohort=shipped_cohort(loop))
        if tick.errors:
            # The pass reports only its check-backs, so an arm that a feed or a price key
            # refused would otherwise disappear without a line in the log.
            print(json.dumps({"tick_errors": list(tick.errors)}), file=sys.stderr, flush=True)
        return tick.run

    return stage


def shipped_cohort(loop: Any) -> Path | None:
    """The checkout's cohort, unless the environment names one.

    A worker started with nothing but `--live` would otherwise quote the one built-in
    mint, so a deploy would record different markets from the demo it is meant to run.
    """
    if os.environ.get(loop.COHORT_ENV, "").strip():
        return None
    shipped = Path(loop.__file__).resolve().parent / "cohort.json"
    return shipped if shipped.is_file() else None


def distill_stage() -> DistillStage:
    """Screen the consolidation gate, then write the rule versions it accepted."""

    def stage(store: Store, now: datetime, agent_id: str) -> Any:
        distill = _demo("scripts.demo.distill").distill
        return distill(store.path, now=now, agent_id=agent_id, write=True)

    return stage


def _demo(module: str) -> Any:
    """The demo feed and its distillation live in `scripts/`, which ships outside the package."""
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise PriorError(
            "invalid_request",
            f"{module} lives in the source checkout's scripts/ directory and this install cannot import it: {exc}",
        ) from exc


# Guest sandboxes are seeded and rebuilt by `prior demo warm`; distilling them every pass buys
# nothing and each one re-decodes the whole corpus.
GUEST_PREFIX = "guest_"


def _agents(store: Store, as_of: datetime, *, since: datetime | None = None) -> tuple[str, ...]:
    """The agents a distill pass can change: real agents with settled evidence newer than `since`.

    A dialect pass screens settled cases and writes the rules the gate accepts, so an agent with
    no outcome settled since the last pass has nothing new to learn. Distilling it anyway rebuilt
    the corpus view to reach the same answer, which is what made a pass outlast its interval.
    """

    # as_of is the pass instant, so the visible view is the one the gate would screen.
    view = store.visible_at(as_of, decorated=False)
    owners = {case.id: case.agent_id for case in view.cases}
    agents = {agent_id for agent_id in owners.values() if not agent_id.startswith(GUEST_PREFIX)}
    if since is None:
        return tuple(sorted(agents))
    settled_since = {
        owners[outcome.case_id]
        for outcome in store.outcomes(as_of)
        if outcome.known_at > since and owners.get(outcome.case_id) in agents
    }
    return tuple(sorted(settled_since))


def _stamp(value: datetime | None) -> str:
    return "-" if value is None else format_utc(value)
