"""The chain behind a case: one mint account, read now, next to what the case recorded.

`/mints/{mint}/onchain` is the raw read. `/cases/{case_id}/onchain` puts a fresh read beside the
two authority facts a spot case records at decision time, so a reader can see whether the token
could still be minted or frozen when the case was written and whether it can be now.

The second read happens now, not at decision time, and the payload says so. A disagreement is a
reason to look, not proof of a bad record: an authority revoked or handed over after the decision
changes the chain without changing what was true when the agent looked.
"""

from __future__ import annotations

import os
from typing import Any

from fastapi.responses import JSONResponse

from prior.adapters.solana.mint import DEFAULT_RPC_URL, MintState, Transport, read_mint
from prior.api.routes.common import Context, as_of
from prior.core.errors import PriorError

# What a spot case records from the mint account, and what a fresh read is compared against.
RECORDED = (
    ("mint_authority_active", "Mint authority active"),
    ("freeze_authority_active", "Freeze authority active"),
)

TIMING = "read now, not at decision time"

_transport: Transport | None = None


def use_transport(transport: Transport | None) -> None:
    """Point the routes at another RPC transport: a test stub, or a proxy a deployment runs."""

    global _transport
    _transport = transport


def _read(mint: str) -> MintState:
    return read_mint(mint, rpc_url=os.environ.get("SOLANA_RPC_URL") or DEFAULT_RPC_URL, transport=_transport)


def mint_onchain(ctx: Context, mint: str) -> JSONResponse:
    return JSONResponse(_read(mint).model_dump())


def case_onchain(ctx: Context, case_id: str) -> JSONResponse:
    found = ctx.store.get_case(case_id, as_of(ctx.query))
    if found is None or found.agent_id != ctx.agent_id:
        raise PriorError("not_found", f"no case {case_id}")
    state = _read(found.instrument.mint)
    comparisons = _compare(found.snapshot.facts, state)
    known = [item["agrees"] for item in comparisons]
    return JSONResponse(
        {
            "case_id": found.id,
            "subject_id": found.subject_id,
            "mint": found.instrument.mint,
            "symbol": found.instrument.symbol,
            "timing": TIMING,
            "recorded_agrees": None if any(checked is None for checked in known) else all(known),
            "recorded": comparisons,
            "onchain": state.model_dump(),
        }
    )


def _compare(facts: dict[str, Any], state: MintState) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for key, label in RECORDED:
        recorded = facts.get(key)
        known_at = _known_at(facts, key)
        onchain = getattr(state, key)
        agrees: bool | None
        if not isinstance(recorded, bool) or not isinstance(onchain, bool):
            agrees = None
        else:
            agrees = recorded is onchain
        rows.append(
            {
                "key": key,
                "label": label,
                "recorded": recorded if isinstance(recorded, bool) else None,
                "known_at": known_at,
                "onchain": onchain if isinstance(onchain, bool) else None,
                "agrees": agrees,
            }
        )
    return rows


def _known_at(facts: dict[str, Any], key: str) -> str | None:
    value = facts.get(f"{key}_at")
    return value if isinstance(value, str) and value.strip() else None


ROUTES = [
    ("/mints/{mint}/onchain", "GET", "read", mint_onchain),
    ("/cases/{case_id}/onchain", "GET", "read", case_onchain),
]
