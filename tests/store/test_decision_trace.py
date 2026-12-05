"""A decision written straight through the store still leaves its recall trace behind."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta

from prior.core.models import Recalled
from prior.store.sqlite import Store
from tests.prior_factory import case, utc

NOW = utc(2026, 12, 1, 12)
STEPS = ["visible_at", "rules", "similar", "decide"]


class DecisionTraceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))
        self.store.record_case(case("case_earlier", NOW - timedelta(days=1)))

    def tearDown(self) -> None:
        self.store.close()

    def _live(self, case_id: str = "case_live") -> str:
        recalled = Recalled(trace_id="tr_live", cutoff=NOW)
        return self.store.record_case(case(case_id, NOW, recalled=recalled)).id

    def test_a_case_recorded_through_the_store_carries_its_trace(self) -> None:
        case_id = self._live()
        trace = self.store.recall_trace(case_id, NOW)
        self.assertIsNotNone(trace)
        assert trace is not None
        self.assertEqual(trace["trace_id"], "tr_live")
        self.assertEqual([step["step"] for step in trace["steps"]], STEPS)
        for step in trace["steps"]:
            self.assertGreaterEqual(step["ms"], 0.0)
            self.assertTrue(step["detail"])

    def test_the_trace_is_known_only_from_the_case_s_known_at(self) -> None:
        case_id = self._live()
        self.assertIsNone(self.store.recall_trace(case_id, NOW - timedelta(seconds=1)))
        self.assertIsNotNone(self.store.recall_trace(case_id, NOW))

    def test_a_case_without_a_recall_leaves_no_trace(self) -> None:
        case_id = self.store.record_case(case("case_plain", NOW)).id
        self.assertIsNone(self.store.recall_trace(case_id, NOW))

    def test_the_live_loop_s_own_record_path_leaves_a_trace(self) -> None:
        from scripts.demo.loop import LocalPrior

        recalled = Recalled(trace_id="tr_loop", cutoff=NOW)
        case_id = LocalPrior(self.store).record(case("case_loop", NOW, recalled=recalled))
        trace = self.store.recall_trace(case_id, NOW)
        self.assertIsNotNone(trace)
        assert trace is not None
        self.assertEqual(trace["trace_id"], "tr_loop")
        self.assertEqual([step["step"] for step in trace["steps"]], STEPS)

    def test_a_trace_that_already_arrived_is_not_measured_twice(self) -> None:
        recalled = Recalled(trace_id="tr_passed", cutoff=NOW)
        trace = {"trace_id": "tr_passed", "steps": [{"at": NOW.isoformat(), "step": "decide", "ms": 1.0, "detail": "passed in"}]}
        stored = self.store.record_case(case("case_passed", NOW, recalled=recalled), trace=trace)
        self.assertEqual(self.store.recall_trace(stored.id, NOW), trace)
