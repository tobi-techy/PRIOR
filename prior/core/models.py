"""Case, Outcome, Rule version, and Subject. Every stored object has known_at."""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, model_validator
from pydantic.functional_validators import BeforeValidator

from prior.core.time import as_utc, format_utc, parse_utc

OutcomeLabel = Literal[
    "win",
    "loss",
    "flat",
    "dump_avoided",
    "runner_missed",
    "rug",
    "resolved_yes",
    "resolved_no",
]
# A rug is a total loss the same way a loss is: the money is gone.
LOSS_LABELS: frozenset[str] = frozenset({"loss", "rug"})
RuleTier = Literal["provisional", "validated"]
Action = Literal["buy", "sell", "skip", "bet_yes", "bet_no", "open_long", "open_short", "close"]


def _ensure_utc(value: Any) -> datetime:
    if isinstance(value, str):
        return parse_utc(value)
    if isinstance(value, datetime):
        return as_utc(value)
    raise ValueError("timestamp must be a datetime or ISO-8601 string")


UtcDateTime = Annotated[
    datetime,
    BeforeValidator(_ensure_utc),
    PlainSerializer(format_utc, when_used="json"),
]


class PriorModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Instrument(PriorModel):
    chain: str = "solana"
    mint: str = Field(min_length=1)
    symbol: str = Field(min_length=1)
    market_id: str | None = None
    venue: str | None = None


class Snapshot(PriorModel):
    seen_at: UtcDateTime
    facts: dict[str, Any] = Field(default_factory=dict)


class RetrievedItem(PriorModel):
    type: Literal["rule", "playbook", "case"]
    id: str = Field(min_length=1)
    handle: str | None = None
    known_at: UtcDateTime
    matched: bool | None = None
    score: float | None = None


class Recalled(PriorModel):
    trace_id: str = Field(min_length=1)
    cutoff: UtcDateTime
    retrieved: tuple[RetrievedItem, ...] = ()
    max_known_at: UtcDateTime | None = None
    # The token the neighbours were retrieved on, so replay rebuilds the same query even
    # when the snapshot carries no mint fact. Absent on records written before it.
    mint: str | None = None


class OutcomePending(PriorModel):
    case_id: str
    status: Literal["pending"] = "pending"


class Attribution(PriorModel):
    """Computed by the check-back runner. Callers do not supply the benchmark return."""

    benchmark: str | None = None
    benchmark_return_pct: float | None = None
    """The return of a position you did not take: holding SOL over the same window for a spot case, or
    the side the market priced as more likely, bought at its implied price, for a prediction case.
    `None` when the runner could not price it."""
    excess_return_pct: float | None = None
    """`decision_return_pct - benchmark_return_pct`, with a skip counted as a return of `0`. This is the
    field that answers whether skipping was right, and a skip never counts as a decision that lost."""
    execution_cost_pct: float | None = None
    decision_return_pct: float | None = None
    """The return of the action the case recorded, priced at settlement. For a skip it is a
    counterfactual rather than that decision: a prediction skip is priced as a `bet_yes` at the implied
    price and a spot skip as though the token had been held, so a skip on a favourite that lost reads
    `-100.0`. `None` when the runner could not price it."""
    intent_met: bool | None = None
    luck_flag: Literal[
        "good_decision_bad_outcome",
        "bad_decision_good_outcome",
        "consistent",
        "unclear",
    ] = "unclear"
    decision_quality: float | None = None
    refused_by: str | None = None
    refusal_evidence: tuple[str, ...] = ()
    counterfactual_pct: float | None = None
    screen_margins: dict[str, tuple[float, float]] = Field(default_factory=dict)


class Outcome(PriorModel):
    case_id: str = Field(min_length=1)
    version: int = Field(ge=1)
    settled_at: UtcDateTime
    settled_by: str = "manual"
    label: OutcomeLabel
    pnl_usd: float | None = None
    pnl_pct: float | None = None
    price_path: dict[str, float] = Field(default_factory=dict)
    brier: float | None = None
    funding_paid_usd: float | None = None
    counterfactual_pnl_usd: float | None = None
    known_at: UtcDateTime
    status: Literal["open", "partially_settled", "settled", "superseded"] = "settled"
    attribution: Attribution | None = None
    disputed: bool = False
    inputs: tuple[str, ...] = ()
    synthetic: bool


CaseOutcome = Annotated[Outcome | OutcomePending, Field(discriminator="status")]


class RuleEffect(PriorModel):
    type: Literal["skip", "size_multiplier", "max_leverage", "exit_at", "prefer"]
    value: float | None = None


class ScreenInterval(PriorModel):
    """The bootstrap interval the gate measured, in percent."""

    low: float
    high: float
    level: float = 0.95


