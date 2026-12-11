"""Jupiter Predict adapter. Fixtures are recorded response shapes, not live calls."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from prior.core.models import (
    Attribution,
    Case,
    Instrument,
    Outcome,
    RecallResult,
    Recalled,
    RuleEffect,
    RuleVersion,
    Snapshot,
)
from prior.core.time import parse_utc
from prior.replay import replay
from prior.store.sqlite import Store
from prior.adapters.jupiter_predict import (
    BASELINE_AGENT,
    RECALL_AGENT,
    WINDOW_END,
    WINDOW_END_ENV,
    COINGECKO_KEY_ENV,
    COINGECKO_SPOT,
    COINGECKO_TIER_ENV,
    CoinGeckoSpot,
    JupiterClient,
    _default_recall,
    backfill_returns,
    case_id_for,
    coingecko_spot_url,
    spot_from_env,
    tier_from_env,
    decide,
    facts_for,
    live_cycle,
    markets_from_events,
    outcome_for,
    paper_pnl_pct,
    brier_score,
    parse_market,
    run_cycle,
    select_markets,
    skip_label,
    sol_price_from_coingecko,
)
from tests.prior_factory import case as fixture_case
from tests.prior_factory import utc

T0 = utc(2026, 12, 3, 22, 0, 0)
CLOSE = utc(2026, 12, 4, 18, 0, 0)
EVENTS = "https://api.jup.ag/prediction/v1/events?provider=polymarket&category={}&includeMarkets=true&filter=live&sortBy=beginAt&sortDirection=desc&start=0&end=40"
SPOT = "https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd"


def _event(market: dict, event_id: str = "POLY-1") -> dict:
    return {
        "data": [
            {
                "eventId": event_id,
                "metadata": {"title": "ETH up or down"},
                "markets": [market],
            }
        ]
    }


def _market(**overrides: object) -> dict:
    payload = {
        "marketId": "POLY-1-0",
        "eventId": "POLY-1",
        "provider": "polymarket",
        "title": "Up",
        "status": "open",
        "result": None,
        "closeTime": int(CLOSE.timestamp()),
        "resolveAt": None,
        "pricing": {
            "buyYesPriceUsd": 720000,
            "buyNoPriceUsd": 300000,
            "sellYesPriceUsd": 700000,
            "sellNoPriceUsd": 280000,
            "volume": 10,
        },
        "rulesPrimary": "Resolves YES if the named source says up.",
    }
    payload.update(overrides)
    return payload


def _case(action: str, *, yes: float | None = 0.72, market_id: str = "POLY-1-0") -> Case:
    facts: dict[str, object] = {
        "price_usd": yes,
        "yes_price_usd": yes,
        "implied_probability": yes,
        "sol_price_usd": 70.0,
    }
    return Case(
        id=case_id_for("recall", market_id),
        agent_id=RECALL_AGENT,
        env="test",
        kind="prediction",
        action=action,
        instrument=Instrument(
            chain="solana",
            mint=market_id,
            symbol="Up",
            market_id=market_id,
            venue="jupiter_predict",
        ),
        decided_at=T0,
        snapshot=Snapshot(seen_at=T0, facts=facts),
        reasoning="test",
        recorded_at=T0,
        known_at=T0,
        synthetic=False,
    )


class MapTransport:
    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    def __call__(self, url: str) -> object:
        self.calls.append(url)
        if url not in self.routes:
            raise RuntimeError(f"upstream_unavailable: {url}")
        return self.routes[url]


class ParserTests(unittest.TestCase):
    def test_missing_price_stays_missing(self) -> None:
        market = parse_market(_market(pricing={}))
        self.assertIsNotNone(market)
        assert market is not None
        facts = facts_for(market, None)
        self.assertIsNone(facts["price_usd"])
        self.assertEqual(facts["price_usd_status"], "missing")
        self.assertIsNone(facts["yes_price_usd"])
        self.assertIsNone(facts["no_price_usd"])
        self.assertEqual(facts["no_price_usd_status"], "missing")
        self.assertEqual(facts["no_price_usd_source"], "missing")
        self.assertIsNone(facts["implied_probability"])
        self.assertIsNone(facts["sol_price_usd"])
        self.assertEqual(facts["sol_price_usd_status"], "missing")
        self.assertNotIn("sol_price_attribution", facts)
        action, _why = decide(facts["yes_price_usd"], None)
        self.assertEqual(action, "skip")

    def test_zero_price_is_absent_not_free(self) -> None:
        market = parse_market(_market(pricing={"buyYesPriceUsd": 0, "buyNoPriceUsd": 0}))
        assert market is not None
        facts = facts_for(market, None)
        self.assertIsNone(facts["yes_price_usd"])
        self.assertEqual(facts["yes_price_usd_status"], "missing")
        self.assertIsNone(facts["no_price_usd"])
        self.assertEqual(facts["no_price_usd_source"], "missing")
        self.assertEqual(decide(facts["yes_price_usd"], None)[0], "skip")
        self.assertIsNone(paper_pnl_pct("bet_yes", 0, "yes"))
        self.assertIsNone(brier_score(0, "yes"))

    def test_a_whole_contract_is_not_a_quoted_price(self) -> None:
        whole = parse_market(_market(pricing={"buyYesPriceUsd": 1_000_000}))
        assert whole is not None
        facts = facts_for(whole, None)
        self.assertIsNone(facts["yes_price_usd"])
        self.assertEqual(facts["yes_price_usd_status"], "missing")
        self.assertIsNone(paper_pnl_pct("bet_yes", 1.0, "yes"))

    def test_no_price_derives_from_yes_only_when_unquoted(self) -> None:
        derived = parse_market(_market(pricing={"buyYesPriceUsd": 200000}))
        assert derived is not None
        facts = facts_for(derived, None)
        self.assertAlmostEqual(facts["no_price_usd"], 0.8)
        self.assertEqual(facts["no_price_usd_source"], "derived")
        quoted = parse_market(_market())
        assert quoted is not None
        self.assertEqual(facts_for(quoted, None)["no_price_usd_source"], "quote")

    def test_absent_market_is_not_invented(self) -> None:
        self.assertIsNone(parse_market({"title": "Up", "status": "open"}))
        self.assertEqual(markets_from_events({"data": []}), ())
        self.assertIsNone(sol_price_from_coingecko({}))
        self.assertIsNone(sol_price_from_coingecko({"solana": {"usd": 0}}))

    def test_selects_only_open_markets_inside_the_window(self) -> None:
        late = _market(
            marketId="POLY-late",
            closeTime=int(datetime(2026, 12, 9, 0, 0, tzinfo=timezone.utc).timestamp()),
        )
        past = _market(marketId="POLY-past", closeTime=int(utc(2026, 12, 1, 0, 0, 0).timestamp()))
        closed = _market(marketId="POLY-closed", status="closed")
        events = {
            "data": [
                {"eventId": "e1", "markets": [_market()]},
                {"eventId": "e2", "markets": [late]},
                {"eventId": "e3", "markets": [past, closed]},
            ]
        }
        chosen = select_markets(markets_from_events(events), T0)
        self.assertEqual([market.market_id for market in chosen], ["POLY-1-0"])
        self.assertLessEqual(chosen[0].close_time, WINDOW_END)

    def test_select_shares_slots_across_categories(self) -> None:
        soon = utc(2026, 12, 4, 1, 0, 0)
        crypto = [
            _market(marketId=f"CRYPTO-{index}", eventId=f"ce{index}", closeTime=int(soon.timestamp()))
            for index in range(6)
        ]
        sports = [
            _market(
                marketId=f"SPORT-{index}",
                eventId=f"se{index}",
                closeTime=int((soon + timedelta(minutes=30 * (index + 1))).timestamp()),
            )
            for index in range(2)
        ]
        crypto_markets = markets_from_events(
            {"data": [{"eventId": item["eventId"], "markets": [item]} for item in crypto]},
            category="crypto",
        )
        sports_markets = markets_from_events(
            {"data": [{"eventId": item["eventId"], "markets": [item]} for item in sports]},
            category="sports",
        )
        chosen = select_markets(
            crypto_markets + sports_markets,
            T0,
            limit=4,
            categories=("crypto", "sports"),
            window_end_at=WINDOW_END,
        )
        self.assertEqual(len(chosen), 4)
        self.assertEqual(len([item for item in chosen if item.market_id.startswith("SPORT")]), 2)


class OutcomeTests(unittest.TestCase):
    def test_known_at_is_fetch_time_and_close_time_is_not_used(self) -> None:
        fetched = utc(2026, 12, 4, 19, 0, 0)
        market = parse_market(_market(status="closed", result="yes", resolveAt=None))
        assert market is not None
        outcome = outcome_for(_case("bet_yes"), market, fetched)
        assert outcome is not None
        self.assertEqual(outcome.known_at, fetched)
        self.assertEqual(outcome.settled_at, fetched)
        self.assertNotEqual(outcome.settled_at, market.close_time)
        self.assertEqual(outcome.label, "resolved_yes")
        self.assertIsNone(outcome.pnl_usd)

    def test_observed_resolve_at_is_event_time(self) -> None:
        fetched = utc(2026, 12, 4, 19, 0, 0)
        resolve = "2026-12-04T18:10:00.000Z"
        market = parse_market(_market(status="closed", result="no", resolveAt=resolve))
        assert market is not None
        outcome = outcome_for(_case("bet_no", yes=0.2), market, fetched)
        assert outcome is not None
        self.assertEqual(outcome.settled_at, parse_utc(resolve))
        self.assertEqual(outcome.known_at, fetched)
        self.assertEqual(outcome.label, "resolved_no")

    def test_future_resolve_at_is_not_used(self) -> None:
        fetched = utc(2026, 12, 4, 19, 0, 0)
        market = parse_market(_market(result="yes", resolveAt="2026-12-05T00:00:00Z"))
        assert market is not None
        outcome = outcome_for(_case("bet_yes"), market, fetched)
        assert outcome is not None
        self.assertEqual(outcome.settled_at, fetched)
        self.assertEqual(outcome.known_at, fetched)

    def test_return_uses_stored_yes_price_and_leaves_size_missing(self) -> None:
        self.assertAlmostEqual(paper_pnl_pct("bet_yes", 0.72, "yes"), (1 - 0.72) / 0.72 * 100)
        self.assertEqual(paper_pnl_pct("bet_yes", 0.72, "no"), -100)
        self.assertAlmostEqual(paper_pnl_pct("bet_no", 0.2, "no"), (1 - 0.8) / 0.8 * 100)
        self.assertEqual(paper_pnl_pct("bet_no", 0.2, "yes"), -100)
        self.assertIsNone(paper_pnl_pct("skip", 0.72, "yes"))
        self.assertIsNone(paper_pnl_pct("bet_yes", 1.0, "yes"))
        self.assertIsNone(paper_pnl_pct("bet_yes", None, "yes"))
        self.assertAlmostEqual(brier_score(0.9, "yes"), 0.01)

    def test_skip_labels_follow_the_two_x_and_half_thresholds(self) -> None:
        self.assertEqual(skip_label(-100.0), "dump_avoided")
        self.assertEqual(skip_label(101.0), "runner_missed")
        self.assertIsNone(skip_label(-12.0))
        self.assertIsNone(skip_label(11.1))
        self.assertIsNone(skip_label(0.0))
        self.assertIsNone(skip_label(None))

    def test_a_skip_at_a_090_yes_price_that_wins_is_not_runner_missed(self) -> None:
        fetched = utc(2026, 12, 4, 19, 0, 0)
        case = _case("skip", yes=0.9)
        market = parse_market(_market(result="yes", status="closed"))
        assert market is not None
        outcome = outcome_for(case, market, fetched)
        assert outcome is not None
        self.assertEqual(outcome.label, "resolved_yes")
        assert outcome.attribution is not None
        self.assertAlmostEqual(outcome.pnl_pct or 0, 0.0, places=6)
        self.assertAlmostEqual(outcome.attribution.benchmark_return_pct or 0, 100 / 9, places=4)
        self.assertGreater(outcome.attribution.excess_return_pct or 0, -50)

    def test_a_skip_at_a_090_yes_price_that_loses_is_dump_avoided(self) -> None:
        fetched = utc(2026, 12, 4, 19, 0, 0)
        case = _case("skip", yes=0.9)
        market = parse_market(_market(result="no", status="closed"))
        assert market is not None
        outcome = outcome_for(case, market, fetched)
        assert outcome is not None
        self.assertEqual(outcome.label, "dump_avoided")

    def test_bets_keep_resolved_labels(self) -> None:
        fetched = utc(2026, 12, 4, 19, 0, 0)
        for action, result, label in (
            ("bet_yes", "yes", "resolved_yes"),
            ("bet_yes", "no", "resolved_no"),
            ("bet_no", "no", "resolved_no"),
            ("bet_no", "yes", "resolved_yes"),
        ):
            market = parse_market(_market(result=result, status="closed"))
            assert market is not None
            outcome = outcome_for(_case(action), market, fetched)
            assert outcome is not None
            self.assertEqual(outcome.label, label)

    def test_unresolved_and_cancelled_write_nothing(self) -> None:
        fetched = utc(2026, 12, 4, 19, 0, 0)
        open_market = parse_market(_market())
        cancelled = parse_market(_market(status="cancelled", result=None))
        assert open_market is not None and cancelled is not None
        self.assertIsNone(outcome_for(_case("bet_yes"), open_market, fetched))
        self.assertIsNone(outcome_for(_case("bet_yes"), cancelled, fetched))


class CycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.now = T0

    def tearDown(self) -> None:
        self.store.close()
        self.dir.cleanup()

    def _recall(self, store: Store, snapshot: Snapshot, as_of: datetime, *, agent_id: str):
        from prior import Prior

        return Prior(store).recall(snapshot, as_of, agent_id=agent_id)

    def _routes(self) -> dict[str, object]:
        return {
            EVENTS.format("crypto"): _event(_market()),
            EVENTS.format("sports"): {"data": []},
            EVENTS.format("esports"): {"data": []},
            SPOT: {"solana": {"usd": 70.48}},
        }

    def _cycle(self, transport: MapTransport, at: datetime) -> dict:
        return run_cycle(
            self.store,
            JupiterClient(transport, lambda: at),
            CoinGeckoSpot(transport, lambda: at),
            now=lambda: at,
            recall_at=self._recall,
        )

    def test_two_arms_share_the_checklist(self) -> None:
        transport = MapTransport(self._routes())
        summary = self._cycle(transport, self.now)
        self.assertEqual(summary["recorded_cases"], 2)
        self.assertEqual(summary["sol_price_usd"], 70.48)
        recall = self.store.decision_record(case_id_for("recall", "POLY-1-0"))
        baseline = self.store.decision_record(case_id_for("baseline", "POLY-1-0"))
        self.assertEqual(recall.action, "bet_yes")
        self.assertEqual(baseline.action, "bet_yes")
        self.assertIsNone(baseline.recalled)
        self.assertIsNotNone(recall.recalled)
        self.assertEqual(recall.snapshot.facts["price_usd"], 0.72)
        self.assertEqual(recall.snapshot.facts["sol_price_usd"], 70.48)
        self.assertFalse(recall.synthetic)
        self.assertEqual(recall.kind, "prediction")
        self.assertLessEqual(recall.snapshot.seen_at, recall.decided_at)

    def test_recall_skip_does_not_change_the_baseline(self) -> None:
        evidence = fixture_case("case_evidence", T0 - timedelta(days=2))
        self.store.record_case(evidence)
        self.store.record_outcome(
            Outcome(
                case_id=evidence.id,
                version=1,
                settled_at=T0 - timedelta(days=1),
                settled_by="manual",
                label="loss",
                known_at=T0 - timedelta(days=1),
                synthetic=True,
                inputs=(evidence.id,),
            )
        )
        self.store.record_rule(
            RuleVersion(
                id="rv_skip_yes",
                rule_id="rule_skip_yes",
                handle="R-jp",
                agent_id=RECALL_AGENT,
                condition={"all": [{"fact": "yes_price_usd", "op": ">=", "value": 0.65}]},
                effect=RuleEffect(type="skip"),
                text="Skip when the YES buy price is at or above 0.65.",
                evidence=(evidence.id,),
                valid_from=T0 - timedelta(hours=1),
                known_at=T0 - timedelta(hours=1),
                synthetic=True,
            )
        )
        transport = MapTransport({**self._routes(), SPOT: {}})
        self._cycle(transport, self.now)
        recall = self.store.decision_record(case_id_for("recall", "POLY-1-0"))
        baseline = self.store.decision_record(case_id_for("baseline", "POLY-1-0"))
        self.assertEqual(recall.action, "skip")
        self.assertEqual(baseline.action, "bet_yes")
        self.assertEqual(recall.snapshot.facts["sol_price_usd_status"], "missing")
        self.assertIsNone(baseline.recalled)
        self.assertEqual(recall.agent_id, RECALL_AGENT)
        self.assertEqual(baseline.agent_id, BASELINE_AGENT)

    def test_spot_fetch_failure_is_reported_not_silent(self) -> None:
        routes = self._routes()
        routes.pop(SPOT)
        summary = self._cycle(MapTransport(routes), self.now)
        self.assertEqual(summary["errors"], ["upstream_unavailable: " + SPOT])
        self.assertIsNone(summary["sol_price_usd"])
        recall = self.store.decision_record(case_id_for("recall", "POLY-1-0"))
        self.assertEqual(recall.snapshot.facts["sol_price_usd_status"], "missing")

    def test_second_cycle_does_not_duplicate_and_writes_outcome(self) -> None:
        transport = MapTransport({**self._routes(), "https://api.jup.ag/prediction/v1/markets/POLY-1-0": _market()})
        first = self._cycle(transport, self.now)
        later = T0 + timedelta(days=1)
        transport.routes["https://api.jup.ag/prediction/v1/markets/POLY-1-0"] = _market(
            status="closed",
            result="yes",
            resolveAt="2026-12-04T18:10:00Z",
        )
        second = self._cycle(transport, later)
        self.assertEqual(first["recorded_cases"], 2)
        self.assertEqual(second["recorded_cases"], 0)
        self.assertEqual(second["outcomes_written"], 2)
        outcomes = self.store.outcomes(later)
        self.assertEqual(len(outcomes), 2)
        for outcome in outcomes:
            self.assertEqual(outcome.known_at, later)
            self.assertEqual(outcome.settled_at, parse_utc("2026-12-04T18:10:00Z"))
            self.assertEqual(outcome.label, "resolved_yes")
        self.assertEqual(len(self.store.cases(later)), 2)
        for item in self.store.outcomes(later):
            self.assertIsNotNone(item.pnl_pct)
            self.assertIsNone(item.pnl_usd)
            self.assertIsNotNone(item.attribution)
            self.assertIsNotNone(item.attribution.excess_return_pct)
            self.assertEqual(item.attribution.benchmark, "implied_probability")
            self.assertIsNone(item.attribution.intent_met)
            self.assertIsNone(item.attribution.execution_cost_pct)

    def test_closed_market_is_not_polled_again(self) -> None:
        transport = MapTransport({**self._routes(), "https://api.jup.ag/prediction/v1/markets/POLY-1-0": _market()})
        self._cycle(transport, self.now)
        later = T0 + timedelta(days=1)
        transport.routes["https://api.jup.ag/prediction/v1/markets/POLY-1-0"] = _market(status="closed", result="yes")
        self._cycle(transport, later)
        transport.calls.clear()
        third = self._cycle(transport, later + timedelta(minutes=15))
        self.assertEqual(third["outcomes_written"], 0)
        self.assertEqual([url for url in transport.calls if "/markets/" in url], [])


class BackfillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "prior.db")

    def tearDown(self) -> None:
        self.store.close()
        self.dir.cleanup()

    def test_a_v1_without_a_return_gains_one_version(self) -> None:
        case = _case("skip", yes=0.9)
        self.store.record_case(case)
        self.store.record_outcome(
            Outcome(
                case_id=case.id,
                version=1,
                settled_at=T0,
                settled_by="resolution",
                label="runner_missed",
                known_at=T0,
                status="settled",
                attribution=Attribution(
                    benchmark="implied_probability",
                    benchmark_return_pct=100 / 9,
                    excess_return_pct=-100 / 9,
                    decision_return_pct=0.0,
                ),
                synthetic=False,
            )
        )
        summary = backfill_returns(self.store, T0 + timedelta(minutes=5))
        self.assertEqual(summary["return_versions_written"], 1)
        self.assertEqual(summary["returns_missing_no_price"], 0)
        latest = self.store.latest_outcome(case.id)
        assert latest is not None
        self.assertEqual(latest.version, 2)
        self.assertEqual(latest.label, "resolved_yes")
        self.assertEqual(latest.settled_by, "resolution")
        self.assertEqual(latest.settled_at, T0)
        self.assertEqual(latest.pnl_pct, 0.0)

    def test_a_settled_case_without_a_price_stays_missing(self) -> None:
        case = _case("bet_yes", yes=None)
        self.store.record_case(case)
        self.store.record_outcome(
            Outcome(
                case_id=case.id,
                version=1,
                settled_at=T0,
                settled_by="resolution",
                label="resolved_yes",
                known_at=T0,
                status="settled",
                synthetic=False,
            )
        )
        summary = backfill_returns(self.store, T0 + timedelta(minutes=5))
        self.assertEqual(summary["return_versions_written"], 0)
        self.assertEqual(summary["returns_missing_no_price"], 1)
        latest = self.store.latest_outcome(case.id)
        assert latest is not None
        self.assertEqual(latest.version, 1)
        self.assertIsNone(latest.pnl_pct)

    def test_a_case_recorded_without_an_implied_fact_backfills_from_its_price(self) -> None:
        case = _case("skip", yes=0.55)
        legacy = case.model_copy(
            update={
                "snapshot": case.snapshot.model_copy(
                    update={
                        "facts": {
                            key: value
                            for key, value in case.snapshot.facts.items()
                            if key != "implied_probability"
                        }
                    }
                )
            }
        )
        self.store.record_case(legacy)
        self.store.record_outcome(
            Outcome(
                case_id=legacy.id,
                version=1,
                settled_at=T0,
                settled_by="resolution",
                label="resolved_no",
                known_at=T0,
                status="settled",
                synthetic=False,
            )
        )
        summary = backfill_returns(self.store, T0 + timedelta(minutes=5))
        self.assertEqual(summary["return_versions_written"], 1)
        latest = self.store.latest_outcome(legacy.id)
        assert latest is not None
        self.assertEqual(latest.version, 2)
        self.assertEqual(latest.label, "dump_avoided")
        self.assertEqual(latest.attribution.benchmark_return_pct, -100.0)
        self.assertEqual(latest.attribution.excess_return_pct, 100.0)

    def test_a_case_with_a_return_but_no_excess_gains_an_excess_once(self) -> None:
        case = _case("bet_no", yes=0.6)
        legacy = case.model_copy(
            update={
                "snapshot": case.snapshot.model_copy(
                    update={
                        "facts": {
                            key: value
                            for key, value in case.snapshot.facts.items()
                            if key != "implied_probability"
                        }
                    }
                )
            }
        )
        self.store.record_case(legacy)
        self.store.record_outcome(
            Outcome(
                case_id=legacy.id,
                version=1,
                settled_at=T0,
                settled_by="resolution",
                label="resolved_no",
                known_at=T0,
                status="settled",
                pnl_pct=150.0,
                synthetic=False,
            )
        )
        summary = backfill_returns(self.store, T0 + timedelta(minutes=5))
        self.assertEqual(summary["return_versions_written"], 1)
        latest = self.store.latest_outcome(legacy.id)
        assert latest is not None
        self.assertEqual(latest.version, 2)
        self.assertAlmostEqual(latest.attribution.excess_return_pct, 250.0)
        again = backfill_returns(self.store, T0 + timedelta(minutes=10))
        self.assertEqual(again["return_versions_written"], 0)
        self.assertEqual(again["returns_missing_no_price"], 0)


class DefaultRecallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.facts = {"yes_price_usd": 0.72, "implied_probability": 0.72}
        self.evidence = fixture_case("case_evidence_9", T0 - timedelta(days=2), facts=self.facts).model_copy(
            update={"agent_id": RECALL_AGENT}
        )
        self.store.record_case(self.evidence)
        self.store.record_outcome(
            Outcome(
                case_id=self.evidence.id,
                version=1,
                settled_at=T0 - timedelta(days=1),
                settled_by="manual",
                label="win",
                known_at=T0 - timedelta(days=1),
                synthetic=True,
                inputs=(self.evidence.id,),
            )
        )
        self.store.record_rule(
            RuleVersion(
                id="rv_size_half",
                rule_id="rule_size_half",
                handle="R-size",
                agent_id=RECALL_AGENT,
                condition={"all": [{"fact": "yes_price_usd", "op": ">=", "value": 0.6}]},
                effect=RuleEffect(type="size_multiplier", value=0.5),
                text="Halve the size when the YES buy price is at or above 0.6.",
                evidence=(self.evidence.id,),
                valid_from=T0 - timedelta(hours=1),
                known_at=T0 - timedelta(hours=1),
                synthetic=True,
            )
        )

    def tearDown(self) -> None:
        self.store.close()
        self.dir.cleanup()

    def test_default_recall_serves_the_replay_call_it_is_stored_from(self) -> None:
        snapshot = Snapshot(seen_at=T0, facts=self.facts)
        result = _default_recall(self.store, snapshot, T0, agent_id=RECALL_AGENT)
        self.assertIsInstance(result, RecallResult)
        self.assertEqual(result.as_of, T0)
        self.assertEqual(
            [(item.type, item.id, item.matched) for item in result.retrieved],
            [("case", self.evidence.id, True), ("rule", "rv_size_half", True)],
        )
        self.assertIn(self.evidence.id, {item["id"] for item in result.similar_cases})

        case = _case("bet_yes").model_copy(
            update={
                "recalled": Recalled(
                    trace_id=result.trace_id,
                    cutoff=result.as_of,
                    retrieved=result.retrieved,
                    max_known_at=result.max_known_at,
                )
            }
        )
        self.store.record_case(case)
        audit = replay(self.store, case.id)
        self.assertTrue(audit.replay_match)
        self.assertTrue(audit.passed)


class LiveCycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.db = Path(self.dir.name) / "book" / "prior.db"

    def tearDown(self) -> None:
        self.dir.cleanup()

    def test_a_rejected_tier_never_opens_the_store(self) -> None:
        with self.assertRaises(ValueError):
            live_cycle(self.db, transport=MapTransport({}), api_key="cg-key", tier="free")
        self.assertFalse(self.db.exists())
        self.assertFalse(self.db.parent.exists())

    def test_one_tick_records_both_arms_and_reexplains_them(self) -> None:
        # The default window is the fixture's own deadline, so this tick states its own and puts
        # the market's close inside it: a test that outlives the hackathon still means a tick.
        opened = datetime.now(timezone.utc)
        close = int((opened + timedelta(hours=6)).timestamp())
        window = {
            WINDOW_END_ENV: (opened + timedelta(hours=12)).isoformat().replace("+00:00", "Z"),
        }
        routes = {
            EVENTS.format("crypto"): _event(_market(closeTime=close)),
            EVENTS.format("sports"): {"data": []},
            EVENTS.format("esports"): {"data": []},
            SPOT: {"solana": {"usd": 70.48}},
        }
        with patch.dict(os.environ, window):
            summary = live_cycle(self.db, transport=MapTransport(routes), api_key="")
        self.assertEqual(summary["errors"], [])
        self.assertEqual(summary["recorded_cases"], 2)
        self.assertGreaterEqual(summary["markets_open_in_window"], 1)
        lines = (self.db.parent / "cycles.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["recorded_cases"], 2)

        store = Store(self.db)
        try:
            for arm in ("recall", "baseline"):
                audit = replay(store, case_id_for(arm, "POLY-1-0"))
                self.assertTrue(audit.replay_match, arm)
                self.assertTrue(audit.passed, arm)
            recalled = store.decision_record(case_id_for("recall", "POLY-1-0"))
            self.assertIsNotNone(recalled.recalled)
            self.assertEqual(recalled.agent_id, RECALL_AGENT)
        finally:
            store.close()

class KeyedTransport:
    def __init__(self, payload: object = None, *, error: str | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls: list[tuple[str, dict[str, str] | None]] = []

    def __call__(self, url: str, headers: dict[str, str] | None = None) -> object:
        self.calls.append((url, headers))
        if self.error is not None:
            raise RuntimeError(f"{self.error}: {url}")
        return self.payload


class SpotTests(unittest.TestCase):
    PRICE = {"solana": {"usd": 70.48}}

    def _spot(self, transport, **kwargs) -> CoinGeckoSpot:
        return CoinGeckoSpot(transport, lambda: T0, **kwargs)

    def test_configured_key_calls_pro_host_with_pro_header(self) -> None:
        transport = KeyedTransport(self.PRICE)
        price, at = self._spot(transport, api_key="cg-key").sol_usd()
        self.assertEqual(price, 70.48)
        self.assertEqual(at, T0)
        self.assertEqual(
            transport.calls,
            [
                (
                    "https://pro-api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd",
                    {"x-cg-pro-api-key": "cg-key"},
                )
            ],
        )

    def test_surrounding_whitespace_in_the_key_never_reaches_the_header(self) -> None:
        transport = KeyedTransport(self.PRICE)
        price, _ = self._spot(transport, api_key="\n  cg-key\n").sol_usd()
        self.assertEqual(price, 70.48)
        self.assertEqual(transport.calls, [(coingecko_spot_url("pro"), {"x-cg-pro-api-key": "cg-key"})])

    def test_demo_tier_calls_demo_host_with_demo_header(self) -> None:
        transport = KeyedTransport(self.PRICE)
        price, _ = self._spot(transport, api_key="cg-key", tier="demo").sol_usd()
        self.assertEqual(price, 70.48)
        self.assertEqual(
            transport.calls,
            [("https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd", {"x-cg-demo-api-key": "cg-key"})],
        )

    def test_no_key_keeps_the_public_host(self) -> None:
        transport = KeyedTransport(self.PRICE)
        price, _ = self._spot(transport).sol_usd()
        self.assertEqual(price, 70.48)
        self.assertEqual(transport.calls, [(COINGECKO_SPOT, None)])
        self.assertEqual(COINGECKO_SPOT, SPOT)

    def test_unknown_tier_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self._spot(KeyedTransport(self.PRICE), api_key="cg-key", tier="free")

    def test_spot_from_env_uses_the_configured_key_and_tier(self) -> None:
        transport = KeyedTransport(self.PRICE)
        with patch.dict(os.environ, {COINGECKO_KEY_ENV: "cg-key", COINGECKO_TIER_ENV: "demo"}):
            spot = spot_from_env(transport, lambda: T0)
        price, _ = spot.sol_usd()
        self.assertEqual(price, 70.48)
        self.assertEqual(
            transport.calls,
            [("https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd", {"x-cg-demo-api-key": "cg-key"})],
        )

    def test_spot_from_env_without_a_key_keeps_the_public_host(self) -> None:
        transport = KeyedTransport(self.PRICE)
        env = {name: "" for name in (COINGECKO_KEY_ENV, COINGECKO_TIER_ENV)}
        with patch.dict(os.environ, env):
            spot = spot_from_env(transport, lambda: T0)
        price, _ = spot.sol_usd()
        self.assertEqual(price, 70.48)
        self.assertEqual(transport.calls, [(COINGECKO_SPOT, None)])

    def test_spot_from_env_takes_an_explicit_tier_over_the_environment(self) -> None:
        transport = KeyedTransport(self.PRICE)
        with patch.dict(os.environ, {COINGECKO_KEY_ENV: "cg-key", COINGECKO_TIER_ENV: "demo"}):
            spot = spot_from_env(transport, lambda: T0, tier="pro")
        price, _ = spot.sol_usd()
        self.assertEqual(price, 70.48)
        self.assertEqual(
            transport.calls,
            [
                (
                    "https://pro-api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd",
                    {"x-cg-pro-api-key": "cg-key"},
                )
            ],
        )

    def test_tier_from_env_falls_back_only_when_the_setting_is_blank(self) -> None:
        with patch.dict(os.environ, {COINGECKO_TIER_ENV: ""}):
            self.assertEqual(tier_from_env(), "pro")
            self.assertEqual(tier_from_env("demo"), "demo")
        with patch.dict(os.environ, {COINGECKO_TIER_ENV: "demo"}):
            self.assertEqual(tier_from_env(), "demo")

    def test_spot_url_follows_the_tier_bases(self) -> None:
        self.assertEqual(
            coingecko_spot_url("pro"), "https://pro-api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd"
        )
        self.assertEqual(coingecko_spot_url("demo"), SPOT)

