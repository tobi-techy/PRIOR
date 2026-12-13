"""Response models. Every object the client returns has trace_id."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from prior.core.models import Instrument, Size, Snapshot
from prior.sdk.time import UtcDateTime

DecisionHint = Literal["skip", "size_down", "proceed", "size_x0.5", "max_leverage_3"]
Action = Literal[
    "buy",
    "sell",
    "skip",
    "bet_yes",
    "bet_no",
    "open_long",
    "open_short",
    "close",
]
Kind = Literal["spot", "prediction", "perp"]


class SdkModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class RuleHit(SdkModel):
    handle: str
    id: str | None = None
    version: int | None = None
    scope: str | None = None
    matched: bool | None = None
    effect: dict[str, Any] | None = None
    text: str | None = None
    evidence_count: int | None = None
    evidence_stats: dict[str, Any] | None = None
    known_at: UtcDateTime | None = None


class SimilarCase(SdkModel):
    id: str
    symbol: str | None = None
    label: str | None = None
    pnl_pct: float | None = None
    similarity: float | None = None
    known_at: UtcDateTime | None = None


class RecallResult(SdkModel):
    """Advice from one recall. degraded means the agent should not treat this as a stored trace."""

    trace_id: str
    decision_hint: DecisionHint | None = None
    size_multiplier: float | None = None
    rules: list[RuleHit] = Field(default_factory=list)
    playbooks: list[RuleHit] = Field(default_factory=list)
    similar_cases: list[SimilarCase] = Field(default_factory=list)
    ignored: list[dict[str, Any]] = Field(default_factory=list)
    limits: dict[str, Any] | None = None
    degraded: bool = False
    cutoff: UtcDateTime | None = None
    reason: str | None = None


class RecordedCase(SdkModel):
    """A record call's return. accepted is false when the store has not confirmed the write."""

    model_config = ConfigDict(extra="allow")

    id: str
    trace_id: str
    action: str
    queued: bool = False
    spilled: bool = False
    accepted: bool = True
    error: str | None = None
    warnings: list[str] = Field(default_factory=list)


class CaseSummary(SdkModel):
    model_config = ConfigDict(extra="allow")

    id: str
    trace_id: str
    action: str | None = None
    kind: str | None = None
    symbol: str | None = None
    mint: str | None = None
    subject_id: str | None = None
    decided_at: UtcDateTime | None = None
    outcome_label: str | None = None
    warnings: list[str] = Field(default_factory=list)


class CasePage(SdkModel):
    trace_id: str
    cases: list[CaseSummary]
    next_cursor: str | None = None


class CaseView(SdkModel):
    model_config = ConfigDict(extra="allow")

    id: str
    trace_id: str
    action: str | None = None
    kind: str | None = None
    decided_at: UtcDateTime | None = None
    outcome_label: str | None = None
    warnings: list[str] = Field(default_factory=list)


class ReplayAudit(SdkModel):
    """Lookahead audit. replay_match and violations have no default: a missing field is not a pass."""

    model_config = ConfigDict(extra="allow")

    trace_id: str
    case_id: str
    cutoff: UtcDateTime
    replay_match: bool
    violations: list[dict[str, Any]]
    max_known_at: UtcDateTime | None = None
    objects_touched: int | None = None
    excluded_as_future: dict[str, int] | None = None
    passed: bool | None = None
    visible: list[dict[str, Any]] = Field(default_factory=list)
    excluded: list[dict[str, Any]] = Field(default_factory=list)


class LeakViolation(SdkModel):
    as_of: UtcDateTime
    kind: str
    object_id: str
    detail: str


class LeakTestReport(SdkModel):
    """Time-honesty result from the store. passed has no default."""

    model_config = ConfigDict(extra="allow")

    trace_id: str
    passed: bool
    cutoffs_checked: int
    violations: list[LeakViolation]


def new_id(prefix: str) -> str:
    from uuid import uuid4

    return f"{prefix}_{uuid4().hex}"


def empty_recall(*, cutoff: datetime | None, reason: str) -> RecallResult:
    return RecallResult(
        trace_id=new_id("tr"),
        decision_hint=None,
        degraded=True,
        cutoff=cutoff,
        reason=reason,
    )