class HoldoutScreen(PriorModel):
    """The gate's held-out arm, when the holdout had enough cases to score."""

    n: int
    mean_edge_pct: float | None = None
    ci_low: float | None = None
    ci_high: float | None = None


class RuleScreen(PriorModel):
    """What the gate measured on the candidate that became this version.

    Consolidation writes it once, so a rules read never reruns the bootstrap.
    """

    mean_edge_pct: float | None = None
    ci: ScreenInterval | None = None
    n_effective: float | None = None
    p_value: float | None = None
    q_value: float | None = None
    holdout: HoldoutScreen | None = None

    @classmethod
    def of(cls, measured: Any) -> RuleScreen:
        """The payload for one `gate_stats.Screen`, read by attribute, not by import."""
        stats = measured.stats
        holdout = measured.holdout
        interval = None
        if stats.ci_low is not None and stats.ci_high is not None:
            interval = ScreenInterval(low=stats.ci_low, high=stats.ci_high)
        return cls(
            mean_edge_pct=stats.mean_edge,
            ci=interval,
            n_effective=stats.n_effective,
            p_value=measured.p_value,
            q_value=measured.q_value,
            holdout=None
            if holdout is None
            else HoldoutScreen(
                n=holdout.n,
                mean_edge_pct=holdout.mean_edge,
                ci_low=holdout.ci_low,
                ci_high=holdout.ci_high,
            ),
        )


class RuleVersion(PriorModel):
    id: str = Field(min_length=1)
    rule_id: str = Field(min_length=1)
    handle: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    subject_id: str | None = None
    kind: Literal["rule", "playbook"] = "rule"
    version: int = Field(default=1, ge=1)
    condition: dict[str, Any]
    effect: RuleEffect
    text: str
    evidence: tuple[str, ...]
    valid_from: UtcDateTime
    valid_to: UtcDateTime | None = None
    known_at: UtcDateTime
    inputs: tuple[str, ...] = ()
    status: Literal["proposed", "current", "replaced", "revoked", "paused"] = "current"
    synthetic: bool
    screen: RuleScreen | None = None
    tier: RuleTier = "validated"
    """Provisional versions advise (size_down / evidence) but never hard-skip; validated skip.
    Versions written before tiers existed read as validated: they cleared the full gate."""
    review_at: UtcDateTime | None = None
    expires_at: UtcDateTime | None = None
    regime_tags: tuple[str, ...] = ()
    inputs_versions: tuple[str, ...] = ()
    """Evidence pinned as `case_id#vN`, so a superseded outcome cannot rewrite a rule's screen."""


class Size(PriorModel):
    quote_ccy: str = "USDC"
    quote_amount: float
    leverage: float | None = None
    probability: float | None = None


class Fill(PriorModel):
    qty: float
    price: float
    at: UtcDateTime


class Execution(PriorModel):
    case_id: str = Field(min_length=1)
    version: int = Field(ge=1)
    status: Literal["filled", "failed", "partial", "not_sent"]
    fills: tuple[Fill, ...] = ()
    filled_pct: float | None = None
    quote_price: float | None = None
    fill_price: float | None = None
    slippage_pct: float | None = None
    fees_usd: float | None = None
    tx_sig: str | None = None
    recorded_by: str | None = None
    known_at: UtcDateTime
    synthetic: bool


QualityStatus = Literal["measured", "not_measured"]


class ExecutionQuality(PriorModel):
    """What one fill cost against CoinGecko's price for the minute it landed in.

    A read model, like the execution it measures: a stored case never carries one. `status` is
    "measured" only when a real candle was read for the fill minute; every other outcome stores
    the reason and no price at all, so nothing here is ever estimated.
    """

    case_id: str = Field(min_length=1)
    execution_version: int = Field(ge=1)
    version: int = Field(ge=1)
    status: QualityStatus
    known_at: UtcDateTime
    source: str | None = None
    endpoint: str | None = None
    candle_time: UtcDateTime | None = None
    reference_price: float | None = None
    fill_price: float | None = None
    fill_at: UtcDateTime | None = None
    side: Literal["buy", "sell"] | None = None
    qty: float | None = None
    notional_usd: float | None = None
    slippage_bps: float | None = None
    slippage_usd: float | None = None
    fees_usd: float | None = None
    total_cost_usd: float | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _measured_carries_its_numbers(self) -> "ExecutionQuality":
        if self.status == "measured" and (
            self.reference_price is None or self.fill_price is None or self.slippage_bps is None
        ):
            raise ValueError("a measured record carries reference_price, fill_price and slippage_bps")
        return self


class QualityPending(PriorModel):
    """A fill with no measurement stored yet: recorded before a price source was wired in."""

    status: Literal["pending"]


