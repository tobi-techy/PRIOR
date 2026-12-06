"""The numbers the demo prints: counts per agent per arm, the delta, and the lines around it."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from prior.core.models import ArmSummary, EvalSummary
from scripts.demo.audit import audit, leak
from scripts.demo.rebuild import fingerprint, rebuild
from scripts.demo.recorded import ARMS, fixture_path, load
from scripts.demo.report import (
    ATTRIBUTION,
    CI_REASON,
    DELTA_METRIC,
    DELTA_NULL_REASON,
    ArmCounts,
    PoolCounts,
    _delta,
    as_dict,
    collect,
    render,
)


class NumberTests(unittest.TestCase):
    def setUp(self) -> None:
        self.recorded = load(fixture_path())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="prior-demo-")))
        self.path = rebuild(self.recorded, self.root / "demo.db")
        self.now = self.recorded.known_at
        self.numbers = collect(self.path, self.recorded, now=self.now)
        self.replay = audit(self.path, self.recorded.case_ids)
        self.leak = leak(self.path)
        self.text = render(
            self.numbers, self.replay, self.leak, self.recorded.dataset, ATTRIBUTION
        )

    def test_counts_are_one_row_per_agent_per_arm(self):
        by_key = {(row.agent_id, row.arm): row for row in self.numbers.rows}
        self.assertEqual(
            len(by_key),
            len([agent for agent in self.recorded.agents if agent.present]) * len(ARMS),
            "every present agent gets every arm, and an absent one gets none",
        )
        self.assertEqual(
            by_key[("ag_memecoin", "no_memory")],
            ArmCounts(agent_id="ag_memecoin", arm="no_memory", cases=1, settled=0, recalled_rules=0),
        )
        self.assertEqual(
            by_key[("ag_memecoin", "prior")],
            ArmCounts(agent_id="ag_memecoin", arm="prior", cases=1, settled=0, recalled_rules=0),
        )
        for arm in ARMS:
            self.assertNotIn(("ag_prediction", arm), by_key)

    def test_no_case_has_settled_so_the_delta_is_null_with_its_reason(self):
        (delta,) = self.numbers.deltas
        self.assertEqual(delta.agent_id, "ag_memecoin")
        self.assertEqual(delta.metric, DELTA_METRIC)
        self.assertIsNone(delta.prior)
        self.assertIsNone(delta.no_memory)
        self.assertIsNone(delta.delta)
        self.assertIsNone(delta.ci)
        self.assertEqual(delta.reason, DELTA_NULL_REASON)

    def test_the_absent_agent_is_carried_and_not_a_delta(self):
        self.assertEqual([agent.id for agent in self.numbers.absent], ["ag_prediction"])
        self.assertEqual([delta.agent_id for delta in self.numbers.deltas], ["ag_memecoin"])

    def test_collecting_leaves_the_demo_store_untouched(self):
        before = fingerprint(self.path, as_of=self.now)
        collect(self.path, self.recorded, now=self.now)
        self.assertEqual(fingerprint(self.path, as_of=self.now), before)

    def test_render_prints_counts_under_their_header(self):
        lines = self.text.split("\n")
        header = lines.index("agent\tarm\tcases\tsettled\trecalled_rules")
        self.assertEqual(lines[header + 1], "ag_memecoin\tno_memory\t1\t0\t0")
        self.assertEqual(lines[header + 2], "ag_memecoin\tprior\t1\t0\t0")
        self.assertTrue(lines[header + 3].startswith("audit\t"))

    def test_render_prints_the_audit_gate_as_one_passed_line(self):
        self.assertIn("audit\tcases\t2\tviolations\t0\tpassed\ttrue", self.text)
        self.assertNotIn("violation\t", self.text)

    def test_render_names_what_this_pass_audited_and_when_a_full_pass_last_ran(self):
        self.assertIn("\taudited_this_tick\t2\t", self.text)
        self.assertIn("\tlast_full_pass\t2026-", self.text)
        self.assertNotIn("last_full_pass\tnever", self.text)

    def test_render_prints_the_leak_read(self):
        self.assertIn(
            f"leak\tpassed\ttrue\tcutoffs_checked\t{self.leak.cutoffs_checked}",
            self.text,
        )

    def test_render_prints_the_delta_as_null_with_its_ci_and_reason(self):
        self.assertIn(
            "delta\tag_memecoin\tmean_excess_when_proceed\tprior\t-\tno_memory\t-\tdelta\t-\tci\tnull",
            self.text,
        )
        self.assertIn(f"reason\tag_memecoin\t{DELTA_NULL_REASON}", self.text)

    def test_the_pool_says_how_much_of_it_carries_an_outcome(self):
        (pool,) = self.numbers.pools
        self.assertEqual(
            pool,
            PoolCounts(
                agent_id="ag_memecoin",
                cases=2,
                attributed=0,
                known=0,
                skipped=(("no_memory", 0), ("prior", 0)),
            ),
            "a case with no settled outcome cannot enter a mean, and the row says so",
        )
        self.assertEqual(pool.dropped, 2, "both cases of the fixture pair lack a settled outcome")

    def test_render_prints_the_pool_beside_the_mean_it_feeds(self):
        lines = self.text.split("\n")
        delta = next(index for index, line in enumerate(lines) if line.startswith("delta\t"))
        self.assertEqual(
            lines[delta + 2],
            "pool\tag_memecoin\tattributed\t0\tof\t2\tknown_token_outcomes\t0\tdropped_no_outcome\t2"
            "\tskips_no_memory\t0\tskips_prior\t0",
        )

    def test_render_prints_the_absent_agent_with_its_reason(self):
        self.assertIn("absent\tag_prediction\t", self.text)
        self.assertIn("the Jupiter prediction adapter is unmerged", self.text)

    def test_render_ends_with_the_attribution_and_no_trailing_newline(self):
        self.assertTrue(self.text.endswith(f"attribution\t{ATTRIBUTION}"))
        self.assertEqual(self.recorded.provenance["attribution"], ATTRIBUTION)

    def test_as_dict_mirrors_the_rendered_lines(self):
        payload = as_dict(self.numbers, self.replay, self.leak, self.recorded.dataset)
        self.assertEqual(payload["dataset"], self.recorded.dataset)
        self.assertEqual(payload["counts"][0]["agent_id"], "ag_memecoin")
        self.assertEqual(payload["audit"]["cases_audited"], sorted(self.recorded.case_ids))
        self.assertTrue(payload["audit"]["passed"])
        self.assertEqual(payload["leak"]["violations"], list(self.leak.violations))
        (delta,) = payload["deltas"]
        self.assertEqual(delta["metric"], DELTA_METRIC)
        self.assertIsNone(delta["delta"])
        self.assertIsNone(delta["ci"])
        self.assertEqual(payload["pools"][0]["attributed"], 0)
        self.assertEqual(payload["pools"][0]["known_token_outcomes"], 0)
        self.assertEqual(payload["pools"][0]["dropped_no_outcome"], 2)
        self.assertEqual(payload["pools"][0]["skips"], {"no_memory": 0, "prior": 0})
        self.assertEqual(payload["absent"][0]["id"], "ag_prediction")



class PairedDeltaTests(unittest.TestCase):
    """The interval the eval already bootstraps belongs on the delta line, not a hardcoded null."""

    def _summary(self, *, deltas, disagreements=()) -> EvalSummary:
        return EvalSummary(
            id="eval_test",
            dataset="ag_memecoin",
            mode="walk_forward",
            arms=(
                ArmSummary(name="no_memory", metrics={DELTA_METRIC: 4.0}),
                ArmSummary(name="prior", metrics={DELTA_METRIC: 4.0}),
            ),
            deltas=deltas,
            disagreements=disagreements,
            known_at=datetime(2026, 12, 5, tzinfo=timezone.utc),
            synthetic=False,
        )

    def test_a_paired_interval_is_carried_onto_the_delta_line(self):
        summary = self._summary(
            deltas={
                "prior - no_memory": {
                    "mean_excess_pct": 0.0,
                    "ci_low": -0.5,
                    "ci_high": 0.5,
                    "dropped_pair_count": 784.0,
                }
            }
        )
        delta = _delta("ag_memecoin", summary)
        self.assertEqual(delta.ci, (-0.5, 0.5))
        self.assertEqual(delta.delta, 0.0)
        self.assertIn("0 decision(s) differ", delta.reason)

    def test_the_reason_counts_the_decisions_the_arms_disagree_on(self):
        summary = self._summary(
            deltas={
                "prior - no_memory": {
                    "mean_excess_pct": 0.0,
                    "ci_low": 0.0,
                    "ci_high": 0.0,
                    "dropped_pair_count": 784.0,
                }
            },
            disagreements=("case_with_a", "case_without_b"),
        )
        self.assertIn("2 decision(s) differ", _delta("ag_memecoin", summary).reason)

    def test_no_paired_read_leaves_the_ci_null_with_its_reason(self):
        delta = _delta("ag_memecoin", self._summary(deltas={}))
        self.assertIsNone(delta.ci)
        self.assertEqual(delta.reason, CI_REASON)

    def test_a_half_written_interval_is_not_quoted(self):
        summary = self._summary(deltas={"prior - no_memory": {"mean_excess_pct": 0.0, "ci_low": 0.0}})
        self.assertIsNone(_delta("ag_memecoin", summary).ci)
        self.assertEqual(_delta("ag_memecoin", summary).reason, CI_REASON)
