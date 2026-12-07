"""Tool functions call the store. A proposal never becomes the current rule."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from prior.core.errors import PriorError
from prior.core.models import Attribution, Outcome
from prior.mcp import quota
from prior.mcp.server import handle
from prior.mcp.tools import (
    call_tool,
    prior_approve_rule,
    prior_check,
    prior_get_rule,
    prior_list_cases,
    prior_log,
    prior_propose_rule,
    prior_recall,
    prior_record_case,
    prior_reject_rule,
    prior_rules,
)
from prior.store import Store
from tests.prior_factory import AGENT, MINT, SYMBOL, case, rule, utc

T0 = utc(2026, 11, 1, 12, 0, 0)
SKIP = {"all": [{"fact": "top10_holders_pct", "op": ">", "value": 60}]}


class ToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "prior.db"
        self.store = Store(self.path)

    def tearDown(self) -> None:
        self.store.close()
        self.dir.cleanup()

    def test_record_and_list_use_the_store(self) -> None:
        stored = prior_record_case(self.store, _case_body("case_mcp"))
        self.assertEqual(stored.id, "case_mcp")
        self.assertIsNotNone(stored.recalled)
        self.assertEqual(stored.recalled.cutoff, stored.decided_at)
        listed = prior_list_cases(self.store, agent_id=AGENT, as_of=T0)
        self.assertEqual([item.id for item in listed.items], ["case_mcp"])
        self.assertEqual(prior_list_cases(self.store, agent_id=AGENT, as_of=T0 - timedelta(seconds=1)).items, [])
        self.assertEqual(prior_list_cases(self.store, agent_id="ag_other", as_of=T0).items, [])
        self.assertEqual(self.store.get_case("case_mcp", T0).id, "case_mcp")

    def test_record_rejects_a_caller_supplied_memory(self) -> None:
        body = _case_body("case_fake")
        body["recalled"] = {"trace_id": "tr_fake", "cutoff": T0.isoformat()}
        with self.assertRaises(PriorError) as raised:
            prior_record_case(self.store, body)
        self.assertEqual(raised.exception.field, "recalled")
        self.assertIsNone(self.store.get_case("case_fake", T0))

    def test_proposal_is_not_a_current_rule(self) -> None:
        prior_record_case(self.store, _case_body("case_ev"))
        proposed = prior_propose_rule(self.store, _proposal("R-mcp", ("case_ev",)))
        self.assertEqual(proposed.status, "proposed")
        looked = prior_get_rule(self.store, agent_id=AGENT, rule_id="R-mcp", as_of=T0 + timedelta(hours=2))
        self.assertIsNone(looked.current_id)
        self.assertEqual(looked.versions[0].status, "proposed")
        recalled = prior_recall(
            self.store,
            agent_id=AGENT,
            snapshot={"seen_at": (T0 + timedelta(hours=2)).isoformat(), "facts": {"top10_holders_pct": 80}},
            as_of=T0 + timedelta(hours=2),
        )
        self.assertEqual(recalled.decision_hint, "proceed")
        self.assertEqual([item.id for item in recalled.retrieved if item.type == "rule"], [])
        with self.assertRaises(PriorError) as raised:
            prior_get_rule(self.store, agent_id=AGENT, rule_id="R-mcp", as_of=T0)
        self.assertEqual(raised.exception.type, "not_found")

    def test_the_rule_id_from_prior_rules_opens_the_rule(self) -> None:
        prior_record_case(self.store, _case_body("case_ev"))
        visible = T0 + timedelta(hours=1)
        self.store.record_rule(
            rule("rv_123", visible, ("case_ev",), handle="R-123").model_copy(update={"rule_id": "rule_123"})
        )
        listed = prior_rules(self.store, agent_id=AGENT, as_of=visible + timedelta(hours=1))
        row = listed["items"][0]
        self.assertEqual((row["id"], row["rule_id"], row["handle"]), ("rv_123", "rule_123", "R-123"))
        looked = prior_get_rule(
            self.store,
            agent_id=AGENT,
            rule_id=row["rule_id"],
            as_of=visible + timedelta(hours=1),
        )
        self.assertEqual(looked.current_id, "rv_123")
        self.assertEqual([version.id for version in looked.versions], ["rv_123"])
        called = call_tool(
            self.store,
            "prior_get_rule",
            {"agent_id": AGENT, "rule_id": "rule_123", "as_of": (visible + timedelta(hours=1)).isoformat()},
        )
        self.assertEqual(called["current_id"], "rv_123")
        self.assertEqual([item["id"] for item in called["versions"]], ["rv_123"])

    def test_status_current_is_refused_and_writes_nothing(self) -> None:
        prior_record_case(self.store, _case_body("case_ev"))
        body = _proposal("R-nope", ("case_ev",))
        body["status"] = "current"
        with self.assertRaises(PriorError) as raised:
            prior_propose_rule(self.store, body)
        self.assertEqual(raised.exception.field, "status")
        self.assertEqual(self.store.memory_versions(T0 + timedelta(days=1)), ())
        self.assertEqual(_rule_change_count(self.path), 0)

    def test_proposal_does_not_replace_a_current_rule(self) -> None:
        prior_record_case(self.store, _case_body("case_ev"))
        current = rule("rv_current", T0 + timedelta(hours=1), ("case_ev",), handle="R-live")
        self.store.record_rule(current)
        prior_propose_rule(
            self.store,
            _proposal("R-live", ("case_ev",), version=2, rule_id="rv_current"),
        )
        looked = prior_get_rule(self.store, agent_id=AGENT, rule_id="R-live", as_of=T0 + timedelta(hours=2))
        self.assertEqual(looked.current_id, "rv_current")
        self.assertEqual([version.status for version in looked.versions], ["current", "proposed"])
        self.assertEqual(_rule_change_count(self.path), 0)
        recalled = prior_recall(
            self.store,
            agent_id=AGENT,
            snapshot={"seen_at": (T0 + timedelta(hours=2)).isoformat(), "facts": {"top10_holders_pct": 80}},
            as_of=T0 + timedelta(hours=2),
        )
        self.assertEqual(recalled.decision_hint, "skip")
        self.assertEqual([item.id for item in recalled.retrieved if item.type == "rule"], ["rv_current"])

    def test_missing_as_of_is_an_error_and_now_is_not_used(self) -> None:
        prior_record_case(self.store, _case_body("case_ev"))
        with patch("prior.mcp.tools.datetime") as clock:
            clock.now.side_effect = AssertionError("as_of must not default to now")
            with self.assertRaises(PriorError) as raised:
                prior_list_cases(self.store, agent_id=AGENT)
            self.assertEqual(raised.exception.field, "as_of")
            with self.assertRaises(PriorError) as recalled:
                prior_recall(
                    self.store,
                    agent_id=AGENT,
                    snapshot={"seen_at": T0.isoformat(), "facts": {}},
                )
            self.assertEqual(recalled.exception.field, "as_of")
            with self.assertRaises(PriorError) as looked:
                prior_get_rule(self.store, agent_id=AGENT, rule_id="R-1")
            self.assertEqual(looked.exception.field, "as_of")
            clock.now.assert_not_called()

    def test_future_known_rule_is_not_recalled(self) -> None:
        prior_record_case(self.store, _case_body("case_ev"))
        self.store.record_rule(rule("rv_equal", T0, ("case_ev",), handle="R-eq"))
        self.store.record_rule(rule("rv_future", T0 + timedelta(days=5), ("case_ev",), handle="R-future"))
        recalled = prior_recall(
            self.store,
            agent_id=AGENT,
            snapshot={"seen_at": T0.isoformat(), "facts": {"top10_holders_pct": 80}},
            as_of=T0,
        )
        ids = [item.id for item in recalled.retrieved if item.type == "rule"]
        self.assertEqual(ids, ["rv_equal"])
        self.assertTrue(all(item.known_at <= T0 for item in recalled.retrieved))
        undated = prior_recall(
            self.store,
            agent_id=AGENT,
            snapshot={
                "seen_at": T0.isoformat(),
                "facts": {"top10_holders_pct": {"value": 99, "known_at": None}},
            },
            as_of=T0,
        )
        self.assertEqual(undated.decision_hint, "proceed")
        self.assertFalse(undated.retrieved[0].matched)
        empty = prior_recall(
            self.store,
            agent_id=AGENT,
            snapshot={"seen_at": T0.isoformat(), "facts": {}},
            as_of=T0,
        )
        self.assertFalse(empty.retrieved[0].matched)

    def test_list_hides_a_future_case_and_a_future_outcome(self) -> None:
        prior_record_case(self.store, _case_body("case_ev"))
        self.store.record_case(case("case_later", T0 + timedelta(days=1)))
        self.store.record_outcome(
            Outcome(
                case_id="case_ev",
                version=1,
                settled_at=T0 + timedelta(days=1),
                label="loss",
                known_at=T0 + timedelta(days=1),
                synthetic=True,
                inputs=("case_ev",),
            )
        )
        listed = prior_list_cases(self.store, agent_id=AGENT, as_of=T0)
        self.assertEqual([item.id for item in listed.items], ["case_ev"])
        self.assertEqual(listed.items[0].outcome.status, "pending")
        self.assertFalse(hasattr(listed.items[0].outcome, "label"))

    def test_catch_all_condition_is_not_stored(self) -> None:
        prior_record_case(self.store, _case_body("case_ev"))
        body = _proposal("R-all", ("case_ev",))
        body["condition"] = {"all": [{"fact": "price_usd", "op": ">", "value": 0}]}
        with self.assertRaises(PriorError) as raised:
            prior_propose_rule(self.store, body)
        self.assertEqual(raised.exception.field, "condition")
        self.assertEqual(self.store.memory_versions(T0 + timedelta(days=1)), ())


class ServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "prior.db"
        self.store = Store(self.path)

    def tearDown(self) -> None:
        self.store.close()
        self.dir.cleanup()

    def test_initialize_and_list_tools(self) -> None:
        opened = handle(self.store, _rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}))
        self.assertEqual(opened["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", opened["result"]["capabilities"])
        self.assertIsNone(handle(self.store, json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})))
        listed = handle(self.store, _rpc("tools/list", {}))
        names = [tool["name"] for tool in listed["result"]["tools"]]
        self.assertEqual(
            names,
            [
                "prior_recall",
                "prior_record_case",
                "prior_list_cases",
                "prior_get_rule",
                "prior_propose_rule",
                "prior_check",
                "prior_log",
                "prior_rules",
                "prior_approve_rule",
                "prior_reject_rule",
            ],
        )

    def test_discover_names_both_eras(self) -> None:
        found = handle(
            self.store,
            _rpc(
                "server/discover",
                {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}},
            ),
        )
        self.assertEqual(found["result"]["supportedVersions"], ["2026-07-28", "2025-11-25"])
        self.assertEqual(found["result"]["resultType"], "complete")

    def test_call_propose_does_not_promote(self) -> None:
        prior_record_case(self.store, _case_body("case_ev"))
        response = handle(
            self.store,
            _rpc(
                "tools/call",
                {
                    "name": "prior_propose_rule",
                    "arguments": _proposal("R-wire", ("case_ev",)),
                    "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"},
                },
            ),
        )
        self.assertFalse(response["result"]["isError"])
        self.assertEqual(response["result"]["structuredContent"]["status"], "proposed")
        self.assertEqual(response["result"]["resultType"], "complete")
        refused = handle(
            self.store,
            _rpc(
                "tools/call",
                {"name": "prior_propose_rule", "arguments": {**_proposal("R-wire", ("case_ev",)), "status": "current"}},
            ),
        )
        self.assertTrue(refused["result"]["isError"])
        self.assertEqual(refused["result"]["structuredContent"]["error"]["field"], "status")
        self.assertEqual(_rule_change_count(self.path), 0)
        versions = self.store.memory_versions(T0 + timedelta(days=1))
        self.assertEqual([version.status for version in versions], ["proposed"])

    def test_missing_as_of_on_the_wire_is_an_error(self) -> None:
        response = handle(
            self.store,
            _rpc("tools/call", {"name": "prior_list_cases", "arguments": {"agent_id": AGENT}}),
        )
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(response["result"]["structuredContent"]["error"]["field"], "as_of")

    def test_unsupported_modern_version(self) -> None:
        response = handle(
            self.store,
            _rpc(
                "tools/list",
                {"_meta": {"io.modelcontextprotocol/protocolVersion": "1900-01-01"}},
            ),
        )
        self.assertEqual(response["error"]["code"], -32022)
        self.assertIn("2026-07-28", response["error"]["data"]["supported"])


class CheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "prior.db"
        self.store = Store(self.path)

    def tearDown(self) -> None:
        self.store.close()
        self.dir.cleanup()

    def test_check_decides_with_a_trace_and_writes_the_case(self) -> None:
        out = prior_check(self.store, agent_id=AGENT, trade=_trade(), as_of=T0)
        self.assertEqual(out["decision"], "proceed")
        self.assertTrue(out["trace_id"].startswith("tr_"))
        self.assertEqual(out["as_of"], "2026-11-01T12:00:00Z")
        self.assertEqual(out["fired"], [])
        self.assertEqual(out["warnings"], [])
        self.assertIsNone(out["checks_remaining"])
        stored = self.store.get_case(out["case_id"], T0)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.agent_id, AGENT)
        self.assertEqual(stored.trace_id, out["trace_id"])
        self.assertEqual(stored.recalled.trace_id, out["trace_id"])
        self.assertTrue(stored.synthetic)
        self.assertIsNone(stored.execution)
        listed = prior_list_cases(self.store, agent_id=AGENT, as_of=T0)
        self.assertEqual([item.id for item in listed.items], [out["case_id"]])

    def test_check_honours_a_current_skip_rule(self) -> None:
        self.store.record_case(case("case_ev", T0))
        self.store.record_rule(rule("rv_live", T0, ("case_ev",), handle="R-live"))
        later = T0 + timedelta(hours=1)
        out = prior_check(self.store, agent_id=AGENT, trade=_trade(seen_at=later), as_of=later)
        self.assertEqual(out["decision"], "skip")
        self.assertEqual([item["id"] for item in out["fired"]], ["rv_live"])
        self.assertIsNone(out["size_multiplier"])
        self.assertEqual(out["similar_cases"], [])

    def test_check_cites_a_settled_loss_as_a_similar_case(self) -> None:
        cited = []
        for token in ("case_loss", "case_loss_twin"):
            stored = prior_record_case(self.store, _case_body(token))
            self.store.record_outcome(
                Outcome(
                    case_id=stored.id,
                    version=1,
                    settled_at=T0 + timedelta(minutes=30),
                    label="loss",
                    known_at=T0 + timedelta(minutes=30),
                    attribution=Attribution(excess_return_pct=-3.0),
                    synthetic=True,
                )
            )
            cited.append(stored.id)
        later = T0 + timedelta(hours=1)
        out = prior_check(self.store, agent_id=AGENT, trade=_trade(seen_at=later), as_of=later)
        self.assertEqual(out["decision"], "skip")
        self.assertEqual(out["fired"], [])
        self.assertEqual(sorted(item["id"] for item in out["similar_cases"]), sorted(cited))
        self.assertTrue(any("settled outcomes" in note for note in out["warnings"]))

    def test_check_refuses_a_snapshot_after_as_of_and_writes_nothing(self) -> None:
        with self.assertRaises(PriorError) as raised:
            prior_check(self.store, agent_id=AGENT, trade=_trade(), as_of=T0 - timedelta(seconds=1))
        self.assertEqual(raised.exception.type, "time_order_violation")
        self.assertEqual(raised.exception.field, "trade.snapshot.seen_at")
        self.assertEqual(prior_list_cases(self.store, agent_id=AGENT, as_of=T0 + timedelta(days=1)).items, [])

    def test_check_refuses_a_missing_agent(self) -> None:
        with self.assertRaises(PriorError) as raised:
            prior_check(self.store, agent_id="", trade=_trade(), as_of=T0)
        self.assertEqual(raised.exception.field, "agent_id")

    def test_check_warns_about_a_fact_known_after_the_cutoff(self) -> None:
        body = _trade()
        body["snapshot"]["facts"] = {
            "top10_holders_pct": {"value": 80, "known_at": (T0 + timedelta(days=2)).isoformat()}
        }
        out = prior_check(self.store, agent_id=AGENT, trade=body, as_of=T0)
        self.assertEqual(out["decision"], "proceed")
        self.assertEqual(len(out["warnings"]), 1)
        self.assertIn("top10_holders_pct", out["warnings"][0])

    def test_check_takes_the_key_as_the_agent_and_counts_the_day(self) -> None:
        key, _ = self.store.issue_key(
            name="check",
            env="test",
            scopes=("read", "recall", "record"),
            agent_id=AGENT,
            synthetic=True,
            now=T0,
        )
        first = prior_check(self.store, agent_id=AGENT, trade=_trade(), as_of=T0, key=key)
        self.assertEqual(first["checks_remaining"], quota.FREE_TIER_CHECKS - 1)
        self.store.record_api_call(
            key_id=key.id,
            agent_id=AGENT,
            method="POST",
            path=quota.CHECK_PATH,
            status=200,
            now=_now(),
        )
        second = prior_check(self.store, agent_id=AGENT, trade=_trade(), as_of=T0, key=key)
        self.assertEqual(second["checks_remaining"], quota.FREE_TIER_CHECKS - 2)


class LogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "prior.db"
        self.store = Store(self.path)
        self.case_id = prior_check(self.store, agent_id=AGENT, trade=_trade(), as_of=T0)["case_id"]
        self.trace_id = self.store.get_case(self.case_id, T0).trace_id

    def tearDown(self) -> None:
        self.store.close()
        self.dir.cleanup()

    def test_log_appends_versions_and_returns_the_case_trace(self) -> None:
        first = prior_log(self.store, agent_id=AGENT, case_id=self.case_id, execution={"status": "filled"})
        self.assertEqual(first, {"case_id": self.case_id, "version": 1, "status": "filled", "trace_id": self.trace_id})
        second = prior_log(
            self.store,
            agent_id=AGENT,
            case_id=self.case_id,
            execution={
                "status": "partial",
                "fills": [{"qty": 1.0, "price": 2.0, "at": T0.isoformat()}],
                "filled_pct": 0.5,
                "recorded_by": "fixture",
            },
        )
        self.assertEqual(second["version"], 2)
        stored = self.store.get_case(self.case_id, _now())
        self.assertEqual(stored.execution.version, 2)
        self.assertEqual(stored.execution.status, "partial")
        self.assertEqual(len(stored.execution.fills), 1)

    def test_log_refuses_another_agent_and_an_unknown_case(self) -> None:
        with self.assertRaises(PriorError) as other:
            prior_log(self.store, agent_id="ag_other", case_id=self.case_id, execution={"status": "filled"})
        self.assertEqual(other.exception.type, "not_found")
        with self.assertRaises(PriorError) as missing:
            prior_log(self.store, agent_id=AGENT, case_id="case_nope", execution={"status": "filled"})
        self.assertEqual(missing.exception.field, "case_id")

    def test_log_refuses_a_bad_execution(self) -> None:
        with self.assertRaises(PriorError) as raised:
            prior_log(self.store, agent_id=AGENT, case_id=self.case_id, execution={"status": "maybe"})
        self.assertEqual(raised.exception.type, "invalid_request")
        self.assertIsNone(self.store.get_case(self.case_id, T0).execution)

    def test_log_ignores_a_client_supplied_known_at(self) -> None:
        back_dated = (T0 - timedelta(days=30)).isoformat()
        prior_log(
            self.store,
            agent_id=AGENT,
            case_id=self.case_id,
            execution={"status": "filled", "known_at": back_dated, "recorded_by": "fixture"},
        )
        stored = self.store.get_case(self.case_id, _now()).execution
        self.assertIsNotNone(stored)
        self.assertGreater(stored.known_at, T0)
        self.assertEqual(len(self.store.executions(self.case_id)), 1)

    def test_log_refuses_a_tx_sig_that_is_not_a_signature(self) -> None:
        for bad in ("sig-from-caller", "0OIl", "5" * 86):
            with self.assertRaises(PriorError) as raised:
                prior_log(
                    self.store,
                    agent_id=AGENT,
                    case_id=self.case_id,
                    execution={"status": "filled", "tx_sig": bad},
                )
            self.assertEqual(raised.exception.type, "invalid_signature", bad)
            self.assertEqual(raised.exception.field, "tx_sig")
        self.assertIsNone(self.store.get_case(self.case_id, _now()).execution)

    def test_log_returns_the_row_already_stored_for_a_repeated_signature(self) -> None:
        signature = "5" * 88
        first = prior_log(
            self.store,
            agent_id=AGENT,
            case_id=self.case_id,
            execution={"status": "filled", "tx_sig": signature, "fill_price": 1.0},
        )
        repeat = prior_log(
            self.store,
            agent_id=AGENT,
            case_id=self.case_id,
            execution={"status": "filled", "tx_sig": signature, "fill_price": 999.0},
        )
        self.assertEqual(repeat, first)
        self.assertEqual(len(self.store.executions(self.case_id)), 1)
        self.assertEqual(self.store.get_case(self.case_id, _now()).execution.fill_price, 1.0)


class RuleWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "prior.db"
        self.store = Store(self.path)
        self.store.record_case(case("case_ev", T0))
        self.proposed = prior_propose_rule(self.store, _proposal("R-mcp", ("case_ev",)))

    def tearDown(self) -> None:
        self.store.close()
        self.dir.cleanup()

    def test_rules_lists_by_handle_and_pages(self) -> None:
        second = prior_propose_rule(self.store, _proposal("R-alpha", ("case_ev",)))
        listed = prior_rules(self.store, agent_id=AGENT, as_of=T0 + timedelta(hours=2), limit=1)
        self.assertEqual(listed["next_cursor"], listed["items"][0]["id"])
        self.assertEqual([item["handle"] for item in listed["items"]], ["R-alpha"])
        rest = prior_rules(
            self.store,
            agent_id=AGENT,
            as_of=T0 + timedelta(hours=2),
            limit=1,
            cursor=listed["next_cursor"],
        )
        self.assertEqual([item["id"] for item in rest["items"]], [self.proposed.id])
        self.assertEqual([item["handle"] for item in rest["items"]], ["R-mcp"])
        self.assertIsNone(rest["next_cursor"])
        self.assertEqual(second.handle, "R-alpha")

    def test_rules_defaults_to_now_and_hides_another_agent(self) -> None:
        listed = prior_rules(self.store, agent_id=AGENT)
        self.assertEqual([item["id"] for item in listed["items"]], [self.proposed.id])
        self.assertEqual(prior_rules(self.store, agent_id="ag_other")["items"], [])

    def test_rules_hides_a_version_known_after_the_cutoff(self) -> None:
        listed = prior_rules(self.store, agent_id=AGENT, as_of=T0)
        self.assertEqual(listed["items"], [])

    def test_approve_promotes_the_newest_proposal(self) -> None:
        out = prior_approve_rule(self.store, agent_id=AGENT, rule_id="R-mcp")
        self.assertEqual(out["change"], "replaced")
        self.assertEqual(out["rule"]["status"], "current")
        self.assertEqual(out["rule"]["version"], 2)
        self.assertEqual(out["replaced"], [self.proposed.id])
        self.assertEqual(out["rule"]["rule_id"], self.proposed.rule_id)
        looked = prior_get_rule(self.store, agent_id=AGENT, rule_id="R-mcp", as_of=_now())
        self.assertEqual(looked.current_id, out["rule"]["id"])

    def test_approve_requires_a_rule_and_refuses_a_second_approval(self) -> None:
        with self.assertRaises(PriorError) as missing:
            prior_approve_rule(self.store, agent_id=AGENT, rule_id="R-nope")
        self.assertEqual(missing.exception.type, "not_found")
        prior_approve_rule(self.store, agent_id=AGENT, rule_id="R-mcp")
        with self.assertRaises(PriorError) as again:
            prior_approve_rule(self.store, agent_id=AGENT, rule_id="R-mcp")
        self.assertEqual(again.exception.type, "conflict")

    def test_reject_marks_a_proposal_revoked(self) -> None:
        out = prior_reject_rule(self.store, agent_id=AGENT, rule_id="R-mcp")
        self.assertEqual(out["change"], "revoked")
        self.assertEqual(out["rule"]["status"], "proposed")
        with self.assertRaises(PriorError) as approved:
            prior_approve_rule(self.store, agent_id=AGENT, rule_id="R-mcp")
        self.assertEqual(approved.exception.type, "conflict")
        with self.assertRaises(PriorError) as rejected:
            prior_reject_rule(self.store, agent_id=AGENT, rule_id="R-mcp")
        self.assertEqual(rejected.exception.type, "conflict")
        recalled = prior_recall(
            self.store,
            agent_id=AGENT,
            snapshot={"seen_at": (T0 + timedelta(hours=2)).isoformat(), "facts": {"top10_holders_pct": 80}},
            as_of=T0 + timedelta(hours=2),
        )
        self.assertEqual(recalled.decision_hint, "proceed")
        self.assertEqual(recalled.retrieved, ())


class QuotaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "prior.db"
        self.store = Store(self.path)
        self.key, _ = self.store.issue_key(
            name="quota",
            env="test",
            scopes=("read", "recall", "record"),
            agent_id=AGENT,
            synthetic=True,
            now=T0,
        )

    def tearDown(self) -> None:
        self.store.close()
        self.dir.cleanup()

    def test_spent_counts_successful_checks_of_this_key_today(self) -> None:
        self._call(status=200)
        self._call(status=400)
        self._call(status=200, path="/mcp/prior_log")
        self._call(status=200, when=_now() - timedelta(days=1))
        now = _now() + timedelta(seconds=1)
        self.assertEqual(quota.spent(self.store, key_id=self.key.id, now=now), 1)

    def test_enforce_refuses_the_check_after_the_tier_is_spent(self) -> None:
        for _ in range(quota.FREE_TIER_CHECKS):
            self._call(status=200, when=_now())
        with self.assertRaises(PriorError) as raised:
            quota.enforce(self.store, key=self.key, now=_now() + timedelta(seconds=1))
        self.assertEqual(raised.exception.type, "quota_exceeded")

    def test_check_stops_at_the_free_tier(self) -> None:
        for _ in range(quota.FREE_TIER_CHECKS):
            self._call(status=200, when=_now())
        with self.assertRaises(PriorError) as raised:
            prior_check(self.store, agent_id=AGENT, trade=_trade(), as_of=T0, key=self.key)
        self.assertEqual(raised.exception.type, "quota_exceeded")
        self.assertEqual(prior_list_cases(self.store, agent_id=AGENT, as_of=_now()).items, [])

    def _call(self, *, status: int, path: str = quota.CHECK_PATH, when=None) -> None:
        self.store.record_api_call(
            key_id=self.key.id,
            agent_id=AGENT,
            method="POST",
            path=path,
            status=status,
            now=when or _now(),
        )


def _now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


def _trade(*, seen_at=None) -> dict:
    when = seen_at or T0
    return {
        "action": "buy",
        "instrument": {"mint": MINT, "symbol": SYMBOL, "venue": "fixture"},
        "snapshot": {"seen_at": when.isoformat(), "facts": {"top10_holders_pct": 80}},
        "reasoning": "Synthetic fixture. Not a real token.",
        "size": {"quote_amount": 100.0},
    }


def _case_body(case_id: str) -> dict:
    row = case(case_id, T0)
    return {
        "id": row.id,
        "agent_id": row.agent_id,
        "action": row.action,
        "instrument": {"mint": MINT, "symbol": SYMBOL, "venue": "fixture"},
        "decided_at": row.decided_at.isoformat(),
        "snapshot": {"seen_at": row.snapshot.seen_at.isoformat(), "facts": {"top10_holders_pct": 80}},
        "recorded_at": row.recorded_at.isoformat(),
        "known_at": row.known_at.isoformat(),
        "synthetic": True,
        "reasoning": "Synthetic fixture. Not a real token.",
    }


def _proposal(handle: str, evidence: tuple[str, ...], *, version: int = 1, rule_id: str | None = None) -> dict:
    when = (T0 + timedelta(hours=1)).isoformat()
    body = {
        "agent_id": AGENT,
        "handle": handle,
        "condition": SKIP,
        "effect": {"type": "skip"},
        "text": "Synthetic proposal. Not a market rule.",
        "evidence": list(evidence),
        "known_at": when,
        "valid_from": when,
        "synthetic": True,
        "version": version,
    }
    if rule_id is not None:
        body["rule_id"] = rule_id
    return body


def _rpc(method: str, params: dict, request_id: int = 1) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})


def _rule_change_count(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM rule_changes").fetchone()[0])
    finally:
        conn.close()


if __name__ == "__main__":
    unittest.main()
