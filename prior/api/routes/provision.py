"""Provisioning: accounts, their agents, and the console's short-lived session keys.

These routes are the only ones a `provision` key can call. They mint keys for an agent but
never read that agent's trading data.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi.responses import JSONResponse

from prior.core.errors import PriorError
from prior.core.models import Account, Agent, ApiKey, KeyCreator
from prior.core.time import format_utc
from prior.sdk.models import new_id

from prior.api.routes.common import Context
from prior.demo.pool import BUILDING, build_behind, pool_for
from prior.demo.sandbox import SANDBOX_TTL_SECONDS, clone_agent, guest_agent_id, mint_guest_key
from prior.demo.seed import DEMO_AGENT

MAX_AGENTS_PER_ACCOUNT = 5
# A console fill copies the newest slice of the demo replay: enough rows to read, one request's cost.
REPLAY_LIMIT = 300
REPLAY_LIMIT_MAX = 2000
GUEST_BASE_ENV = "PRIOR_DEMO_AGENT_ID"
GUEST_BASE_AGENT = DEMO_AGENT
GUEST_POLL_MS = 1500
SESSION_SCOPES = ("read", "recall", "record", "admin")
SESSION_NAME = "console session"
MIN_SESSION_TTL = 1
MAX_SESSION_TTL = 3600
DEFAULT_SESSION_TTL = 900


def _text(body: dict[str, Any], field: str, *, required: bool) -> str | None:
    value = body.get(field)
    if value is None:
        if required:
            raise PriorError("invalid_request", f"{field} is required", field=field)
        return None
    if not isinstance(value, str) or not value.strip():
        raise PriorError("invalid_request", f"{field} must be a non-empty string", field=field)
    return value.strip()


def _account_out(account: Account) -> dict[str, Any]:
    return {
        "id": account.id,
        "external_id": account.external_id,
        "email": account.email,
        "name": account.name,
        "created_at": format_utc(account.created_at),
    }


def create_account(ctx: Context) -> JSONResponse:
    external_id = _text(ctx.body, "external_id", required=True)
    account = ctx.store.upsert_account(
        external_id=external_id,
        email=_text(ctx.body, "email", required=False),
        name=_text(ctx.body, "name", required=False),
        now=datetime.now(timezone.utc),
    )
    return JSONResponse(_account_out(account))


def _held_account(ctx: Context, account_id: str) -> Account:
    account = ctx.store.account(account_id)
    if account is None:
        raise PriorError("not_found", f"no account {account_id}")
    return account


def list_agents(ctx: Context, account_id: str) -> JSONResponse:
    _held_account(ctx, account_id)
    items = []
    for agent in ctx.store.agents_for_account(account_id):
        cases, _first, _last = ctx.store.agent_case_stats(agent.id)
        items.append(
            {
                "id": agent.id,
                "name": agent.name,
                "created_at": format_utc(agent.created_at),
                "cases": cases,
            }
        )
    return JSONResponse({"items": items})


def create_agent(ctx: Context, account_id: str) -> JSONResponse:
    _held_account(ctx, account_id)
    name = _text(ctx.body, "name", required=True)
    held = ctx.store.agents_for_account(account_id)
    if len(held) >= MAX_AGENTS_PER_ACCOUNT:
        raise PriorError(
            "conflict",
            f"an account may hold at most {MAX_AGENTS_PER_ACCOUNT} agents",
            field="account_id",
        )
    now = datetime.now(timezone.utc)
    agent = ctx.store.record_agent(
        Agent(id=new_id("ag"), name=name, created_at=now, account_id=account_id)
    )
    return JSONResponse(
        {"id": agent.id, "name": agent.name, "created_at": format_utc(agent.created_at)},
        status_code=201,
    )


def _ttl(body: dict[str, Any]) -> int:
    raw = body.get("ttl_seconds", DEFAULT_SESSION_TTL)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise PriorError("invalid_request", "ttl_seconds must be an integer", field="ttl_seconds")
    if raw < MIN_SESSION_TTL or raw > MAX_SESSION_TTL:
        raise PriorError(
            "invalid_request",
            f"ttl_seconds must be between {MIN_SESSION_TTL} and {MAX_SESSION_TTL}",
            field="ttl_seconds",
        )
    return raw


def mint_session_key(ctx: Context) -> JSONResponse:
    account_id = _text(ctx.body, "account_id", required=True)
    agent_id = _text(ctx.body, "agent_id", required=True)
    ttl = _ttl(ctx.body)
    account = _held_account(ctx, account_id)
    agent = ctx.store.agent(agent_id)
    if agent is None or agent.account_id != account.id:
        raise PriorError("not_found", f"account {account_id} holds no agent {agent_id}", field="agent_id")
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=ttl)
    key, token = ctx.store.issue_key(
        name=SESSION_NAME,
        env="live",
        scopes=SESSION_SCOPES,
        agent_id=agent.id,
        synthetic=False,
        now=now,
        created_by=KeyCreator(key_id=ctx.key.id, name=ctx.key.name),
        kind="session",
        expires_at=expires_at,
    )
    return JSONResponse(
        {"token": token, "key_id": key.id, "expires_at": format_utc(expires_at)},
        status_code=201,
    )


def revoke_session_key(ctx: Context, key_id: str) -> JSONResponse:
    key: ApiKey | None = ctx.store.key(key_id)
    if key is None or key.key_kind != "session":
        raise PriorError("not_found", f"no session key {key_id}")
    revoked = ctx.store.revoke_key(key_id, datetime.now(timezone.utc))
    return JSONResponse({"id": revoked.id, "revoked_at": format_utc(revoked.revoked_at)})


def _guest_base(ctx: Context) -> str:
    named = _text(ctx.body, "agent_id", required=False)
    base = named or os.environ.get(GUEST_BASE_ENV, "").strip() or GUEST_BASE_AGENT
    if ctx.store.agent(base) is None:
        raise PriorError("not_found", f"no agent {base}", field="agent_id")
    return base


def _sandbox_out(sandbox: Any) -> dict[str, Any]:
    return {
        "token": sandbox.token,
        "key_id": sandbox.key_id,
        "expires_at": format_utc(sandbox.expires_at),
        "agent_id": sandbox.agent_id,
    }


def _claim(ctx: Context, agent_id: str, now: datetime) -> JSONResponse:
    sandbox = mint_guest_key(
        ctx.store,
        agent_id=agent_id,
        now=now,
        ttl_seconds=SANDBOX_TTL_SECONDS,
        created_by=KeyCreator(key_id=ctx.key.id, name=ctx.key.name),
    )
    pool_for(ctx.store).attach_key(agent_id=agent_id, key_id=sandbox.key_id)
    return JSONResponse(_sandbox_out(sandbox), status_code=201)


def create_guest_sandbox(ctx: Context) -> JSONResponse:
    """Hand one guest a ready sandbox, or start building one and say so.

    The clone is paid for by `prior demo warm`, so the usual answer is a claim and a 201. An
    empty pool still answers at once: 202 with the sandbox id, which the console polls.
    """
    base_agent_id = _guest_base(ctx)
    now = datetime.now(timezone.utc)
    pool = pool_for(ctx.store)
    claimed = pool.claim(base_agent_id=base_agent_id, now=now)
    if claimed is not None:
        return _claim(ctx, claimed, now)
    pool.prune(now=now)
    agent_id = guest_agent_id()
    while not pool.reserve(agent_id=agent_id, base_agent_id=base_agent_id, now=now):
        agent_id = guest_agent_id()
    build_behind(ctx.store, base_agent_id=base_agent_id, agent_id=agent_id, now=now)
    return JSONResponse(
        {"agent_id": agent_id, "status": BUILDING, "poll_after_ms": GUEST_POLL_MS},
        status_code=202,
    )


def guest_sandbox_status(ctx: Context, agent_id: str) -> JSONResponse:
    """What a console polls after a 202: still building, or the key it was waiting for."""
    now = datetime.now(timezone.utc)
    pool = pool_for(ctx.store)
    slot = pool.slot(agent_id)
    if slot is None:
        raise PriorError("not_found", f"no sandbox {agent_id}", field="agent_id")
    if slot.state == BUILDING:
        return JSONResponse(
            {"agent_id": agent_id, "status": BUILDING, "poll_after_ms": GUEST_POLL_MS},
            status_code=202,
        )
    if not pool.claim_one(agent_id=agent_id, now=now):
        raise PriorError("conflict", f"sandbox {agent_id} is already claimed", field="agent_id")
    return _claim(ctx, agent_id, now)


def _replay_base(ctx: Context) -> str:
    named = _text(ctx.body, "base_agent_id", required=False)
    base = named or os.environ.get(GUEST_BASE_ENV, "").strip() or GUEST_BASE_AGENT
    if ctx.store.agent(base) is None:
        raise PriorError("not_found", f"no agent {base}", field="base_agent_id")
    return base


def _replay_limit(ctx: Context) -> int:
    asked = ctx.body.get("limit") if isinstance(ctx.body, dict) else None
    if asked is None:
        return REPLAY_LIMIT
    if not isinstance(asked, int) or isinstance(asked, bool) or not 1 <= asked <= REPLAY_LIMIT_MAX:
        raise PriorError(
            "invalid_request", f"limit must be an integer from 1 to {REPLAY_LIMIT_MAX}", field="limit"
        )
    return asked


def load_replay(ctx: Context, account_id: str, agent_id: str) -> JSONResponse:
    """Copy the demo replay onto one of the account's own agents.

    A new account's agent holds no cases, so every console screen is empty until the account's
    own agent records something. This fills that agent from the demo replay instead: cases,
    readings, outcomes, traces, rules and the report each one left.
    """
    account = _held_account(ctx, account_id)
    agent = ctx.store.agent(agent_id)
    if agent is None or agent.account_id != account.id:
        raise PriorError("not_found", f"account {account_id} holds no agent {agent_id}", field="agent_id")
    base_agent_id = _replay_base(ctx)
    now = datetime.now(timezone.utc)
    own = [
        case
        for case in ctx.store.cases(now)
        if case.agent_id == agent_id and not case.id.endswith(f"--{agent_id}")
    ]
    if own:
        raise PriorError(
            "conflict",
            f"agent {agent_id} already holds {len(own)} of its own cases; replay into an agent without any",
            field="agent_id",
        )
    limit = _replay_limit(ctx)
    # One transaction: a copy of thousands of rows pays one flush, not one per row.
    with ctx.store.batch():
        cloned = clone_agent(
            ctx.store, base_agent_id=base_agent_id, guest_id=agent_id, now=now, limit=limit
        )
    return JSONResponse(
        {
            "id": agent_id,
            "base_agent_id": base_agent_id,
            "cases": cloned.cases,
            "rules": cloned.rules,
            "evals": cloned.evals,
        }
    )


ROUTES = [
    ("/provision/guest-sandbox", "POST", "provision", create_guest_sandbox),
    ("/provision/guest-sandbox/{agent_id}", "GET", "provision", guest_sandbox_status),
    ("/provision/accounts", "POST", "provision", create_account),
    ("/provision/accounts/{account_id}/agents", "GET", "provision", list_agents),
    ("/provision/accounts/{account_id}/agents", "POST", "provision", create_agent),
    (
        "/provision/accounts/{account_id}/agents/{agent_id}/replay",
        "POST",
        "provision",
        load_replay,
    ),
    ("/provision/session-keys", "POST", "provision", mint_session_key),
    ("/provision/session-keys/{key_id}/revoke", "POST", "provision", revoke_session_key),
]
