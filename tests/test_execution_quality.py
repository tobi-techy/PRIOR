"""Execution quality: one fill against CoinGecko's minute candle, signed from the trader's side.

Fixtures only: the transport is a stub, so no test here reaches CoinGecko and no number in this
file came from a live read.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from prior.adapters.prices.coingecko import (
    CoinGeckoOnchainPrice,
    PriceSourceError,
    minute_bars,
    minute_candle_at,
)
from prior.core.errors import PriorError
from prior.core.models import Case, Execution, ExecutionQuality, Fill
from prior.services.execution_quality import (
    measure,
    measure_case,
    prices_from_env,
    quality_out,
    side_of,
    window_summary,
)
from prior.store.sqlite import Store
from tests.prior_factory import MINT, case

KEY = "test-key"
FILL_AT = datetime(2026, 12, 1, 12, 0, 30, tzinfo=timezone.utc)
MINUTE = int(FILL_AT.timestamp()) // 60 * 60


def ohlcv(rows: list[list[float]]) -> str:
    return json.dumps({"data": {"id": "req", "type": "ohlcv", "attributes": {"ohlcv_list": rows}}})


class Transport:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self.body = body
        self.seen: list = []

    def __call__(self, outgoing):
        self.seen.append(outgoing)
        return type("Response", (), {"status": self.status, "body": self.body})()


class Failing:
    """A source that fails at the transport rather than at the API: a refused connection, a timeout."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def fetch_minute_candle(self, *, chain: str, mint: str, at: datetime):
        raise self.error


class Candles:
    """Stands in for the CoinGecko client: whatever close the test hands it for the fill minute."""

    def __init__(self, close: float | None, *, status: int = 200) -> None:
        self.close = close
        self.status = status
        self.reads: list[tuple[str, str, datetime]] = []

    def fetch_minute_candle(self, *, chain: str, mint: str, at: datetime):
        from prior.adapters.prices.coingecko import MinuteCandle

        self.reads.append((chain, mint, at))
        if self.status != 200:
            raise PriceSourceError(self.status)
        if self.close is None:
            return None
        return MinuteCandle(start=MINUTE, close=self.close, endpoint=f"/onchain/networks/{chain}/tokens/{mint}/ohlcv/minute")


def execution(case_id: str, *, price: float, at: datetime = FILL_AT, qty: float = 100.0, fees: float | None = 0.02, status: str = "filled", version: int = 1) -> Execution:
    return Execution(
        case_id=case_id,
        version=version,
        status=status,
        fills=(Fill(qty=qty, price=price, at=at),),
        fill_price=price,
        fees_usd=fees,
        tx_sig="5" * 88,
        known_at=at,
        synthetic=True,
    )


