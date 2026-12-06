"""One transaction for many writes, and a reader that never queues behind it.

A clone writes thousands of rows; on a volume that charges a flush per commit, one commit per
row is what made a sandbox take minutes. These pin the transaction, its rollback, and the
journal mode that lets `/health` read while a writer holds the store.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from prior.store.sqlite import Store
from tests.prior_factory import case, utc

NOW = utc(2026, 12, 1, 12)


class BatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "batch.db"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.other = Store(self.path)
        self.addCleanup(self.other.close)

    def test_a_batch_pays_one_commit(self) -> None:
        before = self.store._writes
        with self.store.batch():
            for index in range(50):
                self.store.record_case(case(f"case_{index:03d}", NOW))
        self.assertEqual(self.store._writes - before, 1)
        self.assertEqual(self.store.case_counts(NOW), (50, 0))

    def test_a_nested_batch_commits_once_at_the_edge(self) -> None:
        before = self.store._writes
        with self.store.batch():
            with self.store.batch():
                self.store.record_case(case("case_inner", NOW))
            self.assertEqual(self.store._writes - before, 0)
        self.assertEqual(self.store._writes - before, 1)
        self.assertEqual(self.store.case_counts(NOW), (1, 0))

    def test_a_failed_batch_leaves_nothing_behind(self) -> None:
        with self.assertRaises(RuntimeError):
            with self.store.batch():
                self.store.record_case(case("case_dropped", NOW))
                raise RuntimeError("half a clone")
        self.assertEqual(self.store.case_counts(NOW), (0, 0))
        self.store.record_case(case("case_kept", NOW))
        self.assertEqual(self.store.case_counts(NOW), (1, 0))

    def test_a_reader_answers_inside_a_writers_batch(self) -> None:
        with self.store.batch():
            self.store.record_case(case("case_in_flight", NOW))
            self.assertEqual(self.other.case_counts(NOW), (0, 0))
        self.assertEqual(self.other.case_counts(NOW), (1, 0))

    def test_a_file_store_keeps_a_write_ahead_log(self) -> None:
        mode = self.store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(str(mode).lower(), "wal")

    def test_a_memory_store_still_opens(self) -> None:
        held = Store(":memory:")
        self.addCleanup(held.close)
        held.record_case(case("case_memory", NOW))
        self.assertEqual(held.case_counts(NOW), (1, 0))
