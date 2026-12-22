"""Shared request plumbing for the console routes: auth, scopes, bodies, paging, JSON."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from prior.api.ratelimit import RECALL_ROUTE, KeyRateLimiter
from prior.body import MAX_BODY_BYTES, read_limited_body
from prior.core.errors import PriorError
from prior.core.models import (
    ApiKey,
    Case,
    CaseAudit,
    Execution,
    LookaheadAudit,
    MemoryItem,
    Outcome,
    OutcomePending,
    RuleChange,
    RuleVersion,
)
from prior.core.time import as_utc, format_utc
from prior.sdk.models import new_id
from prior.sdk.time import parse_cutoff
from prior.store.sqlite import Store

Handler = Callable[..., JSONResponse | StreamingResponse]

WINDOWS: dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}

POSITIVE_LABELS = frozenset({"win", "resolved_yes"})

# The plans the server knows. Nothing reads these from an account, so a plan is a property
# of the deployment, named by PRIOR_PLAN; a null limit means unlimited.
PLANS: dict[str, dict[str, Any]] = {
    "dev": {"id": "dev", "name": "Developer", "cases_per_month": 10_000, "calls_per_day": 50_000},
    "self-hosted": {"id": "self-hosted", "name": "Self-hosted", "cases_per_month": None, "calls_per_day": None},
}
DEFAULT_PLAN = "dev"


def plan_entry() -> dict[str, Any] | None:
    """The plan this deployment reports: PRIOR_PLAN names it, unset is the default, an unknown name is no plan."""
    return PLANS.get(os.environ.get("PRIOR_PLAN", "").strip() or DEFAULT_PLAN)


@dataclass(frozen=True)
class Context:
    store: Store
    key: ApiKey
    body: dict[str, Any]
    query: Mapping[str, str]
    started: float
    headers: Mapping[str, str] = field(default_factory=dict)
    # The candle source an execution is measured against, when the deployment holds a key.
    prices: Any = None

    @property
    def agent_id(self) -> str | None:
        return self.key.agent_id


def include_routes(app) -> None:
    from prior.api.routes import (
        adapters,
        cases,
        checkbacks,
        distill,
        evals,
        health,
        keys,
        memory,
        overview,
        provision,
        recall,
        rules,
        solana,
        subjects,
        usage,
        whoami,
    )

    modules = (
        health,
        overview,
        usage,
        whoami,
        adapters,
        subjects,
        rules,
        memory,
        cases,
        checkbacks,
        solana,
        recall,
        keys,
        evals,
        distill,
        provision,
    )
    for module in modules:
        for path, method, scope, handler in module.ROUTES:
            register(
                app,
                path,
                method,
                scope,
                handler,
                limiter=app.state.limiter,
                prices=getattr(app.state, "prices", None),
            )


def handler_executor(app) -> ThreadPoolExecutor:
    """The one thread route handlers run on, made on first use and shut down with the app."""
    executor = getattr(app.state, "executor", None)
    if executor is None:
        # One worker, on purpose: a store is one SQLite connection, and a pool would let two
        # handlers take a transaction at once. The event loop stays free to answer `/livez`
        # and to accept the next request while a handler waits on the disk.
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="prior-api")
        app.state.executor = executor
        app.router.on_shutdown.append(lambda: executor.shutdown(wait=False, cancel_futures=True))
    return executor


def register(
    app,
    path: str,
    method: str,
    scope: str,
    handler: Handler,
    *,
    limiter: KeyRateLimiter,
    prices: Any = None,
) -> None:
    executor = handler_executor(app)
    for prefix in ("", "/v1"):
        for suffix in ("", "/") if path != "/" else ("",):
            full = f"{prefix}{path}{suffix}" or "/"
            app.add_api_route(
                full,
                _endpoint(app.state.store, path, method, scope, handler, limiter, executor, prices),
                methods=[method],
            )


def _endpoint(
    store: Store,
    route: str,
    method: str,
    scope: str,
    handler: Handler,
    limiter: KeyRateLimiter,
    executor: ThreadPoolExecutor,
    prices: Any = None,
):
    """Wrap a sync handler so it runs on the handler thread, never on the event loop.

    The store is synchronous SQLite and a decision is CPU: run in the event loop, one request
    held every other request — health checks included — until it finished.
    """

    async def run(work: Callable[[], JSONResponse | StreamingResponse]) -> Any:
        return await asyncio.get_running_loop().run_in_executor(executor, work)

    if scope == "public":

        def public_work(request: Request) -> JSONResponse | StreamingResponse:
            context = Context(
                store=store,
                key=None,
                body={},
                query=request.query_params,
                started=time.perf_counter(),
                headers=request.headers,
                prices=prices,
            )
            return handler(context, **request.path_params)

        async def public(request: Request):
            return await run(lambda: public_work(request))

        return public
    if method == "POST":

        def post_work(request: Request, body: dict[str, Any]) -> JSONResponse | StreamingResponse:
            started = time.perf_counter()
            context = _context(store, request, scope, body, started, prices)
            limiter.hit(context.key, recall=route == RECALL_ROUTE)
            idempotency = request.headers.get("idempotency-key")
            if idempotency and route != "/keys":
                cached = _cached(context, idempotency, method, route, body)
                if cached is not None:
                    return cached
            response = handler(context, **request.path_params)
            _record_call(context, request, response)
            if idempotency and route != "/keys" and response.status_code < 500:
                store.remember_idempotency(
                    context.key.id,
                    idempotency,
                    _fingerprint(method, route, body),
                    response.status_code,
                    response.body.decode(),
                    datetime.now(timezone.utc),
                )
            return response

        async def post(request: Request):
            body = _parse_body(await read_limited_body(request))
            return await run(lambda: post_work(request, body))

        return post

    def get_work(request: Request) -> JSONResponse | StreamingResponse:
        started = time.perf_counter()
        context = _context(store, request, scope, {}, started, prices)
        limiter.hit(context.key, recall=route == RECALL_ROUTE)
        response = handler(context, **request.path_params)
        _record_call(context, request, response)
        return response

    async def get(request: Request):
        return await run(lambda: get_work(request))

    return get


def _parse_body(raw: bytes) -> dict[str, Any]:
    if not raw:
        return {}
    if len(raw) > MAX_BODY_BYTES:
        raise PriorError("invalid_request", "body is too large", field="body")
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PriorError("invalid_request", "body is not JSON") from exc
    if not isinstance(loaded, dict):
        raise PriorError("invalid_request", "body must be an object")
    return loaded


def _context(
    store: Store,
    request: Request,
    scope: str,
    body: dict[str, Any],
    started: float,
    prices: Any = None,
) -> Context:
    header = request.headers.get("authorization", "")
    key = None
    if header.lower().startswith("bearer "):
        key = store.authenticate(header.split(" ", 1)[1].strip())
    if key is None or key.revoked_at is not None:
        raise PriorError("unauthorized", "missing or revoked key")
    if not _allows(key, scope):
        raise PriorError("forbidden_scope", f"{scope} scope is required")
    return Context(
        store=store,
        key=key,
        body=body,
        query=request.query_params,
        started=started,
        headers=request.headers,
        prices=prices,
    )


def _allows(key: ApiKey, scope: str) -> bool:
    """Admin covers every agent route; provision is service-only and is never implied by admin.

    A rule decision is its own scope on the route and needs admin from a user key. A guest key
    decides rules on its own sandbox without holding admin, which is the one thing "decide"
    grants it that no stored scope does.
    """
    if scope == "provision":
        return "provision" in key.scopes
    if scope == "decide":
        return key.key_kind == "guest" or "admin" in key.scopes
    return scope in key.scopes or "admin" in key.scopes


def _record_call(context: Context, request: Request, response: JSONResponse | StreamingResponse) -> None:
    context.store.record_api_call(
        key_id=context.key.id,
        agent_id=context.key.agent_id,
        method=request.method,
        path=request.url.path,
        status=response.status_code,
        now=datetime.now(timezone.utc),
    )


def _cached(context: Context, idempotency: str, method: str, route: str, body: dict[str, Any]):
    found = context.store.idempotency(context.key.id, idempotency)
    if found is None:
        return None
    body_hash, status, payload = found
    if body_hash != _fingerprint(method, route, body):
        raise PriorError("conflict", "idempotency key was used with a different body")
    return JSONResponse(json.loads(payload), status_code=status)


def _fingerprint(method: str, route: str, body: dict[str, Any]) -> str:
    return _hash({"method": method, "route": route, "body": body})


def _hash(body: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def as_of(query: Mapping[str, str]) -> datetime:
    value = query.get("as_of")
    if value is None:
        return datetime.now(timezone.utc)
    return as_utc(parse_cutoff(value))


def window(query: Mapping[str, str]) -> tuple[str, timedelta]:
    name = query.get("window") or "7d"
    if name not in WINDOWS:
        raise PriorError("invalid_request", "window must be 24h, 7d or 30d", field="window")
    return name, WINDOWS[name]


def limit(query: Mapping[str, str]) -> int:
    value = query.get("limit")
    if value is None:
        return 50
    try:
        parsed = int(value)
    except ValueError as exc:
        raise PriorError("invalid_request", "limit must be an integer", field="limit") from exc
    if parsed < 1:
        raise PriorError("invalid_request", "limit must be positive", field="limit")
    return min(parsed, 200)


def page(rows: list[dict[str, Any]], size: int, cursor: str | None) -> JSONResponse:
    start = 0
    if cursor:
        ids = [row.get("id") for row in rows]
        if cursor not in ids:
            raise PriorError("invalid_request", "cursor is not in this list", field="cursor")
        start = ids.index(cursor) + 1
    window_rows = rows[start : start + size]
    next_cursor = window_rows[-1].get("id") if len(rows) > start + size else None
    return JSONResponse({"items": window_rows, "next_cursor": next_cursor, "trace_id": new_id("tr")})


def keyset_page(
    items: list[Any],
    size: int,
    cursor: str | None,
    *,
    sort_value: Callable[[Any], float | None],
    id_of: Callable[[Any], str],
    render: Callable[[Any], dict[str, Any]],
    descending: bool = True,
    total: int | None = None,
) -> JSONResponse:
    """Page rows already ordered by (sort value, id ascending), which ties blank.

    The cursor is the last row's (sort value, id), so a page survives a new row landing
    ahead of it; `page` loses its place when the row set changes.
    """
    start = 0
    if cursor:
        value, last_id = _decode_cursor(cursor)
        start = len(items)
        for index, item in enumerate(items):
            if _follows(sort_value(item), id_of(item), value, last_id, descending):
                start = index
                break
    window = items[start : start + size]
    payload: dict[str, Any] = {
        "items": [render(item) for item in window],
        "next_cursor": (
            _encode_cursor(sort_value(window[-1]), id_of(window[-1])) if len(items) > start + size else None
        ),
        "trace_id": new_id("tr"),
    }
    if total is not None:
        payload["total"] = total
    return JSONResponse(payload)


def _encode_cursor(value: float | None, row_id: str) -> str:
    payload = json.dumps({"v": value, "i": row_id}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[float | None, str]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        loaded = json.loads(base64.urlsafe_b64decode(padded))
        value = loaded["v"]
        row_id = loaded["i"]
    except (ValueError, KeyError, TypeError) as exc:
        raise PriorError("invalid_request", "cursor is not valid for this list", field="cursor") from exc
    if not isinstance(row_id, str) or not isinstance(value, (int, float, type(None))):
        raise PriorError("invalid_request", "cursor is not valid for this list", field="cursor")
    return (None if value is None else float(value)), row_id


def _position(value: float | None, descending: bool) -> tuple[int, float]:
    if value is None:
        return (1, 0.0)
    return (0, -value if descending else value)


def _follows(
    value: float | None,
    row_id: str,
    cursor_value: float | None,
    cursor_id: str,
    descending: bool,
) -> bool:
    here = _position(value, descending)
    there = _position(cursor_value, descending)
    if here != there:
        return here > there
    return row_id > cursor_id


def error(
    status: int,
    error_type: str,
    message: str,
    field: str | None = None,
    code: str | None = None,
) -> JSONResponse:
    payload: dict[str, Any] = {"type": error_type, "message": message}
    if field:
        payload["field"] = field
    if code:
        payload["code"] = code
    return JSONResponse({"error": payload}, status_code=status)


EXPLORER_TX = "https://solscan.io/tx/"


def explorer_url(tx_sig: str | None) -> str | None:
    """The Solscan link a signature buys. One format, every read path."""
    return None if not tx_sig else f"{EXPLORER_TX}{tx_sig}"


def execution_out(execution: Execution) -> dict[str, Any]:
    """The stored execution plus the explorer link its signature buys."""
    dumped = execution.model_dump(mode="json")
    dumped["explorer_url"] = explorer_url(execution.tx_sig)
    return dumped


def case_out(case: Case, audit: CaseAudit | None = None, replay: dict[str, Any] | None = None) -> dict[str, Any]:
    dumped = case.model_dump(mode="json")
    if case.execution is not None:
        dumped["execution"] = execution_out(case.execution)
    recalled = dumped.get("recalled") or {}
    dumped["trace_id"] = recalled.get("trace_id") or f"tr_{case.id}"
    if audit is not None:
        dumped["audit"] = audit.model_dump(mode="json")
    if replay is not None:
        dumped["replay"] = replay
    return dumped


def audit_out(store: Store, case_id: str) -> CaseAudit:
    """The stored replay audit for one case: pending until the worker reads it, or on demand."""
    audit = store.replay_audit(case_id)
    if audit is None:
        return CaseAudit(state="pending")
    return CaseAudit(state="passed" if audit.passed else "failed", passed=audit.passed, violations=audit.violations)


def stored_replay(store: Store, case_id: str) -> dict[str, Any] | None:
    """The stored lookahead audit, or None until one has been recorded.

    A count row written before the body existed has nothing to show. The console reads this
    field and does not recompute the gate.
    """
    audit = store.replay_audit(case_id)
    if audit is None or audit.body is None:
        return None
    return replay_payload(LookaheadAudit.model_validate(audit.body))


def replay_payload(audit: LookaheadAudit) -> dict[str, Any]:
    """The one replay shape the console, the CLI and the SDK read."""
    dumped = audit.model_dump(mode="json")
    dumped["violations"] = [{"detail": item} for item in dumped.get("violations", [])]
    dumped["trace_id"] = f"tr_replay_{audit.case_id}"
    return dumped


def case_summary(case: Case) -> dict[str, Any]:
    """The list row the console reads: about 0.6 KB instead of the full case's 4.3 KB."""
    instrument = case.instrument
    size = case.size
    return {
        "id": case.id,
        "agent_id": case.agent_id,
        "subject_id": case.subject_id,
        "env": case.env,
        "kind": case.kind,
        "action": case.action,
        "instrument": {
            "chain": instrument.chain,
            "mint": instrument.mint,
            "symbol": instrument.symbol,
            "market_id": instrument.market_id,
            "venue": instrument.venue,
        },
        "decided_at": format_utc(case.decided_at),
        "size": (
            None
            if size is None
            else {
                "quote_ccy": size.quote_ccy,
                "quote_amount": size.quote_amount,
                "leverage": size.leverage,
                "probability": size.probability,
            }
        ),
        "warnings": list(case.warnings),
        "synthetic": case.synthetic,
        "execution": None if case.execution is None else summary_execution(case.execution),
        "outcome": summary_outcome(case.outcome),
    }


