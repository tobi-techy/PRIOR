"""Guest sandboxes: a demo agent cloned per guest, and the janitor that closes expired ones.

The clone is written through the store's own writers, so a sandbox row is shaped exactly like
the row it was copied from. Every id that scopes data to an agent is re-keyed, which is what
keeps one guest's writes invisible to another and to the canonical demo agent.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from prior.core.errors import PriorError
from prior.core.models import Agent, ApiKey, Case, EvalSummary, KeyCreator, RuleVersion
from prior.core.time import as_utc
from prior.sdk.models import new_id
from prior.services.settle import settle_from_readings
from prior.store.sqlite import Store

GUEST_PREFIX = "guest_"
SANDBOX_TTL_SECONDS = 3600
GUEST_SCOPES = ("read", "recall", "record")
GUEST_KEY_NAME = "guest sandbox"
GUEST_ENV = "live"


@dataclass(frozen=True, slots=True)
class Sandbox:
    """What a guest gets back: their own agent, a key scoped to it, and when both expire."""

    agent_id: str
    key_id: str
    token: str
    expires_at: datetime
    cases: int
    rules: int
    evals: int


@dataclass(frozen=True, slots=True)
class CloneReport:
    cases: int
    rules: int
    evals: int


@dataclass(frozen=True, slots=True)
class Prepared:
    """A guest agent that already holds its clone and has no key yet: what the pool builds."""

    agent_id: str
    cases: int
    rules: int
    evals: int


def guest_agent_id() -> str:
    return f"{GUEST_PREFIX}{secrets.token_hex(6)}"


def prepare_sandbox(
    store: Store,
    *,
    base_agent_id: str,
    now: datetime,
    agent_id: str | None = None,
) -> Prepared:
    """Clone `base_agent_id` onto a guest agent and mint nothing.

    The pool builds these ahead of time, so a guest's first paint only pays for a claim.
    """
    base = store.agent(base_agent_id)
    if base is None:
        raise PriorError("not_found", f"no agent {base_agent_id}", field="agent_id")
    clock = as_utc(now)
    guest_id = agent_id or guest_agent_id()
    with store.batch():
        store.record_agent(
            Agent(
                id=guest_id,
                name=f"Guest sandbox of {base.name}",
                created_at=clock,
                account_id=base.account_id,
            )
        )
        cloned = clone_agent(store, base_agent_id=base_agent_id, guest_id=guest_id, now=clock)
    return Prepared(agent_id=guest_id, cases=cloned.cases, rules=cloned.rules, evals=cloned.evals)


def mint_guest_key(
    store: Store,
    *,
    agent_id: str,
    now: datetime,
    ttl_seconds: int = SANDBOX_TTL_SECONDS,
    created_by: KeyCreator | None = None,
    cases: int = 0,
    rules: int = 0,
    evals: int = 0,
) -> Sandbox:
    """Give a prepared guest agent the key it sees the console through."""
    clock = as_utc(now)
    if store.agent(agent_id) is None:
        raise PriorError("not_found", f"no agent {agent_id}", field="agent_id")
    expires_at = clock + timedelta(seconds=ttl_seconds)
    key, token = store.issue_key(
        name=GUEST_KEY_NAME,
        env=GUEST_ENV,
        scopes=GUEST_SCOPES,
        agent_id=agent_id,
        synthetic=False,
        now=clock,
        created_by=created_by,
        kind="guest",
        expires_at=expires_at,
    )
    return Sandbox(
        agent_id=agent_id,
        key_id=key.id,
        token=token,
        expires_at=expires_at,
        cases=cases,
        rules=rules,
        evals=evals,
    )


def open_sandbox(
    store: Store,
    *,
    base_agent_id: str,
    now: datetime,
    ttl_seconds: int = SANDBOX_TTL_SECONDS,
    created_by: KeyCreator | None = None,
) -> Sandbox:
    """Clone `base_agent_id` into a fresh guest agent and mint its key."""
    prepared = prepare_sandbox(store, base_agent_id=base_agent_id, now=now)
    return mint_guest_key(
        store,
        agent_id=prepared.agent_id,
        now=now,
        ttl_seconds=ttl_seconds,
        created_by=created_by,
        cases=prepared.cases,
        rules=prepared.rules,
        evals=prepared.evals,
    )


def clone_agent(
    store: Store,
    *,
    base_agent_id: str,
    guest_id: str,
    now: datetime,
    limit: int | None = None,
) -> CloneReport:
    """Copy one agent's cases, readings, outcomes, traces, rules and evals onto `guest_id`.

    `limit` copies only the newest that many cases, for a copy that has to land in one request.
    Cases `guest_id` already holds are skipped, so a copy that was cut short can be asked again.
    """
    clock = as_utc(now)
    cases = tuple(case for case in store.cases(clock) if case.agent_id == base_agent_id)
    if limit is not None:
        cases = tuple(sorted(cases, key=lambda case: (case.decided_at, case.id))[-limit:])
    held = {case.id for case in store.cases(clock) if case.agent_id == guest_id}
    case_ids = {case.id: _rekey(case.id, guest_id) for case in cases}
    fresh = tuple(case for case in cases if case_ids[case.id] not in held)
    for case in fresh:
        _clone_case(store, case, guest_id=guest_id, case_ids=case_ids, now=clock)
    rule_ids = _clone_rules(store, base_agent_id=base_agent_id, guest_id=guest_id, case_ids=case_ids, now=clock)
    evals = _clone_evals(store, base_agent_id=base_agent_id, guest_id=guest_id, case_ids=case_ids, now=clock)
    return CloneReport(cases=len(fresh), rules=len(rule_ids), evals=evals)


def reap(store: Store, *, now: datetime) -> tuple[tuple[str, str | None], ...]:
    """Revoke every expired guest key and name the sandboxes it held.

    The store is append-only, so a sandbox is closed by revoking its key rather than by
    deleting its rows: a guest's cases stay readable to nobody but the audit trail.
    """
    clock = as_utc(now)
    closed: list[tuple[str, str | None]] = []
    for key in store.list_keys(clock):
        if key.key_kind != "guest" or key.revoked_at is not None:
            continue
        if key.expires_at is None or key.expires_at > clock:
            continue
        store.revoke_key(key.id, clock)
        closed.append((key.id, key.agent_id))
    return tuple(closed)


def _rekey(case_id: str, guest_id: str) -> str:
    return f"{case_id}--{guest_id}"


def _clone_case(
    store: Store,
    case: Case,
    *,
    guest_id: str,
    case_ids: dict[str, str],
    now: datetime,
) -> None:
    base = store.decision_record(case.id)
    new_id_ = case_ids[base.id]
    recalled = base.recalled
    if recalled is not None:
        recalled = recalled.model_copy(update={"trace_id": new_id("tr")})
    execution = base.execution
    if execution is not None:
        execution = execution.model_copy(update={"case_id": new_id_})
    clone = base.model_copy(
        update={
            "id": new_id_,
            "agent_id": guest_id,
            "env": GUEST_ENV,
            "recalled": recalled,
            "execution": execution,
            "check_backs": (),
            "outcome": None,
            "warnings": case.warnings,
        }
    )
    store.record_case(clone)
    due = {checkback.horizon: checkback.id for checkback in store.case_checkbacks(new_id_)}
    for horizon, base_checkback in ((row.horizon, row.id) for row in store.case_checkbacks(base.id)):
        for reading in store.checkback_readings(base_checkback):
            expected = due.get(horizon)
            if expected is None:
                continue
            store.append_checkback_reading(
                reading.model_copy(
                    update={"id": new_id("cbr"), "checkback_id": expected, "case_id": new_id_}
                )
            )
    found = tuple(reading for horizon in due for reading in store.checkback_readings(due[horizon]))
    outcome = settle_from_readings(store.decision_record(new_id_), found, previous=None)
    if outcome is not None:
        store.record_outcome(outcome)
    _clone_traces(store, base_id=base.id, new_id_=new_id_, now=now)


def _clone_traces(store: Store, *, base_id: str, new_id_: str, now: datetime) -> None:
    payload = store.recall_trace(base_id, now)
    if payload is None:
        return
    trace_id = new_id("tr")
    rewritten = _rewrite(payload, {base_id: new_id_, str(payload.get("trace_id")): trace_id})
    store.record_recall_trace(trace_id, new_id_, now, rewritten)


def _rewrite(value: Any, mapping: dict[str, str]) -> Any:
    """Rewrite the ids a payload cites, so a copied trace never points at the copied-from agent."""
    if isinstance(value, dict):
        return {key: _rewrite(item, mapping) for key, item in value.items()}
    if isinstance(value, list):
        return [_rewrite(item, mapping) for item in value]
    if isinstance(value, str):
        found = mapping.get(value)
        if found is not None:
            return found
        for old, new in mapping.items():
            value = value.replace(old, new)
        return value
    return value


def _clone_rules(
    store: Store,
    *,
    base_agent_id: str,
    guest_id: str,
    case_ids: dict[str, str],
    now: datetime,
) -> tuple[str, ...]:
    cloned: list[str] = []
    held = {rule.id for rule in store.rule_versions(now) if rule.agent_id == guest_id}
    for rule in store.rule_versions(now):
        if rule.agent_id != base_agent_id or f"{rule.id}--{guest_id}" in held:
            continue
        copy = rule.model_copy(
            update={
                "id": f"{rule.id}--{guest_id}",
                "rule_id": f"{rule.rule_id}--{guest_id}",
                "agent_id": guest_id,
                "evidence": _remap(rule.evidence, case_ids),
                "inputs": _remap(rule.inputs, case_ids),
            }
        )
        store.record_rule(copy)
        cloned.append(copy.id)
    return tuple(cloned)


def _remap(ids: tuple[str, ...], case_ids: dict[str, str]) -> tuple[str, ...]:
    return tuple(case_ids[item] for item in ids if item in case_ids)


def publish_frozen(store: Store, *, now: datetime, agent_id: str | None = None) -> int:
    """Record the frozen public comparison for the agents this store already holds.

    The numbers come from `evals/report.json`. An agent the store does not hold is not published,
    and a second call does not replace a row the store already has.
    """

    from evals.report import public_report, read

    path = Path("evals/report.json")
    if not path.is_file():
        rooted = next(
            (parent / "evals" / "report.json" for parent in Path(__file__).resolve().parents if (parent / "evals" / "report.json").is_file()),
            None,
        )
        path = rooted if rooted is not None else path
    if not path.is_file():
        return 0
    report = read(path)
    held = {case.agent_id for case in store.cases(now)}
    count = 0
    for agent in report.agents:
        if agent_id is not None and agent.agent_id != agent_id:
            continue
        if agent.agent_id not in held:
            continue
        if store.published_eval(agent.agent_id, now) is not None:
            continue
        store.publish_eval(agent.agent_id, public_report(report, agent.agent_id), report.as_of)
        count += 1
    return count


def _clone_evals(
    store: Store,
    *,
    base_agent_id: str,
    guest_id: str,
    case_ids: dict[str, str],
    now: datetime,
) -> int:
    if store.evals(now, agent_id=guest_id):
        return 0
    count = 0
    for report in store.evals(now, agent_id=base_agent_id):
        copy: EvalSummary = report.model_copy(
            update={
                "id": new_id("eval"),
                "dataset": guest_id,
                "trace_id": new_id("tr"),
                "disagreements": _remap(report.disagreements, case_ids),
            }
        )
        store.save_eval(copy)
        count += 1
    return count


def guest_keys(store: Store, *, now: datetime) -> tuple[ApiKey, ...]:
    """Every guest key, live or revoked: what the janitor and the report read."""
    return tuple(key for key in store.list_keys(now) if key.key_kind == "guest")
