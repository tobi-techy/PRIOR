"""Subjects: list and detail with per-subject stats and rule overrides."""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse

from prior.core.errors import PriorError
from prior.core.models import Case, RuleVersion, Subject

from prior.api.routes.common import (
    POSITIVE_LABELS,
    Context,
    as_of,
    format_utc,
    limit,
    memory_item,
    page,
)


def list_subjects(ctx: Context) -> JSONResponse:
    cutoff = as_of(ctx.query)
    rows = [
        _subject_out(ctx, subject, cutoff)
        for subject in ctx.store.subjects(cutoff)
        if subject.agent_id == ctx.agent_id and _matches(subject, ctx.query.get("q"))
    ]
    return page(rows, limit(ctx.query), ctx.query.get("cursor"))


def get_subject(ctx: Context, subject_id: str) -> JSONResponse:
    cutoff = as_of(ctx.query)
    for subject in ctx.store.subjects(cutoff):
        if subject.agent_id != ctx.agent_id:
            continue
        if subject.id == subject_id or subject.external_id == subject_id:
            return JSONResponse(_subject_out(ctx, subject, cutoff))
    raise PriorError("not_found", f"no subject {subject_id}")


def _subject_out(ctx: Context, subject: Subject, cutoff) -> dict[str, Any]:
    cases = [case for case in ctx.store.cases(cutoff) if case.subject_id == subject.id and case.agent_id == ctx.agent_id]
    rules = [
        rule
        for rule in ctx.store.memory_versions(cutoff)
        if rule.agent_id == ctx.agent_id and rule.subject_id == subject.id
    ]
    stats = _stats(cases, rules)
    return {
        "id": subject.id,
        "external_id": subject.external_id,
        "address": subject.address,
        "agent_id": subject.agent_id,
        "known_at": format_utc(subject.known_at),
        "created_at": format_utc(subject.created_at),
        "synthetic": subject.synthetic,
        "stats": stats,
        "rules": [memory_item(rule) for rule in rules],
    }


def _stats(cases: list[Case], rules: list[RuleVersion]) -> dict[str, Any]:
    settled = [case for case in cases if case.outcome is not None and case.outcome.status != "pending"]
    pnl = sum(case.outcome.pnl_usd or 0.0 for case in settled if case.outcome is not None)
    wins = sum(1 for case in settled if case.outcome is not None and case.outcome.label in POSITIVE_LABELS)
    excess = [value for case in settled if (value := _excess(case)) is not None]
    last_trade = _last_trade(cases)
    return {
        "cases": len(cases),
        "settled": len(settled),
        "pnl_usd": round(pnl, 6),
        "trades": sum(1 for case in cases if case.action != "skip"),
        "skips": sum(1 for case in cases if case.action == "skip"),
        "win_rate": round(100.0 * wins / len(settled), 1) if settled else 0.0,
        "rules": sum(1 for rule in rules if rule.status == "current"),
        "rules_proposed": sum(1 for rule in rules if rule.status == "proposed"),
        "excess_vs_sol_pct": _mean_excess(excess),
        "last_trade_at": None if last_trade is None else format_utc(last_trade.decided_at),
        "last_trade": None
        if last_trade is None
        else {
            "case_id": last_trade.id,
            "symbol": last_trade.instrument.symbol,
            "action": last_trade.action,
        },
    }


def _mean_excess(values: list[float]) -> float | None:
    if not values:
        return None
    mean = round(sum(values) / len(values), 2)
    return 0.0 if mean == 0 else mean


def _excess(case: Case) -> float | None:
    attribution = None if case.outcome is None else case.outcome.attribution
    return None if attribution is None else attribution.excess_return_pct


def _last_trade(cases: list[Case]) -> Case | None:
    trades = [case for case in cases if case.action != "skip"]
    return max(trades, key=lambda case: (case.decided_at, case.id), default=None)


def _matches(subject: Subject, query: str | None) -> bool:
    if not query:
        return True
    needle = query.lower()
    return needle in subject.external_id.lower() or needle in subject.id.lower()


ROUTES = [
    ("/subjects", "GET", "read", list_subjects),
    ("/subjects/{subject_id}", "GET", "read", get_subject),
]
