"""The replay report: the committed file, the README table spliced from it, and the same numbers on a re-read."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from evals.activity import _watched
from evals.report import END, PAIRED_LABEL, START, Report, _frames, as_dict, read, splice, table
from evals.set import load
import prior.services.evals as harness
from prior.services.evals import BASELINE, TREATMENT, walk_forward

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "evals" / "dataset.json"
REPORT = ROOT / "evals" / "report.json"
README = ROOT / "README.md"


def block(text: str) -> str:
    """The README's replay block, without its markers."""

    head, rest = text.split(START, 1)
    body, _ = rest.split(END, 1)
    return body.strip()


class CommittedReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.report = read(REPORT)
        cls.frozen, cls.files = _frames(tuple(cls.report.sets) or (DATASET,))
        cls.readme = README.read_text(encoding="utf-8")

    def test_the_readme_block_is_the_report_table(self):
        self.assertEqual(block(self.readme), table(self.report).strip())

    def test_splicing_an_unchanged_block_leaves_the_readme_alone(self):
        self.assertEqual(splice(README, block(self.readme)), self.readme)
        self.assertEqual(splice(README, table(self.report)), self.readme)

    def test_splicing_refuses_a_readme_with_no_markers(self):
        with tempfile.TemporaryDirectory(prefix="prior-replay-") as tmp:
            path = Path(tmp) / "README.md"
            path.write_text("# Prior\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                splice(path, "| Agent |")

    def test_the_audit_is_clean_and_covers_every_case(self):
        self.assertEqual(self.report.audit.violations, ())
        self.assertTrue(self.report.audit.passed)
        self.assertEqual(self.report.audit.cases_audited, self.report.cases)
        self.assertTrue(self.report.audit.leak_passed)
        self.assertGreater(self.report.audit.cutoffs_checked, 0)

    def test_every_case_in_the_set_was_read_and_settled(self):
        self.assertEqual(self.report.sets, self.files)
        for name in self.files:
            self.assertTrue((ROOT / name).is_file(), name)
        self.assertEqual(self.report.cases, len(self.frozen.items))
        self.assertEqual(self.report.settled, len(self.frozen.items))
        self.assertEqual(tuple(agent.agent_id for agent in self.report.agents), self.frozen.agents)

    def test_each_agent_carries_the_five_arms_of_the_harness(self):
        for agent in self.report.agents:
            self.assertEqual(
                tuple(arm.name for arm in agent.arms),
                (BASELINE, "raw_notes", "rules_no_checkback", TREATMENT, "shuffled"),
            )
            self.assertEqual(agent.cases, len(self.frozen.by_agent(agent.agent_id)))
            self.assertEqual(agent.settled, agent.cases)
            for arm in agent.arms:
                self.assertGreater(arm.cases, 0, f"{agent.agent_id} {arm.name} read no case")

    def test_the_delta_is_a_paired_number_with_a_bootstrap_interval(self):
        for agent in self.report.agents:
            self.assertEqual(agent.delta.metric, PAIRED_LABEL)
            if agent.delta.delta is None:
                self.assertTrue(agent.delta.reason)
                continue
            self.assertIsNotNone(agent.delta.ci_low)
            self.assertIsNotNone(agent.delta.ci_high)
            self.assertLessEqual(agent.delta.ci_low, agent.delta.delta)
            self.assertLessEqual(agent.delta.delta, agent.delta.ci_high)

    def test_the_set_carries_its_attribution_and_its_frame(self):
        self.assertIn("Coingecko", self.report.attribution)
        self.assertTrue(any("survivor frame" in note for note in self.report.notes))
        self.assertIn("Data by Coingecko API", table(self.report))

    def test_the_written_file_round_trips(self):
        with tempfile.TemporaryDirectory(prefix="prior-replay-") as tmp:
            path = self.report.write(Path(tmp) / "report.json")
            self.assertEqual(read(path), self.report)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), as_dict(self.report))

    def test_a_report_with_no_agent_is_refused(self):
        raw = json.loads(REPORT.read_text(encoding="utf-8"))
        raw["agents"] = []
        with tempfile.TemporaryDirectory(prefix="prior-replay-") as tmp:
            path = Path(tmp) / "report.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaises(ValueError):
                read(path)


class WatchedArmTests(unittest.TestCase):
    def test_the_watcher_hands_the_arm_tick_to_the_run_it_wraps(self):
        seen: list[object] = []

        def stub(name, cases, *, agent_id, pairing, progress=None):
            seen.append(progress)
            return None

        original = harness._run_arm
        harness._run_arm = stub
        try:
            with _watched():
                tick = lambda: None
                harness._run_arm("prior", (), agent_id="ag_replay_spot", pairing={}, progress=tick)
        finally:
            harness._run_arm = original
        self.assertEqual(seen, [tick])


if __name__ == "__main__":
    unittest.main()
