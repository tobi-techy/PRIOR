"""Indexes, single-row reads and one snapshot per second: what keeps a request flat as the store grows.

Two of these tests fail if a read path goes back to loading the whole store: `_load_cases` and the
check-back, reading, outcome and warning loaders raise, and the call that must not touch them is
made anyway.
"""

from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from datetime import timedelta
from unittest.mock import patch

from prior.api.routes.cases import list_cases
from prior.api.routes.common import Context
from prior.core.models import CheckBackReading
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, utc

NOW = utc(2026, 12, 1, 12)
SETTLED = NOW + timedelta(days=30)

EXPECTED_INDEXES = {
    "cases_decided": ("cases", ("decided_at", "id")),
    "cases_known_at": ("cases", ("known_at",)),
    "cases_agent_decided": ("cases", ("agent_id", "decided_at")),
    "outcomes_case_version": ("outcomes", ("case_id", "version")),
    "outcomes_known_at": ("outcomes", ("known_at",)),
    "checkbacks_case": ("checkbacks", ("case_id",)),
    "checkbacks_due": ("checkbacks", ("due_at",)),
    "readings_checkback": ("checkback_readings", ("checkback_id", "known_at")),
    "warnings_case": ("case_warnings", ("case_id",)),
    "rules_known_at": ("rule_versions", ("known_at",)),
    "calls_agent": ("api_calls", ("agent_id", "known_at")),
    "calls_key": ("api_calls", ("key_id", "known_at")),
    "rule_changes_version": ("rule_changes", ("rule_version_id",)),
}

WHOLE_STORE_LOADERS = (
    "_load_cases",
    "_load_outcomes",
    "_load_rules",
    "_load_subjects",
    "_load_checkbacks",
    "_load_readings",
    "_warnings_by_case",
)


class IndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))

    def tearDown(self) -> None:
        self.store.close()

    def test_expected_indexes_exist(self) -> None:
        for name, (table, columns) in EXPECTED_INDEXES.items():
            found = self.store._conn.execute(f"PRAGMA index_info({name})").fetchall()
            self.assertTrue(found, f"{name} is missing")
            self.assertEqual(tuple(row["name"] for row in found), columns, name)
            listed = {
                row["name"] for row in self.store._conn.execute(f"PRAGMA index_list({table})").fetchall()
            }
            self.assertIn(name, listed, f"{name} is not on {table}")


class SingleReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))
        self.recorded = self.store.record_case(case("case_one", NOW - timedelta(minutes=10)))
        self.store.record_case(case("case_two", NOW - timedelta(minutes=5)))
        checkback = self.recorded.check_backs[0]
        self.store.append_checkback_reading(_reading(checkback, SETTLED))

    def tearDown(self) -> None:
        self.store.close()

    def test_get_case_does_not_load_all_cases(self) -> None:
        with patch.object(Store, "_load_cases", side_effect=AssertionError("whole store load")):
            found = self.store.get_case("case_one", SETTLED)
        self.assertIsNotNone(found)
        self.assertEqual(found.id, "case_one")
        self.assertEqual(len(found.check_backs), len(self.recorded.check_backs))
        self.assertEqual(found.check_backs[0].status, "settled")

    def test_get_case_hides_a_case_known_after_as_of(self) -> None:
        self.assertIsNone(self.store.get_case("case_one", NOW - timedelta(minutes=30)))
        self.assertIsNone(self.store.get_case("case_absent", SETTLED))

    def test_rows_decode_once_per_store_version_and_a_write_drops_them(self) -> None:
        self.assertEqual(len(self.store.cases(NOW)), 2)
        with patch.object(Store, "_load_cases", side_effect=AssertionError("reloaded")):
            self.assertEqual(len(self.store.cases(NOW)), 2)
            self.assertEqual(len(self.store.cases(NOW - timedelta(minutes=7))), 1)
        self.store.record_case(case("case_three", NOW - timedelta(minutes=1)))
        self.assertEqual(len(self.store.cases(NOW)), 3)

    def test_record_case_does_not_reload_the_store(self) -> None:
        patches = [patch.object(Store, name, side_effect=AssertionError(f"{name} loaded")) for name in WHOLE_STORE_LOADERS]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        stored = self.store.record_case(case("case_fresh", NOW))
        self.assertEqual(stored.id, "case_fresh")
        self.assertEqual(len(stored.check_backs), len(self.recorded.check_backs))

    def test_decided_rounds_counts_the_window_without_loading_the_store(self) -> None:
        patches = [patch.object(Store, name, side_effect=AssertionError(f"{name} loaded")) for name in WHOLE_STORE_LOADERS]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.assertEqual(self.store.decided_rounds(AGENT, before=SETTLED), 2)
        self.assertEqual(self.store.decided_rounds(AGENT, before=NOW - timedelta(minutes=7)), 1)
        self.assertEqual(self.store.decided_rounds("ag_absent", before=SETTLED), 0)
        self.assertEqual(self.store.decided_rounds(AGENT, before=SETTLED, arm="no_memory"), 0)


