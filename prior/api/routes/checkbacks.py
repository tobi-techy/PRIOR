"""Check-backs: every visible check-back across this agent's cases."""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse

from prior.core.errors import PriorError
from prior.core.models import Case, CheckBack
from prior.core.time import format_utc
from prior.sdk.models import new_id

from prior.api.routes.common import Context, as_of, limit, page


ORDERS = ("due_at_asc", "due_at_desc", "known_at_asc", "known_at_desc")
PRIMARY_HORIZON = {"spot": "24h", "perp": "close", "prediction": "resolution"}
STATUSES = ("pending", "settled", "failed", "expired")


def list_checkbacks(ctx: Context) -> JSONResponse:
    view = ctx.query.get("view")
    if view not in (None, "joined"):
        raise PriorError("invalid_request", "view must be joined", field="view")
    if view == "joined":
        return _joined(ctx)
    cutoff = as_of(ctx.query)
    wanted = ctx.query.get("status")
    rows = [
        item.model_dump(mode="json")
        for case in ctx.store.cases(cutoff)
        if case.agent_id == ctx.agent_id
        for item in case.check_backs
        if wanted is None or item.status == wanted
    ]
    return page(rows, limit(ctx.query), ctx.query.get("cursor"))


def _joined(ctx: Context) -> JSONResponse:
    query = ctx.query
    status = query.get("status")
    if status is not None and status not in STATUSES:
        raise PriorError(
            "invalid_request", f"status must be one of {', '.join(STATUSES)}", field="status"
        )
    cutoff = as_of(query)
    order = query.get("sort") or ("known_at_desc" if status == "settled" else "due_at_asc")
    if order not in ORDERS:
        raise PriorError("invalid_request", f"sort must be one of {', '.join(ORDERS)}", field="sort")
    overdue = query.get("overdue")
    if overdue not in (None, "true", "false"):
        raise PriorError("invalid_request", "overdue must be true or false", field="overdue")
    rows = ctx.store.agent_checkbacks(
        cutoff,
        ctx.agent_id,
        status=status,
        horizon=query.get("horizon"),
        case_id=query.get("case_id"),
        overdue=overdue == "true",
        order=order,
    )
    window, cursor = _window(rows, limit(query), query.get("cursor"))
    cases = ctx.store.cases_by_id([item.case_id for item in window], cutoff)
    handles = _handles(ctx, cutoff)
    return JSONResponse(
        {
            "items": [
                _row(
                    item,
                    cases[item.case_id],
                    handles,
                    _next_retry(ctx.store, item.id),
                )
                for item in window
                if item.case_id in cases
            ],
            "next_cursor": cursor,
            "trace_id": new_id("tr"),
        }
    )


def _window(rows: tuple[CheckBack, ...], size: int, cursor: str | None) -> tuple[tuple[CheckBack, ...], str | None]:
    start = 0
    if cursor:
        ids = [item.id for item in rows]
        if cursor not in ids:
            raise PriorError("invalid_request", "cursor is not in this list", field="cursor")
        start = ids.index(cursor) + 1
    window = rows[start : start + size]
    next_cursor = window[-1].id if len(rows) > start + size and window else None
    return window, next_cursor


def _handles(ctx: Context, cutoff) -> dict[str, tuple[str, str]]:
    return {
        rule.id: (rule.rule_id, rule.handle)
        for rule in ctx.store.memory_versions(cutoff)
        if rule.agent_id == ctx.agent_id
    }


def _next_retry(store: Any, checkback_id: str) -> str | None:
    """The next retry the last reading scheduled, or None when none is scheduled."""
    readings = store.checkback_readings(checkback_id)
    latest = readings[-1] if readings else None
    if latest is None or latest.next_retry_at is None:
        return None
    return format_utc(latest.next_retry_at)


