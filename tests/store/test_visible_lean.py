"""A replay reads its cutoff without the per-case decoration, and an audit tick stays bounded.

`visible_at(cutoff)` copies every case once per cutoff to attach check-backs, executions and
warnings. Nothing a replay reads needs those copies, and the worker pays one cutoff per audited
case, so the lean read is what keeps an audit tick off corpus-sized work.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from prior import Prior
from prior.core.models import Outcome
from prior.services.audit import audit_missing
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, claimed, rule, utc

NOW = utc(2026, 12, 1, 12)
RULE = "rv_gate"


class LeanViewTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))
        recorded = self.store.record_case(
            case("case_1", NOW - timedelta(minutes=2), facts={"top10_holders_pct": 80}),
            horizons=("24h",),
        )
        self.store.record_outcome(
            Outcome(
                case_id=recorded.id,
                version=1,
                settled_at=NOW,
                settled_by="manual",
                label="win",
                known_at=NOW,
                synthetic=True,
            )
        )

    def tearDown(self) -> None:
        self.store.close()

    def test_the_lean_view_leaves_the_cases_as_stored(self) -> None:
        decorated = self.store.visible_at(NOW)
        lean = self.store.visible_at(NOW, decorated=False)
        self.assertNotEqual(decorated.cases[0].check_backs, ())
        self.assertEqual(lean.cases[0].check_backs, ())
        self.assertEqual(lean.cases[0].id, decorated.cases[0].id)
        self.assertEqual(lean.cases[0].reasoning, decorated.cases[0].reasoning)

    def test_the_lean_view_carries_what_a_replay_reads(self) -> None:
        decorated = self.store.visible_at(NOW)
        lean = self.store.visible_at(NOW, decorated=False)
        for view in (decorated, lean):
            self.assertEqual(view.as_of, NOW)
            self.assertEqual([item.id for item in view.cases], ["case_1"])
            self.assertEqual(view.cases[0].outcome.label, "win")
            self.assertEqual(view.cases[0].snapshot.facts, {"top10_holders_pct": 80})
            self.assertEqual([item.case_id for item in view.outcomes], ["case_1"])

    def test_a_lean_read_leaves_the_decorated_cache_in_place(self) -> None:
        decorated = self.store.visible_at(NOW)
        decodes = self.store.decodes
        self.store.visible_at(NOW, decorated=False)
        self.assertIs(self.store.visible_at(NOW), decorated)
        self.assertEqual(self.store.decodes, decodes)


class AuditTickTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.prior = Prior.local(Path(directory.name) / "prior.db")
        self.addCleanup(self.prior.close)
        self.store = self.prior._store
        self.store.record_case(case("case_ev", NOW - timedelta(days=2)))
        self.store.record_rule(rule(RULE, NOW - timedelta(days=1), ("case_ev",)))
        for index in range(3):
            receipt = self.prior.record(
                case(f"case_audit_{index}", NOW - timedelta(minutes=10 - index), facts={"top10_holders_pct": 80})
            )
            self.assertEqual(receipt.id, f"case_audit_{index}")

    def test_the_tick_audits_the_whole_batch_when_the_budget_allows(self) -> None:
        self.assertEqual(audit_missing(self.store, now=NOW, budget_seconds=60.0), 3)
        self.assertTrue(all(self.store.replay_audit(f"case_audit_{index}") for index in range(3)))

    def test_the_tick_stops_when_the_budget_is_spent(self) -> None:
        self.assertEqual(audit_missing(self.store, now=NOW, budget_seconds=0.0), 1)
        self.assertEqual(audit_missing(self.store, now=NOW, budget_seconds=0.0), 1)
        self.assertIsNone(self.store.replay_audit("case_audit_2"))

    def test_a_clean_audit_does_not_invalidate_the_decoded_rows(self) -> None:
        self.store.cases(NOW)
        decodes = self.store.decodes
        audit_missing(self.store, now=NOW, budget_seconds=60.0)
        self.store.cases(NOW)
        self.assertEqual(self.store.decodes, decodes)
