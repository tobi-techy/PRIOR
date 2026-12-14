"""`python -m scripts.demo.e2e` runs the whole loop, and `--now` pins every stamped id."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from evals.set import load
from prior.demo.seed import DEMO_DATASET
from prior.store.sqlite import Store
from scripts.demo import e2e

NOW = "2026-12-01T00:00:00Z"
STAMP = "20261201T000000000000"
SKIP = "case_demo_skip_case_replay_spot_anonymous_cat_20261102"
SOURCE = "case_replay_spot_anonymous_cat_20261102"
AFTER = datetime(2026, 12, 2, tzinfo=timezone.utc)


def run(*args: str) -> tuple[int, str]:
    out = io.StringIO()
    with redirect_stdout(out):
        code = e2e.main(list(args))
    return code, out.getvalue()


class PinnedClockTest(unittest.TestCase):
    def test_now_stamps_every_rule_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "demo.db"
            code, printed = run("--db", str(db), "--now", NOW)
            self.assertEqual(code, 0, printed)
            store = Store(db)
            try:
                versions = store.rule_versions(AFTER)
            finally:
                store.close()
        self.assertTrue(versions)
        for version in versions:
            self.assertTrue(version.id.endswith(STAMP), version.id)


class LoopTest(unittest.TestCase):
    def test_every_step_prints(self) -> None:
        code, printed = run("--now", NOW)
        self.assertEqual(code, 0, printed)
        self.assertIn("48 replayed cases, 2 recorded, 48 settled, 12 rules", printed)
        self.assertIn(
            "case_demo_skip_case_replay_spot_anonymous_cat_20261102 settled flat on the 7d path",
            printed,
        )
        self.assertIn("considered 48 settled cases, tried 18 candidates, proposed 0", printed)
        self.assertIn("hint before `proceed`, after `skip`", printed)


class SkipCaseTest(unittest.TestCase):
    def test_the_skip_copies_nothing_that_belongs_to_its_source_case(self) -> None:
        """The copy carries no execution and none of the source case's reading ids."""

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "demo.db"
            code, printed = run("--db", str(db), "--now", NOW)
            self.assertEqual(code, 0, printed)
            store = Store(db)
            try:
                case = store.get_case(SKIP, AFTER)
                executions = store.executions(SKIP)
                own = {
                    reading.id
                    for checkback in store.case_checkbacks(SKIP)
                    for reading in store.checkback_readings(checkback.id)
                }
                known = {row.id for row in store.cases(AFTER)}
            finally:
                store.close()
            conn = sqlite3.connect(db)
            try:
                orphans = conn.execute(
                    "SELECT case_id FROM executions WHERE case_id NOT IN (SELECT id FROM cases)"
                ).fetchall()
                strays = [
                    payload["case_id"]
                    for (row,) in conn.execute("SELECT payload FROM checkback_readings")
                    for payload in (json.loads(row),)
                    if payload["case_id"] not in known
                ]
            finally:
                conn.close()
        source = next(item for item in load(DEMO_DATASET).items if item.case.id == SOURCE)
        self.assertIsNotNone(case)
        self.assertTrue(case.synthetic)
        self.assertTrue(own)
        self.assertEqual(own & {reading.id for reading in source.readings}, set())
        self.assertEqual(executions, ())
        self.assertEqual(orphans, [])
        self.assertEqual(strays, [])


if __name__ == "__main__":
    unittest.main()