class CheckBack(PriorModel):
    """A scheduled read. `known_at` on a settled row is the read time, never `due_at`."""

    id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    horizon: str = Field(min_length=1)
    due_at: UtcDateTime
    status: Literal["pending", "settled", "failed", "expired"] = "pending"
    known_at: UtcDateTime
    price_usd: float | None = None
    liquidity_usd: float | None = None
    sol_price_usd: float | None = None
    resolution: Literal["yes", "no"] | None = None
    implied_probability: float | None = None
    source: str | None = None
    attempts: int = 0
    error: str | None = None
    event_at: UtcDateTime | None = None
    synthetic: bool = False


class CheckBackReading(PriorModel):
    id: str = Field(min_length=1)
    checkback_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    horizon: str
    due_at: UtcDateTime
    status: Literal["settled", "failed", "expired"]
    known_at: UtcDateTime
    attempts: int = Field(ge=1)
    price_usd: float | None = None
    liquidity_usd: float | None = None
    sol_price_usd: float | None = None
    resolution: Literal["yes", "no"] | None = None
    resolve_at: UtcDateTime | None = None
    source: str | None = None
    error: str | None = None
    next_retry_at: UtcDateTime | None = None
    late: bool = False
    synthetic: bool = False


class RuleChange(PriorModel):
    id: str = Field(min_length=1)
    rule_version_id: str = Field(min_length=1)
    change: Literal["replaced", "revoked", "paused", "rejected", "resumed"]
    at: UtcDateTime
    known_at: UtcDateTime
    synthetic: bool
    reason: str | None = None


class KeyCreator(PriorModel):
    """Who issued a key: the key that asked for it, or the CLI."""

    key_id: str | None = None
    name: str | None = None
    cli: bool | None = None

    @model_validator(mode="after")
    def _one_origin(self) -> KeyCreator:
        if (self.key_id is None) == (self.cli is None):
            raise ValueError("a key is created by a key or by the cli, never both or neither")
        if self.cli is not None and self.cli is not True:
            raise ValueError("cli is only ever true")
        return self


KeyKind = Literal["user", "session", "service", "bootstrap", "guest"]


class ApiKey(PriorModel):
    """Public key row. The secret and its hash are not fields."""

    id: str = Field(min_length=1)
    name: str
    prefix: str = Field(min_length=1)
    env: Literal["test", "live"]
    scopes: tuple[Literal["record", "recall", "read", "admin", "provision"], ...]
    agent_id: str | None = Field(default=None, min_length=1)
    created_at: UtcDateTime
    known_at: UtcDateTime
    revoked_at: UtcDateTime | None = None
    synthetic: bool
    created_by: KeyCreator | None = None
    last_used_at: UtcDateTime | None = None
    kind: KeyKind | None = None
    expires_at: UtcDateTime | None = None

    @property
    def key_kind(self) -> str:
        """A key written before kinds existed is a user key."""
        return self.kind or "user"


class Agent(PriorModel):
    """An agent the keys are scoped to. Written by `prior keys create` when it is named."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    owner_name: str | None = None
    owner_email: str | None = None
    created_at: UtcDateTime
    account_id: str | None = None


class Account(PriorModel):
    """A console user. `external_id` is the console's user id and the upsert key."""

    id: str = Field(min_length=1)
    external_id: str = Field(min_length=1)
    email: str | None = None
    name: str | None = None
    created_at: UtcDateTime


class CaseWarning(PriorModel):
    """One stage's warning about one case. Append-only; reads union the stages."""

    id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    stage: Literal["record", "settle", "replay"]
    text: str = Field(min_length=1)
    known_at: UtcDateTime
    synthetic: bool


class ArmSummary(PriorModel):
    name: str = Field(min_length=1)
    metrics: dict[str, float | int | None] = Field(default_factory=dict)


class EvalDaySeries(PriorModel):
    """One arm's running excess at the close of one decision day."""

    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    arm: str = Field(min_length=1)
    cumulative_excess_pct: float


class EvalSummary(PriorModel):
    id: str = Field(min_length=1)
    dataset: str | None = None
    mode: str | None = None
    arms: tuple[ArmSummary, ...] = ()
    cases: int | None = None
    series: tuple[EvalDaySeries, ...] | None = None
    holdout: dict[str, dict[str, float | int | None]] = Field(default_factory=dict)
    deltas: dict[str, dict[str, float | None]] = Field(default_factory=dict)
    disagreements: tuple[str, ...] = ()
    known_at: UtcDateTime
    trace_id: str | None = None
    synthetic: bool


class Heartbeat(PriorModel):
    """What the worker last measured. A field it did not measure is null, never a guess."""

    last_checkback_at: UtcDateTime | None = None
    last_distill_at: UtcDateTime | None = None
    due: int | None = None
    deferred: int | None = None
    failed: int | None = None
    expired: int | None = None


