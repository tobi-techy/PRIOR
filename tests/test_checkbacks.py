"""Check-back scheduling, the retry ladder, and settlement from readings. Fixtures only."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock
from pathlib import Path

from prior.adapters.prices.coingecko import SpotPrice
from prior.core.errors import PriorError
from prior.core.models import Case, CheckBack, CheckBackReading, Execution, Fill, Instrument, Size
from prior.services.checkback import (
    DEFAULT_HORIZONS,
    MAX_ATTEMPTS,
    RESOLUTION_MAX,
    RETRY_BACKOFF,
    schedule_checkbacks,
)
from prior.services.evals import walk_forward
from prior.services import runner
from prior.services.runner import run_due
from prior.services.settle import settle_from_readings
from prior.store.sqlite import Store
from tests.prior_factory import MINT, SYMBOL, case, utc

T0 = utc(2026, 12, 3, 8, 12, 4)
WHEN = T0


class Quote:
    def __init__(self, price=None, liquidity=1000.0, dead=False):
        self.price_usd = None if price is None else float(price)
        self.liquidity_usd = None if liquidity is None else float(liquidity)
        self.dead = dead
        self.source = "fixture"


class Spot:
    def __init__(self, price=None, liquidity=1000.0, dead=False, fail=False, candle=None):
        self.quote = Quote(price, liquidity, dead)
        self.fail = fail
        self.candle = candle
        self.calls = 0
        self.candle_calls = 0

    def fetch_spot_price(self, *, chain, mint):
        self.calls += 1
        if self.fail:
            raise RuntimeError("upstream down")
        return self.quote

    def fetch_candle(self, *, chain, mint, due_at, horizon):
        self.candle_calls += 1
        return self.candle


class Resolution:
    def __init__(self, resolved=False, outcome=None, resolve_at=None):
        self.resolved = resolved
        self.outcome = outcome
        self.resolve_at = resolve_at
        self.source = "fixture-resolution"
        self.calls = 0

    def fetch_resolution(self, *, market_id):
        self.calls += 1
        return self


def _perp(*, action="open_long", market_id="mkt") -> object:
    recorded = case("case_perp", T0, action=action, facts={"price_usd": 1})
    return recorded.model_copy(
        update={
            "kind": "perp",
            "instrument": Instrument(chain="solana", mint=MINT, symbol=SYMBOL, market_id=market_id, venue="fixture"),
            "size": Size(quote_amount=50),
        }
    )


def _prediction(*, action="bet_yes", probability=0.7) -> object:
    recorded = case("case_pred", T0, action=action, facts={"implied_probability": probability, "yes_price_usd": probability, "price_usd": probability})
    return recorded.model_copy(
        update={
            "kind": "prediction",
            "instrument": Instrument(chain="solana", mint=MINT, symbol=SYMBOL, market_id="pred", venue="fixture"),
            "size": Size(quote_amount=50, probability=probability),
        }
    )


def _filled(*, fill=1.01, quote=1.00, fees=0.10, notional=50) -> object:
    recorded = case("case_buy", T0, facts={"price_usd": 1, "sol_price_usd": 100})
    return recorded.model_copy(
        update={
            "size": Size(quote_amount=notional),
            "execution": Execution(
                case_id=recorded.id,
                version=1,
                status="filled",
                fills=(Fill(qty=notional / fill, price=fill, at=T0),),
                filled_pct=50,
                quote_price=quote,
                fill_price=fill,
                fees_usd=fees,
                known_at=T0,
                synthetic=True,
            ),
        }
    )


def _intent(recorded: object, *, horizon: str = "24h", target: float = 20.0, stop: float = -10.0) -> Case:
    return Case.model_validate(
        {
            **recorded.model_dump(mode="json"),
            "intent": {"horizon": horizon, "target_pct": target, "stop_pct": stop},
        }
    )


def _reading(
    checkback: CheckBack,
    *,
    read_at: datetime,
    price: float | None = None,
    liquidity: float | None = 1000.0,
    sol_price: float | None = 100.0,
    resolution: str | None = None,
) -> CheckBackReading:
    return CheckBackReading(
        id=f"cbr_{checkback.id}",
        checkback_id=checkback.id,
        case_id=checkback.case_id,
        horizon=checkback.horizon,
        due_at=checkback.due_at,
        status="settled",
        known_at=read_at,
        attempts=1,
        price_usd=price,
        liquidity_usd=None if price is None else liquidity,
        sol_price_usd=sol_price,
        resolution=resolution,
        source="fixture",
        synthetic=True,
    )


def _all_readings(recorded, prices: dict[str, float], **kwargs) -> tuple[CheckBackReading, ...]:
    created = schedule_checkbacks(recorded)
    return tuple(
        _reading(checkback, read_at=checkback.due_at + timedelta(minutes=4), price=prices[checkback.horizon], **kwargs)
        for checkback in created
        if checkback.horizon in prices
    )


class ScheduleTests(unittest.TestCase):
    def test_skip_gets_the_same_checkbacks_as_a_buy(self) -> None:
        skipped = schedule_checkbacks(case("case_skip", T0, action="skip"))
        bought = schedule_checkbacks(case("case_buy", T0))
        self.assertEqual([cb.horizon for cb in skipped], list(DEFAULT_HORIZONS["spot"]))
        self.assertEqual([cb.horizon for cb in skipped], [cb.horizon for cb in bought])
        self.assertTrue(all(cb.status == "pending" and cb.attempts == 0 for cb in skipped))
        self.assertTrue(all(cb.known_at == T0 + timedelta(seconds=1) for cb in skipped))

    def test_due_at_is_decided_at_plus_horizon_not_a_read_time(self) -> None:
        created = {cb.horizon: cb for cb in schedule_checkbacks(case("case_skip", T0, action="skip"))}
        self.assertEqual(created["1h"].due_at, T0 + timedelta(hours=1))
        self.assertEqual(created["6h"].due_at, T0 + timedelta(hours=6))
        self.assertEqual(created["24h"].due_at, T0 + timedelta(hours=24))
        self.assertEqual(created["7d"].due_at, T0 + timedelta(days=7))

    def test_a_caller_states_the_cadence_and_the_defaults_stay_put(self) -> None:
        declared = schedule_checkbacks(case("case_declared", T0), horizons=("1h", "24h", "72h"))
        self.assertEqual([cb.horizon for cb in declared], ["1h", "24h", "72h"])
        self.assertEqual(declared[2].due_at, T0 + timedelta(hours=72))
        self.assertEqual(
            [cb.horizon for cb in schedule_checkbacks(case("case_default", T0))],
            list(DEFAULT_HORIZONS["spot"]),
        )

    def test_an_unknown_horizon_is_refused_rather_than_due_at_decided(self) -> None:
        with self.assertRaises(PriorError):
            schedule_checkbacks(case("case_typo", T0), horizons=("1h", "24h", "72 hrs"))

    def test_a_cadence_without_the_primary_horizon_is_refused(self) -> None:
        with self.assertRaises(PriorError):
            schedule_checkbacks(case("case_no_primary", T0), horizons=("1h", "72h"))

    def test_a_horizon_finer_than_a_minute_is_refused(self) -> None:
        with self.assertRaises(PriorError) as caught:
            schedule_checkbacks(case("case_second", T0), horizons=("1s", "24h"))
        self.assertEqual(caught.exception.type, "invalid_horizon")
        self.assertEqual(caught.exception.field, "horizons")
        self.assertIn("1m", str(caught.exception))

        minute = schedule_checkbacks(case("case_minute", T0), horizons=("1m", "24h"))
        self.assertEqual(minute[0].due_at, T0 + timedelta(minutes=1))

    def test_a_cadence_states_at_most_eight_horizons(self) -> None:
        eight = ("1m", "2m", "3m", "4m", "5m", "6m", "7m", "24h")
        self.assertEqual(len(schedule_checkbacks(case("case_eight", T0), horizons=eight)), 8)

        with self.assertRaises(PriorError) as caught:
            schedule_checkbacks(case("case_nine", T0), horizons=eight + ("7d",))
        self.assertEqual(caught.exception.type, "invalid_horizon")
        self.assertIn("8", str(caught.exception))

    def test_a_prediction_cadence_keeps_resolution_and_defers_until_it(self) -> None:
        declared = schedule_checkbacks(_prediction(), horizons=("1h", "24h", "resolution"))
        self.assertEqual([cb.horizon for cb in declared], ["1h", "24h", "resolution"])
        self.assertEqual(declared[2].event_at, T0 + timedelta(days=30))
        hour = declared[0]
        early = _reading(hour, read_at=hour.due_at + timedelta(seconds=5), price=0.7)
        deferred = settle_from_readings(_prediction(), (early,), previous=None)
        self.assertEqual((deferred.status, deferred.label), ("partially_settled", "flat"))

    def test_perp_and_prediction_horizons(self) -> None:
        perp = schedule_checkbacks(_perp())
        self.assertEqual([cb.horizon for cb in perp], ["1h", "6h", "24h", "close"])
        prediction = schedule_checkbacks(_prediction())
        self.assertEqual([cb.horizon for cb in prediction], ["resolution"])
        self.assertEqual(prediction[0].due_at, T0)
        self.assertEqual(prediction[0].event_at, T0 + timedelta(days=30))


class ReadTests(unittest.TestCase):
    def _store(self) -> Store:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "prior.db")
        self.addCleanup(store.close)
        return store

    def _read_horizons(self, store: Store, recorded: Case) -> list[str]:
        return [
            checkback.horizon
            for checkback in store.case_checkbacks(recorded.id)
            if any(reading.status == "settled" for reading in store.checkback_readings(checkback.id))
        ]

    def test_the_store_records_the_cadence_the_caller_stated(self) -> None:
        store = self._store()
        recorded = case("case_stored_cadence", T0, facts={"price_usd": 1})
        store.record_case(recorded, horizons=("1h", "24h", "72h"))
        self.assertEqual(
            [cb.horizon for cb in store.case_checkbacks(recorded.id)], ["1h", "24h", "72h"]
        )
        defaulted = case("case_stored_default", T0, facts={"price_usd": 1})
        store.record_case(defaulted)
        self.assertEqual(
            [cb.horizon for cb in store.case_checkbacks(defaulted.id)],
            list(DEFAULT_HORIZONS["spot"]),
        )

    def test_late_read_uses_the_candle_and_stamps_known_at_with_the_clock(self) -> None:
        store = self._store()
        recorded = case("case_late_candle", T0, facts={"price_usd": 1, "sol_price_usd": 100})
        store.record_case(recorded)
        day = next(cb for cb in store.case_checkbacks(recorded.id) if cb.horizon == "24h")
        spot = Spot(price=0.5, candle=0.9)
        read_at = day.due_at + timedelta(hours=2)
        run_due(store, now=read_at, spot=spot)
        reading = store.checkback_readings(day.id)[-1]
        self.assertEqual(spot.candle_calls, 1)
        self.assertEqual(reading.status, "settled")
        self.assertEqual(reading.price_usd, 0.9)
        self.assertEqual(reading.known_at, read_at)
        self.assertNotEqual(reading.known_at, reading.due_at)
        self.assertTrue(reading.late)

    def test_a_pass_checks_the_killswitch_once_not_once_per_settle(self) -> None:
        store = self._store()
        store.record_case(case("case_pause_one", T0, facts={"price_usd": 1}))
        store.record_case(case("case_pause_two", T0, facts={"price_usd": 1}))
        day = T0 + timedelta(hours=24)
        with mock.patch("prior.services.runner.pause_failing") as pause:
            result = run_due(store, now=day, spot=Spot(price=2))
        self.assertEqual(result.settled, 2)
        self.assertEqual(pause.call_count, 1)

    def test_not_due_does_not_read(self) -> None:
        store = self._store()
        recorded = case("case_not_due", T0, facts={"price_usd": 1})
        store.record_case(recorded)
        spot = Spot(price=1)
        result = run_due(store, now=T0 + timedelta(minutes=30), spot=spot)
        self.assertEqual(spot.calls, 0)
        self.assertEqual((result.ran, result.settled, result.failed, result.skipped), (0, 0, 0, 0))
        self.assertTrue(
            all(
                row.status == "pending"
                for checkback in store.case_checkbacks(recorded.id)
                for row in store.checkback_readings(checkback.id)
            )
        )

    def test_three_attempts_then_failed_and_no_fourth(self) -> None:
        store = self._store()
        recorded = case("case_retry", T0, facts={"price_usd": 1})
        store.record_case(recorded)
        hour = next(cb for cb in store.case_checkbacks(recorded.id) if cb.horizon == "1h")
        spot = Spot(fail=True)
        now = hour.due_at
        run_due(store, now=now, spot=spot)
        first = store.checkback_readings(hour.id)[-1]
        self.assertEqual(first.status, "failed")
        self.assertEqual(first.attempts, 1)
        self.assertEqual(first.error, "upstream down")
        self.assertEqual(first.next_retry_at, now + RETRY_BACKOFF[0])
        now = first.next_retry_at
        run_due(store, now=now, spot=spot)
        second = store.checkback_readings(hour.id)[-1]
        self.assertEqual(second.attempts, 2)
        self.assertEqual(second.next_retry_at, now + RETRY_BACKOFF[1])
        now = second.next_retry_at
        run_due(store, now=now, spot=spot)
        third = store.checkback_readings(hour.id)[-1]
        self.assertEqual(third.attempts, MAX_ATTEMPTS)
        self.assertIsNone(third.next_retry_at)
        run_due(store, now=now + timedelta(days=1), spot=spot)
        self.assertEqual(len(store.checkback_readings(hour.id)), 3)

    def test_missing_price_does_not_invent_one(self) -> None:
        store = self._store()
        recorded = case("case_missing", T0, facts={"price_usd": 1})
        store.record_case(recorded)
        day = next(cb for cb in store.case_checkbacks(recorded.id) if cb.horizon == "24h")
        run_due(store, now=day.due_at, spot=Spot(price=None, liquidity=None))
        reading = store.checkback_readings(day.id)[-1]
        self.assertEqual(reading.status, "failed")
        self.assertIsNone(reading.price_usd)
        self.assertIsNone(reading.liquidity_usd)
        self.assertEqual(reading.error, "price source returned no price")
        self.assertEqual(reading.attempts, 1)

    def test_prediction_settles_at_the_resolution_not_the_decision(self) -> None:
        store = self._store()
        predicted = _prediction()
        store.record_case(predicted)
        resolved_at = T0 + timedelta(days=2)
        read_at = resolved_at + timedelta(minutes=3)
        resolution = Resolution(resolved=True, outcome="no", resolve_at=resolved_at)
        result = run_due(store, now=read_at, resolution=resolution)
        checkback = store.case_checkbacks(predicted.id)[0]
        reading = store.checkback_readings(checkback.id)[-1]
        outcome = store.latest_outcome(predicted.id)
        self.assertEqual((result.ran, result.settled), (1, 1))
        self.assertEqual(reading.resolve_at, resolved_at)
        self.assertEqual(outcome.settled_at, resolved_at)
        self.assertEqual(outcome.known_at, read_at)
        self.assertGreater(outcome.settled_at, predicted.decided_at)

    def test_prediction_observed_without_a_resolution_time_settles_when_observed(self) -> None:
        store = self._store()
        predicted = _prediction()
        store.record_case(predicted)
        read_at = T0 + timedelta(days=9)
        result = run_due(store, now=read_at, resolution=Resolution(resolved=True, outcome="yes"))
        checkback = store.case_checkbacks(predicted.id)[0]
        reading = store.checkback_readings(checkback.id)[-1]
        outcome = store.latest_outcome(predicted.id)
        self.assertEqual(result.settled, 1)
        self.assertIsNone(reading.resolve_at)
        self.assertFalse(reading.late)
        self.assertEqual(outcome.settled_at, read_at)
        self.assertEqual(outcome.known_at, read_at)

    def test_resolution_time_after_the_read_is_not_used(self) -> None:
        store = self._store()
        predicted = _prediction()
        store.record_case(predicted)
        read_at = T0 + timedelta(days=2)
        run_due(
            store,
            now=read_at,
            resolution=Resolution(resolved=True, outcome="no", resolve_at=read_at + timedelta(hours=6)),
        )
        outcome = store.latest_outcome(predicted.id)
        self.assertEqual(outcome.settled_at, read_at)
        self.assertEqual(outcome.known_at, read_at)

    def test_a_prediction_observed_weeks_later_is_not_late(self) -> None:
        store = self._store()
        predicted = _prediction()
        store.record_case(predicted)
        resolved_at = T0 + timedelta(days=2)
        read_at = T0 + timedelta(days=29)
        run_due(store, now=read_at, resolution=Resolution(resolved=True, outcome="no", resolve_at=resolved_at))
        checkback = store.case_checkbacks(predicted.id)[0]
        reading = store.checkback_readings(checkback.id)[-1]
        outcome = store.latest_outcome(predicted.id)
        self.assertFalse(reading.late)
        self.assertEqual(outcome.settled_at, resolved_at)
        self.assertEqual(outcome.known_at, read_at)

    def test_a_deferral_is_counted_apart_from_a_failure(self) -> None:
        store = self._store()
        predicted = _prediction()
        store.record_case(predicted)
        result = run_due(store, now=T0, resolution=Resolution(resolved=False))
        checkback = store.case_checkbacks(predicted.id)[0]
        reading = store.checkback_readings(checkback.id)[-1]
        self.assertEqual((result.ran, result.settled, result.deferred, result.failed), (1, 0, 1, 0))
        self.assertEqual(reading.status, "failed")
        self.assertEqual(reading.error, "market is not resolved")
        self.assertEqual(result.report(), "ran\t1\nsettled\t0\ndeferred\t1\nfailed\t0\nexpired\t0\nskipped\t0")

    def test_a_failed_read_is_still_counted_as_a_failure(self) -> None:
        store = self._store()
        recorded = case("case_failed_count", T0, facts={"price_usd": 1})
        store.record_case(recorded)
        hour = next(cb for cb in store.case_checkbacks(recorded.id) if cb.horizon == "1h")
        result = run_due(store, now=hour.due_at, spot=Spot(fail=True))
        self.assertEqual((result.ran, result.settled, result.deferred, result.failed), (1, 0, 0, 1))

    def test_a_closed_resolution_window_is_a_failure_not_a_deferral(self) -> None:
        store = self._store()
        predicted = _prediction()
        store.record_case(predicted)
        result = run_due(store, now=T0 + RESOLUTION_MAX, resolution=Resolution(resolved=False))
        self.assertEqual((result.ran, result.settled, result.deferred, result.failed), (1, 0, 0, 1))

    def test_dead_pool_keeps_the_read_price_and_settles_as_a_rug(self) -> None:
        store = self._store()
        recorded = case("case_dead", T0, facts={"price_usd": 1, "sol_price_usd": 100})
        store.record_case(recorded)
        day = next(cb for cb in store.case_checkbacks(recorded.id) if cb.horizon == "24h")
        run_due(store, now=day.due_at, spot=Spot(price=1.5, liquidity=0.0, dead=True))
        reading = store.checkback_readings(day.id)[-1]
        self.assertEqual(reading.status, "settled")
        self.assertEqual(reading.price_usd, 1.5)
        self.assertEqual(reading.liquidity_usd, 0.0)
        outcome = store.latest_outcome(recorded.id)
        self.assertEqual(outcome.label, "rug")
        self.assertEqual(outcome.settled_by, "checkback:24h")
        self.assertEqual(outcome.price_path, {"24h": 1.5})

    def test_a_pass_reads_only_its_budget_and_leaves_the_rest_due(self) -> None:
        store = self._store()
        for index in range(5):
            store.record_case(case(f"case_budget_{index}", T0, facts={"price_usd": 1}))
        spot = Spot(price=2)
        day = T0 + timedelta(hours=24)
        first = run_due(store, now=day, spot=spot, limit=2)
        self.assertEqual((first.ran, first.settled), (2, 2))
        self.assertEqual(spot.calls, 4)
        second = run_due(store, now=day, spot=spot, limit=2)
        self.assertEqual((second.ran, second.settled), (2, 2))
        third = run_due(store, now=day, spot=spot, limit=2)
        self.assertEqual(third.ran, 1)
        self.assertEqual(len(store.due_checkbacks(day)), 0)

    def test_a_pass_reads_the_freshest_due_check_back_first(self) -> None:
        store = self._store()
        late = case("case_budget_late", T0 + timedelta(hours=2), facts={"price_usd": 1})
        early = case("case_budget_early", T0, facts={"price_usd": 1})
        store.record_case(late)
        store.record_case(early)
        store.record_case(case("case_budget_middle", T0 + timedelta(hours=1), facts={"price_usd": 1}))
        day = T0 + timedelta(hours=26)
        first = run_due(store, now=day, spot=Spot(price=2, candle=2), limit=1)
        self.assertEqual(first.ran, 1)
        self.assertEqual(self._read_horizons(store, late), ["24h"])
        self.assertEqual(self._read_horizons(store, early), [])


    def test_a_deferred_row_ranks_by_the_instant_it_may_retry(self) -> None:
        """A deferred row keeps `due_at` at its decision for life; its retry is the real key.

        Sorted on `due_at` alone the deferred row ranks behind the fresher one and, once the fresh
        edge fills the budget, it is never polled again — the starvation the sort exists to stop.
        """

        store = self._store()
        deferred = case("case_retry_deferred", T0, facts={"price_usd": 1})
        middle = case("case_retry_middle", T0 + timedelta(minutes=10), facts={"price_usd": 1})
        fresh = case("case_retry_fresh", T0 + timedelta(minutes=20), facts={"price_usd": 1})
        for recorded in (deferred, middle, fresh):
            store.record_case(recorded)
        checkback = next(c for c in store.case_checkbacks(deferred.id) if c.horizon == "24h")
        store.append_checkback_reading(
            CheckBackReading(
                id="cbr_retry_deferred",
                checkback_id=checkback.id,
                case_id=deferred.id,
                horizon=checkback.horizon,
                due_at=checkback.due_at,
                status="failed",
                known_at=checkback.due_at,
                attempts=1,
                error="market is not resolved",
                next_retry_at=checkback.due_at + timedelta(minutes=15),
                late=False,
                synthetic=True,
            )
        )

        due = store.due_checkbacks(T0 + timedelta(hours=24, minutes=30))
        selected, _ = runner._one_horizon_each(store, due)
        ordered = sorted(selected, key=lambda item: item.id)
        by_due_at = [item.case_id for item in sorted(ordered, key=lambda item: item.due_at, reverse=True)]
        by_retry = [item.case_id for item in sorted(ordered, key=lambda item: runner._due_instant(store, item), reverse=True)]
        self.assertEqual(by_due_at, [fresh.id, middle.id, deferred.id])
        self.assertEqual(by_retry, [fresh.id, deferred.id, middle.id])

    def test_a_slow_feed_stops_the_pass_at_its_time_budget(self) -> None:
        store = self._store()
        for index in range(4):
            store.record_case(case(f"case_seconds_{index}", T0, facts={"price_usd": 1}))
        day = T0 + timedelta(hours=24)
        spot = Spot(price=2)
        # Two spot calls per read, so the pass is out of time once two reads have happened —
        # measured off the feed's own count rather than how many times the clock is asked.
        with mock.patch("prior.services.runner.time.monotonic", lambda: 0.0 if spot.calls < 4 else 500.0):
            result = run_due(store, now=day, spot=spot, limit=None, seconds=120)
        self.assertEqual(result.ran, 2)
        self.assertGreater(len(store.due_checkbacks(day)), 0)


class SettleTests(unittest.TestCase):
    def test_skip_dump_avoided_runner_missed_and_flat_use_spec_defaults(self) -> None:
        dumped = case("case_skip", T0, action="skip", facts={"price_usd": 1})
        dumped = dumped.model_copy(update={"size": Size(quote_amount=50)})
        readings = _all_readings(dumped, {"1h": 0.49, "6h": 0.49, "24h": 0.49, "7d": 0.49})
        outcome = settle_from_readings(dumped, readings, previous=None)
        self.assertEqual(outcome.label, "dump_avoided")
        self.assertIsNone(outcome.pnl_usd)
        self.assertEqual(outcome.counterfactual_pnl_usd, 50 * (0.49 - 1))
        self.assertEqual(outcome.settled_by, "checkback:24h")
        self.assertEqual(outcome.settled_at, T0 + timedelta(hours=24))
        self.assertEqual(outcome.known_at, T0 + timedelta(days=7, minutes=4))
        self.assertGreater(outcome.known_at, outcome.settled_at)

        ran = settle_from_readings(dumped, _all_readings(dumped, {"24h": 2.01}), previous=None)
        self.assertEqual(ran.label, "runner_missed")
        flat = settle_from_readings(dumped, _all_readings(dumped, {"24h": 1.1}), previous=None)
        self.assertEqual(flat.label, "flat")

    def test_skip_thresholds_are_strict(self) -> None:
        exact_dump = case("case_skip_dump", T0, action="skip", facts={"price_usd": 1})
        exact_dump = exact_dump.model_copy(update={"size": Size(quote_amount=50)})
        self.assertEqual(settle_from_readings(exact_dump, _all_readings(exact_dump, {"24h": 0.5}), previous=None).label, "flat")
        self.assertEqual(settle_from_readings(exact_dump, _all_readings(exact_dump, {"24h": 2.0}), previous=None).label, "flat")

    def test_enriching_horizon_does_not_settle_the_case(self) -> None:
        recorded = case("case_buy", T0, facts={"price_usd": 1})
        outcome = settle_from_readings(recorded, _all_readings(recorded, {"1h": 0.1}), previous=None)
        self.assertEqual(outcome.status, "partially_settled")
        self.assertEqual(outcome.settled_by, "checkback:1h")
        self.assertEqual(outcome.price_path, {"1h": 0.1})
        self.assertEqual(outcome.version, 1)

    def test_the_settled_path_answers_whether_the_intent_was_met(self) -> None:
        intent = _intent(_filled(), target=20.0, stop=-10.0)
        met = settle_from_readings(
            intent,
            _all_readings(intent, {"1h": 1.10, "6h": 1.15, "24h": 1.25, "7d": 1.30}),
            previous=None,
        )
        missed_case = _intent(_filled(), target=40.0, stop=-10.0)
        missed = settle_from_readings(
            missed_case,
            _all_readings(missed_case, {"1h": 1.02, "6h": 1.05, "24h": 1.01, "7d": 0.99}),
            previous=None,
        )
        self.assertIs(met.attribution.intent_met, True)
        self.assertIs(missed.attribution.intent_met, False)

    def test_settlement_appends_a_version_and_leaves_the_previous_one(self) -> None:
        recorded = case("case_buy", T0, facts={"price_usd": 1})
        hour = _all_readings(recorded, {"1h": 1.1})
        first = settle_from_readings(recorded, hour, previous=None)
        all_four = _all_readings(recorded, {"1h": 1.1, "6h": 1.15, "24h": 1.2, "7d": 1.25})
        second = settle_from_readings(recorded, all_four, previous=first)
        self.assertEqual(first.version, 1)
        self.assertEqual(first.status, "partially_settled")
        self.assertEqual(second.version, 2)
        self.assertEqual(second.label, "win")
        self.assertEqual(second.status, "settled")
        self.assertEqual(second.price_path, {"1h": 1.1, "6h": 1.15, "24h": 1.2, "7d": 1.25})
        self.assertEqual(first.model_dump(), settle_from_readings(recorded, hour, previous=None).model_dump())
        self.assertGreater(second.known_at, second.settled_at)

    def test_buy_loss_is_measured_against_the_sol_benchmark(self) -> None:
        recorded = _filled()
        day = next(cb for cb in schedule_checkbacks(recorded) if cb.horizon == "24h")
        reading = _reading(day, read_at=day.due_at + timedelta(seconds=9), price=0.80, sol_price=90.0)
        outcome = settle_from_readings(recorded, (reading,), previous=None)
        self.assertEqual(outcome.label, "loss")
        self.assertAlmostEqual(outcome.pnl_pct, (0.80 - 1.01) / 1.01 * 100.0)
        self.assertEqual(outcome.known_at, reading.known_at)
        self.assertEqual(outcome.settled_at, day.due_at)
        self.assertEqual(outcome.attribution.benchmark, "SOL")
        self.assertAlmostEqual(outcome.attribution.benchmark_return_pct, -10.0)
        self.assertAlmostEqual(outcome.attribution.excess_return_pct, outcome.pnl_pct - -10.0)
        self.assertAlmostEqual(outcome.attribution.decision_quality, (outcome.pnl_pct - -10.0) / 100.0)
        self.assertEqual(outcome.attribution.luck_flag, "unclear")

    def test_prediction_settles_on_the_resolution_and_scores_brier(self) -> None:
        predicted = _prediction()
        resolution = next(cb for cb in schedule_checkbacks(predicted) if cb.horizon == "resolution")
        read_at = T0 + timedelta(days=2, minutes=3)
        reading = _reading(resolution, read_at=read_at, price=None, sol_price=None, resolution="no")
        outcome = settle_from_readings(predicted, (reading,), previous=None)
        self.assertEqual(outcome.label, "resolved_no")
        self.assertEqual(outcome.settled_by, "checkback:resolution")
        self.assertEqual(outcome.known_at, read_at)
        self.assertLessEqual(outcome.settled_at, outcome.known_at)
        self.assertEqual(outcome.price_path, {})
        self.assertEqual(outcome.attribution.benchmark, "implied_probability")
        # 0.7 stated, the market resolved no: Brier 0.49.
        self.assertAlmostEqual(outcome.brier, 0.49)

    def test_perp_close_settles_from_the_close_read(self) -> None:
        opened = _perp()
        close = next(cb for cb in schedule_checkbacks(opened) if cb.horizon == "close")
        read_at = T0 + timedelta(hours=5, minutes=1)
        reading = _reading(close, read_at=read_at, price=1.4)
        outcome = settle_from_readings(opened, (reading,), previous=None)
        self.assertEqual(outcome.label, "win")
        self.assertEqual(outcome.settled_by, "checkback:close")
        self.assertAlmostEqual(outcome.pnl_pct, 40.0)
        self.assertEqual(outcome.known_at, read_at)
        self.assertEqual(outcome.settled_at, close.due_at)


class UnsettledExcessTests(unittest.TestCase):
    def test_a_partially_settled_buy_carries_no_excess(self) -> None:
        recorded = _filled()
        outcome = settle_from_readings(recorded, _all_readings(recorded, {"1h": 0.92}, sol_price=92.0), previous=None)
        self.assertEqual(outcome.status, "partially_settled")
        self.assertAlmostEqual(outcome.attribution.benchmark_return_pct, -8.0)
        self.assertIsNone(outcome.attribution.decision_return_pct)
        self.assertIsNone(outcome.attribution.excess_return_pct)
        self.assertIsNone(outcome.attribution.decision_quality)

    def test_a_partially_settled_skip_carries_no_excess(self) -> None:
        skipped = case("case_skip", T0, action="skip", facts={"price_usd": 1, "sol_price_usd": 100})
        skipped = skipped.model_copy(update={"size": Size(quote_amount=50)})
        outcome = settle_from_readings(skipped, _all_readings(skipped, {"1h": 0.92}, sol_price=92.0), previous=None)
        self.assertEqual(outcome.status, "partially_settled")
        self.assertAlmostEqual(outcome.attribution.benchmark_return_pct, -8.0)
        self.assertIsNone(outcome.attribution.excess_return_pct)
        self.assertIsNone(outcome.attribution.decision_quality)

    def test_the_settled_read_carries_the_excess_the_partial_left_open(self) -> None:
        recorded = _filled()
        partial = settle_from_readings(recorded, _all_readings(recorded, {"1h": 0.92}, sol_price=92.0), previous=None)
        readings = _all_readings(recorded, {"1h": 0.92, "24h": 0.80}, sol_price=90.0)
        settled = settle_from_readings(recorded, readings, previous=partial)
        self.assertIsNone(partial.attribution.excess_return_pct)
        self.assertEqual(settled.status, "settled")
        self.assertAlmostEqual(settled.attribution.excess_return_pct, settled.pnl_pct - -10.0)

    def test_a_partially_settled_case_is_absent_from_the_mean(self) -> None:
        recorded = _filled()
        outcome = settle_from_readings(recorded, _all_readings(recorded, {"1h": 0.92}, sol_price=92.0), previous=None)
        outcome = outcome.model_copy(update={"inputs": (recorded.id,)})
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "prior.db")
            self.addCleanup(store.close)
            store.record_case(recorded)
            store.record_outcome(outcome)
            report = walk_forward(store, now=outcome.known_at + timedelta(days=1), agent_id=recorded.agent_id, seed=0)
        baseline = report.arms[0].metrics
        self.assertEqual(baseline["cases"], 1)
        self.assertIsNone(baseline["mean_excess_when_proceed"])
        self.assertIsNone(baseline["total_excess_pct"])


if __name__ == "__main__":
    unittest.main()
