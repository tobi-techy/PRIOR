"""Prior.local calls the store's Prior.local. One database, no invented market data."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from prior import Prior as SpinePrior
from prior.sdk import Prior


WHEN = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
INSTRUMENT = {"chain": "fixture", "mint": "fixture-mint", "symbol": "FIXTURE", "venue": "fixture"}


class LocalStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "prior.db"
        self.client = Prior.local(
            self.path,
            agent_id="ag_fixture",
            retry_interval_s=None,
            record_budget_ms=1000,
        )
        self.addCleanup(self.client.close)
        self.addCleanup(self.dir.cleanup)

    def test_record_lands_in_the_store_and_a_past_as_of_hides_it(self) -> None:
        receipt = self.client.record(
            action="skip",
            agent_id="ag_fixture",
            synthetic=True,
            instrument=INSTRUMENT,
            facts={},
            seen_at=WHEN - timedelta(seconds=1),
            decided_at=WHEN,
            recorded_at=WHEN + timedelta(seconds=1),
            reasoning="Synthetic fixture. Not a real token.",
        )
        self.assertTrue(receipt.accepted, receipt.error)
        self.assertTrue(self.path.exists())
        self.assertTrue(self.path.read_bytes().startswith(b"SQLite format 3"))

        hidden = self.client.cases.list(as_of=WHEN - timedelta(days=1))
        self.assertEqual(hidden.cases, [])
        visible = self.client.cases.list(as_of=WHEN)
        self.assertEqual([item.id for item in visible.cases], [receipt.id])

        recalled = self.client.recall(
            agent_id="ag_fixture",
            facts={},
            seen_at=WHEN,
            as_of=WHEN,
        )
        self.assertFalse(recalled.degraded)
        self.assertEqual(recalled.decision_hint, "proceed")
        self.assertTrue(recalled.trace_id)

        audit = self.client.replay(receipt.id)
        self.assertTrue(audit.replay_match, audit.violations)
        self.assertFalse(audit.violations)
        self.assertTrue(audit.passed)
        self.assertLessEqual(audit.max_known_at, audit.cutoff)

        self.client.close()
        spine = SpinePrior.local(self.path)
        self.addCleanup(spine.close)
        stored = spine.cases(WHEN)
        self.assertEqual([item.id for item in stored], [receipt.id])
        self.assertTrue(stored[0].synthetic)
        self.assertEqual(stored[0].instrument.mint, "fixture-mint")

    def test_seen_after_cutoff_is_not_an_empty_recall(self) -> None:
        with self.assertRaises(Exception) as caught:
            self.client.recall(
                agent_id="ag_fixture",
                facts={},
                seen_at=WHEN,
                as_of=WHEN - timedelta(hours=1),
            )
        text = str(caught.exception)
        self.assertTrue("seen_at" in text or "time_order" in text)

    def test_bad_as_of_is_rejected(self) -> None:
        with self.assertRaises(Exception) as caught:
            self.client.cases.list(as_of="not-a-time")
        self.assertIn("as_of", str(caught.exception))

    def test_record_execution_attaches_a_fill_to_the_case(self) -> None:
        receipt = self.client.record(
            action="buy",
            synthetic=True,
            instrument=INSTRUMENT,
            facts={"price_usd": 1.0, "sol_price_usd": 200.0},
            seen_at=WHEN - timedelta(seconds=1),
            decided_at=WHEN,
            recorded_at=WHEN + timedelta(seconds=1),
        )
        self.assertTrue(receipt.accepted, receipt.error)
        sig = "1" * 88
        execution = self.client.cases.record_execution(
            receipt.id, status="filled", tx_sig=sig, fill_price=1.5, fees_usd=0.01
        )
        self.assertEqual(execution["status"], "filled")
        self.assertEqual(execution["version"], 1)
        self.assertEqual(execution["case_id"], receipt.id)
        again = self.client.cases.record_execution(receipt.id, status="filled", tx_sig=sig)
        self.assertEqual(again["version"], 1)
        pending = self.client.cases.record_execution(receipt.id, status="not_sent")
        self.assertEqual(pending["status"], "not_sent")
        self.assertEqual(pending["version"], 2)
        with self.assertRaises(Exception):
            self.client.cases.record_execution(receipt.id)

    def test_empty_leak_test_does_not_pass(self) -> None:
        report = self.client.leak_test()
        self.assertFalse(report.passed)
        self.assertEqual(report.cutoffs_checked, 0)
        self.assertTrue(report.trace_id)

    def test_leak_test_on_a_fixture_case_passes(self) -> None:
        receipt = self.client.record(
            action="skip",
            synthetic=True,
            instrument=INSTRUMENT,
            facts={},
            seen_at=WHEN - timedelta(seconds=1),
            decided_at=WHEN,
            recorded_at=WHEN + timedelta(seconds=1),
        )
        self.assertTrue(receipt.accepted, receipt.error)
        report = self.client.leak_test()
        self.assertTrue(report.passed, report.violations)
        self.assertGreater(report.cutoffs_checked, 0)


if __name__ == "__main__":
    unittest.main()
