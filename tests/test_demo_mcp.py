"""The demo driven over the hosted `/mcp` endpoint: one `pr_` key, one POST per call.

The client tests pin the wire: the JSON-RPC body, the bearer key, the
`structuredContent` payload, and the trace header. The tick tests serve the real
app on a loopback port and run the loop's own fakes for the feed, the spot
source, and the SOL price, so nothing here invents a price, a fill, or an outcome.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import httpx2
import uvicorn

from prior.api.app import create_app
from prior.core.errors import PriorError
from prior.store import Store
from scripts.demo.loop import (
    BASELINE_ARM,
    MEMECOIN_AGENT,
    PREDICTION_AGENT,
    HostedPrior,
    case_id,
    mcp_key_env,
    tick,
)
from scripts.demo.mcp import TRACE_HEADER, McpClient, main as mcp_smoke, probe

from tests.test_demo_loop import MINT, T0, FakeJupiter, FakeSol, FakeSpotSource, memecoin

URL = "http://127.0.0.1:9/mcp"
KEY = f"pr_test_{'d' * 32}"
TRACE = "tr_mcp_0001"


def answer(payload: dict[str, Any], *, trace: str | None = TRACE, is_error: bool = False) -> httpx2.Response:
    headers = {TRACE_HEADER: trace} if trace is not None else {}
    return httpx2.Response(
        200,
        json={"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": payload, "isError": is_error}},
        headers=headers,
    )


def client_for(handler: Any, *, key: str = KEY) -> McpClient:
    return McpClient(URL, key, client=httpx2.Client(transport=httpx2.MockTransport(handler)))


@contextlib.contextmanager
def served(store: Store) -> Iterator[str]:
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
            raise RuntimeError("the endpoint did not start")
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


class McpClientTests(unittest.TestCase):
    def test_one_call_posts_one_json_rpc_tools_call_with_the_bearer_key(self):
        seen: list[httpx2.Request] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            seen.append(request)
            return answer({"trace_id": TRACE})

        client = client_for(handler)
        self.addCleanup(client.close)

        result = client.call("prior_recall", {"as_of": "2026-12-04T10:00:00Z"})
        client.call("prior_check", {"as_of": "2026-12-04T10:00:00Z"})

        self.assertEqual(len(seen), 2)
        first = seen[0]
        self.assertEqual(first.method, "POST")
        self.assertEqual(str(first.url), URL)
        self.assertEqual(first.headers["authorization"], f"Bearer {KEY}")
        self.assertEqual(first.headers["content-type"], "application/json")
        self.assertEqual(
            json.loads(first.content),
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "prior_recall", "arguments": {"as_of": "2026-12-04T10:00:00Z"}},
            },
        )
        self.assertEqual(json.loads(seen[1].content)["id"], 2)
        self.assertEqual(result.payload, {"trace_id": TRACE})
        self.assertEqual(result.trace_id, TRACE)

    def test_a_reply_without_a_trace_header_still_carries_its_payload(self):
        client = client_for(lambda request: answer({"ok": True}, trace=None))
        self.addCleanup(client.close)

        result = client.call("prior_recall", {})

        self.assertEqual(result.payload, {"ok": True})
        self.assertIsNone(result.trace_id)

    def test_a_refused_call_raises_the_servers_error_instead_of_a_payload(self):
        cases: list[tuple[str, httpx2.Response, str, str | None]] = [
            (
                "an unknown key",
                httpx2.Response(401, json={"error": {"type": "unauthorized", "message": "unknown key", "field": "key"}}),
                "unauthorized",
                "key",
            ),
            (
                "a method the endpoint does not serve",
                httpx2.Response(405, text="method not allowed"),
                "mcp_refused",
                "status",
            ),
            (
                "a tool error under HTTP 200",
                answer({"error": {"type": "quota_exceeded", "message": "no checks left", "field": "checks"}}, is_error=True),
                "quota_exceeded",
                "checks",
            ),
            (
                "a quota error the endpoint reports with a 429",
                httpx2.Response(
                    429,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "structuredContent": {
                                "error": {"type": "quota_exceeded", "message": "no checks left", "field": "checks"}
                            },
                            "isError": True,
                        },
                    },
                ),
                "quota_exceeded",
                "checks",
            ),
            (
                "a JSON-RPC error",
                httpx2.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "invalid params"}}),
                "mcp_refused",
                "jsonrpc",
            ),
            (
                "a result without structuredContent",
                httpx2.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"content": []}}),
                "mcp_invalid",
                "structuredContent",
            ),
        ]
        for label, response, expected_type, expected_field in cases:
            with self.subTest(label):
                client = client_for(lambda request, response=response: response)
                try:
                    with self.assertRaises(PriorError) as caught:
                        client.call("prior_recall", {})
                finally:
                    client.close()
                self.assertEqual(caught.exception.type, expected_type)
                self.assertEqual(caught.exception.field, expected_field)

    def test_a_key_that_is_not_a_prior_key_never_reaches_the_wire(self):
        seen: list[httpx2.Request] = []

        with self.assertRaises(PriorError) as caught:
            client_for(seen.append, key="sk_test_abc")

        self.assertEqual(caught.exception.type, "invalid_request")
        self.assertEqual(caught.exception.field, "key")
        self.assertEqual(seen, [])

    def test_an_unreachable_endpoint_raises_rather_than_hanging(self):
        def handler(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError("connection refused", request=request)

        client = client_for(handler)
        self.addCleanup(client.close)

        with self.assertRaises(PriorError) as caught:
            client.call("prior_recall", {})

        self.assertEqual(caught.exception.type, "mcp_unreachable")
        self.assertEqual(caught.exception.field, "url")


class RpcTests(unittest.TestCase):
    """The handshake and the refusals the smoke drives, pinned one request at a time."""

    def test_initialize_posts_one_json_rpc_body_and_keeps_the_result(self):
        seen: list[httpx2.Request] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            seen.append(request)
            return httpx2.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"protocolVersion": "2025-06-18", "serverInfo": {"name": "prior-mcp"}},
                },
                headers={TRACE_HEADER: TRACE},
            )

        client = client_for(handler)
        self.addCleanup(client.close)

        reply = client.request("initialize", {"protocolVersion": "2025-06-18"})

        self.assertEqual(
            json.loads(seen[0].content),
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        )
        self.assertEqual(reply.result["serverInfo"]["name"], "prior-mcp")
        self.assertEqual(reply.trace_id, TRACE)

    def test_a_probe_reports_the_status_and_headers_of_a_refusal(self):
        def handler(request: httpx2.Request) -> httpx2.Response:
            self.assertNotIn("authorization", request.headers)
            return httpx2.Response(401, json={"error": {"type": "unauthorized"}}, headers={"WWW-Authenticate": "Bearer"})

        status, headers, payload = probe(
            URL, method="POST", key=None, client=httpx2.Client(transport=httpx2.MockTransport(handler))
        )

        self.assertEqual(status, 401)
        self.assertEqual(headers["www-authenticate"], "Bearer")
        self.assertEqual(payload, {"error": {"type": "unauthorized"}})

    def test_a_probe_leaves_out_the_body_on_a_get(self):
        seen: list[httpx2.Request] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            seen.append(request)
            return httpx2.Response(405, json={"error": {"type": "invalid_request"}}, headers={"Allow": "POST"})

        status, headers, _ = probe(
            URL, method="GET", key=KEY, client=httpx2.Client(transport=httpx2.MockTransport(handler))
        )

        self.assertEqual(status, 405)
        self.assertEqual(headers["allow"], "POST")
        self.assertEqual(seen[0].content, b"")
        self.assertEqual(seen[0].headers["authorization"], f"Bearer {KEY}")


class SmokeTests(unittest.TestCase):
    """The whole smoke against the real app: one key, seven steps, every one passing."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="prior-mcp-smoke-")
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "prior.db")
        self.addCleanup(self.store.close)
        self.key = self.store.issue_key(
            name="mcp-smoke",
            env="test",
            scopes=("record", "recall", "read"),
            agent_id="ag_mcp_smoke",
            synthetic=False,
            now=T0,
        )[1]

    def run_smoke(self, base: str, *extra: str, key: str | None = None) -> tuple[int, list[str]]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = mcp_smoke(["--base", base, "--key", self.key if key is None else key, *extra])
        return code, [line for line in out.getvalue().splitlines() if line.strip()]

    def test_the_smoke_passes_every_step_against_the_served_endpoint(self):
        with served(self.store) as url:
            code, lines = self.run_smoke(url.removesuffix("/mcp"))

        self.assertEqual(code, 0, "\n".join(lines))
        self.assertEqual([line for line in lines if line.startswith("FAIL")], [])
        self.assertEqual(len([line for line in lines if re.match(r"PASS \d ", line)]), 7)
        self.assertIn("PASS all 7 steps", lines[-1])

    def test_the_smoke_records_a_case_and_its_execution_in_the_store(self):
        with served(self.store) as url:
            code, lines = self.run_smoke(url.removesuffix("/mcp"))

        self.assertEqual(code, 0, "\n".join(lines))
        written = self.store.visible_at(datetime.now(timezone.utc) + timedelta(days=1)).cases
        checked = [case for case in written if case.action == "buy" and case.agent_id == "ag_mcp_smoke"]
        recorded = [case for case in written if case.id.startswith("case_mcp_smoke_")]
        self.assertEqual(len(checked), 1)
        self.assertIsNotNone(checked[0].recalled)
        self.assertEqual([execution.version for execution in self.store.executions(checked[0].id)], [1])
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0].action, "skip")

    def test_a_key_the_store_never_issued_fails_the_first_step(self):
        with served(self.store) as url:
            code, lines = self.run_smoke(url.removesuffix("/mcp"), key=f"pr_test_{'b' * 32}")

        self.assertEqual(code, 1, "\n".join(lines))
        self.assertTrue(lines[0].startswith("FAIL 1 "), lines[0])

    def test_a_key_that_is_not_a_pr_key_exits_2_without_a_traceback(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = mcp_smoke(["--base", "http://127.0.0.1:9", "--key", "sk_test_" + "a" * 32])

        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "")

    def test_the_smoke_exits_2_without_a_key_and_prints_no_step(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = mcp_smoke(["--base", "http://127.0.0.1:9", "--key", ""])

        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "")


class HostedTickTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="prior-demo-mcp-")
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "prior.db")
        self.addCleanup(self.store.close)

    def key_for(self, agent_id: str, *, scopes: tuple[str, ...] = ("record", "recall", "read")) -> str:
        _key, secret = self.store.issue_key(
            name=f"demo-{agent_id}",
            env="live",
            scopes=scopes,
            agent_id=agent_id,
            synthetic=False,
            now=T0,
        )
        return secret

    def test_a_tick_records_the_prior_arm_through_the_endpoint(self):
        with served(self.store) as url:
            prior = HostedPrior(url, {PREDICTION_AGENT: self.key_for(PREDICTION_AGENT)})
            self.addCleanup(prior.close)

            result = tick(self.store, FakeJupiter(), now=T0, prior=prior)

        self.assertEqual(result.transport, "mcp")
        self.assertEqual(result.checkbacks_scope, "baseline_only")
        self.assertEqual(result.errors, ())
        self.assertEqual(len(result.recorded), 2)
        self.assertEqual(len(result.mcp_trace_ids), 2)
        self.assertEqual(len(set(result.mcp_trace_ids)), 2)
        self.assertIn("\ttransport\tmcp\t", result.line())
        self.assertIn("\tcheckbacks_scope\tbaseline_only\t", result.line())

        written, baseline_id = result.recorded
        self.assertEqual(baseline_id, case_id(BASELINE_ARM, "POLY-1-0"))
        self.assertFalse(written.startswith("case_without_"))

        hosted = self.store.decision_record(written)
        baseline = self.store.decision_record(baseline_id)
        self.assertIsNotNone(hosted.recalled)
        self.assertIsNotNone(hosted.trace_id)
        self.assertIsNone(hosted.arm)
        self.assertEqual(hosted.agent_id, PREDICTION_AGENT)
        self.assertEqual(hosted.kind, "prediction")
        self.assertEqual(hosted.env, "live")
        self.assertEqual(hosted.instrument.market_id, "POLY-1-0")
        self.assertFalse(hosted.synthetic)
        self.assertEqual(hosted.action, baseline.action)
        self.assertEqual(hosted.snapshot.facts, baseline.snapshot.facts)
        self.assertEqual(baseline.arm, BASELINE_ARM)
        self.assertIsNone(baseline.recalled)

    def test_a_tick_with_both_keys_records_the_spot_cases_through_the_endpoint(self):
        keys = {PREDICTION_AGENT: self.key_for(PREDICTION_AGENT), MEMECOIN_AGENT: self.key_for(MEMECOIN_AGENT)}
        with served(self.store) as url:
            prior = HostedPrior(url, keys)
            self.addCleanup(prior.close)

            result = tick(
                self.store,
                FakeJupiter(),
                now=T0,
                sol=FakeSol(),
                spot=memecoin(FakeSpotSource()),
                prior=prior,
            )

        self.assertEqual(result.transport, "mcp")
        self.assertEqual(result.errors, ())
        self.assertEqual(result.spot_status, "recorded")
        self.assertEqual(len(result.spot_cases), 2)
        self.assertEqual(len(result.mcp_trace_ids), 4)

        hosted_id, baseline_id = result.spot_cases
        hosted = self.store.decision_record(hosted_id)
        baseline = self.store.decision_record(baseline_id)
        self.assertEqual(baseline_id, case_id(BASELINE_ARM, MINT, stamp=baseline.decided_at))
        self.assertEqual(hosted.agent_id, MEMECOIN_AGENT)
        self.assertEqual(hosted.kind, "spot")
        self.assertIsNotNone(hosted.recalled)
        self.assertIsNone(hosted.arm)
        self.assertEqual(hosted.action, baseline.action)
        self.assertEqual(baseline.arm, BASELINE_ARM)

    def test_a_second_tick_finds_both_arms_already_recorded(self):
        with served(self.store) as url:
            prior = HostedPrior(url, {PREDICTION_AGENT: self.key_for(PREDICTION_AGENT)})
            self.addCleanup(prior.close)

            first = tick(self.store, FakeJupiter(), now=T0, prior=prior)
            second = tick(self.store, FakeJupiter(), now=T0 + timedelta(minutes=5), prior=prior)

        self.assertEqual(len(first.recorded), 2)
        self.assertEqual(second.recorded, ())
        self.assertEqual(second.already_recorded, (case_id(BASELINE_ARM, "POLY-1-0"),))
        self.assertEqual(second.errors, ())

    def test_a_missing_key_for_an_agent_is_reported_and_the_tick_still_runs(self):
        with served(self.store) as url:
            prior = HostedPrior(url, {PREDICTION_AGENT: self.key_for(PREDICTION_AGENT)})
            self.addCleanup(prior.close)

            result = tick(
                self.store,
                FakeJupiter(),
                now=T0,
                sol=FakeSol(),
                spot=memecoin(FakeSpotSource()),
                prior=prior,
            )

        self.assertEqual(result.transport, "mcp")
        self.assertEqual(len(result.recorded), 2)
        self.assertEqual(result.spot_status, "prior_refused")
        self.assertEqual(result.spot_cases, ())
        self.assertEqual(len(result.errors), 1)
        self.assertIn(mcp_key_env(MEMECOIN_AGENT), result.errors[0])
        self.assertIn("invalid_request", result.errors[0])
        with self.assertRaises(PriorError):
            self.store.decision_record(case_id(BASELINE_ARM, MINT))

    def test_a_key_without_the_recall_scope_is_reported_and_records_nothing(self):
        with served(self.store) as url:
            prior = HostedPrior(url, {PREDICTION_AGENT: self.key_for(PREDICTION_AGENT, scopes=("read",))})
            self.addCleanup(prior.close)

            result = tick(self.store, FakeJupiter(), now=T0, prior=prior)

        self.assertEqual(result.recorded, ())
        self.assertEqual(len(result.errors), 1)
        self.assertIn("mcp POLY-1-0", result.errors[0])
        self.assertIn("forbidden_scope", result.errors[0])
        with self.assertRaises(PriorError):
            self.store.decision_record(case_id(BASELINE_ARM, "POLY-1-0"))

    def test_a_key_swapped_between_agents_is_refused_instead_of_used(self):
        prediction = self.key_for(PREDICTION_AGENT)
        with served(self.store) as url:
            prior = HostedPrior(url, {PREDICTION_AGENT: prediction, MEMECOIN_AGENT: prediction})
            self.addCleanup(prior.close)

            result = tick(
                self.store,
                FakeJupiter(),
                now=T0,
                sol=FakeSol(),
                spot=memecoin(FakeSpotSource()),
                prior=prior,
            )

        self.assertEqual(len(result.recorded), 2)
        self.assertEqual(result.spot_status, "prior_refused")
        self.assertEqual(len(result.errors), 1)
        self.assertIn("forbidden_scope", result.errors[0])
        self.assertIn("another agent", result.errors[0])
        self.assertEqual(
            [case for case in self.store.cases(T0 + timedelta(hours=1)) if case.agent_id == MEMECOIN_AGENT],
            [],
        )
        with self.assertRaises(PriorError):
            self.store.decision_record(case_id(BASELINE_ARM, MINT))

    def test_a_tick_over_a_local_store_that_lost_its_cases_writes_no_duplicate(self):
        with served(self.store) as url:
            prior = HostedPrior(url, {PREDICTION_AGENT: self.key_for(PREDICTION_AGENT)})
            self.addCleanup(prior.close)

            first = tick(self.store, FakeJupiter(), now=T0, prior=prior)
            empty = Store(Path(self.tmp.name) / "local.db")
            self.addCleanup(empty.close)
            second = tick(empty, FakeJupiter(), now=T0 + timedelta(minutes=5), prior=prior)

        self.assertEqual(len(first.recorded), 2)
        self.assertEqual(second.recorded, ())
        self.assertEqual(second.already_recorded, (first.recorded[0],))
        self.assertEqual(len(self.store.cases(T0 + timedelta(hours=1))), 2)