class MeasureTests(unittest.TestCase):
    def _case(self, action: str = "buy") -> Case:
        return case("case_fill", FILL_AT, action=action)

    def test_a_buy_above_the_candle_pays_slippage(self) -> None:
        record = measure(self._case(), execution("case_fill", price=0.0011), Candles(0.0010), now=FILL_AT)
        self.assertEqual(record.status, "measured")
        self.assertEqual(record.side, "buy")
        self.assertAlmostEqual(record.reference_price, 0.0010)
        self.assertAlmostEqual(record.slippage_bps, 1000.0)
        self.assertAlmostEqual(record.slippage_usd, 0.01)
        self.assertAlmostEqual(record.fees_usd, 0.02)
        self.assertAlmostEqual(record.total_cost_usd, 0.03)
        self.assertAlmostEqual(record.notional_usd, 0.11)
        self.assertEqual(record.source, "coingecko_onchain")
        self.assertEqual(record.candle_time, datetime.fromtimestamp(MINUTE, tz=timezone.utc))
        self.assertIn("/ohlcv/minute", record.endpoint)

    def test_a_buy_below_the_candle_is_negative_slippage(self) -> None:
        record = measure(self._case(), execution("case_fill", price=0.0009), Candles(0.0010), now=FILL_AT)
        self.assertAlmostEqual(record.slippage_bps, -1000.0)
        self.assertAlmostEqual(record.slippage_usd, -0.01)

    def test_a_sell_below_the_candle_pays_slippage(self) -> None:
        record = measure(self._case("sell"), execution("case_fill", price=0.0009), Candles(0.0010), now=FILL_AT)
        self.assertEqual(record.side, "sell")
        self.assertAlmostEqual(record.slippage_bps, 1000.0)
        self.assertAlmostEqual(record.slippage_usd, 0.01)

    def test_a_sell_above_the_candle_is_negative_slippage(self) -> None:
        record = measure(self._case("sell"), execution("case_fill", price=0.0011), Candles(0.0010), now=FILL_AT)
        self.assertAlmostEqual(record.slippage_bps, -1000.0)

    def test_a_skip_has_no_side_and_is_not_measured(self) -> None:
        record = measure(self._case("skip"), execution("case_fill", price=0.0011), Candles(0.0010), now=FILL_AT)
        self.assertEqual(record.status, "not_measured")
        self.assertIn("no fill side", record.reason)
        self.assertIsNone(record.reference_price)
        self.assertIsNone(record.slippage_bps)

    def test_a_minute_with_no_candle_stores_the_reason_and_no_price(self) -> None:
        record = measure(self._case(), execution("case_fill", price=0.0011), Candles(None), now=FILL_AT)
        self.assertEqual(record.status, "not_measured")
        self.assertIn("no minute candle", record.reason)
        self.assertIsNone(record.reference_price)
        self.assertIsNone(record.slippage_bps)
        self.assertIsNone(record.total_cost_usd)

    def test_a_refused_read_stores_the_status_and_no_price(self) -> None:
        record = measure(self._case(), execution("case_fill", price=0.0011), Candles(0.0010, status=429), now=FILL_AT)
        self.assertEqual(record.status, "not_measured")
        self.assertIn("429", record.reason)
        self.assertIsNone(record.reference_price)

    def test_a_failed_connection_stores_the_reason_and_no_price(self) -> None:
        # The transport raises OSError for a refused connection or a timeout, never PriceSourceError:
        # a read that fails must not fail the trader's write.
        for error in (OSError("connection refused"), TimeoutError("timed out")):
            record = measure(
                self._case(), execution("case_fill", price=0.0011), Failing(error), now=FILL_AT
            )
            self.assertEqual(record.status, "not_measured")
            self.assertIn(str(error), record.reason)
            self.assertIsNone(record.reference_price)

    def test_fees_are_counted_next_to_slippage_not_inside_it(self) -> None:
        with_fees = measure(self._case(), execution("case_fill", price=0.0011, fees=0.5), Candles(0.0010), now=FILL_AT)
        without = measure(self._case(), execution("case_fill", price=0.0011, fees=None), Candles(0.0010), now=FILL_AT)
        self.assertEqual(with_fees.slippage_bps, without.slippage_bps)
        self.assertAlmostEqual(without.total_cost_usd, without.slippage_usd)
        self.assertAlmostEqual(with_fees.total_cost_usd, with_fees.slippage_usd + 0.5)

    def test_the_last_fill_closes_the_order(self) -> None:
        later = FILL_AT + timedelta(seconds=90)
        order = execution("case_fill", price=0.0011).model_copy(
            update={"fills": (Fill(qty=40.0, price=0.0010, at=FILL_AT), Fill(qty=60.0, price=0.0011, at=later))}
        )
        candles = Candles(0.0010)
        record = measure(self._case(), order, candles, now=later)
        self.assertEqual(candles.reads[0][2], later)
        self.assertAlmostEqual(record.qty, 100.0)
        self.assertAlmostEqual(record.notional_usd, 0.11)

    def test_a_fill_with_no_time_is_not_measured(self) -> None:
        order = execution("case_fill", price=0.0011).model_copy(update={"fills": ()})
        record = measure(self._case(), order, Candles(0.0010), now=FILL_AT)
        self.assertEqual(record.status, "not_measured")
        self.assertIn("no fill price and time", record.reason)

    def test_a_non_positive_close_is_not_used(self) -> None:
        record = measure(self._case(), execution("case_fill", price=0.0011), Candles(0.0), now=FILL_AT)
        self.assertEqual(record.status, "not_measured")
        self.assertIn("non-positive", record.reason)

    def test_sides_cover_every_action_that_moves_the_book(self) -> None:
        self.assertEqual(side_of(self._case("buy")), "buy")
        self.assertEqual(side_of(self._case("open_long")), "buy")
        self.assertEqual(side_of(self._case("sell")), "sell")
        self.assertEqual(side_of(self._case("close")), "sell")
        self.assertEqual(side_of(self._case("open_short")), "sell")
        self.assertIsNone(side_of(self._case("bet_yes")))
        self.assertIsNone(side_of(self._case("skip")))

    def test_a_measured_record_needs_its_numbers(self) -> None:
        with self.assertRaises(ValueError):
            ExecutionQuality(case_id="c", execution_version=1, version=1, status="measured", known_at=FILL_AT)


