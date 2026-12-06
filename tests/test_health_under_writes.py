"""Health under a write load: the counts ride the worker's snapshot, not the case rows.

The demo shows `/health` on a screen while guests write cases, so a read that decodes every
case and outcome parks the endpoint behind the writer. `cases_recorded` and `cases_settled`
come from the row the worker writes on each pass, and a writer on its own connection cannot
delay the answer.
"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from prior.api.routes.common import Context
from prior.api.routes.health import get_health
from prior.core.models import Agent, Outcome
from prior.services.worker import Stages, run_once
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, outcome, utc

NOW = utc(2026, 12, 1, 12)
BUDGET_SECONDS = 0.1
SEEDED_CASES = 2000


def _decoded_counts(store: Store, now: datetime) -> tuple[int, int]:
    """What health counted before the worker kept the number: every visible row, decoded."""
    cases = store.cases(now)
    latest: dict[str, Outcome] = {}
    for held in store.outcomes(now):
        seen = latest.get(held.case_id)
        if seen is None or held.version > seen.version:
            latest[held.case_id] = held
    known = {item.id for item in cases}
    settled = sum(1 for case_id, held in latest.items() if case_id in known and held.status == "settled")
    return len(cases), settled


class HealthUnderWritesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "health.db"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.other = Store(self.path)
        self.addCleanup(self.other.close)
        key, _ = self.store.issue_key(
            name="health",
            env="test",
            scopes=("read",),
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        self.ctx = Context(store=self.store, key=key, body={}, query={}, started=time.perf_counter())

    def _seed(self, count: int) -> None:
        self.store.record_agent(Agent(id=AGENT, name="Prior demo", created_at=NOW - timedelta(days=1)))
        with self.store.batch():
            for index in range(count):
                self.store.record_case(case(f"case_{index:05d}", NOW - timedelta(seconds=index)))

    def _pass(self, at: datetime | None = None) -> None:
        run_once(self.store, now=at or NOW, stages=Stages())

    def _health(self) -> dict[str, Any]:
        return json.loads(get_health(self.ctx).body)

    def test_health_answers_while_a_writer_holds_the_store(self) -> None:
        self._seed(SEEDED_CASES)
        self._pass()
        stop = threading.Event()
        written: list[str] = []

        def write() -> None:
            index = 0
            while not stop.is_set():
                self.other.record_case(case(f"burst_{index:05d}", NOW))
                written.append(f"burst_{index:05d}")
                index += 1

        writer = threading.Thread(target=write, name="writer", daemon=True)
        writer.start()
        self.addCleanup(stop.set)
        self.addCleanup(writer.join, 5)
        timings: list[float] = []
        try:
            time.sleep(0.05)
            for _ in range(50):
                started = time.perf_counter()
                payload = self._health()
                timings.append(time.perf_counter() - started)
                self.assertEqual(payload["status"], "ok")
                self.assertEqual(payload["cases_recorded"], SEEDED_CASES)
        finally:
            stop.set()
            writer.join(timeout=5)
        self.assertGreater(len(written), 0, "the writer never wrote while health was timed")
        self.assertLess(
            max(timings),
            BUDGET_SECONDS,
            f"slowest health call took {max(timings) * 1000:.1f} ms over {len(written)} writes",
        )

    def test_health_reports_the_counts_the_worker_last_took(self) -> None:
        self._seed(3)
        self._pass()
        self.assertEqual(self._health()["cases_recorded"], 3)
        self.store.record_case(case("case_late", NOW))
        self.assertEqual(self._health()["cases_recorded"], 3)
        self._pass(NOW + timedelta(seconds=1))
        self.assertEqual(self._health()["cases_recorded"], 4)

    def test_a_store_no_worker_has_counted_reads_the_same_numbers(self) -> None:
        self._seed(2)
        self.store.record_outcome(outcome("case_00000", NOW))
        self.assertIsNone(self.store.counts())
        payload = self._health()
        counted = (payload["cases_recorded"], payload["cases_settled"])
        self.assertEqual(counted, (2, 1))
        self.assertEqual(counted, _decoded_counts(self.store, datetime.now(timezone.utc)))

    def test_the_sql_count_matches_the_decoded_one(self) -> None:
        self._seed(4)
        self.store.record_outcome(outcome("case_00000", NOW))
        self.store.record_outcome(outcome("case_00001", NOW, version=1))
        self.store.record_outcome(outcome("case_00001", NOW + timedelta(minutes=1), version=2))
        self.store.record_outcome(
            outcome("case_00002", NOW, version=1).model_copy(update={"status": "partially_settled"})
        )
        self.assertEqual(self.store.case_counts(NOW + timedelta(hours=1)), _decoded_counts(self.store, NOW + timedelta(hours=1)))
        self.assertEqual(self.store.case_counts(NOW), _decoded_counts(self.store, NOW))
    