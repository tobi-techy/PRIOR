"""Rule stats: the gate's own numbers on the row, the fires series, the 30d excess.

The interval, the FDR value and the holdout are read from the payload consolidation
wrote. A rules read never reruns the bootstrap.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import timedelta

from prior.api.routes.common import Context
from prior.api.routes.rules import get_rule, list_rules
from prior.core.models import (
    Attribution,
    HoldoutScreen,
    Outcome,
    RuleScreen,
    ScreenInterval,
)
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, claimed, rule, utc

NOW = utc(2026, 12, 5, 12)


def _context(store: Store, query: dict | None = None) -> Context:
    key, _ = store.issue_key(
        name="rule stats",
        env="test",
        scopes=("read", "record", "admin"),
        agent_id=AGENT,
        synthetic=True,
        now=NOW,
    )
    return Context(store=store, key=key, body={}, query=query or {}, started=time.perf_counter())


def _get(store: Store, path: str = "/rules", **query: str) -> dict:
    handler = list_rules if path == "/rules" else get_rule
    ctx = _context(store, {"as_of": NOW.isoformat(), **query})
    if path == "/rules":
        response = handler(ctx)
    else:
        response = handler(ctx, query.get("rule", "rv_measured"))
    return json.loads(response.body)


class RuleStatsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))

    def tearDown(self) -> None:
        self.store.close()

    def _case(self, case_id: str, when, *, fired: str | None = None, excess: float | None = None) -> None:
        recorded = self.store.record_case(case(case_id, when, recalled=None if fired is None else claimed(fired, when)))
        if excess is not None:
            self.store.record_outcome(
                Outcome(
                    case_id=recorded.id,
                    version=1,
                    settled_at=when,
                    settled_by="manual",
                    label="win",
                    known_at=when,
                    synthetic=True,
                    attribution=Attribution(benchmark="buy_and_hold", benchmark_return_pct=excess),
                )
            )

    def _propose(self, screen: RuleScreen | None, *, effect: str = "skip", when=None) -> None:
        self.store.record_rule(
            rule(
                "rv_measured",
                when or (NOW - timedelta(days=10)),
                ("case_1",),
                effect=effect,
            ).model_copy(update={"rule_id": "rule_measured", "screen": screen})
        )

    def test_rule_stats_include_interval_and_q_from_screen(self) -> None:
        self._case("case_1", NOW - timedelta(days=10))
        self._propose(
            RuleScreen(
                mean_edge_pct=-1.8,
                ci=ScreenInterval(low=-3.2, high=-0.4),
                n_effective=31.5,
                p_value=0.004,
                q_value=0.012,
                holdout=HoldoutScreen(n=12, mean_edge_pct=-1.1, ci_low=-2.9, ci_high=0.6),
            )
        )
        stats = _get(self.store)["items"][0]["stats"]
        self.assertEqual(stats["mean_edge_pct"], -1.8)
        self.assertEqual(stats["ci"], {"low": -3.2, "high": -0.4, "level": 0.95})
        self.assertEqual(stats["n_effective"], 31.5)
        self.assertEqual(stats["p_value"], 0.004)
        self.assertEqual(stats["q_value"], 0.012)
        self.assertEqual(stats["holdout"], {"n": 12, "mean_edge_pct": -1.1, "ci_low": -2.9, "ci_high": 0.6})

    def test_rule_stats_read_the_payload_and_never_the_bootstrap(self) -> None:
        self._case("case_1", NOW - timedelta(days=10))
        self._propose(RuleScreen(mean_edge_pct=-1.8, ci=ScreenInterval(low=-3.2, high=-0.4), n_effective=31.5))
        self.store.record_rule(
            rule(
                "rv_measured_approved",
                NOW - timedelta(days=1),
                ("case_1",),
            ).model_copy(
                update={
                    "rule_id": "rule_measured",
                    "version": 2,
                    "status": "current",
                    "screen": RuleScreen(mean_edge_pct=-2.4, ci=ScreenInterval(low=-4.0, high=-0.8), n_effective=33.0),
                }
            )
        )
        stats = _get(self.store)["items"][0]["stats"]
        self.assertEqual(stats["mean_edge_pct"], -2.4)
        self.assertEqual(stats["ci"]["low"], -4.0)

    def test_holdout_null_when_no_holdout_cases(self) -> None:
        self._case("case_1", NOW - timedelta(days=10))
        self._propose(RuleScreen(mean_edge_pct=-1.8, ci=ScreenInterval(low=-3.2, high=-0.4), n_effective=31.5))
        stats = _get(self.store)["items"][0]["stats"]
        self.assertIsNone(stats["holdout"])

    def test_fires_7d_length_7_and_counts(self) -> None:
        self._case("case_1", NOW - timedelta(days=10))
        for case_id, days_ago in (
            ("case_today", 0.5),
            ("case_two_days", 2),
            ("case_two_days_b", 2),
            ("case_six_days", 6),
            ("case_ten_days", 10),
        ):
            self._case(case_id, NOW - timedelta(days=days_ago), fired="rv_measured")
        self._case("case_unclaimed", NOW - timedelta(days=1))
        self._propose(None)
        stats = _get(self.store, as_of=NOW.isoformat())["items"][0]["stats"]
        self.assertEqual(stats["fires_7d"], [1, 0, 0, 0, 2, 0, 1])
        self.assertEqual(stats["fired"], 5)

    def test_excess_30d_sums_skip_excess_for_settled_fired_cases(self) -> None:
        self._case("case_1", NOW - timedelta(days=10))
        self._case("case_recent", NOW - timedelta(days=5), fired="rv_measured", excess=2.5)
        self._case("case_recent_b", NOW - timedelta(days=20), fired="rv_measured", excess=1.0)
        self._case("case_stale", NOW - timedelta(days=40), fired="rv_measured", excess=9.0)
        self._propose(None)
        stats = _get(self.store)["items"][0]["stats"]
        self.assertEqual(stats["excess_30d_pct"], -3.5)

    def test_no_measurement_keeps_the_numbers_null(self) -> None:
        self._case("case_1", NOW - timedelta(days=10))
        self._propose(None)
        stats = _get(self.store)["items"][0]["stats"]
        self.assertIsNone(stats["mean_edge_pct"])
        self.assertIsNone(stats["ci"])
        self.assertIsNone(stats["n_effective"])
        self.assertIsNone(stats["p_value"])
        self.assertIsNone(stats["q_value"])
        self.assertIsNone(stats["excess_30d_pct"])

    def test_stored_payload_carries_the_screen_and_omits_it_when_absent(self) -> None:
        self._case("case_1", NOW - timedelta(days=10))
        self._propose(RuleScreen(mean_edge_pct=-1.8, p_value=0.004, q_value=0.012))
        self.store.record_rule(
            rule("rv_bare", NOW - timedelta(days=10), ("case_1",)).model_copy(update={"rule_id": "rule_bare"})
        )
        payloads = {
            row["id"]: row["payload"]
            for row in self.store._conn.execute("SELECT id, payload FROM rule_versions").fetchall()
        }
        held = json.loads(payloads["rv_measured"])
        self.assertEqual(held["screen"]["mean_edge_pct"], -1.8)
        self.assertNotIn("holdout", held["screen"])
        bare = json.loads(payloads["rv_bare"])
        self.assertNotIn("screen", bare)
        self.assertNotIn("subject_id", bare)


if __name__ == "__main__":
    unittest.main()
