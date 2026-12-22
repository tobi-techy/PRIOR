"""Ten tools. Each one calls the store. None of them keeps a copy of it."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Mapping
from uuid import uuid4

from pydantic import ValidationError

from prior import Prior
from prior.core.errors import PriorError
from prior.core.models import (
    Action,
    ApiKey,
    Case,
    Fill,
    Instrument,
    Page,
    PriorModel,
    RecallResult,
    Recalled,
    RuleChange,
    RuleEffect,
    RuleVersion,
    Size,
    Snapshot,
    UtcDateTime,
)
from prior.core.time import as_utc, format_utc
from prior.mcp import quota
from prior.sdk.time import parse_cutoff
from prior.services.consolidate import promotable
from prior.services.executions import append_execution
from prior.store import Store

_LIMIT = 50
_LIMIT_MAX = 200


class RuleLookup(PriorModel):
    versions: tuple[RuleVersion, ...]
    current_id: str | None


class _Record(PriorModel):
    agent_id: str
    action: Action
    instrument: Instrument
    decided_at: UtcDateTime
    snapshot: Snapshot
    recorded_at: UtcDateTime
    synthetic: bool
    id: str | None = None
    subject_id: str | None = None
    env: Literal["test", "live"] = "test"
    kind: Literal["spot", "prediction", "perp"] = "spot"
    reasoning: str | None = None
    known_at: UtcDateTime | None = None
    inputs: tuple[str, ...] = ()
    size: Size | None = None


class _Propose(PriorModel):
    agent_id: str
    handle: str
    condition: dict[str, Any]
    effect: RuleEffect
    text: str
    evidence: tuple[str, ...]
    known_at: UtcDateTime
    valid_from: UtcDateTime
    synthetic: bool
    subject_id: str | None = None
    kind: Literal["rule", "playbook"] = "rule"
    version: int = 1
    id: str | None = None
    rule_id: str | None = None


class _Trade(PriorModel):
    action: Action
    instrument: Instrument
    snapshot: Snapshot
    decided_at: UtcDateTime | None = None
    size: Size | None = None
    reasoning: str | None = None
    subject_id: str | None = None
    kind: Literal["spot", "prediction", "perp"] = "spot"
    env: Literal["test", "live"] | None = None


class _Execution(PriorModel):
    status: Literal["filled", "failed", "partial", "not_sent"]
    fills: tuple[Fill, ...] = ()
    filled_pct: float | None = None
    quote_price: float | None = None
    fill_price: float | None = None
    slippage_pct: float | None = None
    fees_usd: float | None = None
    tx_sig: str | None = None
    recorded_by: str | None = None
    # Accepted and ignored: the store stamps known_at, so a client cannot back-date an execution.
    known_at: UtcDateTime | None = None


def prior_recall(
    store: Store,
    *,
    agent_id: str,
    snapshot: Snapshot | dict[str, Any],
    as_of: datetime | str | None = None,
    subject_id: str | None = None,
    mint: str | None = None,
) -> RecallResult:
    seen = snapshot if isinstance(snapshot, Snapshot) else Snapshot.model_validate(snapshot)
    return Prior(store).recall(
        seen,
        _cutoff(as_of),
        agent_id=agent_id,
        subject_id=subject_id,
        mint=mint,
    )


def prior_record_case(store: Store, body: dict[str, Any], *, key: ApiKey | None = None) -> Case:
    refused = next((name for name in ("recalled", "outcome", "execution", "check_backs") if name in body), None)
    if refused is not None:
        raise PriorError(
            "invalid_request",
            "record writes a case; recall and outcomes come from the store",
            field=refused,
        )
    try:
        args = _Record.model_validate(body)
    except ValidationError as exc:
        raise _invalid(exc) from exc
    case = Case(
        id=args.id or f"case_{uuid4().hex}",
        agent_id=args.agent_id,
        subject_id=args.subject_id,
        env=key.env if key is not None else args.env,
        kind=args.kind,
        action=args.action,
        instrument=args.instrument,
        decided_at=args.decided_at,
        snapshot=args.snapshot,
        reasoning=args.reasoning,
        recorded_at=args.recorded_at,
        known_at=args.known_at or args.decided_at,
        inputs=args.inputs,
        synthetic=args.synthetic,
        size=args.size,
    )
    return Prior(store).record(case)


def prior_list_cases(
    store: Store,
    *,
    agent_id: str,
    env: str | None = None,
    as_of: datetime | str | None = None,
    kind: str | None = None,
    action: str | None = None,
    symbol: str | None = None,
    mint: str | None = None,
    subject_id: str | None = None,
    from_time: datetime | str | None = None,
    to_time: datetime | str | None = None,
    limit: int = _LIMIT,
    cursor: str | None = None,
) -> Page[Case]:
    if not agent_id:
        raise PriorError("invalid_request", "agent_id is required", field="agent_id")
    window = _bound(limit)
    cutoff = _cutoff(as_of)
    start_at = parse_cutoff(from_time) if from_time is not None else None
    end_at = parse_cutoff(to_time) if to_time is not None else None
    rows = [
        case
        for case in store.cases(cutoff)
        if case.agent_id == agent_id
        and (env is None or case.env == env)
        and (kind is None or case.kind == kind)
        and (action is None or case.action == action)
        and (symbol is None or case.instrument.symbol == symbol)
        and (mint is None or case.instrument.mint == mint)
        and (subject_id is None or case.subject_id == subject_id)
        and (start_at is None or case.decided_at >= start_at)
        and (end_at is None or case.decided_at <= end_at)
    ]
    start = 0
    if cursor:
        ids = [case.id for case in rows]
        if cursor not in ids:
            raise PriorError("invalid_request", "cursor is not in this list", field="cursor")
        start = ids.index(cursor) + 1
    page = rows[start : start + window]
    next_cursor = page[-1].id if len(rows) > start + window else None
    return Page(items=list(page), next_cursor=next_cursor)


def prior_get_rule(
    store: Store,
    *,
    agent_id: str,
    rule_id: str,
    as_of: datetime | str | None = None,
) -> RuleLookup:
    if not agent_id or not rule_id:
        raise PriorError("invalid_request", "agent_id and rule_id are required", field="rule_id")
    matched = [
        version
        for version in store.memory_versions(_cutoff(as_of))
        if version.agent_id == agent_id
        and (version.id == rule_id or version.rule_id == rule_id or version.handle == rule_id)
    ]
    if not matched:
        raise PriorError("not_found", f"no rule {rule_id}", field="rule_id")
    ordered = tuple(sorted(matched, key=lambda version: (version.version, version.id)))
    current = [version for version in ordered if version.status == "current"]
    return RuleLookup(
        versions=ordered,
        current_id=max(current, key=lambda version: version.version).id if current else None,
    )


def prior_propose_rule(store: Store, body: dict[str, Any]) -> RuleVersion:
    if body.get("status", "proposed") != "proposed":
        raise PriorError("invalid_request", "a proposal is not a current rule", field="status")
    try:
        args = _Propose.model_validate(body)
    except ValidationError as exc:
        raise _invalid(exc) from exc
    if not promotable(args.condition, args.known_at):
        raise PriorError(
            "invalid_request",
            "this condition matches every priced token",
            field="condition",
        )
    version = RuleVersion(
        id=args.id or f"rv_{uuid4().hex}",
        rule_id=args.rule_id or f"rule_{uuid4().hex}",
        handle=args.handle,
        agent_id=args.agent_id,
        subject_id=args.subject_id,
        kind=args.kind,
        version=args.version,
        condition=args.condition,
        effect=args.effect,
        text=args.text,
        evidence=args.evidence,
        valid_from=args.valid_from,
        known_at=args.known_at,
        inputs=args.evidence,
        status="proposed",
        synthetic=args.synthetic,
    )
    return store.record_rule(version)


def prior_check(
    store: Store,
    *,
    agent_id: str,
    trade: dict[str, Any],
    as_of: datetime | str | None = None,
    subject_id: str | None = None,
    key: ApiKey | None = None,
) -> dict[str, Any]:
    if not agent_id:
        raise PriorError("invalid_request", "agent_id is required", field="agent_id")
    try:
        args = _Trade.model_validate(trade)
    except ValidationError as exc:
        raise _invalid(exc) from exc
    seen = args.snapshot
    cutoff = _cutoff(as_of) if as_of is not None else as_utc(seen.seen_at)
    if as_utc(seen.seen_at) > cutoff:
        raise PriorError(
            "time_order_violation",
            "snapshot.seen_at must be at or before as_of",
            field="trade.snapshot.seen_at",
        )
    now = datetime.now(timezone.utc)
    remaining = quota.enforce(store, key=key, now=now) if key is not None else None
    decision = prior_recall(
        store,
        agent_id=agent_id,
        snapshot=seen,
        as_of=cutoff,
        subject_id=args.subject_id or subject_id,
        mint=args.instrument.mint,
    )
    case = Prior(store).record(
        Case(
            id=f"case_{uuid4().hex}",
            agent_id=agent_id,
            subject_id=args.subject_id or subject_id,
            env=key.env if key is not None else (args.env or "test"),
            kind=args.kind,
            action=args.action,
            instrument=args.instrument,
            decided_at=as_utc(args.decided_at) if args.decided_at is not None else cutoff,
            snapshot=seen,
            reasoning=args.reasoning,
            recorded_at=now,
            known_at=as_utc(args.decided_at) if args.decided_at is not None else cutoff,
            inputs=(),
            synthetic=True if key is None else key.synthetic,
            size=args.size,
            recalled=Recalled(
                trace_id=decision.trace_id,
                cutoff=decision.as_of,
                retrieved=decision.retrieved,
                max_known_at=decision.max_known_at,
            ),
            trace_id=decision.trace_id,
        )
    )
    return {
        "decision": decision.decision_hint,
        "size_multiplier": decision.size_multiplier,
        "fired": [view for view in decision.rules if view.get("matched") is True],
        "similar_cases": list(decision.similar_cases[:3]),
        "warnings": _warnings(seen, decision.as_of, decision),
        "trace_id": decision.trace_id,
        "case_id": case.id,
        "as_of": format_utc(decision.as_of),
        "checks_remaining": remaining,
    }


def prior_log(
    store: Store,
    *,
    agent_id: str,
    case_id: str,
    execution: dict[str, Any],
    key: ApiKey | None = None,
) -> dict[str, Any]:
    if not case_id:
        raise PriorError("invalid_request", "case_id is required", field="case_id")
    if not isinstance(execution, dict):
        raise PriorError("invalid_request", "execution must be an object", field="execution")
    try:
        args = _Execution.model_validate(execution)
    except ValidationError as exc:
        raise _invalid(exc) from exc
    record = store.decision_record(case_id)
    # The server owns the clock: a client-supplied known_at cannot back-date an execution. The
    # signature check and de-duplication are the REST route's, so both surfaces agree on one row.
    row, _ = append_execution(
        store,
        case_id=case_id,
        agent_id=agent_id,
        body=args.model_dump(exclude_none=True),
        synthetic=key.synthetic if key is not None else record.synthetic,
    )
    return {
        "case_id": row.case_id,
        "version": row.version,
        "status": row.status,
        "trace_id": record.trace_id,
    }


def prior_rules(
    store: Store,
    *,
    agent_id: str,
    as_of: datetime | str | None = None,
    limit: int = _LIMIT,
    cursor: str | None = None,
) -> dict[str, Any]:
    if not agent_id:
        raise PriorError("invalid_request", "agent_id is required", field="agent_id")
    clock = _cutoff(as_of) if as_of is not None else datetime.now(timezone.utc)
    rows = [_rule_view(version) for version in store.memory_versions(clock) if version.agent_id == agent_id]
    rows.sort(key=lambda row: (row["handle"].lower(), row["rule_id"], row["version"]))
    return _page(rows, _bound(limit), cursor)


def prior_approve_rule(store: Store, *, agent_id: str, rule_id: str) -> dict[str, Any]:
    if not rule_id:
        raise PriorError("invalid_request", "rule_id is required", field="rule_id")
    now = datetime.now(timezone.utc)
    versions = _find(_lineages(store.memory_versions(now), agent_id), rule_id)
    if versions is None:
        raise PriorError("not_found", f"no rule {rule_id}", field="rule_id")
    target = _newest(versions, status="proposed")
    if target is None:
        if any(version.status in {"replaced", "revoked"} for version in versions):
            raise PriorError("conflict", "a replaced or revoked version is not approved")
        raise PriorError("invalid_request", "only a proposed version is approved", field="status")
    old_current = _newest(versions, status="current")
    promoted = _next_version(versions, target, now, status="current", suffix="approved")
    store.record_rule(promoted)
    for replaced in (old_current, target):
        if replaced is not None:
            store.record_rule_change(
                RuleChange(
                    id=f"rch_{promoted.id}_{replaced.id}",
                    rule_version_id=replaced.id,
                    change="replaced",
                    at=now,
                    known_at=now,
                    synthetic=replaced.synthetic,
                )
            )
    return {
        "rule": _rule_view(promoted),
        "change": "replaced",
        "replaced": [version.id for version in (old_current, target) if version is not None],
        "at": format_utc(now),
    }


def prior_reject_rule(store: Store, *, agent_id: str, rule_id: str) -> dict[str, Any]:
    if not rule_id:
        raise PriorError("invalid_request", "rule_id is required", field="rule_id")
    now = datetime.now(timezone.utc)
    versions = _find(_lineages(store.memory_versions(now), agent_id), rule_id)
    if versions is None:
        raise PriorError("not_found", f"no rule {rule_id}", field="rule_id")
    target = _newest(versions, status="proposed")
    if target is None:
        raise PriorError("conflict", "only a proposed version is rejected")
    store.record_rule_change(
        RuleChange(
            id=f"rch_{target.id}_rejected_{now.strftime('%Y%m%dT%H%M%S%f')}",
            rule_version_id=target.id,
            change="revoked",
            at=now,
            known_at=now,
            synthetic=target.synthetic,
        )
    )
    return {
        "rule": _rule_view(target),
        "change": "revoked",
        "at": format_utc(now),
    }


def _warnings(seen: Snapshot, cutoff: datetime, decision: RecallResult) -> list[str]:
    notes: list[str] = []
    if decision.degraded:
        notes.append("retrieval was degraded; this check did not see the whole store")
    if decision.decision_hint == "skip" and not any(view.get("matched") is True for view in decision.rules):
        notes.append("skip comes from settled outcomes that lost, not from a fired rule")
    for name, fact in sorted(seen.facts.items()):
        unknown = _known_after(fact, cutoff)
        if unknown is not None:
            notes.append(
                f"fact {name} is only known at {format_utc(unknown)}, after as_of, so it was treated as missing"
            )
    return notes


def _known_after(fact: Any, cutoff: datetime) -> datetime | None:
    if not isinstance(fact, Mapping) or "value" not in fact or "known_at" not in fact:
        return None
    try:
        known = _cutoff(fact["known_at"])
    except PriorError:
        return None
    return known if known > cutoff else None


def _rule_view(version: RuleVersion) -> dict[str, Any]:
    return {
        "id": version.id,
        "rule_id": version.rule_id,
        "handle": version.handle,
        "agent_id": version.agent_id,
        "subject_id": version.subject_id,
        "kind": version.kind,
        "version": version.version,
        "status": version.status,
        "text": version.text,
        "condition": version.condition,
        "effect": version.effect.model_dump(mode="json"),
        "evidence": list(version.evidence),
        "valid_from": format_utc(version.valid_from),
        "valid_to": format_utc(version.valid_to) if version.valid_to is not None else None,
        "known_at": format_utc(version.known_at),
        "synthetic": version.synthetic,
    }


def _lineages(versions: tuple[RuleVersion, ...], agent_id: str) -> dict[str, list[RuleVersion]]:
    lineages: dict[str, list[RuleVersion]] = {}
    for version in versions:
        if version.agent_id == agent_id:
            lineages.setdefault(version.rule_id, []).append(version)
    for stack in lineages.values():
        stack.sort(key=lambda item: (item.version, item.known_at, item.id))
    return lineages


def _find(lineages: Mapping[str, list[RuleVersion]], rule_id: str) -> list[RuleVersion] | None:
    for stack in lineages.values():
        if any(version.id == rule_id for version in stack):
            return stack
        if any(version.rule_id == rule_id or version.handle == rule_id for version in stack):
            return stack
    return None


def _newest(stack: list[RuleVersion], *, status: str) -> RuleVersion | None:
    found = [version for version in stack if version.status == status]
    if not found:
        return None
    return max(found, key=lambda version: (version.version, version.known_at, version.id))


def _next_version(
    stack: list[RuleVersion],
    target: RuleVersion,
    now: datetime,
    *,
    status: str,
    suffix: str,
) -> RuleVersion:
    return RuleVersion(
        id=f"{target.id}_{suffix}_{now.strftime('%Y%m%dT%H%M%S%f')}",
        rule_id=target.rule_id,
        handle=target.handle,
        agent_id=target.agent_id,
        subject_id=target.subject_id,
        kind=target.kind,
        version=max(version.version for version in stack) + 1,
        condition=target.condition,
        effect=target.effect,
        text=target.text,
        evidence=target.evidence,
        valid_from=now,
        valid_to=None,
        known_at=now,
        inputs=target.inputs or target.evidence,
        status=status,
        synthetic=target.synthetic,
        screen=target.screen,
        tier=target.tier,
        review_at=target.review_at,
        expires_at=target.expires_at,
        regime_tags=target.regime_tags,
        inputs_versions=target.inputs_versions,
    )


def _page(items: list[dict[str, Any]], window: int, cursor: str | None) -> dict[str, Any]:
    start = 0
    if cursor:
        ids = [item["id"] for item in items]
        if cursor not in ids:
            raise PriorError("invalid_request", "cursor is not in this list", field="cursor")
        start = ids.index(cursor) + 1
    page = items[start : start + window]
    return {"items": page, "next_cursor": page[-1]["id"] if len(items) > start + window else None}


def call_tool(
    store: Store,
    name: str,
    arguments: dict[str, Any] | None,
    *,
    key: ApiKey | None = None,
) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise PriorError("invalid_request", "arguments must be an object", field="arguments")
    if name not in TOOLS:
        raise PriorError("not_found", f"unknown tool {name}", field="name")
    if name == "prior_check":
        result: Any = prior_check(
            store,
            agent_id=arguments["agent_id"],
            trade=arguments["trade"],
            as_of=arguments.get("as_of"),
            subject_id=arguments.get("subject_id"),
            key=key,
        )
    elif name == "prior_log":
        result = prior_log(
            store,
            agent_id=arguments["agent_id"],
            case_id=arguments["case_id"],
            execution=arguments["execution"],
            key=key,
        )
    elif name == "prior_rules":
        result = prior_rules(
            store,
            agent_id=arguments["agent_id"],
            as_of=arguments.get("as_of"),
            limit=arguments.get("limit", _LIMIT),
            cursor=arguments.get("cursor"),
        )
    elif name == "prior_approve_rule":
        result = prior_approve_rule(
            store,
            agent_id=arguments["agent_id"],
            rule_id=arguments.get("rule_id") or arguments.get("handle") or "",
        )
    elif name == "prior_reject_rule":
        result = prior_reject_rule(
            store,
            agent_id=arguments["agent_id"],
            rule_id=arguments.get("rule_id") or arguments.get("handle") or "",
        )
    elif name == "prior_recall":
        result = prior_recall(
            store,
            agent_id=arguments["agent_id"],
            snapshot=arguments["snapshot"],
            as_of=arguments.get("as_of"),
            subject_id=arguments.get("subject_id"),
            mint=arguments.get("mint"),
        )
    elif name == "prior_record_case":
        result = prior_record_case(store, arguments, key=key)
    elif name == "prior_list_cases":
        result = prior_list_cases(
            store,
            agent_id=arguments["agent_id"],
            env=key.env if key is not None else None,
            as_of=arguments.get("as_of"),
            kind=arguments.get("kind"),
            action=arguments.get("action"),
            symbol=arguments.get("symbol"),
            mint=arguments.get("mint"),
            subject_id=arguments.get("subject_id"),
            from_time=arguments.get("from"),
            to_time=arguments.get("to"),
            limit=arguments.get("limit", _LIMIT),
            cursor=arguments.get("cursor"),
        )
    elif name == "prior_get_rule":
        result = prior_get_rule(
            store,
            agent_id=arguments["agent_id"],
            rule_id=arguments.get("rule_id") or arguments.get("handle") or "",
            as_of=arguments.get("as_of"),
        )
    else:
        result = prior_propose_rule(store, arguments)
    if isinstance(result, PriorModel):
        return result.model_dump(mode="json")
    return result

def _cutoff(value: datetime | str | None) -> datetime:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise PriorError("invalid_request", "as_of is required", field="as_of")
    return as_utc(parse_cutoff(value))


def _bound(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise PriorError("invalid_request", "limit must be a positive integer", field="limit")
    return min(value, _LIMIT_MAX)


def _invalid(exc: ValidationError) -> PriorError:
    first = exc.errors()[0]
    loc = first.get("loc") or ()
    field = ".".join(str(part) for part in loc) or None
    return PriorError("invalid_request", str(first.get("msg") or "invalid tool arguments"), field=field)


def _schema(
    name: str,
    title: str,
    description: str,
    properties: dict[str, Any],
    required: list[str],
    *,
    read_only: bool,
) -> dict[str, Any]:
    return {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": properties,
            "required": required,
        },
        "annotations": {
            "readOnlyHint": read_only,
            "destructiveHint": False,
            "idempotentHint": read_only,
            "openWorldHint": False,
        },
    }


_STRING = {"type": "string"}
_OBJECT = {"type": "object"}

TOOLS: dict[str, dict[str, Any]] = {
    "prior_recall": _schema(
        "prior_recall",
        "Recall",
        "Read rules visible at as_of from the store. Advises skip or proceed. Does not decide and does not write. as_of is required.",
        {
            "agent_id": _STRING,
            "snapshot": {
                "type": "object",
                "properties": {"seen_at": _STRING, "facts": _OBJECT},
                "required": ["seen_at"],
            },
            "as_of": _STRING,
            "subject_id": _STRING,
            "mint": _STRING,
        },
        ["agent_id", "snapshot", "as_of"],
        read_only=True,
    ),
    "prior_record_case": _schema(
        "prior_record_case",
        "Record case",
        "Append a case to the store. The attached recall is computed by the store. An outcome is not accepted.",
        {
            "agent_id": _STRING,
            "action": _STRING,
            "instrument": _OBJECT,
            "decided_at": _STRING,
            "snapshot": _OBJECT,
            "recorded_at": _STRING,
            "synthetic": {"type": "boolean"},
            "id": _STRING,
            "subject_id": _STRING,
            "env": {"type": "string", "enum": ["test", "live"]},
            "kind": {"type": "string", "enum": ["spot", "prediction", "perp"]},
            "reasoning": _STRING,
            "known_at": _STRING,
            "inputs": {"type": "array", "items": _STRING},
            "size": _OBJECT,
        },
        ["agent_id", "action", "instrument", "decided_at", "snapshot", "recorded_at", "synthetic"],
        read_only=False,
    ),
    "prior_list_cases": _schema(
        "prior_list_cases",
        "List cases",
        "List cases the store can see at as_of for one agent. A missing as_of is an error.",
        {
            "agent_id": _STRING,
            "as_of": _STRING,
            "kind": _STRING,
            "action": _STRING,
            "symbol": _STRING,
            "mint": _STRING,
            "subject_id": _STRING,
            "from": _STRING,
            "to": _STRING,
            "limit": {"type": "integer", "minimum": 1},
            "cursor": _STRING,
        },
        ["agent_id", "as_of"],
        read_only=True,
    ),
    "prior_get_rule": _schema(
        "prior_get_rule",
        "Get rule",
        "Read rule versions knowable at as_of. rule_id takes a version id, the logical rule id or the handle. A missing as_of is an error. current_id is null when every visible version is still a proposal.",
        {
            "agent_id": _STRING,
            "rule_id": _STRING,
            "handle": _STRING,
            "as_of": _STRING,
        },
        ["agent_id", "as_of"],
        read_only=True,
    ),
    "prior_propose_rule": _schema(
        "prior_propose_rule",
        "Propose rule",
        "Append a proposed rule version. Does not promote. A proposal is never a current rule, and recall ignores it.",
        {
            "agent_id": _STRING,
            "handle": _STRING,
            "condition": _OBJECT,
            "effect": _OBJECT,
            "text": _STRING,
            "evidence": {"type": "array", "items": _STRING},
            "known_at": _STRING,
            "valid_from": _STRING,
            "synthetic": {"type": "boolean"},
            "subject_id": _STRING,
            "kind": {"type": "string", "enum": ["rule", "playbook"]},
            "version": {"type": "integer"},
            "id": _STRING,
            "rule_id": _STRING,
        },
        ["agent_id", "handle", "condition", "effect", "text", "evidence", "known_at", "valid_from", "synthetic"],
        read_only=False,
    ),
    "prior_check": _schema(
        "prior_check",
        "Check trade",
        (
            "Call before every trade. Reads the store at as_of, applies the deterministic policy, writes the case "
            "with the recall attached, and returns the decision, the rules that fired, and the case id for prior_log. "
            "as_of defaults to trade.snapshot.seen_at. Respect skip. On size_down, halve size."
        ),
        {
            "agent_id": _STRING,
            "trade": {
                "type": "object",
                "properties": {
                    "action": _STRING,
                    "instrument": _OBJECT,
                    "snapshot": _OBJECT,
                    "decided_at": _STRING,
                    "size": _OBJECT,
                    "reasoning": _STRING,
                    "subject_id": _STRING,
                    "kind": {"type": "string", "enum": ["spot", "prediction", "perp"]},
                    "env": {"type": "string", "enum": ["test", "live"]},
                },
                "required": ["action", "instrument", "snapshot"],
            },
            "as_of": _STRING,
            "subject_id": _STRING,
        },
        ["agent_id", "trade"],
        read_only=False,
    ),
    "prior_log": _schema(
        "prior_log",
        "Log execution",
        (
            "Call after the trade. Appends one execution version to a case this agent owns and never edits the case. "
            "Read the decision first: prior_check returns the case id. The server stamps known_at. "
            "A tx_sig must be a base58 Solana signature of 87 or 88 characters, and the same signature twice "
            "returns the row already stored."
        ),
        {
            "agent_id": _STRING,
            "case_id": _STRING,
            "execution": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": ["filled", "failed", "partial", "not_sent"]},
                    "fills": {"type": "array", "items": _OBJECT},
                    "filled_pct": {"type": "number"},
                    "quote_price": {"type": "number"},
                    "fill_price": {"type": "number"},
                    "slippage_pct": {"type": "number"},
                    "fees_usd": {"type": "number"},
                    "tx_sig": _STRING,
                    "recorded_by": _STRING,
                },
                "required": ["status"],
            },
        },
        ["agent_id", "case_id", "execution"],
        read_only=False,
    ),
    "prior_rules": _schema(
        "prior_rules",
        "List rules",
        "List the rule versions one agent can see at as_of. Read only. as_of defaults to now.",
        {
            "agent_id": _STRING,
            "as_of": _STRING,
            "limit": {"type": "integer", "minimum": 1},
            "cursor": _STRING,
        },
        ["agent_id"],
        read_only=True,
    ),
    "prior_approve_rule": _schema(
        "prior_approve_rule",
        "Approve rule",
        (
            "Promote a proposed rule version to current and replace the one it replaces. "
            "A replaced or revoked version is a conflict, never approved."
        ),
        {"agent_id": _STRING, "rule_id": _STRING, "handle": _STRING},
        ["agent_id"],
        read_only=False,
    ),
    "prior_reject_rule": _schema(
        "prior_reject_rule",
        "Reject rule",
        "Reject a proposed rule version so recall never uses it. Only a proposed version is rejected.",
        {"agent_id": _STRING, "rule_id": _STRING, "handle": _STRING},
        ["agent_id"],
        read_only=False,
    ),
}
