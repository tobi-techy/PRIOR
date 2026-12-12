"""Check-backs joined with their case: one row per check-back, priced and judged server-side."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import timedelta

from prior.api.routes.checkbacks import list_checkbacks
from prior.api.routes.common import Context
from prior.core.models import CheckBackReading, Execution, Outcome, Recalled, RetrievedItem, Size
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, claimed, rule, utc

NOW = utc(2026, 12, 1, 12)
VISIBLE = NOW + timedelta(seconds=5)


def _recalled(when, retrieved=()) -> Recalled:
    return Recalled(trace_id="tr_fixture", cutoff=when, retrieved=retrieved, max_known_at=None)


def _get(store: Store, **query: str) -> dict:
    key, _ = store.issue_key(
        name="joined",
        env="test",
        scopes=("read", "admin"),
        agent_id=AGENT,
        synthetic=True,
        now=NOW,
    )
    ctx = Context(store=store, key=key, body={}, query=query, started=time.perf_counter())
    return json.loads(list_checkbacks(ctx).body)


def _case(store: Store, case_id: str, when, *, facts=None, action="buy", size=100.0, recalled=None):
    recorded = case(
        case_id,
        when,
        facts={"price_usd": 1.0, "sol_price_usd": 100.0} if facts is None else facts,
        action=action,
        recalled=recalled,
    )
    if size is not None:
        recorded = recorded.model_copy(update={"size": Size(quote_ccy="USD", quote_amount=size)})
    return store.record_case(recorded)


def _settle(store: Store, case_id: str, horizon: str, *, price: float, sol: float, at) -> None:
    found = next(item for item in store.case_checkbacks(case_id) if item.horizon == horizon)
    store.append_checkback_reading(
        CheckBackReading(
            id=f"rd_{case_id}_{horizon}",
            checkback_id=found.id,
            case_id=case_id,
            horizon=horizon,
            due_at=found.due_at,
            status="settled",
            known_at=max(at, found.due_at),
            attempts=1,
            price_usd=price,
            sol_price_usd=sol,
            source="fixture",
            synthetic=True,
        )
    )


class CheckbacksJoinedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))
        self.addCleanup(self.store.close)

    def _row(self, body: dict, horizon: str = "24h") -> dict:
        return next(item for item in body["items"] if item["horizon"] == horizon)

    def test_joined_row_shape_matches_spec(self) -> None:
        _case(self.store, "case_shape", NOW)
        body = _get(self.store, view="joined", as_of=VISIBLE.isoformat(), limit="4")
        self.assertEqual(set(body), {"items", "next_cursor", "trace_id"})
        row = self._row(body)
        self.assertEqual(
            set(row),
            {
                "id",
                "case_id",
                "horizon",
                "deciding",
                "status",
                "due_at",
                "known_at",
                "attempts",
                "error",
                "source",
                "next_retry_at",
                "case",
                "decided_by",
                "price",
                "sol",
                "token_move_pct",
                "sol_move_pct",
                "excess_pct",
                "outcome",
                "effect_usd",
                "pnl_usd",
                "fees_usd",
            },
        )
        self.assertEqual(
            set(row["case"]),
            {"action", "kind", "size_usd", "subject_id", "instrument", "decided_at", "seen_at", "execution_status"},
        )
        self.assertEqual(set(row["case"]["instrument"]), {"symbol", "venue", "chain"})
        self.assertEqual(set(row["price"]), {"at_decision", "at_check"})
        self.assertEqual(set(row["sol"]), {"at_decision", "at_check"})
        self.assertEqual(row["decided_by"], {"kind": "agent"})
        self.assertEqual(row["price"]["at_decision"], 1.0)
        self.assertEqual(row["sol"]["at_decision"], 100.0)
        self.assertEqual(row["case"]["execution_status"], "paper")
        self.assertEqual(row["case"]["size_usd"], 100.0)

    def test_moves_excess_and_effect_arithmetic(self) -> None:
        _case(self.store, "case_move", NOW)
        _settle(self.store, "case_move", "24h", price=1.10, sol=102.0, at=NOW + timedelta(days=1))
        body = _get(self.store, view="joined", as_of=(NOW + timedelta(days=2)).isoformat())
        row = self._row(body)
        self.assertAlmostEqual(row["token_move_pct"], 10.0)
        self.assertAlmostEqual(row["sol_move_pct"], 2.0)
        self.assertAlmostEqual(row["excess_pct"], 8.0)
        self.assertAlmostEqual(row["effect_usd"], 8.0)
        self.assertEqual(row["outcome"], "correct_take")
        self.assertEqual(row["status"], "settled")

    def test_skip_outcome_saved_when_token_underperforms_and_effect_positive(self) -> None:
        _case(self.store, "case_skip", NOW, action="skip")
        _settle(self.store, "case_skip", "24h", price=0.90, sol=100.0, at=NOW + timedelta(days=1))
        body = _get(self.store, view="joined", as_of=(NOW + timedelta(days=2)).isoformat())
        row = self._row(body)
        self.assertAlmostEqual(row["excess_pct"], -10.0)
        self.assertEqual(row["outcome"], "saved")
        self.assertAlmostEqual(row["effect_usd"], 10.0)

    def test_skip_outcome_missed_when_token_outruns_the_skip(self) -> None:
        _case(self.store, "case_skip_late", NOW, action="skip")
        _settle(self.store, "case_skip_late", "24h", price=1.05, sol=100.0, at=NOW + timedelta(days=1))
        body = _get(self.store, view="joined", as_of=(NOW + timedelta(days=2)).isoformat())
        row = self._row(body)
        self.assertEqual(row["outcome"], "missed")
        self.assertAlmostEqual(row["effect_usd"], -5.0)

    def test_pending_rows_have_null_outcome_and_effect(self) -> None:
        _case(self.store, "case_pending", NOW)
        body = _get(self.store, view="joined", as_of=VISIBLE.isoformat())
        rows = body["items"]
        self.assertEqual(len(rows), 4)
        for row in rows:
            self.assertEqual(row["status"], "pending")
            self.assertIsNone(row["outcome"])
            self.assertIsNone(row["effect_usd"])
            self.assertIsNone(row["price"]["at_check"])
            self.assertIsNone(row["token_move_pct"])
            self.assertIsNone(row["excess_pct"])

    def test_deciding_follows_settled_by_then_primary_horizon(self) -> None:
        _case(self.store, "case_deciding", NOW)
        body = _get(self.store, view="joined", as_of=VISIBLE.isoformat())
        self.assertEqual([row["horizon"] for row in body["items"] if row["deciding"]], ["24h"])

        self.store.record_outcome(
            Outcome(
                case_id="case_deciding",
                version=1,
                settled_at=NOW + timedelta(hours=6),
                settled_by="checkback:6h",
                label="win",
                known_at=NOW + timedelta(hours=6),
                synthetic=True,
                inputs=("case_deciding",),
            )
        )
        later = _get(self.store, view="joined", as_of=(NOW + timedelta(hours=7)).isoformat())
        self.assertEqual([row["horizon"] for row in later["items"] if row["deciding"]], ["6h"])

    def test_decided_by_rule_handle_resolves_from_recall(self) -> None:
        _case(self.store, "case_seed", NOW - timedelta(days=3))
        version = rule("rv_j", NOW - timedelta(days=1), ("case_seed",), handle="R-volume_usd-ge-73.2985")
        self.store.record_rule(version)
        recalled = _recalled(
            NOW,
            (RetrievedItem(type="rule", id="rv_j", known_at=NOW, matched=True, score=None),),
        )
        _case(self.store, "case_rule", NOW, recalled=recalled)
        body = _get(self.store, view="joined", as_of=VISIBLE.isoformat(), case_id="case_rule")
        row = self._row(body)
        self.assertEqual(row["decided_by"]["kind"], "rule")
        self.assertEqual(row["decided_by"]["handle"], "R-volume_usd-ge-73.2985")
        self.assertEqual(row["decided_by"]["rule_id"], "rv_j")
        self.assertEqual(row["decided_by"]["version_id"], "rv_j")

        _case(self.store, "case_agent", NOW, recalled=claimed("rv_missing", NOW))
        other = _get(self.store, view="joined", as_of=VISIBLE.isoformat(), case_id="case_agent")
        self.assertEqual(other["items"][0]["decided_by"], {"kind": "agent"})

    def test_overdue_filter_and_due_at_sort(self) -> None:
        _case(self.store, "case_early", NOW)
        _case(self.store, "case_late", NOW + timedelta(minutes=30))
        at = (NOW + timedelta(hours=2)).isoformat()
        body = _get(self.store, view="joined", as_of=at, overdue="true")
        self.assertEqual({row["case_id"] for row in body["items"]}, {"case_early", "case_late"})
        self.assertTrue(all(row["horizon"] == "1h" for row in body["items"]))
        dues = [row["due_at"] for row in body["items"]]
        self.assertEqual(dues, sorted(dues))

        ordered = _get(self.store, view="joined", as_of=at, sort="due_at_desc", limit="3")
        self.assertEqual([row["horizon"] for row in ordered["items"]], ["7d", "7d", "24h"])
        dues_desc = [row["due_at"] for row in ordered["items"]]
        self.assertEqual(dues_desc, sorted(dues_desc, reverse=True))

    def test_as_of_hides_later_readings(self) -> None:
        _case(self.store, "case_late_read", NOW)
        _settle(self.store, "case_late_read", "24h", price=1.10, sol=102.0, at=NOW + timedelta(days=1))
        early = _get(self.store, view="joined", as_of=VISIBLE.isoformat(), horizon="24h")
        self.assertEqual(early["items"][0]["status"], "pending")
        self.assertIsNone(early["items"][0]["outcome"])
        late = _get(self.store, view="joined", as_of=(NOW + timedelta(days=2)).isoformat(), horizon="24h")
        self.assertEqual(late["items"][0]["status"], "settled")
        self.assertEqual(late["items"][0]["outcome"], "correct_take")

    def test_unknown_view_and_sort_are_invalid_requests(self) -> None:
        from prior.core.errors import PriorError

        with self.assertRaises(PriorError) as raised:
            _get(self.store, view="flat")
        self.assertEqual(raised.exception.field, "view")
        with self.assertRaises(PriorError) as raised:
            _get(self.store, view="joined", sort="price_desc")
        self.assertEqual(raised.exception.field, "sort")


if __name__ == "__main__":
    unittest.main()


class CheckbackMoneyTest(unittest.TestCase):
    """The joined row carries the money a per-rule total needs: realised P&L and its fee."""

    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))
        self.addCleanup(self.store.close)

    def test_pending_row_reports_no_realised_money(self) -> None:
        _case(self.store, "case_pending", NOW)
        body = _get(self.store, view="joined", as_of=VISIBLE.isoformat())
        row = self._row(body)
        self.assertIsNone(row["pnl_usd"])
        self.assertIsNone(row["fees_usd"])

    def test_fee_from_the_execution_rides_on_the_row(self) -> None:
        _case(self.store, "case_fee", NOW)
        self.store.record_execution(
            Execution(
                case_id="case_fee",
                version=1,
                status="filled",
                fees_usd=0.31,
                known_at=NOW,
                synthetic=True,
            )
        )
        body = _get(self.store, view="joined", as_of=VISIBLE.isoformat())
        self.assertAlmostEqual(self._row(body)["fees_usd"], 0.31)

    def _row(self, body: dict, horizon: str = "24h") -> dict:
        return next(item for item in body["items"] if item["horizon"] == horizon)