class MinuteCandleTests(unittest.TestCase):
    def test_reads_the_candle_that_contains_the_instant(self) -> None:
        rows = [[MINUTE - 60, 1.0, 1.0, 1.0, 0.0009, 5.0], [MINUTE, 1.0, 1.0, 1.0, 0.0010, 7.0]]
        self.assertEqual(minute_candle_at(ohlcv(rows), int(FILL_AT.timestamp())), (MINUTE, 0.0010))

    def test_a_gap_in_the_minutes_is_not_bridged(self) -> None:
        rows = [[MINUTE - 60, 1.0, 1.0, 1.0, 0.0009, 5.0]]
        self.assertIsNone(minute_candle_at(ohlcv(rows), int(FILL_AT.timestamp())))

    def test_the_request_names_the_token_minute_endpoint(self) -> None:
        transport = Transport(200, ohlcv([[MINUTE, 1.0, 1.0, 1.0, 0.0010, 7.0]]))
        client = CoinGeckoOnchainPrice(KEY, transport=transport)
        candle = client.fetch_minute_candle(chain="solana", mint=MINT, at=FILL_AT)
        self.assertEqual(candle.start, MINUTE)
        self.assertEqual(candle.close, 0.0010)
        url = transport.seen[0].url
        self.assertIn("/onchain/networks/solana/tokens/", url)
        self.assertIn("/ohlcv/minute?aggregate=1", url)
        self.assertIn(f"before_timestamp={int(FILL_AT.timestamp())}", url)
        self.assertEqual(transport.seen[0].headers["x-cg-pro-api-key"], KEY)

    def test_a_refused_read_raises(self) -> None:
        client = CoinGeckoOnchainPrice(KEY, transport=Transport(401, ""))
        with self.assertRaises(PriceSourceError):
            client.fetch_minute_candle(chain="solana", mint=MINT, at=FILL_AT)


