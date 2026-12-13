"""`python -m scripts.demo.e2e` runs the whole loop, and `--now` pins every stamped id."""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from prior.store.sqlite import Store
from scripts.demo import e2e

NOW = "2026-12-01T00:00:00Z"
STAMP = "20261201T000000000000"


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
                versions = store.rule_versions(datetime(2026, 12, 2, tzinfo=timezone.utc))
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
        self.assertIn("considered 48 settled cases, tried 0 candidates, proposed 0", printed)
        self.assertIn("hint before `proceed`, after `skip`", printed)


if __name__ == "__main__":
    unittest.main()
