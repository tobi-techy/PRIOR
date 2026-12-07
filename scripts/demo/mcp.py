"""The hosted MCP endpoint as one `pr_` key sees it: one POST per tool call.

`POST /mcp` answers JSON-RPC 2.0. A tool result carries its payload in
`structuredContent` and its trace in `X-Prior-Trace-Id`; a refusal carries the
server's own error type. Every failure raises `PriorError`, so a caller never
sees a decision, price, or outcome the endpoint did not send.

Run it as a smoke against one deployment:

    BASE=https://prior-api.fly.dev PRIOR_MCP_KEY=pr_test_... python -m scripts.demo.mcp

Each step prints `PASS` with what it measured or `FAIL` with why, and the process
exits 2 without a key and 1 on the first failing step — the same contract as
`scripts.smoke_e2e`. It walks the handshake (`initialize`), the tool listing, and
the four calls a connector makes in order: check, log, record, recall. Two
refusals close it out: no key is 401 and a GET is 405, because a client that
speaks the wrong shape must not reach the store.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from uuid import uuid4

from prior.core.errors import PriorError

TRACE_HEADER = "X-Prior-Trace-Id"
TIMEOUT_SECONDS = 30.0
KEY_PREFIXES = ("pr_live_", "pr_test_")
PROTOCOL_VERSION = "2025-06-18"
DEFAULT_BASE = "https://prior-api.fly.dev"
SMOKE_TOOLS = ("prior_record_case", "prior_recall", "prior_log", "prior_check")
SMOKE_MINT = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
SMOKE_SYMBOL = "BONK"


def _http() -> Any:
    """`httpx2` is in the dev extra, so the in-process transport never needs it."""

    try:
        import httpx2
    except ModuleNotFoundError as exc:
        raise PriorError(
            "mcp_unavailable",
            "the mcp transport needs the dev extra: pip install -e '.[dev]'",
            field="dependency",
        ) from exc
    return httpx2


@dataclass(frozen=True)
class ToolResult:
    payload: dict[str, Any]
    trace_id: str | None


@dataclass(frozen=True)
class Reply:
    """One JSON-RPC answer that is not a tool call: `initialize` or `tools/list`."""

    result: dict[str, Any]
    trace_id: str | None


class McpClient:
    """JSON-RPC 2.0 `tools/call` over one URL, authorized by one key."""

    def __init__(self, url: str, key: str, *, client: Any | None = None) -> None:
        if not key.startswith(KEY_PREFIXES):
            raise PriorError("invalid_request", "the MCP key must be a pr_live_ or pr_test_ key", field="key")
        self._http = _http()
        self.url = url
        self._key = key
        self._client = client if client is not None else self._http.Client(timeout=TIMEOUT_SECONDS)
        self._request_id = 0

    def close(self) -> None:
        self._client.close()

    def call(self, name: str, arguments: Mapping[str, Any]) -> ToolResult:
        reply = self.request("tools/call", {"name": name, "arguments": dict(arguments)})
        payload = reply.result.get("structuredContent")
        if not isinstance(payload, dict):
            raise PriorError("mcp_invalid", f"{name} answered without structuredContent", field="structuredContent")
        if reply.result.get("isError") is True:
            raise _error({"result": reply.result}) or PriorError("mcp_refused", "the tool reported an error without a type")
        return ToolResult(payload=payload, trace_id=reply.trace_id)

    def request(self, method: str, params: Mapping[str, Any] | None = None) -> Reply:
        """One JSON-RPC method other than `tools/call`, with the same bearer key and refusal handling."""

        self._request_id += 1
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": self._request_id, "method": method}
        if params is not None:
            body["params"] = dict(params)
        try:
            response = self._client.post(
                self.url,
                json=body,
                headers={"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"},
            )
        except self._http.HTTPError as exc:
            raise PriorError("mcp_unreachable", f"{self.url} did not answer: {exc}", field="url") from exc
        message = _envelope(response)
        if response.status_code != 200:
            raise _refused(response, message)
        if message is None:
            raise PriorError(
                "mcp_invalid",
                f"{response.status_code} from {response.request.url} is not a JSON object",
                field="body",
            )
        if "error" in message:
            raise _rpc_error(message["error"])
        result = message.get("result")
        if not isinstance(result, dict):
            raise PriorError("mcp_invalid", f"{method} answered without a result", field="result")
        return Reply(result=result, trace_id=response.headers.get(TRACE_HEADER))


def probe(
    url: str,
    *,
    method: str,
    key: str | None,
    body: Mapping[str, Any] | None = None,
    client: Any | None = None,
) -> tuple[int, dict[str, str], dict[str, Any] | None]:
    """One raw request: the status, its headers, and the JSON body when there is one.

    The refusals a smoke checks — a missing key, a method the endpoint does not
    take — are answers no `pr_` key can produce, so they go around `McpClient`.
    """

    http = _http()
    owned = client is None
    sender = client if client is not None else http.Client(timeout=TIMEOUT_SECONDS)
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        response = sender.request(method, url, json=None if body is None else dict(body), headers=headers)
    except http.HTTPError as exc:
        raise PriorError("mcp_unreachable", f"{url} did not answer: {exc}", field="url") from exc
    finally:
        if owned:
            sender.close()
    return (
        response.status_code,
        {name.lower(): value for name, value in response.headers.items()},
        _envelope(response),
    )


def _envelope(response: Any) -> dict[str, Any] | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _refused(response: Any, envelope: dict[str, Any] | None) -> PriorError:
    """The server's own error, whether it rode a plain error body or a 429 tool result."""

    return _error(envelope) or PriorError("mcp_refused", f"HTTP {response.status_code} {response.reason_phrase}", field="status")


