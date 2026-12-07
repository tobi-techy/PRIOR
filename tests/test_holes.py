"""The six holes from the 3 Dec review. Synthetic fixtures. No invented prices."""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import timedelta
from pathlib import Path

from prior.core.models import Attribution, Outcome
from prior.services.benchmark import prediction_benchmark_return
from prior.services.consolidate import consolidate, promotable
from prior.services.evals import walk_forward
from prior.services.runner import run_due
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, utc

WHEN = utc(2026, 11, 1, 12, 0, 0)


class HoleTests(unittest.TestCase):
    def test_consolidation_does_not_propose_a_universal_skip(self) -> None:
        """Eight identical setups offer only conditions that skip the whole book.

        Every fact the eight losses share is a fact every case in the book
        answers, so each condition on offer would skip all eight: the run
        registers them to price them, the blanket guard refuses the only one
        the book can price, and nothing is promoted.
        """

        store = self._store()
        for index in range(8):
            item = case(f"case_{index}", WHEN + timedelta(days=index), facts={"top10_holders_pct": 70, "price_usd": 1})
            store.record_case(item)
            store.record_outcome(_loss(item.id, WHEN + timedelta(days=index, hours=25)))
        result = consolidate(store, now=WHEN + timedelta(days=40), agent_id=AGENT, draft=lambda condition, cases: "injected")
        self.assertEqual(result.proposed, ())
        self.assertEqual(result.family, 1)
        self.assertEqual(result.candidates_tried, 1)
        (screen,) = result.screened
        self.assertEqual(screen.handle, "R-price_usd-ge-1")
        self.assertEqual(screen.rejected, ("blanket:8/8", "no_holdout"))
        self.assertTrue(promotable({"all": [{"fact": "top10_holders_pct", "op": ">=", "value": 70}]}, WHEN))
        self.assertFalse(promotable({"all": [{"fact": "price_usd", "op": ">", "value": 0}]}, WHEN))
        self.assertFalse(promotable({"all": [{"fact": "no_price_usd", "op": ">=", "value": 0}]}, WHEN))
        self.assertEqual(
            consolidate(
                self._priced("no_price_usd", 8),
                now=WHEN + timedelta(days=40),
                agent_id=AGENT,
                draft=lambda condition, cases: "injected",
            ).proposed,
            (),
        )
        self._too_cautious_proposes(store)

    def test_a_lost_favourite_bet_is_screened_and_the_refusal_says_why(self) -> None:
        eight = self._resolved("resolved_no", 8)
        self._resolved("resolved_yes", 4, implied=0.6, store=eight)
        result = consolidate(eight, now=WHEN + timedelta(days=40), agent_id=AGENT, draft=lambda condition, cases: "injected")
        losses = tuple(item for item in result.considered if item.outcome.label == "resolved_no")
        self.assertEqual(len(losses), 8)
        for item in losses:
            self.assertEqual(item.outcome.attribution.excess_return_pct, 0.0)
            self.assertEqual(item.outcome.attribution.decision_return_pct, -100.0)
        self.assertEqual(result.candidates_tried, 1)
        self.assertEqual(result.proposed, ())
        self.assertEqual(len(result.screened), 1)
        screen = result.screened[0]
        self.assertEqual(screen.statistic, "skipped")
        self.assertEqual(screen.realized.mean_edge, 0.0)
        self.assertTrue(screen.realized.crosses_zero)
        self.assertAlmostEqual(screen.counterfactual.mean_edge, 100.0)
        self.assertNotIn("interval", screen.rejected)
        self.assertEqual(screen.rejected, ("no_holdout",))
        self.assertEqual(
            sorted(evidence.id for evidence in screen.evidence),
            sorted(item.id for item in losses),
        )
        self.assertEqual(
            consolidate(self._resolved("resolved_no", 7), now=WHEN + timedelta(days=40), agent_id=AGENT, draft=lambda condition, cases: "injected").candidates_tried,
            0,
        )
        self.assertEqual(
            consolidate(self._resolved("resolved_yes", 8), now=WHEN + timedelta(days=40), agent_id=AGENT, draft=lambda condition, cases: "injected").candidates_tried,
            0,
        )
        self.assertFalse(
            consolidate(
                self._positive_only(),
                now=WHEN + timedelta(days=40),
                agent_id=AGENT,
            ).proposed
        )

    def test_a_skip_never_becomes_evidence_however_it_would_have_settled(self) -> None:
        for resolution in ("no", "yes"):
            store = self._skipped(resolution, 8)
            result = consolidate(store, now=WHEN + timedelta(days=40), agent_id=AGENT, draft=lambda condition, cases: "injected")
            self.assertEqual(result.candidates_tried, 0)
            self.assertEqual(result.proposed, ())

    def test_eval_arms_can_differ_and_report_excess(self) -> None:
        store = self._store()
        loss = case("case_loss", WHEN, facts={"top10_holders_pct": 80, "price_usd": 1}).model_copy(
            update={"instrument": case("case_loss", WHEN).instrument.model_copy(update={"mint": "mint-loss"})}
        )
        twin = case("case_loss_twin", WHEN, facts={"top10_holders_pct": 80, "price_usd": 1}).model_copy(
            update={"instrument": case("case_loss_twin", WHEN).instrument.model_copy(update={"mint": "mint-twin"})}
        )
        win = case("case_win", WHEN + timedelta(days=1), facts={"top10_holders_pct": 80, "price_usd": 1}).model_copy(
            update={"instrument": case("case_win", WHEN).instrument.model_copy(update={"mint": "mint-win"})}
        )
        decision = case("case_now", WHEN + timedelta(days=2), facts={"top10_holders_pct": 80, "price_usd": 1}).model_copy(
            update={"instrument": case("case_now", WHEN).instrument.model_copy(update={"mint": "mint-now"})}
        )
        for item, outcome in (
            (loss, _loss(loss.id, WHEN + timedelta(hours=25))),
            (twin, _loss(twin.id, WHEN + timedelta(hours=25))),
            (win, _win(win.id, WHEN + timedelta(days=1, hours=25))),
        ):
            store.record_case(item)
            store.record_outcome(outcome)
        store.record_case(decision)
        report = walk_forward(store, now=WHEN + timedelta(days=10), agent_id=AGENT, seed=1)
        metrics = {arm.name: arm.metrics for arm in report.arms}
        self.assertIn("mean_excess_when_proceed", metrics["prior"])
        self.assertIn("no_memory", metrics)
        self.assertNotEqual(metrics["prior"]["skip_count"], metrics["shuffled"]["skip_count"])

    def test_late_runner_does_not_stamp_one_price_on_every_horizon(self) -> None:
        store = self._store()
        item = case("case_late", WHEN, facts={"price_usd": 1, "sol_price_usd": 100})
        store.record_case(item)

        class Live:
            def fetch_spot_price(self, *, chain: str, mint: str):
                from prior.adapters.prices.coingecko import SpotPrice

                return SpotPrice(price_usd=0.4, liquidity_usd=1, dead=False, source="fixture")

        late = WHEN + timedelta(days=8)
        run_due(store, now=late, spot=Live())
        readings = [
            reading
            for checkback in store.case_checkbacks(item.id)
            for reading in store.checkback_readings(checkback.id)
            if reading.price_usd is not None
        ]
        self.assertEqual(readings, [])
        closed = [
            reading
            for checkback in store.case_checkbacks(item.id)
            for reading in store.checkback_readings(checkback.id)
        ]
        self.assertTrue(closed)
        self.assertEqual({reading.status for reading in closed}, {"expired"})
        self.assertTrue(all("window closed" in (reading.error or "") for reading in closed))

    def test_record_warns_when_prices_are_missing(self) -> None:
        from prior.sdk import Prior

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        client = Prior.local(str(Path(directory.name) / "prior.db"), agent_id=AGENT, retry_interval_s=None, record_budget_ms=1000)
        self.addCleanup(client.close)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            receipt = client.record(
                action="skip",
                agent_id=AGENT,
                synthetic=True,
                instrument={"mint": "fixture-mint", "symbol": "FIXTURE"},
                facts={"liquidity_usd": 1},
                seen_at=WHEN,
                decided_at=WHEN,
                recorded_at=WHEN + timedelta(seconds=1),
            )
        self.assertTrue(receipt.accepted, receipt.error)
        self.assertTrue(any("price_usd" in warning for warning in receipt.warnings))
        self.assertIn("price_usd", stderr.getvalue())

    def test_one_cli_and_package_name(self) -> None:
        from prior.__main__ import main as script_main
        from prior.cli.main import main as module_main

        self.assertIs(script_main, module_main)
        text = Path("pyproject.toml").read_text()
        self.assertIn('name = "prior-sdk"', text)
        self.assertNotIn('name = "tracemind"', text)


    def _too_cautious_proposes(self, store: Store) -> None:
        from prior.core.models import Recalled, RetrievedItem, RuleEffect, RuleVersion

        missed = case("case_missed", WHEN + timedelta(days=50), action="skip", facts={"top10_holders_pct": 90})
        missed = missed.model_copy(
            update={
                "recalled": Recalled(
                    trace_id="tr_missed",
                    cutoff=missed.decided_at,
                    retrieved=(RetrievedItem(type="rule", id="rv_tight", known_at=WHEN, matched=True),),
                    max_known_at=WHEN,
                )
            }
        )
        store.record_case(missed)
        store.record_outcome(
            Outcome(
                case_id=missed.id,
                version=1,
                settled_at=WHEN + timedelta(days=51),
                label="runner_missed",
                known_at=WHEN + timedelta(days=51),
                attribution=Attribution(benchmark="SOL", excess_return_pct=-5),
                synthetic=True,
                inputs=(missed.id,),
            )
        )
        store.record_rule(
            RuleVersion(
                id="rv_tight",
                rule_id="rule_tight",
                handle="R-tight",
                agent_id=AGENT,
                condition={"all": [{"fact": "top10_holders_pct", "op": ">=", "value": 40}]},
                effect=RuleEffect(type="skip"),
                text="Tight skip.",
                evidence=(missed.id,),
                valid_from=WHEN,
                known_at=WHEN + timedelta(days=51),
                status="current",
                synthetic=True,
            )
        )
        result = consolidate(store, now=WHEN + timedelta(days=60), agent_id=AGENT, draft=lambda condition, cases: "loosened")
        loosened = [item for item in result.proposed if item.handle == "R-tight-loose"]
        self.assertTrue(loosened)
        self.assertGreater(loosened[0].condition["all"][0]["value"], 40)


