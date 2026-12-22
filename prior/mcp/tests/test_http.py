"""The hosted streamable HTTP endpoint: one POST, one `pr_` key, one ledger row per check."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
from pathlib import Path
from typing import Any
from urllib import error, request

import uvicorn

from prior.api.app import create_app
from prior.mcp import quota
from prior.mcp.http import AUTO_KEY_NAME
from prior.mcp.server import INSTRUCTIONS
from prior.store import Store
from tests.prior_factory import AGENT, MINT, SYMBOL, case, utc

NOW = utc(2026, 12, 1, 12)
SCOPES = ("record", "recall", "read")
CHECK_KEY = f"pr_test_{'k' * 32}"


def _serve(store: Store) -> str:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    config = uvicorn.Config(create_app(store), host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}"


def _post(
    base: str,
    *,
    token: str | None = None,
    body: str | dict[str, Any],
    path: str = "/mcp",
    method: str = "POST",
) -> tuple[int, dict[str, Any] | None, dict[str, str], str]:
    data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    req = request.Request(base + path, data=data if method == "POST" else None, method=method)
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    try:
        with request.urlopen(req, timeout=15) as response:
            raw = response.read().decode()
            headers = {name.lower(): value for name, value in response.headers.items()}
            return response.status, json.loads(raw) if raw else None, headers, raw
    except error.HTTPError as exc:
        raw = exc.read().decode()
        headers = {name.lower(): value for name, value in exc.headers.items()}
        return exc.code, json.loads(raw) if raw else None, headers, raw


def _rpc(method: str, params: dict, request_id: int | None = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
    if request_id is not None:
        message["id"] = request_id
    return message


def _trade(*, seen_at=None, **overrides) -> dict[str, Any]:
    when = seen_at or NOW
    body: dict[str, Any] = {
        "action": "buy",
        "instrument": {"mint": MINT, "symbol": SYMBOL, "venue": "fixture"},
        "snapshot": {"seen_at": when.isoformat(), "facts": {"top10_holders_pct": 80}},
        "reasoning": "Synthetic fixture. Not a real token.",
        "size": {"quote_amount": 100.0},
    }
    body.update(overrides)
    return body


class HostedHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "prior.db"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.key, self.secret = self.store.issue_key(
            name="hosted",
            env="test",
            scopes=SCOPES,
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        self.base = _serve(self.store)

    def test_initialize_returns_the_instructions_verbatim(self) -> None:
        status, body, headers, _ = _post(
            self.base,
            token=self.secret,
            body=_rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}),
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"].split(";")[0], "application/json")
        self.assertEqual(body["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(body["result"]["instructions"], INSTRUCTIONS)
        self.assertEqual(body["result"]["serverInfo"]["name"], "prior-mcp")

    def test_check_over_http_decides_traces_and_writes_one_ledger_row(self) -> None:
        status, body, headers, _ = _post(
            self.base,
            token=self.secret,
            body=_rpc("tools/call", {"name": "prior_check", "arguments": {"trade": _trade(), "as_of": NOW.isoformat()}}),
        )
        self.assertEqual(status, 200)
        result = body["result"]
        self.assertFalse(result["isError"])
        payload = result["structuredContent"]
        self.assertEqual(payload["decision"], "proceed")
        self.assertEqual(headers["x-prior-trace-id"], payload["trace_id"])
        self.assertEqual(payload["checks_remaining"], quota.FREE_TIER_CHECKS - 1)
        stored = self.store.get_case(payload["case_id"], NOW)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.agent_id, AGENT)
        self.assertEqual(stored.trace_id, payload["trace_id"])
        self.assertEqual(stored.known_at, NOW)
        calls = self.store.api_calls(datetime.now(timezone.utc))
        self.assertEqual([(call.path, call.status, call.key_id) for call in calls], [("/mcp/prior_check", 200, self.key.id)])

    def test_log_over_http_returns_the_case_trace(self) -> None:
        _, checked, _, _ = _post(
            self.base,
            token=self.secret,
            body=_rpc("tools/call", {"name": "prior_check", "arguments": {"trade": _trade(), "as_of": NOW.isoformat()}}),
        )
        checked_id = checked["result"]["structuredContent"]["case_id"]
        status, body, headers, _ = _post(
            self.base,
            token=self.secret,
            body=_rpc(
                "tools/call",
                {"name": "prior_log", "arguments": {"case_id": checked_id, "execution": {"status": "filled"}}},
            ),
        )
        self.assertEqual(status, 200)
        payload = body["result"]["structuredContent"]
        self.assertEqual(payload["version"], 1)
        self.assertEqual(headers["x-prior-trace-id"], checked["result"]["structuredContent"]["trace_id"])
        self.assertEqual(payload["trace_id"], checked["result"]["structuredContent"]["trace_id"])

    def test_rules_over_http_pages(self) -> None:
        self.store.record_case(case("case_ev", NOW))
        _, proposed, _, _ = _post(
            self.base,
            token=self.secret,
            body=_rpc(
                "tools/call",
                {
                    "name": "prior_propose_rule",
                    "arguments": {
                        "handle": "R-http",
                        "condition": {"all": [{"fact": "top10_holders_pct", "op": ">", "value": 60}]},
                        "effect": {"type": "skip"},
                        "text": "Synthetic proposal. Not a market rule.",
                        "evidence": ["case_ev"],
                        "known_at": (NOW + timedelta(hours=1)).isoformat(),
                        "valid_from": (NOW + timedelta(hours=1)).isoformat(),
                        "synthetic": True,
                    },
                },
            ),
        )
        self.assertFalse(proposed["result"]["isError"])
        status, body, _, _ = _post(
            self.base,
            token=self.secret,
            body=_rpc(
                "tools/call",
                {"name": "prior_rules", "arguments": {"as_of": (NOW + timedelta(hours=2)).isoformat(), "limit": 1}},
            ),
        )
        self.assertEqual(status, 200)
        listed = body["result"]["structuredContent"]
        self.assertEqual([item["handle"] for item in listed["items"]], ["R-http"])
        self.assertEqual(listed["items"][0]["status"], "proposed")
        self.assertIsNone(listed["next_cursor"])

    def test_a_test_key_is_adopted_once_when_adoption_is_on(self) -> None:
        with mock.patch.dict("os.environ", {"PRIOR_MCP_ADOPT": "1"}):
            status, body, _, _ = _post(
                self.base,
                token=CHECK_KEY,
                body=_rpc("tools/call", {"name": "prior_check", "arguments": {"trade": _trade(), "as_of": NOW.isoformat()}}),
            )
        self.assertEqual(status, 200)
        agent = "ag_" + hashlib.sha256(CHECK_KEY.encode()).hexdigest()[:16]
        first = body["result"]["structuredContent"]
        self.assertEqual(self.store.get_case(first["case_id"], NOW).agent_id, agent)
        adopted = [key for key in self.store.list_keys(datetime.now(timezone.utc)) if key.agent_id == agent]
        self.assertEqual([key.name for key in adopted], [AUTO_KEY_NAME])
        self.assertEqual([key.scopes for key in adopted], [("read", "recall", "record")])
        self.assertEqual([key.env for key in adopted], ["test"])

    def test_an_adopted_test_key_is_found_by_its_hash_on_the_next_call(self) -> None:
        with mock.patch.dict("os.environ", {"PRIOR_MCP_ADOPT": "1"}):
            _post(
                self.base,
                token=CHECK_KEY,
                body=_rpc("tools/call", {"name": "prior_check", "arguments": {"trade": _trade(), "as_of": NOW.isoformat()}}),
            )
            found = self.store.authenticate(CHECK_KEY)
            self.assertIsNotNone(found)
            _, again, _, _ = _post(
                self.base,
                token=CHECK_KEY,
                body=_rpc("tools/call", {"name": "prior_check", "arguments": {"trade": _trade(), "as_of": NOW.isoformat()}}),
            )
        self.assertEqual(again["result"]["structuredContent"]["decision"], "proceed")
        agent = "ag_" + hashlib.sha256(CHECK_KEY.encode()).hexdigest()[:16]
        self.assertEqual([key.agent_id for key in self.store.list_keys(datetime.now(timezone.utc)) if key.name == AUTO_KEY_NAME], [agent])

    def test_an_unknown_live_key_is_refused_even_with_adoption_on(self) -> None:
        token = f"pr_live_{'x' * 32}"
        with mock.patch.dict("os.environ", {"PRIOR_MCP_ADOPT": "1"}):
            status, body, headers, _ = _post(
                self.base,
                token=token,
                body=_rpc("initialize", {"protocolVersion": "2025-06-18"}),
            )
        self.assertEqual(status, 401, body)
        self.assertEqual(body["error"]["type"], "unauthorized")
        self.assertEqual(headers["www-authenticate"], "Bearer")
        self.assertEqual([key for key in self.store.list_keys(datetime.now(timezone.utc)) if key.name == AUTO_KEY_NAME], [])

    def test_an_unknown_test_key_is_refused_while_adoption_is_off(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=False):
            os.environ.pop("PRIOR_MCP_ADOPT", None)
            status, body, _, _ = _post(
                self.base,
                token=CHECK_KEY,
                body=_rpc("initialize", {"protocolVersion": "2025-06-18"}),
            )
        self.assertEqual(status, 401, body)
        self.assertEqual([key for key in self.store.list_keys(datetime.now(timezone.utc)) if key.name == AUTO_KEY_NAME], [])

    def test_an_expired_key_is_refused_rather_than_adopted(self) -> None:
        _, secret = self.store.issue_key(
            name="spent",
            env="test",
            scopes=SCOPES,
            agent_id="ag_spent",
            synthetic=True,
            now=NOW - timedelta(days=2),
            expires_at=NOW - timedelta(days=1),
        )
        with mock.patch.dict("os.environ", {"PRIOR_MCP_ADOPT": "1"}):
            status, body, _, _ = _post(
                self.base,
                token=secret,
                body=_rpc("initialize", {"protocolVersion": "2025-06-18"}),
            )
        self.assertEqual(status, 401, body)
        self.assertIsNone(self.store.authenticate(secret))
        self.assertEqual([key.name for key in self.store.list_keys(datetime.now(timezone.utc)) if key.name == AUTO_KEY_NAME], [])

    def test_a_key_cannot_call_for_another_agent(self) -> None:
        status, body, _, _ = _post(
            self.base,
            token=self.secret,
            body=_rpc(
                "tools/call",
                {
                    "name": "prior_check",
                    "arguments": {"agent_id": "ag_other", "trade": _trade(), "as_of": NOW.isoformat()},
                },
            ),
        )
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["type"], "forbidden_scope")
        self.assertEqual(body["error"]["field"], "agent_id")
        self.assertEqual(self.store.api_calls(datetime.now(timezone.utc)), ())

    def test_a_key_without_the_scope_is_refused_before_the_call(self) -> None:
        _, read_secret = self.store.issue_key(
            name="read",
            env="test",
            scopes=("read",),
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        status, body, _, _ = _post(
            self.base,
            token=read_secret,
            body=_rpc("tools/call", {"name": "prior_check", "arguments": {"trade": _trade(), "as_of": NOW.isoformat()}}),
        )
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["type"], "forbidden_scope")
        self.assertIn("recall", body["error"]["message"])

    def test_rule_decisions_need_admin_unless_the_key_is_a_guest(self) -> None:
        for tool in ("prior_approve_rule", "prior_reject_rule"):
            status, body, _, _ = _post(
                self.base,
                token=self.secret,
                body=_rpc("tools/call", {"name": tool, "arguments": {"rule_id": "R-none"}}),
            )
            self.assertEqual(status, 403, tool)
            self.assertEqual(body["error"]["type"], "forbidden_scope")
        _, guest_secret = self.store.issue_key(
            name="guest",
            env="test",
            scopes=("read", "recall", "record"),
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
            kind="guest",
        )
        status, body, _, _ = _post(
            self.base,
            token=guest_secret,
            body=_rpc("tools/call", {"name": "prior_approve_rule", "arguments": {"rule_id": "R-none"}}),
        )
        # Past the gate: the missing rule is a tool error, not a 403.
        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["isError"])
        self.assertEqual(body["result"]["structuredContent"]["error"]["type"], "not_found")

    def test_a_bad_timestamp_is_a_tool_error_not_a_transport_failure(self) -> None:
        status, body, _, _ = _post(
            self.base,
            token=self.secret,
            body=_rpc("tools/call", {"name": "prior_list_cases", "arguments": {"as_of": "garbage"}}),
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["isError"])
        self.assertEqual(body["result"]["structuredContent"]["error"]["type"], "invalid_request")

    def test_every_non_post_is_405_with_allow(self) -> None:
        for method in ("GET", "PUT", "PATCH", "DELETE"):
            status, body, headers, _ = _post(self.base, token=self.secret, body={}, method=method)
            self.assertEqual(status, 405)
            self.assertEqual(headers["allow"], "POST")
            self.assertEqual(body["error"]["type"], "invalid_request")

    def test_a_notification_is_202_with_no_body(self) -> None:
        status, body, _, raw = _post(
            self.base,
            token=self.secret,
            body=_rpc("notifications/initialized", {}, request_id=None),
        )
        self.assertEqual(status, 202)
        self.assertEqual(raw, "")

    def test_no_key_and_a_revoked_key_are_401(self) -> None:
        status, body, headers, _ = _post(
            self.base,
            body=_rpc("tools/list", {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}),
        )
        self.assertEqual(status, 401)
        self.assertEqual(headers["www-authenticate"], "Bearer")
        self.assertEqual(body["error"]["type"], "unauthorized")
        self.store.revoke_key(self.key.id, datetime.now(timezone.utc))
        status, body, _, _ = _post(
            self.base,
            token=self.secret,
            body=_rpc("tools/call", {"name": "prior_check", "arguments": {"trade": _trade(), "as_of": NOW.isoformat()}}),
        )
        self.assertEqual(status, 401)
        self.assertIn("revoked", body["error"]["message"])

    def test_bad_json_and_an_unknown_method_are_400(self) -> None:
        status, body, _, _ = _post(self.base, token=self.secret, body="{not json")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["type"], "invalid_request")
        self.assertEqual(body["error"]["field"], "body")
        status, body, _, _ = _post(self.base, token=self.secret, body=_rpc("tools/nope", {}))
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], -32601)

    def test_a_missing_as_of_is_a_tool_error_at_200(self) -> None:
        status, body, _, _ = _post(
            self.base,
            token=self.secret,
            body=_rpc("tools/call", {"name": "prior_list_cases", "arguments": {}}),
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["isError"])
        self.assertEqual(body["result"]["structuredContent"]["error"]["field"], "as_of")
        self.assertEqual(self.store.api_calls(datetime.now(timezone.utc)), ())

    def test_a_spent_tier_is_429_and_the_refusal_is_ledgered(self) -> None:
        for _ in range(quota.FREE_TIER_CHECKS):
            self.store.record_api_call(
                key_id=self.key.id,
                agent_id=AGENT,
                method="POST",
                path=quota.CHECK_PATH,
                status=200,
                now=datetime.now(timezone.utc) - timedelta(minutes=1),
            )
        status, body, headers, _ = _post(
            self.base,
            token=self.secret,
            body=_rpc("tools/call", {"name": "prior_check", "arguments": {"trade": _trade(), "as_of": NOW.isoformat()}}),
        )
        self.assertEqual(status, 429)
        self.assertEqual(body["result"]["structuredContent"]["error"]["type"], "quota_exceeded")
        self.assertNotIn("x-prior-trace-id", headers)
        calls = self.store.api_calls(datetime.now(timezone.utc))
        self.assertEqual(calls[-1].status, 429)
        self.assertEqual(calls[-1].path, "/mcp/prior_check")

    def test_a_key_in_a_trade_argument_is_refused(self) -> None:
        status, body, _, _ = _post(
            self.base,
            token=self.secret,
            body=_rpc(
                "tools/call",
                {
                    "name": "prior_check",
                    "arguments": {"trade": _trade(reasoning=f"key {CHECK_KEY}"), "as_of": NOW.isoformat()},
                },
            ),
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["isError"])
        self.assertEqual(body["result"]["structuredContent"]["error"]["type"], "invalid_request")
        self.assertIsNone(body["result"]["structuredContent"]["error"]["field"])
        self.assertNotIn(CHECK_KEY, json.dumps(body))



if __name__ == "__main__":
    unittest.main()