def _error(envelope: Any) -> PriorError | None:
    """The typed error an envelope carries, at the top level or inside a tool result."""

    if not isinstance(envelope, Mapping):
        return None
    result = envelope.get("result")
    payload = result.get("structuredContent") if isinstance(result, Mapping) else None
    for holder in (envelope, payload):
        if not isinstance(holder, Mapping):
            continue
        error = holder.get("error")
        if isinstance(error, Mapping) and isinstance(error.get("type"), str):
            return PriorError(error["type"], str(error.get("message") or error["type"]), error.get("field"))
    return None


def _rpc_error(error: Any) -> PriorError:
    message = error.get("message") if isinstance(error, dict) else None
    return PriorError("mcp_refused", str(message or "the endpoint refused the call"), field="jsonrpc")


class SmokeFail(Exception):
    """One step's expectation did not hold. The message is what the run prints."""


@dataclass(frozen=True)
class Smoke:
    """One hosted endpoint, one `pr_` key, and what the steps remember between them."""

    url: str
    key: str
    client: McpClient
    state: dict[str, Any]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the hosted MCP smoke against one Prior API.")
    parser.add_argument("--base", default=os.environ.get("BASE", DEFAULT_BASE), help="API base URL")
    parser.add_argument(
        "--key",
        default=os.environ.get("PRIOR_MCP_KEY") or os.environ.get("PRIOR_SMOKE_KEY"),
        help="a pr_live_ or pr_test_ key (defaults to $PRIOR_MCP_KEY)",
    )
    args = parser.parse_args(argv)
    if not args.key:
        print("FAIL 0 no key: set PRIOR_MCP_KEY to a pr_live_ or pr_test_ key", file=sys.stderr)
        return 2
    if not args.key.startswith(KEY_PREFIXES):
        print("FAIL 0 the key is not a pr_live_ or pr_test_ key: check PRIOR_MCP_KEY", file=sys.stderr)
        return 2
    url = f"{args.base.rstrip('/')}/mcp"
    client = McpClient(url, args.key)
    smoke = Smoke(url=url, key=args.key, client=client, state={})
    steps = [
        ("initialize names the protocol version and the server", lambda: step_initialize(smoke)),
        ("tools/list carries the four tools a connector calls", lambda: step_tools_list(smoke)),
        ("prior_check decides and stamps the trace header", lambda: step_check(smoke)),
        ("prior_log appends one execution version", lambda: step_log(smoke)),
        ("prior_record_case appends the case it was handed", lambda: step_record(smoke)),
        ("prior_recall answers under the trace header", lambda: step_recall(smoke)),
        ("no key is 401 and a GET is 405", lambda: step_refusals(smoke)),
    ]
    try:
        for number, (title, run) in enumerate(steps, start=1):
            try:
                detail = run()
            except (SmokeFail, PriorError) as exc:
                print(f"FAIL {number} {title}: {exc}")
                return 1
            print(f"PASS {number} {title}: {detail}")
        print(f"PASS all {len(steps)} steps against {smoke.url}")
        return 0
    finally:
        client.close()


