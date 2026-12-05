"""Whoami: the key that called, the agent it is scoped to, and the server's clock.

The console's sidebar, account button and settings header read their name and agent
from here instead of hard-coding them. The token and its hash are never returned.
"""

from __future__ import annotations

from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version

from fastapi.responses import JSONResponse

from prior.api.routes.common import Context, plan_entry
from prior.core.time import format_utc

try:
    VERSION = version("prior-sdk")
except PackageNotFoundError:
    VERSION = "0.0.0"

CACHE_SECONDS = 60


def get_whoami(ctx: Context) -> JSONResponse:
    key = ctx.key
    agent = ctx.store.agent(key.agent_id)
    account = None if agent is None or agent.account_id is None else ctx.store.account(agent.account_id)
    cases, first_case_at, last_case_at = ctx.store.agent_case_stats(key.agent_id)
    entry = plan_entry()
    plan = None if entry is None else {"id": entry["id"], "name": entry["name"]}
    return JSONResponse(
        {
            "key": {
                "id": key.id,
                "name": key.name,
                "prefix": key.prefix,
                "env": key.env,
                "scopes": list(key.scopes),
            },
            "agent": {
                "id": key.agent_id,
                "name": key.agent_id if agent is None else agent.name,
                "created_at": None if agent is None else format_utc(agent.created_at),
                "cases": cases,
                "first_case_at": _stamp(first_case_at),
                "last_case_at": _stamp(last_case_at),
            },
            "owner": {
                "name": None if agent is None else agent.owner_name,
                "email": None if agent is None else agent.owner_email,
            },
            "account": None
            if account is None
            else {"id": account.id, "email": account.email, "name": account.name},
            "plan": plan,
            "server": {"version": VERSION, "as_of": format_utc(datetime.now(timezone.utc))},
        },
        headers={"Cache-Control": f"private, max-age={CACHE_SECONDS}"},
    )


def _stamp(when: datetime | None) -> str | None:
    return None if when is None else format_utc(when)


ROUTES = [
    ("/whoami", "GET", "read", get_whoami),
]
