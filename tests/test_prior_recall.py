"""Condition recall. A missing fact is not matched. Fixtures are synthetic."""

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from prior import Prior
from prior.core.errors import PriorError
from prior.core.models import Attribution, Outcome, RuleEffect, Snapshot
from tests.prior_factory import AGENT, case, rule, utc

T0 = utc(2026, 11, 10, 12, 0, 0)


class RecallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.prior = Prior.local(Path(self.dir.name) / "prior.db")
        self.prior.record(case("case_ev", T0 - timedelta(days=1)))
        self.prior.record_rule(rule("rv_skip", T0 - timedelta(hours=1), ("case_ev",)))

    def tearDown(self) -> None:
        self.prior.close()
        self.dir.cleanup()

    def test_missing_fact_is_not_matched(self) -> None:
        result = self.prior.recall(Snapshot(seen_at=T0, facts={}), T0, agent_id=AGENT)
        self.assertEqual(result.decision_hint, "proceed")
        self.assertEqual(result.similar_cases, ())
        self.assertEqual(result.retrieved[0].matched, False)
        self.assertFalse(result.rules[0]["matched"])

    def test_missing_fact_inside_not_does_not_match(self) -> None:
        self.prior.record_rule(
            rule("rv_not", T0 - timedelta(minutes=30), ("case_ev",), handle="R-2").model_copy(
                update={"condition": {"not": {"fact": "dev_sold", "op": "==", "value": True}}}
            )
        )
        result = self.prior.recall(Snapshot(seen_at=T0, facts={}), T0, agent_id=AGENT)
        not_rule = next(item for item in result.retrieved if item.id == "rv_not")
        self.assertFalse(not_rule.matched)

    def test_skip_hint_when_rule_matches(self) -> None:
        result = self.prior.recall(
            Snapshot(seen_at=T0, facts={"top10_holders_pct": 71}),
            T0,
            agent_id=AGENT,
        )
        self.assertEqual(result.decision_hint, "skip")
        self.assertTrue(result.retrieved[0].matched)

    def test_ops_and_type_mismatch_do_not_raise(self) -> None:
        self.prior.record_rule(
            rule("rv_in", T0 - timedelta(minutes=20), ("case_ev",), handle="R-3", op="in", value=1).model_copy(
                update={"condition": {"any": [{"fact": "symbol", "op": "in", "value": ["FIXTURE", "OTHER"]}]}}
            )
        )
        result = self.prior.recall(
            Snapshot(seen_at=T0, facts={"symbol": "FIXTURE", "top10_holders_pct": "nope"}),
            T0,
            agent_id=AGENT,
        )
        by_id = {item.id: item.matched for item in result.retrieved}
        self.assertFalse(by_id["rv_skip"])
        self.assertTrue(by_id["rv_in"])

    def test_fact_known_later_is_missing(self) -> None:
        later = (T0 + timedelta(days=1)).isoformat().replace("+00:00", "Z")
        result = self.prior.recall(
            Snapshot(
                seen_at=T0,
                facts={"top10_holders_pct": {"value": 90, "known_at": later}},
            ),
            T0,
            agent_id=AGENT,
        )
        self.assertFalse(result.retrieved[0].matched)
        self.assertEqual(result.decision_hint, "proceed")

    def test_playbook_does_not_skip(self) -> None:
        self.prior.record_rule(
            rule("rv_pb", T0 - timedelta(minutes=10), ("case_ev",), effect="prefer", handle="P-1").model_copy(
                update={"kind": "playbook", "effect": RuleEffect(type="prefer")}
            )
        )
        result = self.prior.recall(
            Snapshot(seen_at=T0, facts={"top10_holders_pct": 10}),
            T0,
            agent_id=AGENT,
        )
        self.assertEqual(result.decision_hint, "proceed")
        self.assertEqual(len(result.playbooks), 1)

    def test_snapshot_seen_after_cutoff_is_rejected(self) -> None:
        with self.assertRaises(PriorError) as raised:
            self.prior.recall(
                Snapshot(seen_at=T0 + timedelta(days=1), facts={"top10_holders_pct": 90}),
                T0,
                agent_id=AGENT,
            )
        self.assertEqual(raised.exception.type, "time_order_violation")
        self.assertEqual(raised.exception.field, "snapshot.seen_at")

    def test_future_rule_is_not_recalled(self) -> None:
        self.prior.record_rule(rule("rv_future", T0 + timedelta(days=5), ("case_ev",), handle="R-9"))
        result = self.prior.recall(
            Snapshot(seen_at=T0, facts={"top10_holders_pct": 99}),
            T0,
            agent_id=AGENT,
        )
        self.assertNotIn("rv_future", [item.id for item in result.retrieved])
        self.assertTrue(all(item.known_at <= T0 for item in result.retrieved))


class PlaybookDecisionTests(unittest.TestCase):
    """A current playbook reaches the live decision alongside the rules."""

    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.prior = Prior.local(Path(self.dir.name) / "prior.db")
        for token in ("case_lost", "case_lost_twin"):
            lost = case(token, T0 - timedelta(hours=3), facts={"top10_holders_pct": 30.0})
            self.prior.record(lost)
            self.prior.record_outcome(
                Outcome(
                    case_id=lost.id,
                    version=1,
                    settled_at=T0 - timedelta(hours=2),
                    settled_by="checkback:24h",
                    label="loss",
                    known_at=T0 - timedelta(hours=2),
                    attribution=Attribution(benchmark_return_pct=1.0, excess_return_pct=-6.0),
                    inputs=(lost.id,),
                    synthetic=True,
                )
            )

    def tearDown(self) -> None:
        self.prior.close()
        self.dir.cleanup()

    def _recall(self):
        return self.prior.recall(
            Snapshot(seen_at=T0, facts={"top10_holders_pct": 30.0}),
            T0,
            agent_id=AGENT,
        )

    def _playbook(self, op: str = "<=", value: float = 45.0) -> None:
        self.prior.record_rule(
            rule(
                "rv_playbook",
                T0 - timedelta(minutes=10),
                ("case_lost",),
                effect="prefer",
                op=op,
                value=value,
                handle="P-1",
            ).model_copy(update={"kind": "playbook", "effect": RuleEffect(type="prefer")})
        )

    def test_a_losing_lookalike_alone_skips_through_recall(self) -> None:
        self.assertEqual(self._recall().decision_hint, "skip")

    def test_a_current_playbook_turns_the_lookalike_skip_into_a_proceed(self) -> None:
        self._playbook()
        result = self._recall()
        self.assertEqual(result.decision_hint, "proceed")
        playbooks = [item for item in result.retrieved if item.type == "playbook"]
        self.assertEqual(len(playbooks), 1)
        self.assertTrue(playbooks[0].matched)

    def test_a_playbook_that_does_not_fire_leaves_the_lookalike_skip_standing(self) -> None:
        self._playbook(op=">", value=90.0)
        self.assertEqual(self._recall().decision_hint, "skip")

    def test_an_explicit_skip_rule_still_wins_over_a_firing_playbook(self) -> None:
        self._playbook()
        self.prior.record_rule(
            rule("rv_skip", T0 - timedelta(minutes=5), ("case_lost",), op="<=", value=45.0, handle="R-1")
        )
        self.assertEqual(self._recall().decision_hint, "skip")
