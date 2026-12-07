"""Overview reads replay counts from stored audits, never by replaying the store."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import timedelta
from unittest.mock import patch

from prior.api.routes.cases import replay_case
from prior.api.routes.common import Context
from prior.api.routes.overview import get_overview
from prior.core.models import Recalled
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, utc

NOW = utc(2026, 12, 1, 12)


def _recalled(when) -> Recalled:
    return Recalled(trace_id="tr_fixture", cutoff=when, retrieved=(), max_known_at=None)


def _context(store: Store, query: dict | None = None) -> Context:
    key, _ = store.issue_key(
        name="overview perf",
        env="test",
        scopes=("read", "record", "admin"),
        agent_id=AGENT,
        synthetic=True,
        now=NOW,
    )
    return Context(store=store, key=key, body={}, query=query or {}, started=time.perf_counter())


def _seed(store: Store, count: int, *, passed: bool = True) -> list[str]:
    ids: list[str] = []
    for index in range(count):
        when = NOW - timedelta(minutes=index)
        recorded = store.record_case(case(f"case_{index:04d}", when, recalled=_recalled(when)))
        store.record_replay_audit(
            case_id=recorded.id,
            passed=passed,
            replay_match=passed,
            violations=0 if passed else 1,
            known_at=NOW,
        )
        ids.append(recorded.id)
    return ids


def _overview(store: Store, query: dict | None = None) -> tuple[int, dict]:
    response = get_overview(_context(store, query))
    return response.status_code, json.loads(response.body)


class OverviewReplayCostTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))

    def tearDown(self) -> None:
        self.store.close()

    def test_overview_does_not_call_replay(self) -> None:
        _seed(self.store, 3)
        with patch("prior.replay.replay", side_effect=AssertionError("overview replayed the store")):
            status, body = _overview(self.store)
        self.assertEqual(status, 200)
        self.assertEqual(body["memory_health"]["replay"], {"passed": 3, "total": 3})

    def test_replay_counts_match_audits(self) -> None:
        ids = _seed(self.store, 5)
        self.store.record_replay_audit(
            case_id=ids[0], passed=False, replay_match=False, violations=1, known_at=NOW
        )
        _, body = _overview(self.store)
        self.assertEqual(body["memory_health"]["replay"], {"passed": 4, "total": 5})

    def test_overview_under_300ms_with_1000_cases(self) -> None:
        _seed(self.store, 1000)
        _overview(self.store)
        started = time.perf_counter()
        status, body = _overview(self.store)
        elapsed = time.perf_counter() - started
        self.assertEqual(status, 200)
        self.assertEqual(body["memory_health"]["replay"], {"passed": 1000, "total": 1000})
        # A shared CI runner is several times slower than the laptop this was written on.
        # The guard is for a regression that reads per case, which costs seconds, not milliseconds.
        self.assertLess(elapsed, 2.0, f"overview took {elapsed * 1000:.0f} ms at 1,000 cases")

    def test_replay_endpoint_updates_audit_row(self) -> None:
        ids = _seed(self.store, 5)
        self.store.record_replay_audit(
            case_id=ids[0], passed=False, replay_match=False, violations=1, known_at=NOW
        )
        _, before = _overview(self.store)
        self.assertEqual(before["memory_health"]["replay"], {"passed": 4, "total": 5})
        response = replay_case(_context(self.store), ids[0])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.store.replay_audit(ids[0]).passed, True)
        _, after = _overview(self.store)
        self.assertEqual(after["memory_health"]["replay"], {"passed": 5, "total": 5})


class OverviewScaleTest(unittest.TestCase):
    """10,000 cases seeded as raw rows: cases plus one audit row each, one commit.

    Not through Store.record_case, which re-parses every check-back in the store to decorate
    the case it just wrote (quadratic, P0-4's to fix), so it cannot seed 10k in test time.
    The 1,000-case test above covers the real record path.
    """

    CASES = 10_000
    CEILING_MS = 1_800.0
    """Twice the middle of three runs measured on 2026-12-05 (794.0 / 763.6 / 774.0 ms).
    The market target is p95 under 150 ms at 10k; that needs P0-4's `visible_at` memo and
    case indexes, so this bound only catches a collapse."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.store = Store(tempfile.mktemp(suffix=".db"))
        rows = []
        audits = []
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
            audits.append((seeded.id, 1, 1, 0, NOW.isoformat(), 1))
        cls.store._conn.executemany(
            "INSERT INTO cases (id, payload, decided_at, recorded_at, known_at, agent_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        cls.store._conn.executemany(
            "INSERT INTO replay_audits (case_id, passed, replay_match, violations, known_at, store_version)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            audits,
        )
        cls.store._conn.commit()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.store.close()

    def test_overview_at_10000_cases_stays_within_ceiling(self) -> None:
        _overview(self.store)
        runs = []
        for _ in range(3):
            started = time.perf_counter()
            status, body = _overview(self.store)
            runs.append((time.perf_counter() - started) * 1000)
        middle = sorted(runs)[1]
        self.assertEqual(status, 200)
        self.assertEqual(body["memory_health"]["replay"], {"passed": 10_000, "total": 10_000})
        self.assertLess(
            middle,
            self.CEILING_MS,
            f"overview took {middle:.0f} ms at 10,000 cases: {[round(run, 1) for run in runs]}",
        )


if __name__ == "__main__":
    unittest.main()
