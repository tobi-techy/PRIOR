"""A commit is folded into the decoded rows rather than decoded over the whole corpus again.

`deploy/start.sh` runs the worker and the API over one file. Every write the API makes, and every
commit the worker makes, used to cost a full decode of every table — seconds of work on a large
store, on the request path. The tables a view reads are append-only, so a commit only ever adds
rows: reading past a high-water mark rebuilds the cache without the corpus.

A store's own commit counts the same way as another store's. Dropping the cache on every write
made a record-then-read request pay the corpus decode of 7,657 cases and 11,804 check-backs
(22.7s on the 8 Dec volume) where folding the one new case in costs 319ms.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from prior.core.models import CheckBackReading
from prior.store.sqlite import Store
from tests.prior_factory import case, utc

NOW = utc(2026, 12, 1, 12)


def _refuse() -> None:
    raise AssertionError("the full corpus was decoded again")


class IncrementalDecodeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self._dir.name) / "prior.db")
        self.reader = Store(self.path)
        self.writer = Store(self.path)

    def tearDown(self) -> None:
        self.reader.close()
        self.writer.close()
        self._dir.cleanup()

    def test_a_case_this_store_records_is_folded_in_without_decoding_the_corpus(self) -> None:
        self.reader.record_case(case("case_1", NOW - timedelta(minutes=3)))
        self.assertEqual([row.id for row in self.reader.cases(NOW)], ["case_1"])
        self.reader._load_cases = _refuse  # type: ignore[method-assign]
        self.reader.record_case(case("case_2", NOW - timedelta(minutes=2)))
        self.assertEqual(sorted(row.id for row in self.reader.cases(NOW)), ["case_1", "case_2"])

    def test_an_outside_case_is_folded_in_without_decoding_the_corpus(self) -> None:
        self.reader.record_case(case("case_1", NOW - timedelta(minutes=3)))
        self.assertEqual([row.id for row in self.reader.cases(NOW)], ["case_1"])
        decodes = self.reader.decodes
        self.reader._load_cases = _refuse  # type: ignore[method-assign]
        self.writer.record_case(case("case_2", NOW - timedelta(minutes=2)))
        self.assertEqual(sorted(row.id for row in self.reader.cases(NOW)), ["case_1", "case_2"])
        self.assertGreater(self.reader.decodes, decodes)

    def test_successive_commits_each_land_once(self) -> None:
        self.assertEqual(self.reader.cases(NOW), ())
        for index in range(1, 4):
            self.writer.record_case(case(f"case_{index}", NOW - timedelta(minutes=5 - index)))
            self.assertEqual(len(self.reader.cases(NOW)), index)

    def test_a_reading_from_another_store_is_folded_into_the_due_set(self) -> None:
        self.reader.record_case(case("case_1", NOW - timedelta(minutes=2)), horizons=("24h",))
        due_at = NOW + timedelta(hours=24)
        self.assertEqual(len(self.reader.due_checkbacks(due_at)), 1)
        item = self.reader.due_checkbacks(due_at)[0]
        self.writer.append_checkback_reading(
            CheckBackReading(
                id="cbr_1",
                checkback_id=item.id,
                case_id=item.case_id,
                horizon=item.horizon,
                due_at=item.due_at,
                status="settled",
                known_at=due_at + timedelta(minutes=1),
                attempts=1,
                price_usd=1.0,
                liquidity_usd=2.0,
                sol_price_usd=3.0,
                source="fixture",
            )
        )
        self.assertEqual(self.reader.due_checkbacks(due_at + timedelta(hours=1)), ())
        seen = self.reader.visible_at(due_at + timedelta(hours=1)).cases[0]
        self.assertEqual(seen.check_backs[0].status, "settled")
