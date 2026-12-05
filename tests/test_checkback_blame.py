"""The refuser a skip records, derived at its decision instant. Fixtures only."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from prior.adapters.jupiter_predict import NO_BET_AT, YES_BET_AT
from prior.core.models import Attribution, Case, CheckBackReading, Instrument, Outcome, Size
from prior.services.checkback import PREDICTION_BAND, refusal_at, refusal_for, schedule_checkbacks
from prior.services.gate_stats import skipped_excess
from prior.services.consolidate import consolidate
from prior.services.settle import settle_from_readings
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, MINT, SYMBOL, case, claimed, rule, utc

WHEN = utc(2026, 12, 1, 9, 0, 0)
LATER = utc(2026, 12, 20, 0, 0, 0)
DRAFT_TEXT = "Synthetic loosening."


def _skip(case_id: str, when: datetime, facts: dict | None = None, rule_id: str | None = None) -> Case:
    return case(
        case_id,
        when,
        action="skip",
        facts=facts if facts is not None else {"price_usd": 1.0, "sol_price_usd": 100.0, "top10_holders_pct": 80.0},
        recalled=claimed(rule_id, when) if rule_id is not None else None,
    )


def _prediction(case_id: str, when: datetime, *, yes_price: float | None) -> Case:
    facts = {"implied_probability": yes_price, "yes_price_usd": yes_price, "price_usd": yes_price}
    recorded = case(case_id, when, action="skip", facts=facts)
    return Case.model_validate(
        {
            **recorded.model_dump(mode="json"),
            "kind": "prediction",
            "instrument": Instrument(
                chain="solana", mint=MINT, symbol=SYMBOL, market_id="pred", venue="fixture"
            ).model_dump(mode="json"),
            "size": Size(quote_amount=50).model_dump(mode="json"),
        }
    )


def _reading(recorded: Case, *, horizon: str = "24h", price: float = 1.0, sol_price: float = 101.0) -> CheckBackReading:
    checkback = next(row for row in schedule_checkbacks(recorded) if row.horizon == horizon)
    return CheckBackReading(
        id=f"cbr_{checkback.id}",
        checkback_id=checkback.id,
        case_id=checkback.case_id,
        horizon=checkback.horizon,
        due_at=checkback.due_at,
        status="settled",
        known_at=checkback.due_at + timedelta(minutes=4),
        attempts=1,
        price_usd=price,
        liquidity_usd=1000.0,
        sol_price_usd=sol_price,
        source="fixture",
        synthetic=True,
    )


class BlameTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(str(Path(self.tmp.name) / "blame.db"))
        self.addCleanup(self.store.close)

    def test_the_band_the_adapter_refuses_on_is_the_one_the_blame_names(self) -> None:
        self.assertEqual(PREDICTION_BAND, (NO_BET_AT, YES_BET_AT))

    def test_a_matching_skip_rule_is_named_with_the_cases_that_justified_it(self) -> None:
        evidence = _evidence(self.store, "case_ev_1", "case_ev_2")
        version = rule("rv_holders", WHEN, evidence=evidence)
        self.store.record_rule(version)
        skipped = _skip("case_rule", WHEN + timedelta(hours=1))
        self.store.record_case(skipped)
        refusal = refusal_at(self.store, skipped)
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal.refused_by, f"rule:{version.handle}")
        self.assertEqual(refusal.kind, "rule")
        self.assertEqual(refusal.evidence, (version.id, "case_ev_1", "case_ev_2"))

    def test_a_hard_authority_decline_is_named_by_the_checklist(self) -> None:
        skipped = _skip("case_mint", WHEN, facts={"price_usd": 1.0, "mint_authority_active": True})
        refusal = refusal_for(skipped, _visible(skipped))
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal.refused_by, "screen:mint_authority")
        self.assertEqual(refusal.screen, {})
        self.assertEqual(refusal.cited, ("mint_authority_active=true",))

    def test_a_thin_pool_is_named_by_the_screen_and_cites_its_reading(self) -> None:
        skipped = _skip("case_thin", WHEN, facts={"price_usd": 1.0, "liquidity_usd": 900.0})
        refusal = refusal_for(skipped, _visible(skipped))
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal.refused_by, "screen:thin_liquidity")
        self.assertEqual(refusal.cited, ("liquidity_usd=900",))
        threshold, margin = refusal.screen["liquidity_usd>=15000"]
        self.assertEqual(threshold, 15000.0)
        self.assertAlmostEqual(margin, -14100.0)

    def test_a_prediction_inside_the_band_is_named_by_the_adapter(self) -> None:
        skipped = _prediction("case_band", WHEN, yes_price=0.5)
        refusal = refusal_for(skipped, _visible(skipped))
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal.refused_by, "screen:prediction_price_band")
        self.assertEqual(refusal.cited, ("yes_price_usd=0.5", "band=0.35-0.65"))
        self.assertAlmostEqual(refusal.screen["yes_price_usd>=0.35"][1], 0.15)
        self.assertAlmostEqual(refusal.screen["yes_price_usd<=0.65"][1], 0.15)

    def test_a_prediction_with_no_price_is_named_by_the_adapter(self) -> None:
        skipped = _prediction("case_noprice", WHEN, yes_price=None)
        refusal = refusal_for(skipped, _visible(skipped))
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal.refused_by, "screen:missing_price")

    def test_a_rule_refusal_outranks_the_band_because_the_adapter_reads_the_hint_first(self) -> None:
        version = rule(
            "rv_holders",
            WHEN,
            evidence=_evidence(self.store, "case_ev_1"),
            fact="implied_probability",
            op=">=",
            value=0.1,
        )
        self.store.record_rule(version)
        skipped = _prediction("case_rule_band", WHEN + timedelta(hours=1), yes_price=0.5)
        self.store.record_case(skipped)
        refusal = refusal_at(self.store, skipped)
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal.refused_by, f"rule:{version.handle}")

    def test_a_losing_neighbour_is_named_with_the_case_that_lost(self) -> None:
        neighbours = []
        for token in ("case_neighbour", "case_neighbour_twin"):
            neighbour = _skip(token, WHEN - timedelta(hours=3), facts={"top10_holders_pct": 80.0})
            self.store.record_case(neighbour)
            self.store.record_outcome(
                Outcome(
                    case_id=neighbour.id,
                    version=1,
                    settled_at=WHEN - timedelta(hours=2),
                    settled_by="checkback:24h",
                    label="loss",
                    known_at=WHEN - timedelta(hours=2),
                    attribution=Attribution(benchmark_return_pct=5.0, excess_return_pct=-5.0),
                    inputs=(neighbour.id,),
                    synthetic=True,
                )
            )
            neighbours.append(neighbour.id)
        skipped = _skip("case_after", WHEN, facts={"top10_holders_pct": 80.0})
        self.store.record_case(skipped)
        refusal = refusal_at(self.store, skipped)
        self.assertIsNotNone(refusal)
        self.assertEqual(refusal.refused_by, "neighbour:loss")
        self.assertEqual(refusal.evidence, tuple(neighbours))

    def test_a_bought_case_carries_no_blame(self) -> None:
        bought = case("case_buy", WHEN, facts={"price_usd": 1.0, "sol_price_usd": 100.0})
        self.store.record_case(bought)
        self.assertIsNone(refusal_at(self.store, bought))


class SettledBlameTests(unittest.TestCase):
    """A settled skip carries its refuser, and the loosening path reads it."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(str(Path(self.tmp.name) / "settled.db"))
        self.addCleanup(self.store.close)

    def test_a_screen_refusal_settles_with_its_threshold_vector_and_margin(self) -> None:
        thin = {"price_usd": 1.0, "sol_price_usd": 100.0, "liquidity_usd": 900.0}
        skipped = _skip("case_screen", WHEN + timedelta(hours=1), facts=thin)
        self.store.record_case(skipped)
        reading = _reading(skipped, sol_price=101.0)
        self.store.append_checkback_reading(reading)
        outcome = settle_from_readings(skipped, (reading,), previous=None, refusal=refusal_at(self.store, skipped))
        self.assertIsNotNone(outcome)
        attribution = outcome.attribution
        self.assertEqual(attribution.refused_by, "screen:thin_liquidity")
        self.assertEqual(attribution.screen_margins["liquidity_usd>=15000"], (15000.0, -14100.0))
        self.assertAlmostEqual(attribution.counterfactual_pct, skipped_excess(skipped.model_copy(update={"outcome": outcome})))

    def _settled_skip(self, case_id: str, when: datetime, *, sol_exit: float, rule_id: str | None = None) -> Case:
        skipped = _skip(case_id, when, rule_id=rule_id)
        self.store.record_case(skipped)
        reading = _reading(skipped, sol_price=sol_exit)
        self.store.append_checkback_reading(reading)
        outcome = settle_from_readings(
            skipped,
            (reading,),
            previous=None,
            refusal=refusal_at(self.store, skipped),
        )
        self.assertIsNotNone(outcome)
        self.store.record_outcome(outcome)
        return self.store.decision_record(case_id)

    def test_a_settled_skip_records_the_rule_and_what_the_refusal_cost(self) -> None:
        evidence = _evidence(self.store, "case_ev_1")
        version = rule("rv_holders", WHEN, evidence=evidence)
        self.store.record_rule(version)
        settled = self._settled_skip("case_one", WHEN + timedelta(hours=1), sol_exit=101.0, rule_id=version.id)
        attribution = self.store.latest_outcome(settled.id).attribution
        self.assertEqual(attribution.refused_by, f"rule:{version.handle}")
        self.assertEqual(attribution.refusal_evidence, (version.id, *evidence))
        self.assertAlmostEqual(attribution.benchmark_return_pct, 1.0)
        self.assertAlmostEqual(attribution.excess_return_pct, -1.0)
        self.assertAlmostEqual(attribution.counterfactual_pct, -1.0)
        self.assertEqual(attribution.screen_margins, {})
        carried = settled.model_copy(update={"outcome": self.store.latest_outcome(settled.id)})
        self.assertAlmostEqual(attribution.counterfactual_pct, skipped_excess(carried))

    def _quiet_skips(self, count: int, *, start: int = 2) -> None:
        """Skips no rule refused, so the loosening is judged on a book it fired a share of."""

        for index in range(count):
            case_id = f"case_quiet_{index}"
            when = WHEN + timedelta(days=start + index)
            self.store.record_case(
                _skip(case_id, when, facts={"price_usd": 1.0, "sol_price_usd": 100.0, "top10_holders_pct": 20.0})
            )
            self.store.record_outcome(
                Outcome(
                    case_id=case_id,
                    version=1,
                    settled_at=when + timedelta(hours=2),
                    settled_by="manual",
                    label="flat",
                    known_at=when + timedelta(hours=2),
                    attribution=Attribution(
                        benchmark="SOL",
                        benchmark_return_pct=0.0,
                        excess_return_pct=0.0,
                        decision_return_pct=0.0,
                        decision_quality=0.0,
                    ),
                    synthetic=True,
                    inputs=(case_id,),
                )
            )

    def test_a_rule_whose_refusals_would_have_won_loosens_on_that_counterfactual(self) -> None:
        evidence = _evidence(self.store, "case_ev_1")
        version = rule("rv_holders", WHEN, evidence=evidence, handle="R-holders")
        self.store.record_rule(version)
        settled = [
            self._settled_skip(
                f"case_refused_{index}", WHEN + timedelta(days=index + 1), sol_exit=101.0, rule_id=version.id
            )
            for index in range(5)
        ]
        self._quiet_skips(20)
        result = consolidate(self.store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        loosened = [item for item in result.proposed if item.handle == "R-holders-loose"]
        self.assertEqual(len(loosened), 1)
        self.assertEqual(loosened[0].evidence, tuple(item.id for item in settled))
        self.assertGreater(loosened[0].condition["all"][0]["value"], 60)

    def test_a_rule_whose_refusals_would_have_lost_never_loosens(self) -> None:
        evidence = _evidence(self.store, "case_ev_1")
        version = rule("rv_holders", WHEN, evidence=evidence, handle="R-holders")
        self.store.record_rule(version)
        for index in range(5):
            self._settled_skip(
                f"case_saved_{index}", WHEN + timedelta(days=index + 1), sol_exit=99.0, rule_id=version.id
            )
        result = consolidate(self.store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        self.assertEqual(result.proposed, ())


def _evidence(store: Store, *case_ids: str) -> tuple[str, ...]:
    for case_id in case_ids:
        store.record_case(case(case_id, WHEN - timedelta(days=1), facts={"price_usd": 1.0, "sol_price_usd": 100.0}))
    return tuple(case_ids)


def _visible(recorded: Case):
    from prior.core.time import VisibleAt

    clock = recorded.decided_at
    return VisibleAt(
        as_of=clock,
        cases=(),
        outcomes=(),
        rule_versions=(),
        subjects=(),
        pending_outcome_case_ids=frozenset(),
    )


if __name__ == "__main__":
    unittest.main()
