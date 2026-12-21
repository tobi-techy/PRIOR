"""Hosted MCP over streamable HTTP. One POST endpoint, one `pr_` key, one ledger row per call."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.routing import Route

from prior.core.errors import PriorError
from prior.core.models import ApiKey
from prior.mcp.server import denial, handle
from prior.store import Store

AUTO_KEY_NAME = "hosted-mcp-auto"
AUTO_SCOPES = ("read", "recall", "record")
PATHS = ("/mcp", "/mcp/")
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_STATUS = {
    "not_found": 404,
    "conflict": 409,
    "forbidden_scope": 403,
    "unauthorized": 401,
}
_TOKEN = re.compile(r"pr_(?:live|test)_[A-Za-z0-9_\-]{16,}")
_ADOPTABLE = re.compile(r"pr_test_[A-Za-z0-9_\-]{16,}")
_ADOPT_ENV = "PRIOR_MCP_ADOPT"
_TRUE = {"1", "true", "yes", "on"}

__all__ = ["AUTO_KEY_NAME", "AUTO_SCOPES", "mount"]


def mount(app: FastAPI, store: Store) -> None:
    """Handle /mcp before the app's catch-all, which is a full match on every other POST path."""

    async def endpoint(request: Request) -> Response:
        try:
            return await _serve(store, request)
        except PriorError as exc:
            return _error(_STATUS.get(exc.type, 400), exc.type, str(exc), exc.field)

    for path in PATHS:
        app.router.routes.insert(0, Route(path, endpoint=endpoint, methods=list(METHODS)))


async def _serve(store: Store, request: Request) -> Response:
    if request.method != "POST":
        return _error(405, "invalid_request", "the hosted MCP endpoint takes POST", "method", {"Allow": "POST"})
    key = _key(store, request.headers.get("authorization", ""))
    if key is None:
        return _unauthorized("a pr_ key is required")
    if key.revoked_at is not None:
        return _unauthorized("this key is revoked")
    payload = await request.body()
    if len(payload) > 1_000_000:
        return _error(400, "invalid_request", "the body is too large", "body")
    try:
        raw = payload.decode("utf-8")
    except UnicodeDecodeError:
        return _error(400, "invalid_request", "the body must be UTF-8 JSON", "body")
    try:
        message = json.loads(raw)
    except json.JSONDecodeError:
        return _error(400, "invalid_request", "the body is not JSON", "body")
    method = message.get("method") if isinstance(message, dict) else None
    name = _call_name(message, method)
    if name is not None:
        denied = denial(key, name, _arguments(message))
        if denied is not None:
            error_type, text, field = denied
            return _error(_STATUS[error_type], error_type, text, field)
    response = handle(store, raw, key=key)
    if response is None:
        return Response(status_code=202)
    if name is not None:
        spent = _ledger_status(response)
        if spent is not None:
            store.record_api_call(
                key_id=key.id,
                agent_id=key.agent_id,
                method="POST",
                path=f"/mcp/{name}",
                status=spent,
                now=datetime.now(timezone.utc),
            )
    headers: dict[str, str] = {}
    trace = _trace(response)
    if trace is not None:
        headers["X-Prior-Trace-Id"] = trace
    return JSONResponse(response, status_code=_http_status(response), headers=headers)


def _key(store: Store, header: str) -> ApiKey | None:
    if not header.lower().startswith("bearer "):
        return None
    token = header.split(" ", 1)[1].strip()
    if _TOKEN.fullmatch(token) is None:
        return None
    key = store.authenticate(token)
    if key is not None:
        return key
    if store.key_for_token(token) is not None:
        # Issued here once, but spent or revoked: a key the store knows is never re-issued.
        return None
    if _ADOPTABLE.fullmatch(token) is not None and _adoption_allowed():
        return _adopt(store, token)
    return None


def _adoption_allowed() -> bool:
    return os.environ.get(_ADOPT_ENV, "").strip().lower() in _TRUE


def _adopt(store: Store, token: str) -> ApiKey:
    """A well-formed test key the store never issued becomes one stable test agent of its own."""
    now = datetime.now(timezone.utc)
    agent_id = "ag_" + hashlib.sha256(token.encode()).hexdigest()[:16]
    for key in store.list_keys(now):
        if key.name == AUTO_KEY_NAME and key.agent_id == agent_id:
            return key
    key, _ = store.issue_key(
        name=AUTO_KEY_NAME,
        env="test",
        scopes=AUTO_SCOPES,
        agent_id=agent_id,
        synthetic=True,
        now=now,
        secret=token,
    )
    return key


def _call_name(message: Any, method: Any) -> str | None:
    if method != "tools/call" or not isinstance(message, dict):
        return None
    params = message.get("params")
    if not isinstance(params, dict):
        return None
    name = params.get("name")
    return name if isinstance(name, str) and name else None


def _arguments(message: dict[str, Any]) -> dict[str, Any]:
    params = message.get("params")
    arguments = params.get("arguments") if isinstance(params, dict) else None
    return arguments if isinstance(arguments, dict) else {}


def _http_status(response: dict[str, Any]) -> int:
    if "error" in response:
        return 400
    if _error_type(response) == "quota_exceeded":
        return 429
    return 200


def _ledger_status(response: dict[str, Any]) -> int | None:
    """One row per executed tool call. A refused or failed call spends nothing and writes nothing."""
    if "error" in response:
        return None
    result = response.get("result")
    if not isinstance(result, dict):
        return None
    if result.get("isError") is not True:
        return 200
    return 429 if _error_type(response) == "quota_exceeded" else None


def _error_type(response: dict[str, Any]) -> str | None:
    result = response.get("result")
    payload = result.get("structuredContent") if isinstance(result, dict) else None
    error = payload.get("error") if isinstance(payload, dict) else None
    return error.get("type") if isinstance(error, dict) else None


def _trace(response: dict[str, Any]) -> str | None:
    result = response.get("result")
    if not isinstance(result, dict):
        return None
    payload = result.get("structuredContent")
    trace = payload.get("trace_id") if isinstance(payload, dict) else None
    return trace if isinstance(trace, str) else None


def _unauthorized(message: str) -> JSONResponse:
    return _error(401, "unauthorized", message, None, {"WWW-Authenticate": "Bearer"})


def _error(
    status: int,
    error_type: str,
    message: str,
    field: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body = {"error": {"type": error_type, "message": message, "field": field}}
    return JSONResponse(body, status_code=status, headers=headers)