def summary_execution(execution: Execution) -> dict[str, Any]:
    """What a list row needs to price the trade.

    Fees and slippage are included so a page of cases can be netted without reading every case;
    fills and per-fill prices stay on the case. Both are optional in the model, so a response from
    before they were recorded still serialises as null rather than failing.
    """
    return {
        "status": execution.status,
        "tx_sig": execution.tx_sig,
        "explorer_url": explorer_url(execution.tx_sig),
        "filled_pct": execution.filled_pct,
        "fees_usd": execution.fees_usd,
        "slippage_pct": execution.slippage_pct,
    }


def summary_outcome(outcome: Outcome | OutcomePending | None) -> dict[str, Any] | None:
    if outcome is None:
        return None
    if isinstance(outcome, OutcomePending):
        return {"status": "pending"}
    attribution = outcome.attribution
    return {
        "status": outcome.status,
        "label": outcome.label,
        "pnl_usd": outcome.pnl_usd,
        "pnl_pct": outcome.pnl_pct,
        "counterfactual_pnl_usd": outcome.counterfactual_pnl_usd,
        "settled_at": format_utc(outcome.settled_at),
        "settled_by": outcome.settled_by,
        "disputed": outcome.disputed,
        "excess_return_pct": None if attribution is None else attribution.excess_return_pct,
        "benchmark_return_pct": None if attribution is None else attribution.benchmark_return_pct,
    }