class MinuteBarsTests(unittest.TestCase):
    def test_reads_open_and_close_oldest_first(self) -> None:
        rows = [
            [MINUTE, 0.0011, 1.0, 1.0, 0.0012, 7.0],
            [MINUTE - 60, 0.0010, 1.0, 1.0, 0.0011, 5.0],
        ]
        bars = minute_bars(ohlcv(rows))
        self.assertEqual([bar.start for bar in bars], [MINUTE - 60, MINUTE])
        self.assertEqual((bars[1].open, bars[1].close), (0.0011, 0.0012))

    def test_drops_a_row_it_cannot_price(self) -> None:
        rows = [
            [MINUTE - 60, 0.0, 1.0, 1.0, 0.0011, 5.0],
            [MINUTE, 0.0011, 1.0, 1.0, 0.0, 7.0],
            [MINUTE + 60, 0.0011],
            [MINUTE + 120, 0.0011, 1.0, 1.0, 0.0013, 9.0],
        ]
        self.assertEqual([bar.start for bar in minute_bars(ohlcv(rows))], [MINUTE + 120])

    def test_an_answer_with_nothing_to_read_is_empty(self) -> None:
        self.assertEqual(minute_bars("{}"), ())
        self.assertEqual(minute_bars("not json"), ())

    def test_the_request_names_the_minute_endpoint_and_the_limit(self) -> None:
        transport = Transport(200, ohlcv([[MINUTE, 0.0011, 1.0, 1.0, 0.0012, 7.0]]))
        client = CoinGeckoOnchainPrice(KEY, transport=transport)
        bars = client.fetch_minute_bars(chain="solana", mint=MINT, limit=8)
        self.assertEqual(len(bars), 1)
        url = transport.seen[0].url
        self.assertIn("/ohlcv/minute?", url)
        self.assertIn("aggregate=1", url)
        self.assertIn("limit=8", url)
        self.assertNotIn("before_timestamp", url)

    def test_a_refused_read_raises(self) -> None:
        client = CoinGeckoOnchainPrice(KEY, transport=Transport(429, ""))
        with self.assertRaises(PriceSourceError):
            client.fetch_minute_bars(chain="solana", mint=MINT)


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)
        self.store.record_case(case("case_fill", FILL_AT))
        self.store.record_execution(execution("case_fill", price=0.0011))

    def _case(self) -> Case:
        return case("case_fill", FILL_AT)

    def test_a_measurement_is_appended_and_read_back(self) -> None:
        first = measure_case(self.store, self._case(), prices=Candles(0.0010), now=FILL_AT)
        self.assertIsNotNone(first)
        stored = self.store.execution_quality("case_fill")
        self.assertEqual(stored.version, 1)
        self.assertAlmostEqual(stored.slippage_bps, 1000.0)
        self.assertEqual(quality_out(self.store, self.store.get_case("case_fill", FILL_AT))["status"], "measured")

    def test_a_second_measurement_is_the_next_version_and_the_first_stays(self) -> None:
        measure_case(self.store, self._case(), prices=Candles(0.0010), now=FILL_AT)
        second = measure_case(self.store, self._case(), prices=Candles(0.0012), now=FILL_AT)
        self.assertEqual(second.version, 2)
        self.assertEqual(len(self.store.quality_versions("case_fill")), 2)
        self.assertAlmostEqual(self.store.execution_quality("case_fill").reference_price, 0.0012)

    def test_a_measurement_cannot_be_rewritten(self) -> None:
        measure_case(self.store, self._case(), prices=Candles(0.0010), now=FILL_AT)
        with self.assertRaises(sqlite3.DatabaseError):
            self.store._conn.execute("UPDATE execution_quality SET status = 'measured'")

    def test_a_case_with_no_execution_has_no_quality(self) -> None:
        self.store.record_case(case("case_bare", FILL_AT))
        self.assertIsNone(quality_out(self.store, self.store.get_case("case_bare", FILL_AT)))
        self.assertIsNone(measure_case(self.store, case("case_bare", FILL_AT), prices=Candles(0.0010)))

    def test_an_unmeasured_fill_reads_pending(self) -> None:
        self.assertEqual(quality_out(self.store, self.store.get_case("case_fill", FILL_AT)), {"status": "pending"})

    def test_no_key_means_no_source(self) -> None:
        self.assertIsNone(prices_from_env({}))
        self.assertIsNone(prices_from_env({"COINGECKO_API_KEY": "   "}))
        self.assertIsNotNone(prices_from_env({"COINGECKO_API_KEY": "\ntest-key\n", "COINGECKO_TIER": "pro"}))

    def test_a_key_with_no_tier_is_refused_rather_than_guessed(self) -> None:
        # A key sent to the other host's tier is refused, and that is indistinguishable in a pass
        # from a feed with no candle: guessing would store not_measured for every fill.
        for tier in ({}, {"COINGECKO_TIER": ""}, {"COINGECKO_TIER": "analyst"}):
            env = {"COINGECKO_API_KEY": "test-key", **tier}
            with self.assertRaises(PriorError) as caught:
                prices_from_env(env)
            self.assertEqual(caught.exception.field, "COINGECKO_TIER")
        self.assertIsNotNone(prices_from_env({"COINGECKO_API_KEY": "test-key", "COINGECKO_TIER": "demo"}))

    def test_a_measurement_stored_later_is_not_visible_in_an_earlier_read(self) -> None:
        later = FILL_AT + timedelta(days=2)
        measure_case(self.store, self._case(), prices=Candles(0.0010), now=later)
        case_now = self.store.get_case("case_fill", later)
        self.assertEqual(quality_out(self.store, case_now)["status"], "measured")
        self.assertEqual(quality_out(self.store, case_now, cutoff=FILL_AT)["status"], "pending")
        self.assertIsNone(self.store.execution_quality("case_fill", as_of=FILL_AT))
        self.assertEqual(self.store.execution_qualities(["case_fill"], as_of=FILL_AT), {})
        summary = window_summary(self.store, [case_now], name="7d", cutoff=FILL_AT)
        self.assertEqual((summary["measured"], summary["pending"]), (0, 1))
        self.assertIsNone(summary["median_slippage_bps"])

    def test_a_taken_version_number_is_numbered_again(self) -> None:
        self.store.record_execution_quality(measure(self._case(), execution("case_fill", price=0.0011), Candles(0.0010)))
        again = measure(self._case(), execution("case_fill", price=0.0012), Candles(0.0011))
        stored = self.store.record_execution_quality(again.model_copy(update={"version": 1}))
        self.assertEqual(stored.version, 2)
        self.assertEqual(len(self.store.quality_versions("case_fill")), 2)

    def test_two_connections_measuring_the_same_fill_both_land(self) -> None:
        other = Store(self.store.path)
        self.addCleanup(other.close)
        ready = threading.Barrier(2)
        errors: list[BaseException] = []
        versions: list[int] = []

        def run(store: Store, close: float) -> None:
            try:
                ready.wait(timeout=5)
                versions.append(measure_case(store, case("case_fill", FILL_AT), prices=Candles(close), now=FILL_AT).version)
            except BaseException as exc:  # noqa: BLE001 - the assertion below reports it
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(self.store, 0.0010)), threading.Thread(target=run, args=(other, 0.0012))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(versions), [1, 2])
        self.assertEqual(len(self.store.quality_versions("case_fill")), 2)

    def test_the_window_summary_counts_measured_pending_and_cost(self) -> None:
        measured = measure_case(self.store, self._case(), prices=Candles(0.0010), now=FILL_AT)
        self.assertEqual(measured.status, "measured")
        self.store.record_case(case("case_bare", FILL_AT))
        self.store.record_execution(execution("case_bare", price=0.0011))
        cases = [self.store.get_case("case_fill", FILL_AT), self.store.get_case("case_bare", FILL_AT)]
        summary = window_summary(self.store, cases, name="7d")
        self.assertEqual(summary["window"], "7d")
        self.assertEqual(summary["fills"], 2)
        self.assertEqual(summary["measured"], 1)
        self.assertEqual(summary["pending"], 1)
        self.assertEqual(summary["not_measured"], 0)
        self.assertAlmostEqual(summary["median_slippage_bps"], 1000.0)
        self.assertAlmostEqual(summary["total_slippage_usd"], 0.01)
        self.assertAlmostEqual(summary["total_fees_usd"], 0.02)
        self.assertAlmostEqual(summary["total_hidden_cost_usd"], 0.03)

