"""Rules: version stacks, evidence, stats, approve and pause."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from fastapi.responses import JSONResponse

from prior.core.errors import PriorError
from prior.core.models import Case, Outcome, RuleChange, RuleScreen, RuleVersion
from prior.services.gate_stats import skipped_excess

from prior.api.routes.common import (
    POSITIVE_LABELS,
    Context,
    as_of,
    change_view,
    format_utc,
    limit,
    memory_item,
    outcomes_by_case,
    page,
    saved_usd,
)


def list_rules(ctx: Context) -> JSONResponse:
    cutoff = as_of(ctx.query)
    lineages = _lineages(ctx.store.memory_versions(cutoff), ctx.agent_id)
    cases, outcomes = _agent_cases(ctx, cutoff)
    changes = _own_changes(ctx, cutoff, lineages)
    rows = [
        _rule_out(versions, cases, outcomes, changes, cutoff)
        for versions in lineages.values()
        if _rule_matches(versions, ctx.query)
    ]
    rows.sort(key=lambda row: (row["handle"].lower(), row["rule_id"]))
    return page(rows, limit(ctx.query), ctx.query.get("cursor"))


def get_rule(ctx: Context, rule_id: str) -> JSONResponse:
    cutoff = as_of(ctx.query)
    lineages = _lineages(ctx.store.memory_versions(cutoff), ctx.agent_id)
    versions = _find(lineages, rule_id)
    if versions is None:
        raise PriorError("not_found", f"no rule {rule_id}")
    cases, outcomes = _agent_cases(ctx, cutoff)
    changes = _own_changes(ctx, cutoff, lineages)
    return JSONResponse(
        _rule_out(
            versions,
            cases,
            outcomes,
            changes,
            cutoff,
        )
    )


def approve_rule(ctx: Context, rule_id: str) -> JSONResponse:
    now = datetime.now(timezone.utc)
    lineages = _lineages(ctx.store.memory_versions(now), ctx.agent_id)
    versions = _find(lineages, rule_id)
    if versions is None:
        raise PriorError("not_found", f"no rule {rule_id}")
    target = _newest(versions, status="proposed")
    if target is None:
        if any(version.status in {"replaced", "revoked"} for version in versions):
            raise PriorError("conflict", "a replaced or revoked version is not approved")
        raise PriorError("invalid_request", "only a proposed version is approved", "status")
    old_current = _newest(versions, status="current")
    promoted = _next_version(
        target,
        now,
        versions,
        status="current",
        suffix="approved",
        valid_to=None,
        inputs=target.inputs or target.evidence,
    )
    ctx.store.record_rule(promoted)
    for replaced in (old_current, target):
        if replaced is not None:
            ctx.store.record_rule_change(
                RuleChange(
                    id=f"rch_{promoted.id}_{replaced.id}",
                    rule_version_id=replaced.id,
                    change="replaced",
                    at=now,
                    known_at=now,
                    synthetic=replaced.synthetic,
                )
            )
    return JSONResponse(memory_item(promoted))


def pause_rule(ctx: Context, rule_id: str) -> JSONResponse:
    now = datetime.now(timezone.utc)
    lineages = _lineages(ctx.store.memory_versions(now), ctx.agent_id)
    versions = _find(lineages, rule_id)
    if versions is None:
        raise PriorError("not_found", f"no rule {rule_id}")
    target = _newest(versions, status="current")
    if target is None:
        raise PriorError("invalid_request", "only a current version is paused", "status")
    paused = _next_version(
        target,
        now,
        versions,
        status="paused",
        suffix="paused",
        valid_to=None,
        inputs=target.inputs or target.evidence,
    )
    ctx.store.record_rule(paused)
    ctx.store.record_rule_change(
        RuleChange(
            id=f"rch_{paused.id}",
            rule_version_id=target.id,
            change="paused",
            at=now,
            known_at=now,
            synthetic=target.synthetic,
        )
    )
    return JSONResponse(memory_item(paused))


def reject_rule(ctx: Context, rule_id: str) -> JSONResponse:
    """Retire a proposed version. Only a proposal is rejected; a live one is not."""
    reason = ctx.body.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise PriorError("invalid_request", "reason is a string", "reason")
    now = datetime.now(timezone.utc)
    lineages = _lineages(ctx.store.memory_versions(now), ctx.agent_id)
    versions = _find(lineages, rule_id)
    if versions is None:
        raise PriorError("not_found", f"no rule {rule_id}")
    target = versions[-1]
    if target.status != "proposed":
        raise PriorError("conflict", "the newest version is not proposed", "status")
    rejected = _next_version(
        target,
        now,
        versions,
        status="revoked",
        suffix="rejected",
        valid_to=None,
        inputs=target.inputs or target.evidence,
    )
    ctx.store.record_rule(rejected)
    ctx.store.record_rule_change(
        RuleChange(
            id=f"rch_{rejected.id}",
            rule_version_id=target.id,
            change="rejected",
            at=now,
            known_at=now,
            synthetic=target.synthetic,
            reason=reason,
        )
    )
    return JSONResponse(memory_item(rejected))


def _lineages(versions: tuple[RuleVersion, ...], agent_id: str) -> dict[str, list[RuleVersion]]:
    lineages: dict[str, list[RuleVersion]] = {}
    for version in versions:
        if version.agent_id == agent_id:
            lineages.setdefault(version.rule_id, []).append(version)
    for versions in lineages.values():
        versions.sort(key=lambda item: (item.version, item.known_at, item.id))
    return lineages


def _find(lineages: Mapping[str, list[RuleVersion]], rule_id: str) -> list[RuleVersion] | None:
    for versions in lineages.values():
        if any(version.id == rule_id for version in versions):
            return versions
        if any(version.rule_id == rule_id or version.handle == rule_id for version in versions):
            return versions
    return None


def _newest(versions: list[RuleVersion], *, status: str) -> RuleVersion | None:
    found = [version for version in versions if version.status == status]
    if not found:
        return None
    return max(found, key=lambda version: (version.version, version.known_at, version.id))


def _next_version(
    target: RuleVersion,
    now: datetime,
    versions: list[RuleVersion],
    *,
    status: str,
    suffix: str,
    valid_to: datetime | None,
    inputs: tuple[str, ...],
) -> RuleVersion:
    return RuleVersion(
        id=f"{target.id}_{suffix}_{now.strftime('%Y%m%dT%H%M%S%f')}",
        rule_id=target.rule_id,
        handle=target.handle,
        agent_id=target.agent_id,
        subject_id=target.subject_id,
        kind=target.kind,
        version=max(version.version for version in versions) + 1,
        condition=target.condition,
        effect=target.effect,
        text=target.text,
        evidence=target.evidence,
        valid_from=now,
        valid_to=valid_to,
        known_at=now,
        inputs=inputs,
        status=status,
        synthetic=target.synthetic,
        screen=target.screen,
        tier=target.tier,
        review_at=target.review_at,
        expires_at=target.expires_at,
        regime_tags=target.regime_tags,
        inputs_versions=target.inputs_versions,
    )


def _agent_cases(ctx: Context, cutoff: datetime) -> tuple[tuple[Case, ...], dict[str, Outcome]]:
    """Cases and outcomes this agent owns. Stats must not credit another tenant's money.

    The view is asked for this agent, so another tenant's cases are not decoded on the call.
    """
    cases = tuple(
        case
        for case in ctx.store.visible_at(cutoff, agent_id=ctx.agent_id).cases
        if case.agent_id == ctx.agent_id
    )
    owned = {case.id for case in cases}
    outcomes = {
        case_id: outcome
        for case_id, outcome in outcomes_by_case(ctx.store, cutoff).items()
        if case_id in owned
    }
    return cases, outcomes


def _own_changes(
    ctx: Context,
    cutoff: datetime,
    lineages: Mapping[str, list[RuleVersion]],
) -> dict[str, RuleChange]:
    own = {version.id for versions in lineages.values() for version in versions}
    return {
        version_id: change
        for version_id, change in _changes(ctx.store.rule_changes(cutoff)).items()
        if version_id in own
    }


def _changes(changes: tuple[RuleChange, ...]) -> dict[str, RuleChange]:
    latest: dict[str, RuleChange] = {}
    for change in changes:
        found = latest.get(change.rule_version_id)
        if found is None or (change.at, change.id) > (found.at, found.id):
            latest[change.rule_version_id] = change
    return latest


def _rule_matches(versions: list[RuleVersion], query: Mapping[str, str]) -> bool:
    newest = versions[-1]
    if query.get("kind") and newest.kind != query.get("kind"):
        return False
    if query.get("status") and newest.status != query.get("status"):
        return False
    if query.get("subject") and newest.subject_id != query.get("subject"):
        return False
    if query.get("scope") == "agent" and newest.subject_id is not None:
        return False
    if query.get("scope") == "subject" and newest.subject_id is None:
        return False
    needle = query.get("q")
    if needle:
        text = f"{newest.handle} {newest.text}".lower()
        if needle.lower() not in text:
            return False
    return True


def _rule_out(
    versions: list[RuleVersion],
    cases: tuple[Case, ...],
    outcomes: Mapping[str, Outcome],
    changes: Mapping[str, RuleChange],
    cutoff: datetime,
) -> dict[str, Any]:
    newest = versions[-1]
    version_ids = {version.id for version in versions}
    evidence = _evidence(versions)
    stats = _stats(versions, version_ids, cases, outcomes, cutoff)
    return {
        "id": newest.rule_id,
        "rule_id": newest.rule_id,
        "handle": newest.handle,
        "agent_id": newest.agent_id,
        "subject_id": newest.subject_id,
        "kind": newest.kind,
        "status": newest.status,
        "version": newest.version,
        "text": newest.text,
        "condition": newest.condition,
        "effect": newest.effect.model_dump(mode="json"),
        "evidence": evidence,
        "evidence_count": len(evidence),
        "valid_from": format_utc(newest.valid_from),
        "valid_to": format_utc(newest.valid_to) if newest.valid_to else None,
        "known_at": format_utc(newest.known_at),
        "synthetic": newest.synthetic,
        "stats": stats,
        "versions": [
            {
                **memory_item(version),
                "change": change_view(changes[version.id]) if version.id in changes else None,
            }
            for version in versions
        ],
    }


def _evidence(versions: list[RuleVersion]) -> list[str]:
    seen: list[str] = []
    for version in versions:
        for case_id in version.evidence:
            if case_id not in seen:
                seen.append(case_id)
    return seen


def _measured(versions: list[RuleVersion]) -> RuleScreen | None:
    """The newest gate measurement in the lineage: written once, read, never rerun."""
    for version in reversed(versions):
        if version.screen is not None:
            return version.screen
    return None


def _stats(
    versions: list[RuleVersion],
    version_ids: set[str],
    cases: tuple[Case, ...],
    outcomes: Mapping[str, Outcome],
    cutoff: datetime,
) -> dict[str, Any]:
    fired = 0
    saved = 0.0
    missed = 0.0
    dumps = 0
    runners = 0
    fires_7d = [0] * 7
    excess = 0.0
    scored = 0
    skips = versions[-1].effect.type == "skip"
    today = cutoff.date()
    window_start = cutoff - timedelta(days=30)
    for case in cases:
        recalled = case.recalled
        if recalled is None:
            continue
        touched = [
            item
            for item in recalled.retrieved
            if item.type == "rule" and item.id in version_ids and item.matched is True
        ]
        if not touched:
            continue
        fired += 1
        days_back = (today - case.decided_at.date()).days
        if 0 <= days_back < 7:
            fires_7d[6 - days_back] += 1
        outcome = outcomes.get(case.id)
        if outcome is None or outcome.status == "pending":
            continue
        settled_at = getattr(outcome, "settled_at", None)
        if settled_at is not None and window_start < settled_at <= cutoff:
            value = skipped_excess(case) if skips else getattr(outcome.attribution, "excess_return_pct", None)
            if value is not None:
                excess += float(value)
                scored += 1
        if outcome.label == "dump_avoided":
            dumps += 1
            saved += saved_usd(outcome)
        elif outcome.label == "runner_missed":
            runners += 1
            missed += _missed(outcome)
    measured = _measured(versions)
    holdout = None if measured is None else measured.holdout
    interval = None if measured is None else measured.ci
    return {
        "fired": fired,
        "saved_usd": round(saved, 6),
        "missed_usd": round(missed, 6),
        "dumps_avoided": dumps,
        "runners_missed": runners,
        "hit_rate": round(saved / (saved + missed), 4) if saved + missed > 0 else 0.0,
        "fires_7d": fires_7d,
        "mean_edge_pct": None if measured is None else measured.mean_edge_pct,
        "ci": None if interval is None else interval.model_dump(mode="json"),
        "n_effective": None if measured is None else measured.n_effective,
        "p_value": None if measured is None else measured.p_value,
        "q_value": None if measured is None else measured.q_value,
        "holdout": None if holdout is None else holdout.model_dump(mode="json"),
        "excess_30d_pct": round(excess, 4) if scored else None,
    }


def _missed(outcome: Outcome) -> float:
    amount = outcome.counterfactual_pnl_usd
    if amount is None:
        amount = outcome.pnl_usd
    return max(0.0, amount or 0.0)


ROUTES = [
    ("/rules", "GET", "read", list_rules),
    ("/rules/{rule_id}", "GET", "read", get_rule),
    ("/rules/{rule_id}/approve", "POST", "decide", approve_rule),
    ("/rules/{rule_id}/pause", "POST", "decide", pause_rule),
    ("/rules/{rule_id}/reject", "POST", "decide", reject_rule),
]