def memory_item(rule: RuleVersion) -> dict[str, Any]:
    return MemoryItem(
        id=rule.id,
        handle=rule.handle,
        agent_id=rule.agent_id,
        kind=rule.kind,
        version=rule.version,
        status=rule.status,
        text=rule.text,
        known_at=rule.known_at,
        valid_from=rule.valid_from,
        valid_to=rule.valid_to,
        subject_id=rule.subject_id,
        evidence=rule.evidence,
        synthetic=rule.synthetic,
    ).model_dump(mode="json")


def memory_matches(rule: RuleVersion, query: Mapping[str, str]) -> bool:
    if query.get("rule_id") and rule.rule_id != query.get("rule_id") and rule.id != query.get("rule_id"):
        return False
    if query.get("kind") and rule.kind != query.get("kind"):
        return False
    if query.get("status") and rule.status != query.get("status"):
        return False
    if query.get("subject") and rule.subject_id != query.get("subject"):
        return False
    if query.get("scope") == "agent" and rule.subject_id is not None:
        return False
    if query.get("scope") == "subject" and rule.subject_id is None:
        return False
    return True


def saved_usd(outcome) -> float:
    if outcome is None or outcome.status == "pending" or outcome.label != "dump_avoided":
        return 0.0
    amount = outcome.counterfactual_pnl_usd
    if amount is None:
        amount = outcome.pnl_usd
    return max(0.0, -(amount or 0.0))


