"""stdio MCP server. Legacy initialize and 2026-07-28 discovery, same tools either way."""

from __future__ import annotations

import json
import re
import sys
from typing import Any, TextIO

from prior.core.errors import PriorError
from prior.core.models import ApiKey
from prior.mcp.tools import TOOLS, call_tool
from prior.sdk.errors import PriorValidationError
from prior.store import Store

LEGACY_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
MODERN_VERSION = "2026-07-28"
SUPPORTED = (*LEGACY_VERSIONS, MODERN_VERSION)
PROTOCOL_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
_SECRET = re.compile(r"pr_(?:live|test)_[A-Za-z0-9_\-]{8,}")
SERVER_INFO = {"name": "prior-mcp", "version": "0.2.0"}
INSTRUCTIONS = (
    "Call prior_check before every trade. Respect skip. On size_down, halve size. "
    "Call prior_log after. Prior advises; you decide. Never invent prices or outcomes."
)
TOOL_SCOPES: dict[str, tuple[str, ...]] = {
    "prior_recall": ("recall",),
    "prior_record_case": ("record",),
    "prior_list_cases": ("read",),
    "prior_get_rule": ("read",),
    "prior_propose_rule": ("record",),
    "prior_check": ("recall", "record"),
    "prior_log": ("record",),
    "prior_rules": ("read",),
    "prior_approve_rule": ("decide",),
    "prior_reject_rule": ("decide",),
}


def serve(store: Store, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
    incoming = stdin if stdin is not None else sys.stdin
    outgoing = stdout if stdout is not None else sys.stdout
    for line in incoming:
        if not line.strip():
            continue
        response = handle(store, line)
        if response is None:
            continue
        outgoing.write(_dump(response) + "\n")
        outgoing.flush()


def handle(store: Store, raw: str, *, key: ApiKey | None = None) -> dict[str, Any] | None:
    try:
        message = json.loads(raw)
    except json.JSONDecodeError:
        return _error(None, -32700, "Parse error")
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or "method" not in message:
        return _error(_id(message), -32600, "Invalid Request")
    method = message["method"]
    if "id" not in message:
        return None
    request_id = message["id"]
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _error(request_id, -32602, "Invalid params")
    version = _requested_version(params)
    if version is not None and version not in SUPPORTED:
        return _error(
            request_id,
            -32022,
            "Unsupported protocol version",
            {"supported": list(SUPPORTED), "requested": version},
        )
    if method == "initialize":
        return _result(request_id, _initialize(params))
    if method == "server/discover":
        return _result(request_id, _discover())
    if method == "ping":
        return _result(request_id, {})
    if method == "tools/list":
        body: dict[str, Any] = {"tools": [TOOLS[name] for name in TOOLS]}
        if version == MODERN_VERSION:
            body["resultType"] = "complete"
        return _result(request_id, body)
    if method == "tools/call":
        return _result(request_id, _call(store, params, modern=version == MODERN_VERSION, key=key))
    return _error(request_id, -32601, "Method not found")


def _initialize(params: dict[str, Any]) -> dict[str, Any]:
    requested = params.get("protocolVersion")
    version = requested if requested in LEGACY_VERSIONS else LEGACY_VERSIONS[-1]
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {}},
        "serverInfo": SERVER_INFO,
        "instructions": INSTRUCTIONS,
    }


def _discover() -> dict[str, Any]:
    return {
        "resultType": "complete",
        "supportedVersions": [MODERN_VERSION, LEGACY_VERSIONS[-1]],
        "capabilities": {"tools": {}},
        "instructions": INSTRUCTIONS,
        "_meta": {"io.modelcontextprotocol/serverInfo": SERVER_INFO},
    }


def _call(
    store: Store,
    params: dict[str, Any],
    *,
    modern: bool,
    key: ApiKey | None = None,
) -> dict[str, Any]:
    name = params.get("name")
    if not isinstance(name, str) or not name:
        return _tool_error("tool name is required", "invalid_request", "name", modern=modern)
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        return _tool_error("arguments must be an object", "invalid_request", "arguments", modern=modern)
    if key is not None:
        denied = denial(key, name, arguments)
        if denied is not None:
            return _tool_error(denied[1], denied[0], denied[2], modern=modern)
        arguments = {**arguments, "agent_id": key.agent_id}
    if _SECRET.search(json.dumps(arguments, default=str)):
        return _tool_error("refusing a value that looks like an API key", "invalid_request", None, modern=modern)
    try:
        payload = call_tool(store, name, arguments, key=key)
    except PriorError as exc:
        return _tool_error(str(exc), exc.type, exc.field, modern=modern)
    except PriorValidationError as exc:
        return _tool_error(str(exc), "invalid_request", None, modern=modern)
    except (KeyError, TypeError, ValueError) as exc:
        return _tool_error(str(exc), "invalid_request", None, modern=modern)
    text = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    if _SECRET.search(text):
        return _tool_error("refusing to return a result that contains a key", "invalid_request", None, modern=modern)
    body: dict[str, Any] = {
        "content": [{"type": "text", "text": text}],
        "structuredContent": payload,
        "isError": False,
    }
    if modern:
        body["resultType"] = "complete"
    return body


def denial(key: ApiKey, name: str, arguments: dict[str, Any]) -> tuple[str, str, str | None] | None:
    """The error type, message and field for a call this key may not make, or None."""
    held = arguments.get("agent_id")
    if held is not None and held != key.agent_id:
        return "forbidden_scope", "this key belongs to another agent", "agent_id"
    if "admin" in key.scopes:
        return None
    for scope in TOOL_SCOPES.get(name, ()):
        if scope == "decide":
            # Same rule as REST's _allows: a guest decides rules on its own
            # sandbox, any other key needs admin (already returned above).
            if key.key_kind != "guest":
                return "forbidden_scope", "this key lacks the admin scope", None
        elif scope not in key.scopes:
            return "forbidden_scope", f"this key lacks the {scope} scope", None
    return None


def _tool_error(message: str, error_type: str, field: str | None, *, modern: bool) -> dict[str, Any]:
    payload = {"error": {"type": error_type, "message": message, "field": field}}
    body: dict[str, Any] = {
        "content": [{"type": "text", "text": json.dumps(payload, separators=(",", ":"))}],
        "structuredContent": payload,
        "isError": True,
    }
    if modern:
        body["resultType"] = "complete"
    return body


def _requested_version(params: dict[str, Any]) -> str | None:
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return None
    version = meta.get(PROTOCOL_VERSION_KEY)
    return version if isinstance(version, str) else None


def _result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _id(message: Any) -> Any:
    if isinstance(message, dict):
        return message.get("id")
    return None


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
