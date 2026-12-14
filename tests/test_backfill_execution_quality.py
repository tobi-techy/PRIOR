"""The backfill script walks the store for fills whose price it can still read.

Fixtures only: the store is scratch, and no pass here builds a price client.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from prior.core.models import Execution, ExecutionQuality, Fill
from prior.services.bootstrap import open_store
from scripts.backfill_execution_quality import main, pending
from tests.prior_factory import case

AT = datetime(2026, 12, 1, 12, 0, 30, tzinfo=timezone.utc)


def measured(case_id: str, *, version: int = 1, status: str = "measured") -> ExecutionQuality:
    return ExecutionQuality(
        case_id=case_id,
        execution_version=version,
        version=1,
        status=status,
        known_at=AT,
        reference_price=0.001 if status == "measured" else None,
        fill_price=0.0011,
        slippage_bps=1000.0 if status == "measured" else None,
        reason=None if status == "measured" else "coingecko has no minute candle for the fill minute",
    )


class PendingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = open_store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)
        self.store.record_case(case("case_backfill", AT))
        self.store.record_execution(
            Execution(
                case_id="case_backfill",
                version=1,
                status="filled",
                fills=(Fill(qty=100.0, price=0.0011, at=AT),),
                fill_price=0.0011,
                known_at=AT,
                synthetic=True,
            )
        )
        self.case = self.store.get_case("case_backfill", AT)

    def test_a_fill_with_no_measurement_is_waiting(self) -> None:
        self.assertTrue(pending(self.store, self.case))

    def test_a_measured_fill_is_done(self) -> None:
        self.store.record_execution_quality(measured("case_backfill"))
        self.assertFalse(pending(self.store, self.store.get_case("case_backfill", AT)))

    def test_a_missing_candle_is_read_again_on_the_next_pass(self) -> None:
        self.store.record_execution_quality(measured("case_backfill", status="not_measured"))
        self.assertTrue(pending(self.store, self.store.get_case("case_backfill", AT)))

    def test_a_measurement_of_an_older_execution_is_read_again(self) -> None:
        self.store.record_execution_quality(measured("case_backfill", version=1))
        self.store.record_execution(
            Execution(
                case_id="case_backfill",
                version=2,
                status="filled",
                fills=(Fill(qty=100.0, price=0.0012, at=AT),),
                fill_price=0.0012,
                known_at=AT,
                synthetic=True,
            )
        )
        self.assertTrue(pending(self.store, self.store.get_case("case_backfill", AT)))

    def test_a_case_with_no_execution_is_not_waiting(self) -> None:
        self.store.record_case(case("case_bare", AT))
        self.assertFalse(pending(self.store, self.store.get_case("case_bare", AT)))


class CliTest(unittest.TestCase):
    def test_no_key_means_nothing_is_written(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "prior.db"
            store = open_store(path)
            store.record_case(case("case_backfill", AT))
            store.close()
            with mock.patch.dict(os.environ, {"COINGECKO_API_KEY": ""}):
                self.assertEqual(main(["--db", str(path), "--dry-run"]), 2)