def missed_usd(outcome) -> float:
    if outcome is None or outcome.status == "pending" or outcome.label != "runner_missed":
        return 0.0
    amount = outcome.counterfactual_pnl_usd
    if amount is None:
        amount = outcome.pnl_usd
    return max(0.0, amount or 0.0)


def settled(outcome) -> bool:
    return outcome is not None and outcome.status != "pending"


def change_view(change: RuleChange) -> dict[str, Any]:
    return {"change": change.change, "at": format_utc(change.at)}


def sse_response(events: list[dict[str, Any]], headers: Mapping[str, str] | None = None) -> StreamingResponse:
    merged = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    merged.update(headers or {})

    def lines():
        for event in events:
            yield f"data: {json.dumps(event, default=str)}\n\n"

    return StreamingResponse(
        lines(),
        media_type="text/event-stream",
        headers=merged,
    )


def named_sse(
    events: Iterable[tuple[str, Mapping[str, Any]]], headers: Mapping[str, str] | None = None
) -> StreamingResponse:
    """Server-sent events carrying a name per event, yielded as the producer advances."""

    merged = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    merged.update(headers or {})

    def lines():
        for name, payload in events:
            yield f"event: {name}\ndata: {json.dumps(payload, default=str)}\n\n"

    return StreamingResponse(lines(), media_type="text/event-stream", headers=merged)


def step(name: str, status: str, ms: float, detail: str) -> dict[str, Any]:
    return {"step": name, "status": status, "ms": round(ms, 3), "detail": detail}


def wants_stream(query: Mapping[str, str]) -> bool:
    value = query.get("stream")
    return value is not None and value.lower() in {"1", "true", "yes"}


def outcomes_by_case(store: Store, cutoff: datetime) -> dict[str, Outcome]:
    latest: dict[str, Outcome] = {}
    for outcome in store.outcomes(cutoff):
        found = latest.get(outcome.case_id)
        if found is None or outcome.version > found.version:
            latest[outcome.case_id] = outcome
    return latest
