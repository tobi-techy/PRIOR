"""Liveness counts straight from the tables: same numbers as a full read, at a flat price.

`/health` is what fly-proxy polls, so it must not decode the store and decorate every case the
way `Store.cases()` does: on the 3,742-case production store that read took longer than the
health-check timeout and the machine dropped out of rotation.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import timedelta
from unittest.mock import patch

from prior.api.routes.common import Context
from prior.api.routes.health import get_health
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, outcome, utc

NOW = utc(2026, 12, 1, 12)


def _context(store: Store) -> Context:
    return Context(store=store, key=None, body={}, query={}, started=time.perf_counter())


def _health(store: Store) -> tuple[int, dict]:
    response = get_health(_context(store))
    return response.status_code, json.loads(response.body)


def _full_read(store: Store, as_of) -> tuple[int, int]:
    """The count the decorated store gives, which `case_totals` has to reproduce."""
    cases = store.cases(as_of)
    latest: dict[str, object] = {}
    for item in store.outcomes(as_of):
        held = latest.get(item.case_id)
        if held is None or item.version > held.version:
            latest[item.case_id] = item
    known = {item.id for item in cases}
    settled = sum(
        1 for case_id, item in latest.items() if case_id in known and item.status == "settled"
    )
    return len(cases), settled


class CaseTotalsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))

    def tearDown(self) -> None:
        self.store.close()

    def test_totals_match_the_decorated_store_at_every_cutoff(self) -> None:
        self.store.record_case(case("case_a", NOW - timedelta(days=3)))
        self.store.record_case(case("case_b", NOW - timedelta(days=3)))
        self.store.record_outcome(outcome("case_a", NOW - timedelta(days=2)))
        self.store.record_outcome(
            outcome("case_b", NOW - timedelta(days=2)).model_copy(
                update={"status": "partially_settled"}
            )
        )
        self.store.record_outcome(
            outcome("case_b", NOW - timedelta(hours=1), version=2)
        )

        for as_of in (NOW, NOW - timedelta(days=4), NOW - timedelta(days=2, hours=12)):
            self.assertEqual(self.store.case_totals(as_of), _full_read(self.store, as_of), as_of)

    def test_an_outcome_known_after_the_cutoff_does_not_settle_the_case(self) -> None:
        self.store.record_case(case("case_a", NOW - timedelta(days=3)))
        self.store.record_outcome(outcome("case_a", NOW, version=1))

        self.assertEqual(self.store.case_totals(NOW - timedelta(hours=1)), (1, 0))
        self.assertEqual(self.store.case_totals(NOW), (1, 1))

    def test_a_case_known_after_the_cutoff_is_not_counted(self) -> None:
        self.store.record_case(case("case_a", NOW))

        self.assertEqual(self.store.case_totals(NOW - timedelta(seconds=1)), (0, 0))
        self.assertEqual(self.store.case_totals(NOW), (1, 0))


class HealthCostTest(unittest.TestCase):
    CASES = 10_000
    CEILING_MS = 100.0
    """Two indexed counts. The decorated read this replaced ran into seconds at this size."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.store = Store(tempfile.mktemp(suffix=".db"))
        rows = []
        outcomes = []
        for index in range(cls.CASES):
            seeded = case(f"case_{index:05d}", NOW - timedelta(minutes=index))
            rows.append(
                (
                    seeded.id,
                    seeded.model_dump_json(),
                    seeded.decided_at.isoformat(),
                    seeded.recorded_at.isoformat(),
                    seeded.known_at.isoformat(),
                    seeded.agent_id,
                )
            )
            if index % 2 == 0:
                settled = outcome(seeded.id, NOW - timedelta(minutes=index), version=1)
                outcomes.append(
                    (
                        seeded.id,
                        1,
                        settled.model_dump_json(),
                        settled.settled_at.isoformat(),
                        NOW.isoformat(),
                    )
                )
        cls.store._conn.executemany(
            "INSERT INTO cases (id, payload, decided_at, recorded_at, known_at, agent_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        cls.store._conn.executemany(
            "INSERT INTO outcomes (case_id, version, payload, settled_at, known_at)"
            " VALUES (?, ?, ?, ?, ?)",
            outcomes,
        )
        cls.store._conn.commit()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.store.close()

    def test_health_never_materialises_the_cases(self) -> None:
        with patch.object(Store, "cases", side_effect=AssertionError("health read every case")):
            status, body = _health(self.store)
        self.assertEqual(status, 200)
        self.assertEqual(body["cases_recorded"], self.CASES)
        self.assertEqual(body["cases_settled"], self.CASES // 2)

    def test_health_stays_under_the_ceiling_at_ten_thousand_cases(self) -> None:
        _health(self.store)
        started = time.perf_counter()
        status, body = _health(self.store)
        elapsed = time.perf_counter() - started
        self.assertEqual(status, 200)
        self.assertEqual(body["cases_recorded"], self.CASES)
        self.assertLess(elapsed, self.CEILING_MS / 1000, f"health took {elapsed * 1000:.0f} ms")