def _loss(case_id: str, when) -> Outcome:
    return Outcome(
        case_id=case_id,
        version=1,
        settled_at=when,
        label="loss",
        pnl_pct=-20,
        known_at=when,
        attribution=Attribution(
            benchmark="SOL",
            benchmark_return_pct=-1,
            excess_return_pct=-19,
            decision_return_pct=-20,
            decision_quality=-0.19,
        ),
        synthetic=True,
        inputs=(case_id,),
    )


def _win(case_id: str, when) -> Outcome:
    return Outcome(
        case_id=case_id,
        version=1,
        settled_at=when,
        label="win",
        pnl_pct=10,
        known_at=when,
        attribution=Attribution(
            benchmark="SOL",
            benchmark_return_pct=1,
            excess_return_pct=9,
            decision_return_pct=10,
            decision_quality=0.09,
        ),
        synthetic=True,
        inputs=(case_id,),
    )


class _StoreMixin:
    def _store(self) -> Store:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "prior.db")
        self.addCleanup(store.close)
        return store

    def _priced(self, fact: str, count: int) -> Store:
        store = self._store()
        for index in range(count):
            item = case(
                f"{fact}_{index}",
                WHEN + timedelta(days=index),
                action="skip",
                facts={fact: 0.4},
            )
            store.record_case(item)
            store.record_outcome(
                Outcome(
                    case_id=item.id,
                    version=1,
                    settled_at=WHEN + timedelta(days=index, hours=25),
                    label="resolved_no",
                    known_at=WHEN + timedelta(days=index, hours=25),
                    attribution=Attribution(
                        benchmark="implied_probability",
                        excess_return_pct=-8,
                        decision_quality=-0.08,
                    ),
                    synthetic=True,
                    inputs=(item.id,),
                )
            )
        return store

    def _resolved(self, label: str, count: int, *, implied: float = 0.7, store: Store | None = None) -> Store:
        store = self._store() if store is None else store
        resolution = "yes" if label == "resolved_yes" else "no"
        realised = prediction_benchmark_return(implied, resolution)
        for index in range(count):
            when = WHEN + timedelta(days=index, hours=25)
            item = case(
                f"{label}_{index}",
                WHEN + timedelta(days=index),
                facts={"implied_probability": implied, "price_usd": implied},
            ).model_copy(update={"kind": "prediction", "action": "bet_yes"})
            store.record_case(item)
            store.record_outcome(
                Outcome(
                    case_id=item.id,
                    version=1,
                    settled_at=when,
                    pnl_pct=realised,
                    label=label,
                    known_at=when,
                    attribution=Attribution(
                        benchmark="implied_probability",
                        benchmark_return_pct=realised,
                        excess_return_pct=0.0,
                        decision_return_pct=realised,
                        decision_quality=0.0,
                    ),
                    synthetic=True,
                    inputs=(item.id,),
                )
            )
        return store

    def _skipped(self, resolution: str, count: int) -> Store:
        store = self._store()
        implied = 0.7
        realised = prediction_benchmark_return(implied, resolution)
        for index in range(count):
            when = WHEN + timedelta(days=index, hours=25)
            item = case(
                f"skip_{resolution}_{index}",
                WHEN + timedelta(days=index),
                action="skip",
                facts={"implied_probability": implied, "price_usd": implied},
            ).model_copy(update={"kind": "prediction"})
            store.record_case(item)
            store.record_outcome(
                Outcome(
                    case_id=item.id,
                    version=1,
                    settled_at=when,
                    label="dump_avoided" if resolution == "no" else "runner_missed",
                    known_at=when,
                    attribution=Attribution(
                        benchmark="implied_probability",
                        benchmark_return_pct=realised,
                        excess_return_pct=-realised,
                        decision_return_pct=realised,
                        decision_quality=max(-1.0, min(1.0, -realised / 100.0)),
                    ),
                    synthetic=True,
                    inputs=(item.id,),
                )
            )
        return store

    def _positive_only(self) -> Store:
        store = self._store()
        for index in range(8):
            item = case(f"win_{index}", WHEN + timedelta(days=index), facts={"top10_holders_pct": 70})
            store.record_case(item)
            store.record_outcome(_win(item.id, WHEN + timedelta(days=index, hours=25)))
        return store


HoleTests.__bases__ = (HoleTests.__bases__[0], _StoreMixin)
