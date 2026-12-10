"""Cases list: newest first, server-side search, slim rows, keyset pages.

Ties break on id ascending, so a page boundary never depends on row order the store
could return differently.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import timedelta

from prior.api.routes.cases import list_cases
from prior.api.routes.common import Context
from prior.core.errors import PriorError
from prior.core.models import Attribution, Execution, Outcome, Size
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, utc

NOW = utc(2026, 12, 1, 12)


def _context(store: Store, query: dict | None = None) -> Context:
    key, _ = store.issue_key(
        name="cases list",
        env="test",
        scopes=("read", "record", "admin"),
        agent_id=AGENT,
        synthetic=True,
        now=NOW,
    )
    return Context(store=store, key=key, body={}, query=query or {}, started=time.perf_counter())


def _get(store: Store, **query: str) -> tuple[int, dict]:
    response = list_cases(_context(store, query))
    return response.status_code, json.loads(response.body)


class CasesListTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))

    def tearDown(self) -> None:
        self.store.close()

    def _case(self, case_id: str, minutes_ago: int, **kwargs) -> None:
        self.store.record_case(case(case_id, NOW - timedelta(minutes=minutes_ago), **kwargs))

    def _settled(self, case_id: str, minutes_ago: int, **kwargs) -> None:
        recorded = self.store.record_case(case(case_id, NOW - timedelta(minutes=minutes_ago), **kwargs))
        self.store.record_outcome(
            Outcome(
                case_id=recorded.id,
                version=1,
                settled_at=NOW,
                settled_by="manual",
                label="win",
                known_at=NOW,
                synthetic=True,
            )
        )

    def test_default_sort_is_newest_first(self) -> None:
        self._case("case_old", 300)
        self._case("case_mid", 120)
        self._case("case_new", 30)
        _, body = _get(self.store)
        self.assertEqual([item["id"] for item in body["items"]], ["case_new", "case_mid", "case_old"])

    def test_sort_asc_and_pnl_and_excess_orders_with_nulls_last(self) -> None:
        for case_id, minutes, pnl, excess in (
            ("case_old", 300, 12.0, 0.5),
            ("case_new", 30, -3.0, None),
            ("case_pending", 60, None, -1.2),
        ):
            recorded = self.store.record_case(case(case_id, NOW - timedelta(minutes=minutes)))
            attribution = None if excess is None else Attribution(excess_return_pct=excess)
            self.store.record_outcome(
                Outcome(
                    case_id=recorded.id,
                    version=2,
                    settled_at=NOW,
                    settled_by="manual",
                    label="win" if (pnl or 0) >= 0 else "loss",
                    pnl_usd=pnl,
                    known_at=NOW,
                    synthetic=True,
                    attribution=attribution,
                )
            )

        _, asc = _get(self.store, sort="decided_at_asc")
        self.assertEqual([item["id"] for item in asc["items"]], ["case_old", "case_pending", "case_new"])

        _, pnl_desc = _get(self.store, sort="pnl_desc")
        self.assertEqual([item["id"] for item in pnl_desc["items"]], ["case_old", "case_new", "case_pending"])

        _, pnl_asc = _get(self.store, sort="pnl_asc")
        self.assertEqual([item["id"] for item in pnl_asc["items"]], ["case_new", "case_old", "case_pending"])

        _, excess_desc = _get(self.store, sort="excess_desc")
        self.assertEqual([item["id"] for item in excess_desc["items"]], ["case_old", "case_pending", "case_new"])

        _, excess_asc = _get(self.store, sort="excess_asc")
        self.assertEqual([item["id"] for item in excess_asc["items"]], ["case_pending", "case_old", "case_new"])

    def test_q_matches_symbol_with_and_without_dollar_and_case_id(self) -> None:
        self._case("case_symbol", 10)
        self._case("case_other", 20)
        self.assertEqual([item["id"] for item in _get(self.store, q="fixture")[1]["items"]], ["case_symbol", "case_other"])

        recorded = self.store.record_case(
            case("case_mint_match", NOW - timedelta(minutes=5)).model_copy(
                update={"instrument": case("x", NOW).instrument.model_copy(update={"mint": "zerebro_mint"})}
            )
        )
        self.assertEqual(recorded.id, "case_mint_match")
        self.assertEqual([item["id"] for item in _get(self.store, q="$ZEREBRO")[1]["items"]], ["case_mint_match"])
        self.assertEqual([item["id"] for item in _get(self.store, q="case_other")[1]["items"]], ["case_other"])

        too_long = "x" * 101
        with self.assertRaises(PriorError) as raised:
            _get(self.store, q=too_long)
        self.assertEqual(raised.exception.field, "q")

    def test_q_respects_as_of(self) -> None:
        self.store.record_case(case("case_late", NOW + timedelta(minutes=5)))
        _, body = _get(self.store, q="case_late", as_of=NOW.isoformat())
        self.assertEqual(body["items"], [])
        _, after = _get(self.store, q="case_late", as_of=(NOW + timedelta(minutes=10)).isoformat())
        self.assertEqual([item["id"] for item in after["items"]], ["case_late"])

    def test_keyset_cursor_pages_without_gaps_or_repeats(self) -> None:
        for index in range(5):
            self._case(f"case_{index}", 60 - index * 10)
        seen: list[str] = []
        cursor = None
        pages = 0
        while True:
            query = {"limit": "2"}
            if cursor:
                query["cursor"] = cursor
            _, body = _get(self.store, **query)
            self.assertEqual(body["total"], 5)
            seen.extend(item["id"] for item in body["items"])
            pages += 1
            cursor = body["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(pages, 3)
        self.assertEqual(sorted(seen), [f"case_{index}" for index in range(5)])
        self.assertEqual(len(seen), len(set(seen)))

    def test_cursor_stays_valid_after_a_new_case_is_recorded(self) -> None:
        for index in range(4):
            self._case(f"case_{index}", 60 - index * 10)
        _, first = _get(self.store, limit="2")
        self.assertEqual([item["id"] for item in first["items"]], ["case_3", "case_2"])

        self._case("case_newer", 1)
        _, second = _get(self.store, limit="2", cursor=first["next_cursor"])
        self.assertEqual([item["id"] for item in second["items"]], ["case_1", "case_0"])
        self.assertIsNone(second["next_cursor"])

    def test_fields_summary_shape_matches_spec(self) -> None:
        self._settled("case_summary", 10)
        _, body = _get(self.store, fields="summary")
        row = body["items"][0]
        self.assertEqual(
            set(row),
            {
                "id",
                "agent_id",
                "subject_id",
                "env",
                "kind",
                "action",
                "instrument",
                "decided_at",
                "size",
                "warnings",
                "synthetic",
                "outcome",
                "execution",
            },
        )
        self.assertIsNone(row["execution"])
        self.assertEqual(set(row["instrument"]), {"chain", "mint", "symbol", "market_id", "venue"})
        self.assertEqual(
            set(row["outcome"]),
            {
                "status",
                "label",
                "pnl_usd",
                "pnl_pct",
                "counterfactual_pnl_usd",
                "settled_at",
                "settled_by",
                "disputed",
                "excess_return_pct",
                "benchmark_return_pct",
            },
        )

        _, full = _get(self.store)
        self.assertIn("snapshot", full["items"][0])
        self.assertGreater(len(json.dumps(full["items"][0])), len(json.dumps(row)) * 3)

    def test_total_counts_matching_rows(self) -> None:
        for index in range(4):
            self._case(f"case_{index}", 60 - index * 10)
        self._case("case_skip", 5, action="skip")
        _, body = _get(self.store, limit="2")
        self.assertEqual(len(body["items"]), 2)
        self.assertEqual(body["total"], 5)
        _, filtered = _get(self.store, action="skip")
        self.assertEqual(filtered["total"], 1)

    def test_invalid_sort_is_400_invalid_request_with_field_sort(self) -> None:
        with self.assertRaises(PriorError) as raised:
            _get(self.store, sort="pnl_sideways")
        self.assertEqual(raised.exception.type, "invalid_request")
        self.assertEqual(raised.exception.field, "sort")

    def test_cases_sort_rejects_unknown_field(self) -> None:
        for value in ("", "pnl", "decided_at", "decided_at_desc,id_desc", "pnl_desc;drop"):
            if value:
                with self.assertRaises(PriorError) as raised:
                    _get(self.store, sort=value)
                self.assertEqual(raised.exception.type, "invalid_request")
                self.assertEqual(raised.exception.field, "sort")
        _, body = _get(self.store, sort="decided_at_asc")
        self.assertEqual(body["items"], [])

    def test_cases_summary_fields_projection(self) -> None:
        self._settled("case_slim", 10)
        _, slim = _get(self.store, fields="summary")
        _, full = _get(self.store)
        self.assertLess(len(json.dumps(slim["items"][0])), 1000)
        self.assertAlmostEqual(
            len(json.dumps(slim["items"][0])) / len(json.dumps(full["items"][0])),
            0.6 / 4.3,
            delta=0.2,
        )
        with self.assertRaises(PriorError) as raised:
            _get(self.store, fields="everything")
        self.assertEqual(raised.exception.field, "fields")

    def test_cases_total_matches_filtered_set(self) -> None:
        for index in range(6):
            self._case(f"case_{index}", 60 - index * 5)
        self._case("case_skip", 100, action="skip")
        _, body = _get(self.store, limit="2", action="buy")
        self.assertEqual(len(body["items"]), 2)
        self.assertEqual(body["total"], 6)
        _, narrow = _get(self.store, q="case_skip")
        self.assertEqual(narrow["total"], 1)
        self.assertEqual(len(narrow["items"]), 1)

    def test_cases_keyset_paging_is_stable(self) -> None:
        for index in range(4):
            for suffix in ("a", "b"):
                self.store.record_case(
                    case(f"case_{index}{suffix}", NOW - timedelta(minutes=30 * (index + 1)))
                )
        seen: list[str] = []
        cursor = None
        for _ in range(4):
            query = {"limit": "2", "sort": "decided_at_desc"}
            if cursor:
                query["cursor"] = cursor
            _, body = _get(self.store, **query)
            seen.extend(item["id"] for item in body["items"])
            cursor = body["next_cursor"]
        self.assertIsNone(cursor)
        self.assertEqual(len(seen), 8)
        self.assertEqual(len(set(seen)), 8)
        self.assertEqual(seen, ["case_0a", "case_0b", "case_1a", "case_1b", "case_2a", "case_2b", "case_3a", "case_3b"])

    def test_cases_default_response_unchanged(self) -> None:
        self._settled("case_plain", 10)
        _, body = _get(self.store)
        self.assertEqual(set(body), {"items", "next_cursor", "total", "trace_id"})
        row = body["items"][0]
        self.assertIn("snapshot", row)
        self.assertIn("recalled", row)
        self.assertIn("trace_id", row)
        self.assertIn("reasoning", row)
        self.assertEqual(row["id"], "case_plain")


if __name__ == "__main__":
    unittest.main()


class ExecutionFeesOnListRowTest(unittest.TestCase):
    """A page of cases must be priceable without reading each case: fees ride on the summary row."""

    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))
        self.addCleanup(self.store.close)

    def test_fees_and_slippage_are_on_the_summary_row(self) -> None:
        self.store.record_case(case("case_fees", NOW))
        self.store.record_execution(
            Execution(
                case_id="case_fees",
                version=1,
                status="filled",
                filled_pct=100.0,
                fees_usd=0.42,
                slippage_pct=1.5,
                known_at=NOW,
                synthetic=True,
            )
        )
        _, body = _get(self.store, fields="summary")
        execution = body["items"][0]["execution"]
        self.assertEqual(
            set(execution),
            {"status", "tx_sig", "explorer_url", "filled_pct", "fees_usd", "slippage_pct"},
        )
        self.assertAlmostEqual(execution["fees_usd"], 0.42)
        self.assertAlmostEqual(execution["slippage_pct"], 1.5)