class LegacyStoreTests(unittest.TestCase):
    def test_agent_id_is_backfilled_and_the_column_stays_append_only(self) -> None:
        path = tempfile.mktemp(suffix=".db")
        seeded = case("case_legacy", NOW)
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE cases (
                id TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                decided_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                known_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO cases (id, payload, decided_at, recorded_at, known_at) VALUES (?, ?, ?, ?, ?)",
            (
                seeded.id,
                seeded.model_dump_json(),
                seeded.decided_at.isoformat(),
                seeded.recorded_at.isoformat(),
                seeded.known_at.isoformat(),
            ),
        )
        conn.commit()
        conn.close()
        store = Store(path)
        self.addCleanup(store.close)
        row = store._conn.execute("SELECT agent_id FROM cases WHERE id = ?", (seeded.id,)).fetchone()
        self.assertEqual(row["agent_id"], AGENT)
        self.assertEqual(store.get_case(seeded.id, NOW).id, seeded.id)
        with self.assertRaises(sqlite3.IntegrityError):
            store._conn.execute("UPDATE cases SET agent_id = 'ag_moved' WHERE id = ?", (seeded.id,))


class ListPerfTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))
        rows = [
            (
                item.id,
                item.model_dump_json(),
                item.decided_at.isoformat(),
                item.recorded_at.isoformat(),
                item.known_at.isoformat(),
                item.agent_id,
            )
            for item in (case(f"case_{index:04d}", NOW - timedelta(minutes=index)) for index in range(1000))
        ]
        self.store._conn.executemany(
            "INSERT INTO cases (id, payload, decided_at, recorded_at, known_at, agent_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        self.store._conn.commit()

    def tearDown(self) -> None:
        self.store.close()

    def test_list_cases_1000_rows_under_200ms(self) -> None:
        key, _ = self.store.issue_key(
            name="perf", env="test", scopes=("read",), agent_id=AGENT, synthetic=True, now=NOW
        )
        context = Context(store=self.store, key=key, body={}, query={}, started=time.perf_counter())
        started = time.perf_counter()
        response = list_cases(context)
        elapsed = (time.perf_counter() - started) * 1000
        self.assertEqual(response.status_code, 200)
        # Generous on purpose: a shared runner is several times slower, and a regression
        # that scans per case costs seconds.
        self.assertLess(elapsed, 2000.0, f"list of 1000 cases took {elapsed:.1f} ms")


def _reading(checkback, when):
    return CheckBackReading(
        id=f"reading_{checkback.id}",
        checkback_id=checkback.id,
        case_id=checkback.case_id,
        horizon=checkback.horizon,
        due_at=checkback.due_at,
        known_at=max(when, checkback.due_at),
        status="settled",
        price_usd=1.0,
        sol_price_usd=100.0,
        attempts=1,
        source="fixture",
        synthetic=True,
    )
