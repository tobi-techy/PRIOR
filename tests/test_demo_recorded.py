"""The recorded demo set: two arms over the cases the recorder actually wrote."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable

from scripts.demo.recorded import FixtureError, arm_from_id, fixture_path, load


def mutated(mutate: Callable[[dict[str, Any]], None]) -> Any:
    payload = json.loads(fixture_path().read_text(encoding="utf-8"))
    mutate(payload)
    with tempfile.TemporaryDirectory(prefix="prior-demo-fixture-") as tmp:
        path = Path(tmp) / "fixture.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return load(path)


class RecordedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.recorded = load(fixture_path())

    def test_the_demo_set_is_the_two_recorded_cases_split_by_arm(self):
        self.assertEqual(self.recorded.dataset, "memecoin-bb84")
        self.assertEqual(
            self.recorded.arms,
            {
                "case_without_acd4c4a0832d": "no_memory",
                "case_with_c06fb3dbb8b1": "prior",
            },
        )
        self.assertEqual(
            [case.id for case in self.recorded.arm_cases("ag_memecoin", "no_memory")],
            ["case_without_acd4c4a0832d"],
        )
        self.assertEqual(
            [case.id for case in self.recorded.arm_cases("ag_memecoin", "prior")],
            ["case_with_c06fb3dbb8b1"],
        )
        with self.assertRaises(FixtureError):
            self.recorded.arm_cases("ag_memecoin", "shuffled")

    def test_the_baseline_arm_carries_no_retrieved_memory(self):
        for case in self.recorded.arm_cases("ag_memecoin", "no_memory"):
            self.assertIsNotNone(case.recalled)
            self.assertEqual(case.recalled.retrieved, ())

    def test_the_arm_pair_records_the_same_decision_twice(self):
        without = self.recorded.arm_cases("ag_memecoin", "no_memory")[0]
        with_prior = self.recorded.arm_cases("ag_memecoin", "prior")[0]
        self.assertEqual(without.decided_at, with_prior.decided_at)
        self.assertEqual(without.action, with_prior.action)
        self.assertEqual(without.snapshot.facts, with_prior.snapshot.facts)
        self.assertNotEqual(without.recalled.trace_id, with_prior.recalled.trace_id)

    def test_the_transcribed_market_values_are_locked(self):
        case = self.recorded.arm_cases("ag_memecoin", "prior")[0]
        facts = case.snapshot.facts
        self.assertEqual(case.instrument.mint, "BB843oCDKgqZyQXiGfF5RAHF1ZYsEBQx8oxGq5dPZqHq")
        self.assertEqual(case.instrument.symbol, "BB84")
        self.assertEqual(
            case.instrument.market_id, "JDr2NLW1FArFFxUGpz39xiz7mfWiVqZd8zgxWD4gHEry"
        )
        self.assertIsNone(case.instrument.venue)
        self.assertEqual(facts["price_usd"], 0.00017156499524896806)
        self.assertEqual(facts["sol_price_usd"], 70.05617974114202)
        self.assertEqual(facts["liquidity_usd"], 17635.69273771514)
        self.assertEqual(facts["geckoterminal_reserve_usd"], 35327.012)
        self.assertEqual(facts["price_change_24h_pct"], 162.92091319658812)
        self.assertEqual(facts["block_id"], 477141304)
        self.assertEqual(facts["token_age_hours"], 631.0124227808333)
        self.assertEqual(facts["decimals"], 6)
        self.assertFalse(facts["mint_authority_active"])
        self.assertFalse(facts["freeze_authority_active"])
        self.assertEqual(
            facts["authority_owner"], "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
        )
        self.assertEqual(facts["pool_created_at"], "2026-11-07T15:59:16Z")
        self.assertEqual(facts["price_usd_source"], "jupiter /swap/v2/order outUsdValue / outAmount")
        self.assertEqual(facts["sol_price_usd_source"], "jupiter /price/v3")

    def test_the_transcribed_times_are_locked(self):
        case = self.recorded.arm_cases("ag_memecoin", "prior")[0]
        self.assertEqual(case.decided_at.isoformat(), "2026-12-03T22:47:21.722011+00:00")
        self.assertEqual(case.snapshot.seen_at.isoformat(), "2026-12-03T22:47:21.722011+00:00")
        self.assertEqual(case.recalled.cutoff.isoformat(), "2026-12-03T22:47:21.722011+00:00")
        self.assertEqual(case.recorded_at.isoformat(), "2026-12-03T22:47:39.095446+00:00")
        self.assertEqual(case.execution.known_at.isoformat(), "2026-12-03T22:47:39.095446+00:00")
        self.assertEqual(case.size.quote_ccy, "SOL")
        self.assertEqual(case.size.quote_amount, 0.01)
        self.assertEqual(case.execution.status, "not_sent")
        self.assertIsNone(case.execution.tx_sig)
        self.assertIsNone(case.execution.fill_price)
        self.assertFalse(case.synthetic)
        self.assertFalse(case.execution.synthetic)

    def test_the_set_holds_no_outcome_and_no_check_back(self):
        for case in self.recorded.cases:
            self.assertIsNone(case.outcome)
            self.assertEqual(case.check_backs, ())

    def test_the_prediction_agent_is_declared_absent_with_a_reason(self):
        agent = self.recorded.agent("ag_prediction")
        self.assertFalse(agent.present)
        self.assertEqual(agent.kind, "prediction")
        self.assertIn("the Jupiter prediction adapter is unmerged", agent.reason or "")
        self.assertEqual(self.recorded.absent_agents, (agent,))
        self.assertEqual(self.recorded.arm_cases("ag_prediction", "prior"), ())
        self.assertEqual(self.recorded.arm_cases("ag_prediction", "no_memory"), ())

    def test_the_memecoin_agent_is_declared_present(self):
        agent = self.recorded.agent("ag_memecoin")
        self.assertTrue(agent.present)
        self.assertEqual(agent.kind, "spot")
        self.assertIsNone(agent.reason)

    def test_the_provenance_names_its_sources_and_what_it_assigned(self):
        provenance = self.recorded.provenance
        self.assertEqual(provenance["handoff"], "handoffs/MIND-16-memecoin.json")
        self.assertEqual(provenance["report"], "reports/MIND-16.md")
        self.assertEqual(provenance["attribution"], "Data by Coingecko API")
        self.assertTrue(any("agent id" in line for line in provenance["assigned"]))
        self.assertTrue(any("known_at" in line for line in provenance["assigned"]))


class FixtureRefusalTests(unittest.TestCase):
    def test_an_id_prefix_that_disagrees_with_the_declared_arm_is_refused(self):
        with self.assertRaises(FixtureError):
            mutated(lambda payload: payload["cases"][0].__setitem__("arm", "prior"))

    def test_an_unknown_arm_is_refused(self):
        with self.assertRaises(FixtureError):
            mutated(lambda payload: payload["cases"][0].__setitem__("arm", "shuffled"))

    def test_a_duplicate_case_id_is_refused(self):
        with self.assertRaises(FixtureError):
            mutated(lambda payload: payload["cases"].append(dict(payload["cases"][0])))

    def test_memory_on_the_no_memory_arm_is_refused(self):
        def mutate(payload: dict[str, Any]) -> None:
            recalled = payload["cases"][0]["recalled"]
            recalled["retrieved"] = [
                {
                    "type": "rule",
                    "id": "rule_1",
                    "known_at": "2026-12-03T20:00:00Z",
                    "matched": True,
                    "score": 1.0,
                }
            ]

        with self.assertRaises(FixtureError):
            mutated(mutate)

    def test_a_missing_dataset_is_refused(self):
        with self.assertRaises(FixtureError):
            mutated(lambda payload: payload.pop("dataset"))

    def test_a_case_for_an_agent_declared_absent_is_refused(self):
        with self.assertRaises(FixtureError):
            mutated(
                lambda payload: payload["cases"][0].__setitem__(
                    "agent_id", "ag_prediction"
                )
            )

    def test_a_case_for_an_undeclared_agent_is_refused(self):
        with self.assertRaises(FixtureError):
            mutated(
                lambda payload: payload["cases"][0].__setitem__(
                    "agent_id", "ag_nowhere"
                )
            )

    def test_an_absent_agent_without_a_reason_is_refused(self):
        with self.assertRaises(FixtureError):
            mutated(lambda payload: payload["agents"][1].__setitem__("reason", None))

    def test_a_case_that_does_not_match_the_model_is_refused(self):
        with self.assertRaises(FixtureError):
            mutated(lambda payload: payload["cases"][0].__setitem__("action", "maybe"))

    def test_an_id_without_an_arm_prefix_has_no_arm(self):
        with self.assertRaises(FixtureError):
            arm_from_id("case_other")
