"""A commit from another process is visible here on the next read.

`deploy/start.sh` runs `prior worker` and `prior serve` as two processes over one file, and the
serving process reads through a Store of its own. That Store must see the worker's commits, so
its decoded rows and its cutoff view rebuild when the file moves underneath it. Its own logged
API calls stay cached, as they are not content.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, outcome, utc

NOW = utc(2026, 12, 1, 12)


class ExternalWriteFreshnessTest(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "prior.db")
        self.reader = Store(self.path)
        self.writer = Store(self.path)

    def tearDown(self) -> None:
        self.reader.close()
        self.writer.close()
        self._dir.cleanup()

    def test_a_case_from_another_store_appears_on_the_next_read(self) -> None:
        self.reader.record_case(case("case_1", NOW - timedelta(minutes=2)))
        self.assertEqual([row.id for row in self.reader.cases(NOW)], ["case_1"])
        decodes = self.reader.decodes
        self.writer.record_case(case("case_2", NOW - timedelta(minutes=1)))
        self.assertEqual(sorted(row.id for row in self.reader.cases(NOW)), ["case_1", "case_2"])
        self.assertGreater(self.reader.decodes, decodes)

    def test_visible_at_rebuilds_its_view_after_an_outside_case(self) -> None:
        self.assertEqual(self.reader.visible_at(NOW).cases, ())
        self.writer.record_case(case("case_1", NOW - timedelta(minutes=1)))
        self.assertEqual([row.id for row in self.reader.visible_at(NOW).cases], ["case_1"])

    def test_an_outside_outcome_settles_the_case_on_the_next_read(self) -> None:
        self.reader.record_case(case("case_1", NOW - timedelta(minutes=2)))
        self.assertIsNone(self.reader.visible_at(NOW).cases[0].outcome)
        self.writer.record_outcome(outcome("case_1", NOW - timedelta(minutes=1)))
        seen = self.reader.visible_at(NOW).cases[0]
        self.assertIsNotNone(seen.outcome)
        self.assertEqual(seen.outcome.version, 1)

    def test_a_case_inserted_by_a_plain_connection_appears_on_the_next_read(self) -> None:
        stored = case("case_1", NOW - timedelta(minutes=1))
        self.assertEqual(self.reader.cases(NOW), ())
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "INSERT INTO cases (id, payload, decided_at, recorded_at, known_at, agent_id)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    stored.id,
                    stored.model_dump_json(exclude_none=True),
                    stored.decided_at.isoformat(),
                    stored.recorded_at.isoformat(),
                    stored.known_at.isoformat(),
                    stored.agent_id,
                ),
            )
        self.assertEqual([row.id for row in self.reader.cases(NOW)], ["case_1"])

    def test_this_process_logged_call_does_not_rebuild(self) -> None:
        self.reader.record_case(case("case_1", NOW - timedelta(minutes=2)))
        self.reader.cases(NOW)
        decodes = self.reader.decodes
        self.reader.record_api_call(
            key_id="key_1",
            agent_id=AGENT,
            method="GET",
            path="/v1/cases",
            status=200,
            now=NOW,
        )
        self.assertEqual([row.id for row in self.reader.cases(NOW)], ["case_1"])
        self.assertEqual(self.reader.decodes, decodes)
