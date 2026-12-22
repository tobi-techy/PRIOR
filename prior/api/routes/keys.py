"""API keys: list, issue and revoke."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi.responses import JSONResponse

from prior.core.errors import PriorError
from prior.core.models import ApiKey, KeyCreator

from prior.api.routes.common import Context, as_of, error, limit, page


def _key_row(item: ApiKey) -> dict[str, Any]:
    """A key row: the stored fields, the creator without nulls inside it, and when it last called."""
    row = item.model_dump(mode="json", exclude={"created_by"})
    row["created_by"] = None if item.created_by is None else item.created_by.model_dump(
        mode="json", exclude_none=True
    )
    row["kind"] = item.key_kind
    return row


HIDDEN_KINDS = frozenset({"session", "service", "guest"})
KNOWN_SCOPES = frozenset({"record", "recall", "read", "admin"})
DEFAULT_SCOPES = ("read", "recall", "record")
KEY_LIMIT = 20
KEY_WINDOW = timedelta(hours=1)


def list_keys(ctx: Context) -> JSONResponse:
    cutoff = as_of(ctx.query)
    last_used = ctx.store.key_last_used(cutoff)
    rows = [
        _key_row(item.model_copy(update={"last_used_at": last_used.get(item.id)}))
        for item in ctx.store.list_keys(cutoff)
        if item.agent_id == ctx.agent_id and item.key_kind not in HIDDEN_KINDS
    ]
    return page(rows, limit(ctx.query), ctx.query.get("cursor"))


def _created_within_window(ctx: Context, now: datetime) -> int:
    """Keys minted by this agent in the last hour. Mounted at /keys and /v1/keys, so match the tail."""
    since = now - KEY_WINDOW
    return sum(
        1
        for call in ctx.store.api_calls(now, agent_id=ctx.agent_id)
        if call.method == "POST"
        and call.path.endswith("/keys")
        and call.status < 400
        and call.known_at > since
    )


def create_key(ctx: Context) -> JSONResponse:
    body = ctx.body
    now = datetime.now(timezone.utc)
    if _created_within_window(ctx, now) >= KEY_LIMIT:
        raise PriorError("rate_limited", f"at most {KEY_LIMIT} keys per agent per hour")
    scopes = body.get("scopes") or list(DEFAULT_SCOPES)
    if isinstance(scopes, str):
        scopes = [scopes]
    for scope in scopes:
        if scope == "provision" or scope not in ctx.key.scopes:
            raise PriorError(
                "forbidden_scope", f"cannot mint {scope}: the calling key does not hold it", field="scopes"
            )
        if scope not in KNOWN_SCOPES:
            raise PriorError("invalid_request", "scopes must be record, recall, read, or admin", field="scopes")
    env = str(body.get("env") or ctx.key.env)
    if env != ctx.key.env and env != "test":
        # Downgrading to test is safe; a test key must never mint a live one.
        raise PriorError("forbidden_scope", "only a live key can mint a live key", field="env")
    synthetic = body.get("synthetic", True)
    if not isinstance(synthetic, bool):
        raise PriorError("invalid_request", "synthetic must be a boolean", field="synthetic")
    created, secret = ctx.store.issue_key(
        name=str(body.get("name") or "key"),
        env=env,
        scopes=tuple(scopes),
        agent_id=ctx.agent_id,
        synthetic=synthetic,
        now=now,
        created_by=KeyCreator(key_id=ctx.key.id, name=ctx.key.name),
    )
    payload = _key_row(created)
    payload["token"] = secret
    return JSONResponse(payload, status_code=201)


def revoke_key(ctx: Context, key_id: str) -> JSONResponse:
    found = [item for item in ctx.store.list_keys(datetime.now(timezone.utc)) if item.id == key_id]
    if not found or found[0].agent_id != ctx.agent_id:
        raise PriorError("not_found", f"no key {key_id}")
    revoked = ctx.store.revoke_key(key_id, datetime.now(timezone.utc))
    return JSONResponse(revoked.model_dump(mode="json"))


ROUTES = [
    ("/keys", "GET", "read", list_keys),
    ("/keys", "POST", "admin", create_key),
    ("/keys/{key_id}/revoke", "POST", "admin", revoke_key),
]