def _row(
    item: CheckBack,
    case: Case,
    handles: dict[str, tuple[str, str]],
    next_retry_at: str | None = None,
) -> dict[str, Any]:
    decision_price = _fact(case, "price_usd")
    decision_sol = _fact(case, "sol_price_usd")
    token_move = _move(decision_price, item.price_usd)
    sol_move = _move(decision_sol, item.sol_price_usd)
    excess = None if token_move is None or sol_move is None else token_move - sol_move
    return {
        "id": item.id,
        "case_id": item.case_id,
        "horizon": item.horizon,
        "deciding": item.horizon == _deciding(case),
        "status": item.status,
        "due_at": format_utc(item.due_at),
        "known_at": format_utc(item.known_at),
        "attempts": item.attempts,
        "error": item.error,
        "source": item.source,
        "next_retry_at": next_retry_at,
        "case": {
            "action": case.action,
            "kind": case.kind,
            "size_usd": None if case.size is None else case.size.quote_amount,
            "subject_id": case.subject_id,
            "instrument": {
                "symbol": case.instrument.symbol,
                "venue": case.instrument.venue,
                "chain": case.instrument.chain,
            },
            "decided_at": format_utc(case.decided_at),
            "seen_at": format_utc(case.snapshot.seen_at),
            "execution_status": "paper" if case.execution is None else case.execution.status,
        },
        "decided_by": _decided_by(case, handles),
        "price": {"at_decision": decision_price, "at_check": item.price_usd},
        "sol": {"at_decision": decision_sol, "at_check": item.sol_price_usd},
        "token_move_pct": token_move,
        "sol_move_pct": sol_move,
        "excess_pct": excess,
        "outcome": None if item.status != "settled" or excess is None else _outcome(case, excess),
        "effect_usd": _effect(case, excess),
        # Realised money and its cost, so a caller can aggregate per rule without re-reading cases.
        "pnl_usd": _pnl(case),
        "fees_usd": None if case.execution is None else case.execution.fees_usd,
    }


def _fact(case: Case, name: str) -> float | None:
    value = case.snapshot.facts.get(name)
    return None if value is None else float(value)


def _move(before: float | None, after: float | None) -> float | None:
    if before is None or after is None or before == 0:
        return None
    return (after - before) / before * 100


def _outcome(case: Case, excess: float) -> str:
    if case.action == "skip":
        return "saved" if excess < 0 else "missed"
    return "correct_take" if excess >= 0 else "bad_take"


def _pnl(case: Case) -> float | None:
    """Realised P&L once the case is settled; None while it is pending."""
    outcome = case.outcome
    if outcome is None or getattr(outcome, "status", None) == "pending":
        return None
    return getattr(outcome, "pnl_usd", None)


def _effect(case: Case, excess: float | None) -> float | None:
    if excess is None or case.size is None:
        return None
    effect = case.size.quote_amount * excess / 100
    return -effect if case.action == "skip" else effect


def _deciding(case: Case) -> str | None:
    """The horizon whose reading decides this case. A pending outcome names none."""
    settled_by = getattr(case.outcome, "settled_by", None)
    if settled_by:
        prefix, _, horizon = settled_by.partition(":")
        if prefix == "checkback" and horizon:
            return horizon
    primary = PRIMARY_HORIZON.get(case.kind)
    horizons = {item.horizon for item in case.check_backs}
    if primary in horizons:
        return primary
    open_items = [item for item in case.check_backs if item.status == "pending"]
    if open_items:
        return min(open_items, key=lambda item: item.due_at).horizon
    return None


def _decided_by(case: Case, handles: dict[str, tuple[str, str]]) -> dict[str, Any]:
    for item in (case.recalled.retrieved if case.recalled is not None else ()):
        if item.type == "rule" and item.matched and item.id in handles:
            rule_id, handle = handles[item.id]
            return {"kind": "rule", "rule_id": rule_id, "handle": handle, "version_id": item.id}
    return {"kind": "agent"}


ROUTES = [
    ("/checkbacks", "GET", "read", list_checkbacks),
]