def step_initialize(smoke: Smoke) -> str:
    reply = smoke.client.request("initialize", {"protocolVersion": PROTOCOL_VERSION})
    result = reply.result
    version = result.get("protocolVersion")
    if version != PROTOCOL_VERSION:
        raise SmokeFail(f"initialize answered protocolVersion {version!r}, wanted {PROTOCOL_VERSION!r}")
    server = result.get("serverInfo") or {}
    if not isinstance(server, dict) or not server.get("name"):
        raise SmokeFail(f"initialize answered serverInfo {server!r}")
    capabilities = result.get("capabilities") or {}
    if "tools" not in capabilities:
        raise SmokeFail("initialize did not advertise the tools capability")
    return f"{server.get('name')} {server.get('version')} speaking {version}"


def step_tools_list(smoke: Smoke) -> str:
    reply = smoke.client.request("tools/list", {})
    tools = reply.result.get("tools")
    if not isinstance(tools, list) or not tools:
        raise SmokeFail("tools/list answered no tools")
    listed = {tool.get("name") for tool in tools if isinstance(tool, dict)}
    missing = [name for name in SMOKE_TOOLS if name not in listed]
    if missing:
        raise SmokeFail(f"tools/list is missing {', '.join(missing)}")
    schemaless = [name for name in SMOKE_TOOLS if not isinstance(_tool(tools, name).get("inputSchema"), dict)]
    if schemaless:
        raise SmokeFail(f"{', '.join(schemaless)} listed without an inputSchema")
    return f"{len(listed)} tools, including {', '.join(SMOKE_TOOLS)}"


def step_check(smoke: Smoke) -> str:
    now = datetime.now(timezone.utc)
    snapshot = {"seen_at": _stamp(now - timedelta(seconds=30)), "facts": {"price_usd": 2.31e-05}}
    result = smoke.client.call(
        "prior_check",
        {
            "trade": {
                "action": "buy",
                "instrument": {"mint": SMOKE_MINT, "symbol": SMOKE_SYMBOL, "venue": "jupiter"},
                "snapshot": snapshot,
                "reasoning": "Hosted MCP smoke: one small spot buy on the demo mint.",
            }
        },
    )
    payload = result.payload
    case_id = payload.get("case_id")
    trace = payload.get("trace_id")
    if not isinstance(case_id, str) or not case_id:
        raise SmokeFail(f"prior_check answered no case_id: {json.dumps(payload)[:200]}")
    if not isinstance(payload.get("decision"), str):
        raise SmokeFail(f"prior_check answered decision {payload.get('decision')!r}")
    _same_trace(result, trace)
    smoke.state["case_id"] = case_id
    smoke.state["snapshot"] = snapshot
    return f"decision {payload['decision']} on {case_id}, trace {trace}"


