"""The live smoke script's steps, run against a served store instead of the deployed API."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

from prior.core.models import Heartbeat
from prior.services.runner import run_due
from prior.store.sqlite import Store
from scripts import smoke_e2e
from tests.prior_factory import AGENT, case, outcome, rule, subject, utc
from tests.test_console_api import NOW, SCOPES, _serve

SIGNATURE = "5" + "k" * 86


class SettledPrice:
    """One token's price and nothing else, so a check-back settles without the network."""

    price_usd = 2.31e-05
    liquidity_usd = 250_000.0
    source = "fixture-spot"

    def fetch_spot_price(self, *, chain: str, mint: str) -> "SettledPrice":
        return self


class SmokeStepTests(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["TX_SIG"] = SIGNATURE
        self.addCleanup(os.environ.pop, "TX_SIG", None)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)
        _key, secret = self.store.issue_key(
            name="smoke",
            env="test",
            scopes=SCOPES,
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        self.api = smoke_e2e.Api(_serve(self.store), secret)

    def test_health_reports_a_worker_that_is_not_running(self) -> None:
        with self.assertRaises(smoke_e2e.SmokeFail) as caught:
            smoke_e2e.step_health(self.api)
        self.assertIn("worker_alive", str(caught.exception))

    def test_a_heartbeat_makes_the_health_step_pass(self) -> None:
        self.store.write_heartbeat(
            Heartbeat(last_checkback_at=datetime.now(timezone.utc)), now=datetime.now(timezone.utc)
        )
        self.assertIn("worker_alive true", smoke_e2e.step_health(self.api))

    def test_the_recorded_case_shows_one_cutoff_and_hides_the_other(self) -> None:
        detail = smoke_e2e.step_record_case(self.api)
        self.assertIn("3m", detail)
        detail = smoke_e2e.step_two_cutoffs(self.api)
        self.assertIn("hidden at", detail)

    def test_the_same_signature_is_stored_once(self) -> None:
        smoke_e2e.step_record_case(self.api)
        detail = smoke_e2e.step_execution(self.api)
        self.assertIn("version 1", detail)
        stored = self.store.execution_by_sig(self.api.state["case"]["id"], SIGNATURE)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.version, 1)

    def test_a_pending_check_back_does_not_pass_the_settle_step(self) -> None:
        smoke_e2e.step_record_case(self.api)
        with self.assertRaises(smoke_e2e.SmokeFail) as caught:
            smoke_e2e.step_checkback_settles(self.api, timeout=0.0)
        self.assertIn("still pending", str(caught.exception))

    def test_a_settled_check_back_passes_the_settle_step(self) -> None:
        smoke_e2e.step_record_case(self.api)
        case_id = self.api.state["case"]["id"]
        decided = self.store.decision_record(case_id).decided_at
        run_due(self.store, now=decided + timedelta(minutes=3), spot=SettledPrice())
        detail = smoke_e2e.step_checkback_settles(
            self.api, timeout=0.0, as_of=smoke_e2e._stamp(decided + timedelta(minutes=4))
        )
        self.assertIn("settled", detail)

    def test_a_pass_that_accepts_nothing_still_passes(self) -> None:
        with mock.patch.object(smoke_e2e, "spot_price", return_value=2.31e-05):
            detail = smoke_e2e.step_rules(self.api, timeout=0.0)
        self.assertIn("accepted none", detail)

    def test_a_stored_rule_passes_the_rules_step(self) -> None:
        self.store.record_subject(subject("sub_1", utc(2026, 11, 20)))
        self.store.record_case(
            case("case_1", utc(2026, 11, 20), facts={"top10_holders_pct": 70}, action="skip")
        )
        self.store.record_outcome(outcome("case_1", utc(2026, 11, 21)))
        self.store.record_rule(rule("rule_1", utc(2026, 11, 21), ("case_1",), subject_id="sub_1"))
        with mock.patch.object(smoke_e2e, "spot_price", return_value=2.31e-05):
            detail = smoke_e2e.step_rules(self.api, timeout=0.0)
        self.assertIn("holds 1 from earlier passes", detail)

    def test_the_rules_step_matches_written_version_ids_not_lineage_ids(self) -> None:
        """`written` holds version ids (`rv_…`); a `/rules` row is keyed by its lineage `rule_…`."""

        rules = [{"rule_id": "rule_1", "versions": [{"id": "rv_1"}, {"id": "rv_2"}]}]
        self.assertEqual(smoke_e2e._version_ids(rules), {"rv_1", "rv_2"})

    def test_a_wrong_key_and_a_foreign_agent_are_refused(self) -> None:
        detail = smoke_e2e.step_refusals(self.api)
        self.assertIn("403", detail)

    def test_no_key_exits_before_any_request(self) -> None:
        self.assertEqual(smoke_e2e.main(["--base", "http://127.0.0.1:1", "--key", ""]), 2)

    def test_a_step_failure_exits_non_zero(self) -> None:
        code = smoke_e2e.main(["--base", self.api.base, "--key", self.api.key])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
