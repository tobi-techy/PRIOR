"""A rule that keeps losing gets paused. Append-only, deterministic, never backdated."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from prior.core.models import Attribution, Outcome, Snapshot
from prior.recall import recall as recall_at
from prior.services.killswitch import MIN_FIRES, WINDOW, change_id, pause_failing
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, claimed, rule, utc

WHEN = utc(2026, 12, 1, 12, 0, 0)
RULE = "rv_gate"


class NoRuleTests(unittest.TestCase):
    def _store(self) -> Store:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "prior.db")
        self.addCleanup(store.close)
        return store

    def test_no_current_rule_reads_no_cases(self) -> None:
        store = self._store()
        store.record_case(case("case_unruled", WHEN, facts={"price_usd": 1}))
        with mock.patch.object(store, "cases", side_effect=AssertionError("loaded the corpus")):
            self.assertEqual(pause_failing(store, now=WHEN), ())


class KillSwitchTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "prior.db")
        self.addCleanup(self.store.close)

    def _rule(self, *, status: str = "current") -> None:
        first = case("case_evidence", WHEN - timedelta(days=40))
        self.store.record_case(first)
        self.store.record_rule(
            rule(RULE, WHEN - timedelta(days=39), (first.id,), value=60).model_copy(
                update={"status": status}
            )
        )

    def _fire(self, index: int, *, excess: float = -5.0, days_ago: int = 5, fired: bool = True) -> None:
        when = WHEN - timedelta(days=days_ago) + timedelta(minutes=index)
        recalled = claimed(RULE, when) if fired else None
        item = case(f"case_fire_{index}", when, facts={"top10_holders_pct": 80}, recalled=recalled)
        self.store.record_case(item)
        settled = when + timedelta(hours=1)
        self.store.record_outcome(
            Outcome(
                case_id=item.id,
                version=1,
                settled_at=settled,
                label="loss" if excess < 0 else "win",
                pnl_pct=excess,
                known_at=settled,
                attribution=Attribution(benchmark="SOL", benchmark_return_pct=0, excess_return_pct=excess),
                synthetic=True,
                inputs=(item.id,),
            )
        )

    def _recall(self):
        snapshot = Snapshot(seen_at=WHEN, facts={"top10_holders_pct": 80, "price_usd": 1})
        return recall_at(self.store.visible_at(WHEN), snapshot, WHEN, agent_id=AGENT)

    def test_ten_fired_losses_pause_the_rule_and_it_leaves_recall(self) -> None:
        self._rule()
        for index in range(MIN_FIRES):
            self._fire(index)
        self.assertEqual([item["id"] for item in self._recall().rules], [RULE])
        changes = pause_failing(self.store, now=WHEN, agent_id=AGENT)
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0].change, "paused")
        self.assertEqual(changes[0].rule_version_id, RULE)
        self.assertEqual(changes[0].id, change_id(RULE, "paused", WHEN - WINDOW))
        self.assertEqual(changes[0].known_at, WHEN)
        self.assertEqual(self.store.rule_versions(WHEN), ())
        self.assertEqual(self._recall().rules, ())

    def test_nine_fires_leave_the_rule_current(self) -> None:
        self._rule()
        for index in range(MIN_FIRES - 1):
            self._fire(index)
        self.assertEqual(pause_failing(self.store, now=WHEN, agent_id=AGENT), ())
        self.assertEqual(len(self.store.rule_versions(WHEN)), 1)

    def test_a_positive_mean_leaves_the_rule_current(self) -> None:
        self._rule()
        for index in range(MIN_FIRES):
            self._fire(index, excess=4.0 if index else -5.0)
        self.assertEqual(pause_failing(self.store, now=WHEN, agent_id=AGENT), ())
        self.assertEqual(len(self.store.rule_versions(WHEN)), 1)

    def test_fires_older_than_the_window_do_not_count(self) -> None:
        self._rule()
        for index in range(MIN_FIRES):
            self._fire(index, days_ago=45)
        self.assertEqual(pause_failing(self.store, now=WHEN, agent_id=AGENT), ())
        self.assertEqual(len(self.store.rule_versions(WHEN)), 1)

    def test_a_rule_the_agent_never_fired_is_left_alone(self) -> None:
        self._rule()
        for index in range(MIN_FIRES):
            self._fire(index, fired=False)
        self.assertEqual(pause_failing(self.store, now=WHEN, agent_id=AGENT), ())
        self.assertEqual(len(self.store.rule_versions(WHEN)), 1)

    def test_pausing_twice_records_one_change(self) -> None:
        self._rule()
        for index in range(MIN_FIRES):
            self._fire(index)
        first = pause_failing(self.store, now=WHEN, agent_id=AGENT)
        second = pause_failing(self.store, now=WHEN, agent_id=AGENT)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, ())
        self.assertEqual(len(self.store.rule_versions(WHEN)), 0)

    def test_another_agents_cases_do_not_pause_this_rule(self) -> None:
        self._rule()
        for index in range(MIN_FIRES):
            self._fire(index)
        self.assertEqual(pause_failing(self.store, now=WHEN, agent_id="ag_other"), ())
        self.assertEqual(len(self.store.rule_versions(WHEN)), 1)

    def test_the_change_id_is_deterministic_per_rule_and_window(self) -> None:
        start = WHEN - WINDOW
        self.assertEqual(change_id(RULE, "paused", start), change_id(RULE, "paused", start))
        self.assertNotEqual(change_id(RULE, "paused", start), change_id("rv_other", "paused", start))
        self.assertTrue(change_id(RULE, "paused", start).startswith("rc_"))
