"""A logged call is not a content change: the decode cache survives it."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta

from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, utc

NOW = utc(2026, 12, 1, 12)


class DecodeCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))

    def tearDown(self) -> None:
        self.store.close()

    def _log(self, count: int) -> None:
        for index in range(count):
            self.store.record_api_call(
                key_id="key_1",
                agent_id=AGENT,
                method="GET",
                path="/v1/rules",
                status=200,
                now=NOW + timedelta(seconds=index),
            )

    def test_a_case_recorded_between_two_reads_is_visible_on_the_second(self) -> None:
        self.store.record_case(case("case_1", NOW - timedelta(minutes=2)))
        self.assertEqual([row.id for row in self.store.cases(NOW)], ["case_1"])
        self.store.record_case(case("case_2", NOW - timedelta(minutes=1)))
        self.assertEqual(sorted(row.id for row in self.store.cases(NOW)), ["case_1", "case_2"])

    def test_twenty_logged_calls_do_not_decode_again(self) -> None:
        self.store.record_case(case("case_1", NOW - timedelta(minutes=2)))
        self.store.cases(NOW)
        decodes = self.store.decodes
        self.assertGreater(decodes, 0)
        self._log(20)
        self.store.cases(NOW)
        self.assertEqual(self.store.decodes, decodes)

    def test_a_logged_call_still_moves_the_store_version(self) -> None:
        self.store.record_case(case("case_1", NOW - timedelta(minutes=2)))
        version = self.store.writes
        self._log(1)
        self.assertEqual(self.store.writes, version + 1)
        audit = self.store.record_replay_audit(
            case_id="case_1", passed=True, replay_match=True, violations=0, known_at=NOW
        )
        self.assertEqual(audit.store_version, version + 1)