def step_log(smoke: Smoke) -> str:
    result = smoke.client.call(
        "prior_log",
        {
            "case_id": smoke.state["case_id"],
            "execution": {"status": "not_sent", "filled_pct": 0.0, "recorded_by": "mcp-smoke"},
        },
    )
    payload = result.payload
    if payload.get("case_id") != smoke.state["case_id"]:
        raise SmokeFail(f"prior_log answered case {payload.get('case_id')!r} for {smoke.state['case_id']!r}")
    if payload.get("version") != 1:
        raise SmokeFail(f"the first execution came back as version {payload.get('version')!r}, wanted 1")
    return f"{payload['case_id']} version 1, status {payload.get('status')}"


def step_record(smoke: Smoke) -> str:
    now = datetime.now(timezone.utc)
    # Two runs inside one second would collide on the id, and the store refuses a repeat insert.
    case_id = f"case_mcp_smoke_{now.strftime('%Y%m%dT%H%M%S')}_{uuid4().hex[:8]}"
    result = smoke.client.call(
        "prior_record_case",
        {
            "id": case_id,
            "action": "skip",
            "reasoning": "Hosted MCP smoke: record a synthetic case so the store has one this key wrote.",
            "synthetic": True,
            "decided_at": _stamp(now),
            "recorded_at": _stamp(now),
            "instrument": {"mint": SMOKE_MINT, "symbol": SMOKE_SYMBOL, "venue": "jupiter"},
            "snapshot": {"seen_at": _stamp(now - timedelta(seconds=30)), "facts": {"price_usd": 2.31e-05}},
        },
    )
    stored = result.payload.get("id")
    if stored != case_id:
        raise SmokeFail(f"prior_record_case stored {stored!r} instead of {case_id!r}")
    smoke.state["recorded"] = case_id
    return f"{case_id} recorded as {result.payload.get('action')}"


def step_recall(smoke: Smoke) -> str:
    now = datetime.now(timezone.utc)
    result = smoke.client.call(
        "prior_recall",
        {"snapshot": smoke.state["snapshot"], "as_of": _stamp(now)},
    )
    payload = result.payload
    trace = payload.get("trace_id")
    if not isinstance(payload.get("decision_hint"), str):
        raise SmokeFail(f"prior_recall answered decision_hint {payload.get('decision_hint')!r}")
    _same_trace(result, trace)
    return f"{payload['decision_hint']}, {len(payload.get('retrieved') or [])} held cases, trace {trace}"


def _same_trace(result: ToolResult, trace: Any) -> None:
    """The header and the payload must both carry the same trace; two nulls are not a match."""

    if not isinstance(trace, str) or not trace:
        raise SmokeFail(f"the tool answered no trace_id in structuredContent: {result.payload.get('trace_id')!r}")
    if not result.trace_id:
        raise SmokeFail(f"the tool answered no {TRACE_HEADER}")
    if result.trace_id != trace:
        raise SmokeFail(f"the {TRACE_HEADER} header {result.trace_id!r} is not the trace {trace!r} in structuredContent")


def step_refusals(smoke: Smoke) -> str:
    status, headers, payload = probe(smoke.url, method="POST", key=None, body=_initialize_body())
    if status != 401:
        raise SmokeFail(f"POST with no key answered {status}, wanted 401 {json.dumps(payload or {})[:200]}")
    if "bearer" not in str(headers.get("www-authenticate", "")).lower():
        raise SmokeFail(f"the 401 carries {headers.get('www-authenticate')!r} instead of a Bearer challenge")
    status, headers, payload = probe(smoke.url, method="GET", key=smoke.key)
    if status != 405:
        raise SmokeFail(f"GET answered {status}, wanted 405 {json.dumps(payload or {})[:200]}")
    if "post" not in str(headers.get("allow", "")).lower():
        raise SmokeFail(f"the 405 carries Allow {headers.get('allow')!r}")
    return "no key 401 with a Bearer challenge, GET 405 allowing POST"


def _initialize_body() -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": PROTOCOL_VERSION}}


def _tool(tools: list[Any], name: str) -> dict[str, Any]:
    for tool in tools:
        if isinstance(tool, dict) and tool.get("name") == name:
            return tool
    return {}


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


if __name__ == "__main__":
    sys.exit(main())
