"""Measure every stored fill against CoinGecko's minute candle, one read at a time.

A fill recorded while the API was off, or measured in a minute CoinGecko had no candle for yet, is
still waiting for its price. This pass walks the store and takes every case whose newest execution
has no measurement, a measurement of an older execution, or a measurement that came back
`not_measured`; it appends one measurement per fill, never rewriting an older one.

    python -m scripts.backfill_execution_quality --db prior.db
    python -m scripts.backfill_execution_quality --db prior.db --dry-run

The key is `COINGECKO_API_KEY`, with `COINGECKO_TIER` set to `pro` or `demo` — the tier is never
guessed, because a key sent to the wrong host is refused and every fill would store `not_measured`.
It comes from the environment and never from an argument, so it stays out of shell history. `--min-interval` keeps the pass under the plan's rate limit: the
Analyst tier allows about 30 calls a minute, so the default 2.1 seconds between reads leaves room.
A refused read or a missing candle is stored as `not_measured` with the reason rather than failing
the pass, and the next pass picks that case up again: CoinGecko's minute candles are sparse, so a
fill made in the last hour often has no bar yet.
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timezone

from prior.core.errors import PriorError
from prior.core.models import Case
from prior.services.bootstrap import open_store
from prior.services.execution_quality import measure_case, prices_from_env
from prior.store.sqlite import Store

DEFAULT_MIN_INTERVAL = 2.1


def pending(store: Store, case: Case) -> bool:
    """True when this case's newest execution has no measurement of its own version yet, or the one
    it has came back `not_measured` and is worth another read."""
    execution = case.execution
    if execution is None or execution.status not in {"filled", "partial"}:
        return False
    if not execution.fills and execution.fill_price is None:
        return False
    latest = store.execution_quality(case.id)
    if latest is None or latest.execution_version != execution.version:
        return True
    return latest.status == "not_measured"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backfill execution quality from CoinGecko minute candles.")
    parser.add_argument("--db", required=True, help="path to the SQLite store")
    parser.add_argument("--limit", type=int, default=None, help="measure at most this many cases")
    parser.add_argument(
        "--min-interval",
        type=float,
        default=DEFAULT_MIN_INTERVAL,
        help="seconds to wait between reads, to stay under the plan's rate limit",
    )
    parser.add_argument("--dry-run", action="store_true", help="list what would be measured, write nothing")
    args = parser.parse_args(argv)

    store = open_store(args.db)
    try:
        try:
            prices = prices_from_env()
        except PriorError as exc:
            print(exc.message, file=sys.stderr)
            return 2
        if prices is None:
            print("COINGECKO_API_KEY is not set: nothing can be measured, so nothing is written", file=sys.stderr)
            return 2
        now = datetime.now(timezone.utc)
        waiting = [case for case in store.cases(now) if pending(store, case)]
        if args.limit is not None:
            waiting = waiting[: args.limit]
        if args.dry_run:
            for case in waiting:
                print(f"would measure {case.id} {case.instrument.symbol} at {case.execution.known_at.isoformat()}")
            print(f"{len(waiting)} case(s) waiting for a measurement")
            return 0
        measured = not_measured = 0
        for index, case in enumerate(waiting):
            if index:
                time.sleep(max(args.min_interval, 0.0))
            record = measure_case(store, case, prices=prices)
            if record is None:
                continue
            if record.status == "measured":
                measured += 1
                print(f"measured {case.id} {case.instrument.symbol} {record.slippage_bps:+.1f} bps")
            else:
                not_measured += 1
                print(f"not measured {case.id} {case.instrument.symbol}: {record.reason}")
        print(f"{measured} measured, {not_measured} not measured, {len(waiting) - measured - not_measured} skipped")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