class MemoryItem(PriorModel):
    id: str = Field(min_length=1)
    handle: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    kind: Literal["rule", "playbook"] = "rule"
    version: int = Field(ge=1)
    status: Literal["proposed", "current", "replaced", "revoked", "paused"]
    text: str
    known_at: UtcDateTime
    valid_from: UtcDateTime
    valid_to: UtcDateTime | None = None
    subject_id: str | None = None
    evidence: tuple[str, ...] = ()
    synthetic: bool


class Subject(PriorModel):
    id: str = Field(min_length=1)
    external_id: str = Field(min_length=1)
    address: str | None = None
    agent_id: str = Field(min_length=1)
    known_at: UtcDateTime
    created_at: UtcDateTime
    synthetic: bool


class Intent(PriorModel):
    """The move a decision meant to make: the target it wanted, the stop it refused, and by when."""

    horizon: str = Field(min_length=1)
    target_pct: float = Field(gt=0)
    stop_pct: float = Field(lt=0)


class CaseAudit(PriorModel):
    """Where a case's replay audit stands. A stored case never carries one: reads fill it."""

    state: Literal["pending", "passed", "failed"]
    passed: bool | None = None
    violations: int | None = Field(default=None, ge=0)


class Diagnostic(PriorModel):
    """Agent-declared case data that the store keeps out of the hot path: skip thresholds, funding.

    Callers used to smuggle these through snapshot.facts; a named field keeps settlement honest
    without widening the fact vocabulary rules search.
    """

    dump_threshold_pct: float | None = None
    runner_threshold_pct: float | None = None
    funding_paid_usd: float | None = None


class Case(PriorModel):
    id: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    subject_id: str | None = None
    env: Literal["test", "live"] = "test"
    kind: Literal["spot", "prediction", "perp"] = "spot"
    action: Action
    arm: str | None = None
    instrument: Instrument
    decided_at: UtcDateTime
    snapshot: Snapshot
    reasoning: str | None = None
    intent: Intent | None = None
    recalled: Recalled | None = None
    recorded_at: UtcDateTime
    known_at: UtcDateTime
    inputs: tuple[str, ...] = ()
    synthetic: bool
    size: Size | None = None
    execution: Execution | None = None
    check_backs: tuple[CheckBack, ...] = ()
    warnings: tuple[str, ...] = ()
    trace_id: str | None = None
    outcome: CaseOutcome | None = None
    audit: CaseAudit | None = None
    received_at: UtcDateTime | None = None
    """Server receipt time, stamped by the store at write (= recorded_at, unconditionally
    overwriting any caller value). Never caller-supplied."""
    diagnostics: Diagnostic | None = None
    execution_quality: ExecutionQuality | QualityPending | None = None
    """How the fill priced against CoinGecko's minute candle. A stored case never carries one:
    reads fill it, and it stays pending until the fill has been measured."""


T = TypeVar("T")


class Page(PriorModel, Generic[T]):
    items: list[T]
    next_cursor: str | None = None
    trace_id: str | None = None
    total: int | None = None


class RecallResult(PriorModel):
    trace_id: str
    as_of: UtcDateTime
    decision_hint: Literal["skip", "size_down", "proceed"]
    size_multiplier: float | None = None
    rules: tuple[dict[str, Any], ...]
    playbooks: tuple[dict[str, Any], ...] = ()
    similar_cases: tuple[dict[str, Any], ...] = ()
    retrieved: tuple[RetrievedItem, ...] = ()
    max_known_at: UtcDateTime | None = None
    degraded: bool = False


class TouchedObject(PriorModel):
    type: str
    id: str
    known_at: UtcDateTime


def warning_id(case_id: str, stage: str, text: str) -> str:
    """Deterministic warning id, so a repeated stage write is the same row."""
    digest = hashlib.sha256(f"{case_id}:{stage}:{text}".encode()).hexdigest()[:20]
    return f"cw_{digest}"


class AuditRule(PriorModel):
    """One rule or playbook the cutoff kept or hid. The console lists these; it does not rebuild them."""

    kind: Literal["rule", "playbook"]
    id: str
    handle: str | None = None
    known_at: UtcDateTime
    text: str | None = None


class LookaheadAudit(PriorModel):
    case_id: str
    cutoff: UtcDateTime
    replay_match: bool
    objects_touched: int
    objects: tuple[TouchedObject, ...]
    max_known_at: UtcDateTime | None
    violations: tuple[str, ...]
    excluded_as_future: dict[str, int]
    passed: bool
    notes: tuple[str, ...] = ()
    visible: tuple[AuditRule, ...] = ()
    excluded: tuple[AuditRule, ...] = ()
