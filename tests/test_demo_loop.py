"""The live loop: one tick opens both arms on one feed, later ticks settle them.

The feed, the spot source, and the recall are fakes here. Nothing in this file
invents a price, a fill, or an outcome; the payload shapes are the ones the
Jupiter Predict adapter returns.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import patch

from prior.core.errors import PriorError
from prior.core.models import RecallResult
from prior.store.sqlite import Store

from scripts.demo.loop import (
    BASELINE_ARM,
    COHORT_ENV,
    COHORT_PER_TICK,
    PRIOR_ARM,
    LocalPrior,
    SpotMemecoin,
    case_id,
    read_cohort,
    spot_cohort,
    tick,
)

T0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=timezone.utc)
CLOSE = datetime(2026, 12, 5, 0, 0, 0, tzinfo=timezone.utc)
MARKET_ID = "POLY-1-0"
MINT = "BB843oCDKgqZyQXiGfF5RAHF1ZYsEBQx8oxGq5dPZqHq"
SECOND_MINT = "A7bdiYdS5GjqGFtxf17ppRHtDKPkkRqbKtR27dxvQXaS"
COHORT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "demo" / "cohort.json"


def payload(
    market_id: str = MARKET_ID,
    *,
    yes: int = 720_000,
    no: int = 280_000,
    result: str | None = None,
    status: str = "open",
    close: datetime = CLOSE,
    title: str = "Up",
) -> dict[str, Any]:
    return {
        "marketId": market_id,
        "eventId": f"EV-{market_id}",
        "provider": "polymarket",
        "title": title,
        "status": status,
        "result": result,
        "closeTime": int(close.timestamp()),
        "resolveAt": None,
        "pricing": {
            "buyYesPriceUsd": yes,
            "buyNoPriceUsd": no,
            "sellYesPriceUsd": yes - 20_000,
            "sellNoPriceUsd": no - 20_000,
            "volume": 10,
        },
    }


class FakeJupiter:
    def __init__(self, markets: tuple[dict[str, Any], ...] = (payload(),)) -> None:
        self.markets = markets
        self.result: str | None = None
        self.error: str | None = None
        self.categories: list[str] = []
        self.market_reads: list[str] = []

    def list_events(self, *, provider: str, category: str) -> tuple[dict[str, Any], datetime]:
        self.categories.append(category)
        if self.error is not None:
            raise RuntimeError(self.error)
        events = [
            {
                "eventId": market["eventId"],
                "metadata": {"title": market["title"]},
                "markets": [market],
            }
            for market in self.markets
        ]
        return {"data": events}, T0

    def market(self, market_id: str) -> tuple[dict[str, Any], datetime]:
        self.market_reads.append(market_id)
        found = next((market for market in self.markets if market["marketId"] == market_id), None)
        if found is None:
            return {}, T0
        settled = dict(found)
        settled["result"] = self.result
        return settled, T0


def quote(price: float = 0.0002, liquidity: float = 17_000.0, *, dead: bool = False) -> Any:
    return SimpleNamespace(
        price_usd=price,
        liquidity_usd=liquidity,
        dead=dead,
        source="coingecko_onchain",
    )


class FakeSpotSource:
    def __init__(self, price: float = 0.0002, liquidity: float = 17_000.0) -> None:
        self.price = price
        self.liquidity = liquidity
        self.reads: list[tuple[str, str]] = []
        self.candles: list[datetime] = []

    def fetch_spot_price(self, *, chain: str, mint: str) -> Any:
        self.reads.append((chain, mint))
        if mint == "So11111111111111111111111111111111111111112":
            return quote(price=140.0, liquidity=1_000_000.0)
        return quote(price=self.price, liquidity=self.liquidity)

    def fetch_candle(self, *, chain: str, mint: str, due_at: datetime, horizon: str) -> float:
        self.candles.append(due_at)
        return self.price


class FakeSol:
    def __init__(self, price: float = 140.0) -> None:
        self.price = price

    def sol_usd(self) -> tuple[float, datetime]:
        return self.price, T0


def memecoin(source: FakeSpotSource) -> SpotMemecoin:
    return SpotMemecoin(source, chain="solana", mint=MINT, symbol="BB84")


def recall_with(hint: str = "proceed") -> Callable[..., Any]:
    calls: list[str] = []

    def recall(snapshot: Any, as_of: datetime, *, agent_id: str, mint: str | None = None) -> Any:
        calls.append(agent_id)
        return RecallResult(
            trace_id="tr_live_0001",
            as_of=as_of,
            decision_hint=hint,
            rules=(),
            retrieved=(),
            max_known_at=None,
            degraded=False,
        )

    recall.calls = calls  # type: ignore[attr-defined]
    return recall


class DemoLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="prior-demo-loop-")
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "prior.db")
        self.addCleanup(self.store.close)

    def tick(self, jupiter: FakeJupiter, *, now: datetime = T0, spot: Any = None, hint: str = "proceed") -> Any:
        return tick(self.store, jupiter, now=now, spot=spot, prior=LocalPrior(self.store, recall_at=recall_with(hint)))

    def cases_for(self, agent_id: str) -> list[Any]:
        as_of = datetime(2027, 1, 1, tzinfo=timezone.utc)
        return [case for case in self.store.visible_at(as_of).cases if case.agent_id == agent_id]

    def readings_for(self, case: Any) -> list[Any]:
        checkbacks = self.store.case_checkbacks(case.id)
        return [self.store.checkback_readings(item.id)[-1] for item in checkbacks]

    def test_one_tick_opens_one_pair_per_market_with_the_arm_on_the_case(self):
        jupiter = FakeJupiter()

        result = self.tick(jupiter)

        self.assertEqual(result.markets_seen, 1)
        self.assertEqual(result.markets_selected, (MARKET_ID,))
        self.assertEqual(result.transport, "in-process")
        self.assertEqual(result.checkbacks_scope, "both_arms")
        self.assertEqual(len(result.recorded), 2)
        self.assertEqual(sorted(result.recorded), sorted([case_id(PRIOR_ARM, MARKET_ID), case_id(BASELINE_ARM, MARKET_ID)]))
        without = self.store.decision_record(case_id(BASELINE_ARM, MARKET_ID))
        with_prior = self.store.decision_record(case_id(PRIOR_ARM, MARKET_ID))
        self.assertEqual(without.arm, BASELINE_ARM)
        self.assertEqual(with_prior.arm, PRIOR_ARM)
        self.assertEqual(without.agent_id, with_prior.agent_id)
        self.assertEqual(without.agent_id, "ag_prediction")
        self.assertEqual(without.kind, "prediction")
        self.assertEqual(without.env, "live")
        self.assertEqual(without.instrument.market_id, MARKET_ID)
        self.assertEqual(without.snapshot.facts, with_prior.snapshot.facts)
        self.assertEqual(without.snapshot.facts["yes_price_usd"], 0.72)
        self.assertEqual(without.snapshot.facts["attribution"], "Data by Coingecko API")
        self.assertIsNotNone(with_prior.recalled)
        self.assertEqual(with_prior.recalled.trace_id, "tr_live_0001")
        self.assertIsNone(without.recalled)
        self.assertIn("No Prior recall.", without.reasoning or "")
        self.assertTrue(all(case.synthetic is False for case in (without, with_prior)))
        self.assertEqual(without.size.quote_amount, 0.01)
        self.assertEqual(without.size.quote_ccy, "SOL")
        self.assertIsNone(without.execution)

    def test_a_second_tick_records_nothing_new_for_the_same_market(self):
        self.tick(FakeJupiter())

        second = self.tick(FakeJupiter(), now=T0 + timedelta(minutes=15))

        self.assertEqual(second.recorded, ())
        self.assertEqual(
            sorted(second.already_recorded),
            sorted([case_id(PRIOR_ARM, MARKET_ID), case_id(BASELINE_ARM, MARKET_ID)]),
        )
        self.assertEqual(len(self.cases_for("ag_prediction")), 2)

    def test_a_skip_hint_flips_only_the_arm_that_recalls(self):
        result = self.tick(FakeJupiter(), hint="skip")

        self.assertEqual(result.run.settled, 0)
        without = self.store.decision_record(case_id(BASELINE_ARM, MARKET_ID))
        with_prior = self.store.decision_record(case_id(PRIOR_ARM, MARKET_ID))
        self.assertEqual(without.action, "bet_yes")
        self.assertEqual(with_prior.action, "skip")

    def test_the_same_policy_decides_both_arms_when_memory_is_empty(self):
        self.tick(FakeJupiter())

        without = self.store.decision_record(case_id(BASELINE_ARM, MARKET_ID))
        with_prior = self.store.decision_record(case_id(PRIOR_ARM, MARKET_ID))
        self.assertEqual(without.action, with_prior.action)
        self.assertIn("No Prior recall.", without.reasoning or "")
        self.assertNotIn("No Prior recall.", with_prior.reasoning or "")

    def test_a_later_tick_settles_both_arms_once_the_market_resolves(self):
        first = self.tick(FakeJupiter())
        self.assertEqual(first.run.settled, 0)
        self.assertIsNone(self.store.latest_outcome(case_id(PRIOR_ARM, MARKET_ID)))
        jupiter = FakeJupiter()
        jupiter.result = "yes"

        later = self.tick(jupiter, now=T0 + timedelta(hours=2))

        self.assertEqual(later.recorded, ())
        self.assertEqual(later.run.settled, 2)
        self.assertEqual(later.run.failed, 0)
        self.assertEqual(self.store.latest_outcome(case_id(PRIOR_ARM, MARKET_ID)).label, "resolved_yes")
        self.assertEqual(self.store.latest_outcome(case_id(BASELINE_ARM, MARKET_ID)).label, "resolved_yes")
        self.assertIn(MARKET_ID, jupiter.market_reads)

    def test_a_tick_before_resolution_defers_and_invents_no_outcome(self):
        self.tick(FakeJupiter())

        retry = self.tick(FakeJupiter(), now=T0 + timedelta(minutes=15))

        self.assertEqual(retry.run.settled, 0)
        self.assertEqual(retry.run.failed, 0)
        for arm in (PRIOR_ARM, BASELINE_ARM):
            case = self.store.decision_record(case_id(arm, MARKET_ID))
            self.assertIsNone(self.store.latest_outcome(case.id))
            reading = self.readings_for(case)[-1]
            self.assertEqual(reading.status, "failed")
            self.assertEqual(reading.error, "market is not resolved")
            self.assertEqual(reading.next_retry_at, reading.known_at + timedelta(hours=1))

    def test_without_a_price_source_the_spot_arm_is_not_invented(self):
        result = self.tick(FakeJupiter())

        self.assertEqual(result.spot_status, "no_price_source")
        self.assertEqual(result.spot_cases, ())
        self.assertEqual(result.spot_subjects, ())
        self.assertEqual(self.cases_for("ag_memecoin"), [])

    def test_a_second_tick_over_the_same_mint_records_a_new_spot_pair(self):
        first = self.tick(FakeJupiter(), spot=memecoin(FakeSpotSource()))
        second = self.tick(FakeJupiter(), now=T0 + timedelta(minutes=5), spot=memecoin(FakeSpotSource()))

        self.assertEqual(first.spot_status, "recorded")
        self.assertEqual(second.spot_status, "recorded")
        self.assertEqual(len(second.spot_cases), 2)
        self.assertEqual(set(first.spot_cases) & set(second.spot_cases), set())
        self.assertEqual(set(second.spot_cases) & set(second.already_recorded), set())
        self.assertEqual(len(self.cases_for("ag_memecoin")), 4)
        self.assertEqual({case.instrument.mint for case in self.cases_for("ag_memecoin")}, {MINT})
        self.assertEqual({case.action for case in self.cases_for("ag_memecoin")} <= {"buy", "skip"}, True)

    def test_re_running_the_same_decision_records_no_second_spot_case(self):
        self.tick(FakeJupiter(), spot=memecoin(FakeSpotSource()))

        again = self.tick(FakeJupiter(), spot=memecoin(FakeSpotSource()))

        self.assertEqual(again.spot_status, "already_recorded")
        self.assertEqual(again.spot_cases, ())
        self.assertEqual(again.spot_subjects, ())
        self.assertEqual(len(self.cases_for("ag_memecoin")), 2)

    def test_a_cohort_of_two_mints_writes_four_cases_in_one_tick(self):
        source = FakeSpotSource()
        cohort = (
            SpotMemecoin(source, chain="solana", mint=MINT, symbol="BB84"),
            SpotMemecoin(source, chain="solana", mint=SECOND_MINT, symbol="ZEC"),
        )

        result = tick(
            self.store,
            FakeJupiter(),
            now=T0,
            sol=FakeSol(),
            spot=cohort,
            prior=LocalPrior(self.store, recall_at=recall_with()),
        )

        self.assertEqual(result.spot_status, "recorded")
        self.assertEqual(len(result.spot_cases), 4)
        self.assertEqual(set(result.spot_subjects), {MINT, SECOND_MINT})
        self.assertEqual(source.reads, [("solana", MINT), ("solana", SECOND_MINT)])
        self.assertEqual(len(self.cases_for("ag_memecoin")), 4)

    def test_re_running_a_cohort_tick_records_no_second_case(self):
        source = FakeSpotSource()
        tokens = read_cohort(COHORT_PATH)[:COHORT_PER_TICK]
        cohort = tuple(
            SpotMemecoin(source, chain="solana", mint=token.mint, symbol=token.symbol) for token in tokens
        )

        first = self.tick(FakeJupiter(), spot=cohort)
        again = self.tick(FakeJupiter(), spot=cohort)

        self.assertEqual(len(first.spot_cases), 2 * COHORT_PER_TICK)
        self.assertEqual(again.spot_status, "already_recorded")
        self.assertEqual(again.spot_cases, ())
        self.assertEqual(again.spot_subjects, ())
        self.assertEqual(len(self.cases_for("ag_memecoin")), 2 * COHORT_PER_TICK)

    def test_a_cohort_larger_than_the_window_rotates_between_ticks(self):
        tokens = read_cohort(COHORT_PATH)[: COHORT_PER_TICK + 1]
        source = FakeSpotSource()
        cohort = tuple(
            SpotMemecoin(source, chain="solana", mint=token.mint, symbol=token.symbol) for token in tokens
        )

        first = self.tick(FakeJupiter(), spot=cohort)
        second = self.tick(FakeJupiter(), now=T0 + timedelta(minutes=5), spot=cohort)

        self.assertEqual(first.spot_subjects, tuple(token.mint for token in tokens[:COHORT_PER_TICK]))
        self.assertEqual(second.spot_subjects[0], tokens[COHORT_PER_TICK].mint)
        self.assertNotEqual(first.spot_subjects, second.spot_subjects)
        self.assertEqual(len(self.cases_for("ag_memecoin")), 2 * 2 * COHORT_PER_TICK)

    def test_the_checked_in_cohort_lists_one_real_mint_per_token(self):
        payload = json.loads(COHORT_PATH.read_text())
        tokens = read_cohort(COHORT_PATH)

        self.assertEqual(payload["attribution"], "Data by Coingecko API")
        self.assertGreaterEqual(len(tokens), COHORT_PER_TICK)
        self.assertEqual(len({token.mint for token in tokens}), len(tokens))
        for token in tokens:
            self.assertEqual(len(token.mint), 44)
            self.assertTrue(token.symbol)

    def test_a_cohort_file_that_is_not_a_mint_list_is_refused(self):
        path = Path(self.tmp.name) / "cohort.json"

        for body in ("{}", '{"tokens": []}', '{"tokens": [{"symbol": "ZEC"}]}', "not json"):
            path.write_text(body)
            with self.assertRaises(PriorError) as caught:
                read_cohort(path)
            self.assertEqual(caught.exception.type, "invalid_request")

    def test_a_cohort_file_wins_over_a_single_mint_and_keeps_its_symbols(self):
        path = Path(self.tmp.name) / "cohort.json"
        path.write_text(
            json.dumps(
                {
                    "tokens": [
                        {"mint": MINT, "symbol": "BB84"},
                        {"mint": SECOND_MINT, "symbol": "ZEC"},
                        {"mint": MINT, "symbol": "BB84"},
                    ]
                }
            )
        )
        env = {"COINGECKO_API_KEY": "test-key", COHORT_ENV: str(path), "PRIOR_DEMO_MINT": SECOND_MINT}

        with patch.dict(os.environ, env, clear=False):
            cohort = spot_cohort()

        self.assertEqual([spot.mint for spot in cohort or ()], [MINT, SECOND_MINT])
        self.assertEqual([spot.symbol for spot in cohort or ()], ["BB84", "ZEC"])

    def test_a_spot_quote_records_two_checklist_decided_cases(self):
        source = FakeSpotSource(price=0.0002)
        spot = memecoin(source)

        result = tick(
            self.store,
            FakeJupiter(),
            now=T0,
            sol=FakeSol(),
            spot=spot,
            prior=LocalPrior(self.store, recall_at=recall_with()),
        )

        self.assertEqual(result.spot_status, "recorded")
        self.assertEqual(len(result.spot_cases), 2)
        self.assertEqual(result.spot_subjects, (MINT,))
        self.assertEqual(source.reads[0], ("solana", MINT))
        cases = [self.store.decision_record(item) for item in result.spot_cases]
        self.assertEqual(sorted(case.arm for case in cases), sorted([PRIOR_ARM, BASELINE_ARM]))
        for case in cases:
            self.assertEqual(case.kind, "spot")
            self.assertEqual(case.env, "live")
            self.assertEqual(case.agent_id, "ag_memecoin")
            self.assertEqual(case.instrument.mint, MINT)
            self.assertEqual(case.snapshot.facts["price_usd"], 0.0002)
            self.assertEqual(case.snapshot.facts["price_usd_source"], "coingecko_onchain")
            self.assertEqual(case.snapshot.facts["sol_price_usd"], 140.0)
            self.assertEqual(case.snapshot.facts["attribution"], "Data by Coingecko API")
            self.assertIn(case.action, {"buy", "skip"})

    def test_a_later_tick_settles_the_spot_pair_from_a_candle_at_the_horizon(self):
        first = self.tick(FakeJupiter(), spot=memecoin(FakeSpotSource()))

        source = FakeSpotSource(price=0.0003)
        later = self.tick(FakeJupiter(), now=T0 + timedelta(hours=25), spot=memecoin(source))

        self.assertEqual(later.run.settled, 2)
        self.assertEqual(source.candles, [T0 + timedelta(hours=24), T0 + timedelta(hours=24)])
        for item in first.spot_cases:
            case = self.store.decision_record(item)
            outcome = self.store.latest_outcome(case.id)
            self.assertIsNotNone(outcome)
            self.assertEqual(outcome.status, "settled")
            self.assertEqual(outcome.label, "win")
            self.assertAlmostEqual(outcome.pnl_pct, 50.0, places=6)

    def test_a_tick_after_the_window_records_nothing_and_says_so(self):
        past = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)

        result = self.tick(FakeJupiter(), now=past)

        self.assertTrue(result.window_closed)
        self.assertEqual(result.recorded, ())
        self.assertEqual(result.markets_selected, ())
        self.assertEqual(self.cases_for("ag_prediction"), [])
        self.assertTrue(any(error.startswith("window_closed") for error in result.errors))

    def test_a_feed_that_fails_is_reported_rather_than_invented(self):
        jupiter = FakeJupiter()
        jupiter.error = "jupiter predict returned 502"

        result = self.tick(jupiter)

        self.assertEqual(result.markets_seen, 0)
        self.assertEqual(result.recorded, ())
        self.assertIn("jupiter predict returned 502", result.errors)
        self.assertEqual(self.cases_for("ag_prediction"), [])

    def test_the_tick_line_is_one_tab_separated_line(self):
        result = self.tick(FakeJupiter())

        line = result.line()

        self.assertNotIn("\n", line)
        parts = line.split("\t")
        self.assertEqual(parts[0], "tick")
        self.assertIn("recorded", parts)
        self.assertIn("window_closed", parts)
        self.assertIn("Data by Coingecko API", line)

    def test_case_id_is_deterministic_and_carries_the_arm(self):
        self.assertEqual(case_id(PRIOR_ARM, MARKET_ID), case_id(PRIOR_ARM, MARKET_ID))
        self.assertNotEqual(case_id(PRIOR_ARM, MARKET_ID), case_id(BASELINE_ARM, MARKET_ID))
        self.assertTrue(case_id(PRIOR_ARM, MARKET_ID).startswith("case_with_"))
        self.assertTrue(case_id(BASELINE_ARM, MARKET_ID).startswith("case_without_"))
        with self.assertRaises(PriorError) as raised:
            case_id("shuffled", MARKET_ID)
        self.assertEqual(raised.exception.type, "invalid_request")
        self.assertEqual(raised.exception.field, "arm")

    def test_both_arms_share_one_agent_id_per_subject(self):
        self.tick(FakeJupiter(), spot=memecoin(FakeSpotSource()))

        for agent_id in ("ag_prediction", "ag_memecoin"):
            cases = self.cases_for(agent_id)
            self.assertEqual(len(cases), 2)
            self.assertEqual({case.agent_id for case in cases}, {agent_id})
            self.assertEqual({case.arm for case in cases}, {PRIOR_ARM, BASELINE_ARM})


if __name__ == "__main__":
    unittest.main()
