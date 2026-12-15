"""Money lost and money rugged are the same lesson. Fixtures only, no market data."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path

from prior.api.routes.common import Context
from prior.api.routes.recall import recall_endpoint
from prior.core.models import Attribution, Outcome, Snapshot
from prior.recall import recall
from prior.replay import replay
from prior.services import evals
from prior.services.checkback import refusal_at
from prior.services.decisions import record_decision
from prior.services.policy import decide
from prior.services.runner import run_due
from prior.services.similar import Neighbour
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, MINT, case, utc

WHEN = utc(2026, 12, 3, 8, 0, 0)
LATER = WHEN + timedelta(days=1, hours=1)
SOL = "So11111111111111111111111111111111111111112"


class Quote:
    def __init__(self, price=None, liquidity=1000.0, dead=False):
        self.price_usd = None if price is None else float(price)
        self.liquidity_usd = None if liquidity is None else float(liquidity)
        self.dead = dead
        self.source = "fixture"


class Spot:
    """A token gone from the payload while SOL still prices."""

    def __init__(self, token: Quote, *, sol: Quote | None = None, candle: float | None = None):
        self.token = token
        self.sol = sol or Quote(price=100.0, liquidity=10_000_000.0)
        self.candle = candle
        self.candle_calls = 0

    def fetch_spot_price(self, *, chain, mint):
        return self.sol if mint == SOL else self.token

    def fetch_candle(self, *, chain, mint, due_at, horizon):
        self.candle_calls += 1
        return self.candle


def _rug(case_id: str, when, *, attribution: Attribution | None = None) -> Outcome:
    return Outcome(
        case_id=case_id,
        version=1,
        settled_at=when,
        label="rug",
        pnl_pct=-100.0,
        known_at=when,
        attribution=attribution,
        synthetic=True,
        inputs=(case_id,),
    )


def _attributed_rug(case_id: str, when) -> Outcome:
    return _rug(
        case_id,
        when,
        attribution=Attribution(
            benchmark="SOL",
            benchmark_return_pct=-1,
            excess_return_pct=-99,
            decision_return_pct=-100,
            decision_quality=-0.99,
        ),
    )


class DeadTokenTests(unittest.TestCase):
    def _due(self, store: Store, recorded, horizon: str = "24h"):
        return next(cb for cb in store.case_checkbacks(recorded.id) if cb.horizon == horizon)

    def test_a_mint_gone_from_the_price_source_settles_as_a_rug(self) -> None:
        store = self._store()
        recorded = case("case_pulled", WHEN, facts={"price_usd": 1, "sol_price_usd": 100})
        store.record_case(recorded)
        day = self._due(store, recorded)
        result = run_due(store, now=day.due_at, spot=Spot(Quote(price=None, liquidity=None, dead=True)))
        self.assertEqual(result.settled, 1)
        reading = store.checkback_readings(day.id)[-1]
        self.assertEqual(reading.status, "settled")
        self.assertEqual(reading.price_usd, 0.0)
        self.assertEqual(reading.liquidity_usd, 0.0)
        self.assertEqual(reading.sol_price_usd, 100.0)
        outcome = store.latest_outcome(recorded.id)
        self.assertEqual(outcome.label, "rug")
        self.assertEqual(outcome.pnl_pct, -100.0)

    def test_a_live_source_with_no_price_is_still_a_failed_read(self) -> None:
        store = self._store()
        recorded = case("case_no_price", WHEN, facts={"price_usd": 1})
        store.record_case(recorded)
        day = self._due(store, recorded)
        run_due(store, now=day.due_at, spot=Spot(Quote(price=None, liquidity=1000.0, dead=False)))
        reading = store.checkback_readings(day.id)[-1]
        self.assertEqual(reading.status, "failed")
        self.assertIsNone(reading.price_usd)
        self.assertIsNone(store.latest_outcome(recorded.id))

    def test_a_late_read_never_reads_a_dead_mint_as_a_rug(self) -> None:
        store = self._store()
        recorded = case("case_late_dead", WHEN, facts={"price_usd": 1, "sol_price_usd": 100})
        store.record_case(recorded)
        day = self._due(store, recorded)
        spot = Spot(Quote(price=None, liquidity=None, dead=True))
        run_due(store, now=day.due_at + timedelta(hours=6), spot=spot)
        self.assertEqual(spot.candle_calls, 1)
        self.assertIsNone(store.latest_outcome(recorded.id))

    def _store(self) -> Store:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "prior.db")
        self.addCleanup(store.close)
        return store


class RugRecallTests(unittest.TestCase):
    def test_a_rug_on_the_same_mint_is_skip_evidence(self) -> None:
        store = self._store()
        lost = case("case_rugged", WHEN, facts={"mint": MINT, "price_usd": 1, "liquidity_usd": 20_000})
        store.record_case(lost)
        store.record_outcome(_attributed_rug(lost.id, WHEN + timedelta(hours=25)))
        result = recall(store.visible_at(LATER), _snapshot(LATER), LATER, agent_id=AGENT)
        self.assertEqual(result.decision_hint, "skip")
        self.assertIsNone(result.size_multiplier)
        self.assertEqual([item["id"] for item in result.similar_cases], [lost.id])
        self.assertEqual(result.similar_cases[0]["label"], "rug")
        self.assertEqual(result.similar_cases[0]["similarity"], 1.0)
        self.assertEqual(result.max_known_at, WHEN + timedelta(hours=25))

    def test_the_trade_instrument_finds_the_rug_without_a_mint_fact(self) -> None:
        store = self._store()
        lost = case("case_rugged_by_mint", WHEN, facts={"top10_holders_pct": 80.0})
        store.record_case(lost)
        store.record_outcome(_attributed_rug(lost.id, WHEN + timedelta(hours=25)))
        facts = {"price_usd": 1.0, "liquidity_usd": 20_000.0}
        body = {"snapshot": Snapshot(seen_at=LATER, facts=facts).model_dump(mode="json"), "as_of": LATER.isoformat()}
        without = _recall_body(store, body)
        self.assertEqual(without["similar_cases"], [])
        trades = dict(body, instrument={"mint": MINT, "symbol": "FIXTURE"})
        with_mint = _recall_body(store, trades)
        self.assertEqual(with_mint["decision_hint"], "skip")
        self.assertEqual([item["id"] for item in with_mint["similar_cases"]], [lost.id])

    def test_a_rug_known_after_the_cutoff_stays_out_of_recall(self) -> None:
        store = self._store()
        lost = case("case_future_rug", WHEN, facts={"mint": MINT, "price_usd": 1, "liquidity_usd": 20_000})
        store.record_case(lost)
        store.record_outcome(_attributed_rug(lost.id, WHEN + timedelta(hours=25)))
        cutoff = WHEN + timedelta(hours=2)
        result = recall(store.visible_at(cutoff), _snapshot(cutoff), cutoff, agent_id=AGENT)
        self.assertEqual(result.decision_hint, "proceed")
        # The case is knowable, its rug is not: it is cited with no outcome, never a label.
        self.assertEqual([item["label"] for item in result.similar_cases], [None])
        later = recall(store.visible_at(LATER), _snapshot(LATER), LATER, agent_id=AGENT)
        self.assertEqual([item["label"] for item in later.similar_cases], ["rug"])

    def test_a_rug_needs_no_excess_reading_to_refuse(self) -> None:
        bare = case("case_bare_rug", WHEN).model_copy(
            update={"outcome": _rug("case_bare_rug", WHEN + timedelta(hours=1), attribution=None)}
        )
        self.assertEqual(
            decide(
                {},
                rules=(),
                neighbours=(Neighbour(case=bare, similarity=1.0, same_mint=True),),
                cutoff=LATER,
            ),
            ("skip", None),
        )

    def test_one_lookalike_rug_is_not_yet_a_blanket(self) -> None:
        bare = case("case_lookalike_rug", WHEN).model_copy(
            update={"outcome": _rug("case_lookalike_rug", WHEN + timedelta(hours=1), attribution=None)}
        )
        self.assertEqual(
            decide({}, rules=(), neighbours=(Neighbour(case=bare, similarity=0.9),), cutoff=LATER),
            ("proceed", None),
        )

    def test_the_refusal_names_the_rug_neighbour(self) -> None:
        store = self._store()
        lost = case("case_blamed_rug", WHEN, facts={"mint": MINT, "price_usd": 1, "liquidity_usd": 20_000})
        store.record_case(lost)
        store.record_outcome(_attributed_rug(lost.id, WHEN + timedelta(hours=25)))
        refused = case(
            "case_refused_later",
            WHEN + timedelta(days=2),
            action="skip",
            facts={"mint": MINT, "price_usd": 1, "liquidity_usd": 20_000},
        )
        store.record_case(refused)
        refusal = refusal_at(store, refused)
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal.refused_by, "neighbour:loss")
        self.assertIn(lost.id, refusal.evidence)

    def _store(self) -> Store:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "prior.db")
        self.addCleanup(store.close)
        return store


class InstrumentMintTests(unittest.TestCase):
    """The mint arrives beside the snapshot; record, refusal and eval must all read it."""

    def _store(self) -> Store:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "prior.db")
        self.addCleanup(store.close)
        return store

    def _lost(self, store: Store, case_id: str) -> None:
        lost = case(case_id, WHEN, facts={"top10_holders_pct": 80.0})
        store.record_case(lost)
        store.record_outcome(_attributed_rug(lost.id, WHEN + timedelta(hours=25)))

    def test_a_facts_only_decision_records_the_mint_it_replayed_on(self) -> None:
        store = self._store()
        self._lost(store, "case_mint_recorded")
        decided = case("case_decides_without_mint", LATER, facts={"price_usd": 1.0, "liquidity_usd": 20_000.0})
        recorded = record_decision(store, decided)
        self.assertEqual(recorded.recalled.mint, MINT)
        cited = [item.id for item in recorded.recalled.retrieved if item.type == "case"]
        self.assertEqual(cited, ["case_mint_recorded"])
        audit = replay(store, recorded.id)
        self.assertTrue(audit.passed)
        self.assertTrue(audit.replay_match)

    def test_the_refusal_names_a_rug_found_by_the_instrument(self) -> None:
        store = self._store()
        self._lost(store, "case_mint_blamed")
        refused = case(
            "case_refused_without_mint",
            WHEN + timedelta(days=2),
            action="skip",
            facts={"price_usd": 1, "liquidity_usd": 20_000},
        )
        store.record_case(refused)
        refusal = refusal_at(store, refused)
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal.refused_by, "neighbour:loss")
        self.assertIn("case_mint_blamed", refusal.evidence)

    def test_the_eval_treatment_arm_cites_the_same_mint_precedent(self) -> None:
        settled = case("case_eval_mint", WHEN, facts={"top10_holders_pct": 80.0}).model_copy(
            update={"outcome": _rug("case_eval_mint", WHEN + timedelta(hours=25))}
        )
        deciding = case("case_eval_decides", LATER, action="skip", facts={"price_usd": 1.0})
        found = evals._neighbours("prior", deciding, (settled, deciding), LATER, {})
        self.assertEqual([item.case.id for item in found], ["case_eval_mint"])
        self.assertTrue(found[0].same_mint)


def _recall_body(store: Store, body: dict) -> dict:
    key, _ = store.issue_key(
        name=AGENT,
        env="test",
        scopes=("read", "recall"),
        agent_id=AGENT,
        synthetic=True,
        now=LATER,
    )
    ctx = Context(store=store, key=key, body=body, query={}, started=time.perf_counter())
    return json.loads(recall_endpoint(ctx).body or b"null")


def _snapshot(at):
    return Snapshot(
        seen_at=at - timedelta(seconds=1),
        facts={"mint": MINT, "price_usd": 1.0, "liquidity_usd": 20_000.0},
    )


if __name__ == "__main__":
    unittest.main()
