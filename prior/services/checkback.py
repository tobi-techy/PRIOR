"""Schedule check-backs when a case is recorded. A skip gets the same set.

It also names the refuser. A skip's blame is derived, never inferred from a label:
`refusal_for` re-runs the deciding layers at `decided_at` over the memory that was
visible then, so the store answers "which rule refused this" by name.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from prior.checklist.decision import THIN_LIQUIDITY_USD, TOO_NEW_HOURS
from prior.core.errors import PriorError
from prior.core.models import LOSS_LABELS, Case, CheckBack, RuleVersion
from prior.core.time import VisibleAt, as_utc

if TYPE_CHECKING:
    from prior.store.ports import CaseStore

TIMED_HORIZONS = {
    "1h": timedelta(hours=1),
    "6h": timedelta(hours=6),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
}
DEFAULT_HORIZONS = {
    "spot": ("1h", "6h", "24h", "7d"),
    "perp": ("1h", "6h", "24h", "close"),
    "prediction": ("resolution",),
}
PRIMARY_HORIZON = {
    "spot": "24h",
    "perp": "close",
    "prediction": "resolution",
}
RESOLUTION_MAX = timedelta(days=30)
MIN_HORIZON = timedelta(minutes=1)
MAX_HORIZONS = 8
HORIZON_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
EVENT_HORIZONS = {"perp": "close", "prediction": "resolution"}
_HORIZON_SPEC = re.compile(r"([1-9]\d*)([smhd])")
MAX_ATTEMPTS = 3
RETRY_BACKOFF = (
    timedelta(seconds=60),
    timedelta(seconds=300),
    timedelta(seconds=900),
)


def checkback_id(case_id: str, horizon: str) -> str:
    digest = sha256(f"{case_id}:{horizon}".encode()).hexdigest()[:20]
    return f"cb_{digest}"


def horizon_delta(horizon: str) -> timedelta | None:
    """How long after the decision a timed horizon falls. None for an event horizon."""
    known = TIMED_HORIZONS.get(horizon)
    if known is not None:
        return known
    match = _HORIZON_SPEC.fullmatch(horizon) if isinstance(horizon, str) else None
    if match is None:
        return None
    count, unit = match.groups()
    try:
        return timedelta(**{HORIZON_UNITS[unit]: int(count)})
    except OverflowError:
        return None


def stated_horizons(case: Case, horizons: Sequence[str] | None) -> tuple[str, ...]:
    """The caller's cadence for one case, or the kind's defaults when it states none."""
    if horizons is None:
        return _with_intent_horizon(case, DEFAULT_HORIZONS[case.kind])
    if isinstance(horizons, str):
        raise PriorError("invalid_request", "horizons takes a sequence of names, not one string", "horizons")
    names = tuple(horizons)
    if not names:
        raise PriorError("invalid_request", "horizons cannot be empty", "horizons")
    if len(set(names)) != len(names):
        raise PriorError("invalid_request", "horizon names have to be unique", "horizons")
    event = EVENT_HORIZONS.get(case.kind)
    for name in names:
        timed = horizon_delta(name)
        if timed is None and name != event:
            raise PriorError(
                "invalid_request",
                f"{name!r} is not a horizon on a {case.kind} case; timed names read like 90m, 72h, 7d",
                "horizons",
            )
        if timed is not None and timed < MIN_HORIZON:
            raise PriorError(
                "invalid_horizon",
                f"{name!r} is under the one-minute floor; the shortest horizon a case can state is 1m",
                "horizons",
            )
    if len(names) > MAX_HORIZONS:
        raise PriorError(
            "invalid_horizon",
            f"a case states at most {MAX_HORIZONS} horizons, not {len(names)}",
            "horizons",
        )
    primary = PRIMARY_HORIZON[case.kind]
    if primary not in names:
        raise PriorError(
            "invalid_request",
            f"a {case.kind} cadence keeps its primary horizon {primary}, the one its outcome settles at",
            "horizons",
        )
    return _with_intent_horizon(case, names)


def _with_intent_horizon(case: Case, names: tuple[str, ...]) -> tuple[str, ...]:
    """The cadence plus the intent horizon settlement waits on.

    Settlement labels at the intent horizon whenever `_primary_name` reads it:
    every spot case, and a perp *skip* (a perp take settles at `close`, while the
    position is actually closed). A cadence that never schedules that horizon
    would leave the case partially_settled forever, so the horizon is added here
    for exactly the kinds whose primary is the intent horizon.
    """
    reads_intent = case.kind == "spot" or (case.kind == "perp" and case.action == "skip")
    if not reads_intent or case.intent is None:
        return names
    intent = case.intent.horizon
    if not intent or intent in names:
        return names
    # An intent horizon the cadence cannot spell (timed names and event horizons
    # only) can never be scheduled, yet `_primary_name` would still return it and
    # strand the case partially_settled. Reject it here, the way an unusable
    # cadence name is rejected above.
    if horizon_delta(intent) is None and intent != EVENT_HORIZONS.get(case.kind):
        raise PriorError(
            "invalid_request",
            f"intent horizon {intent!r} is not a horizon on a {case.kind} case; timed names read like 90m, 72h, 7d",
            "intent.horizon",
        )
    if len(names) + 1 > MAX_HORIZONS:
        raise PriorError(
            "invalid_horizon",
            f"a case states at most {MAX_HORIZONS} horizons, intent horizon {intent!r} included",
            "horizons",
        )
    return (*names, intent)


def schedule_checkbacks(case: Case, horizons: Sequence[str] | None = None) -> tuple[CheckBack, ...]:
    decided = as_utc(case.decided_at)
    created: list[CheckBack] = []
    for horizon in stated_horizons(case, horizons):
        timed = horizon_delta(horizon)
        if timed is not None:
            due_at, event_at = decided + timed, None
        elif horizon == "resolution":
            due_at, event_at = decided, decided + RESOLUTION_MAX
        else:
            due_at, event_at = decided, None
        created.append(
            CheckBack(
                id=checkback_id(case.id, horizon),
                case_id=case.id,
                horizon=horizon,
                due_at=due_at,
                event_at=event_at,
                status="pending",
                known_at=as_utc(case.recorded_at),
                synthetic=case.synthetic,
            )
        )
    return tuple(created)


PREDICTION_BAND = (0.35, 0.65)
_AUTHORITY = (
    ("mint_authority_active", "mint_authority"),
    ("freeze_authority_active", "freeze_authority"),
)


@dataclass(frozen=True)
class Refusal:
    """Which layer refused a case, what it cited, and the screen maths it read.

    `refused_by` is `<kind>:<name>`: `rule:R-history_points_7d-ge-143` for a memory
    rule, `screen:thin_liquidity` for a checklist threshold, `neighbour:loss` for the
    similar-case layer. A screen refusal also carries each threshold it applied with
    the case's margin against it, in the fact's own units and negative when the case
    failed that threshold, so a threshold can be swept from the record.
    """

    refused_by: str
    evidence: tuple[str, ...] = ()
    cited: tuple[str, ...] = ()
    screen: dict[str, tuple[float, float]] = field(default_factory=dict)

    @property
    def kind(self) -> str:
        return self.refused_by.split(":", 1)[0]


def refusal_for(case: Case, visible: VisibleAt) -> Refusal | None:
    """The layer that refused this skip, in the order the decision runs them.

    The checklist's hard declines run first, then the kind's own screen (the spot
    checklist's soft thresholds), then recall's memory and neighbour layers, then
    the prediction adapter's price gate. Nothing here reads an outcome: the blame
    is what the memory visible at `decided_at` says, never what the trade did.
    """

    if case.action != "skip":
        return None
    facts = case.snapshot.facts
    for fact, name in _AUTHORITY:
        if facts.get(fact) is True:
            return Refusal(f"screen:{name}", (), (f"{fact}=true",))
    screened = _screened(facts)
    if screened is not None:
        return screened
    memory, refused = _memory_refusal(case, visible)
    if memory is not None or refused:
        return memory
    if case.kind == "prediction":
        return _priced(case, facts)
    return None


def refusal_at(store: CaseStore, case: Case) -> Refusal | None:
    """The refusal for one case, over the store as it stood at the decision."""

    if case.action != "skip":
        return None
    clock = as_utc(case.decided_at)
    visible = VisibleAt(
        as_of=clock,
        cases=store.cases(clock),
        outcomes=(),
        rule_versions=store.rule_versions(clock),
        subjects=(),
        pending_outcome_case_ids=frozenset(),
    )
    return refusal_for(case, visible)


def _screened(facts: dict[str, Any]) -> Refusal | None:
    liquidity = _number(facts.get("liquidity_usd"))
    if liquidity is not None and liquidity < THIN_LIQUIDITY_USD:
        threshold = float(THIN_LIQUIDITY_USD)
        return Refusal(
            "screen:thin_liquidity",
            (),
            (f"liquidity_usd={_shown(liquidity)}",),
            {f"liquidity_usd>={threshold:g}": (threshold, liquidity - threshold)},
        )
    age = _number(facts.get("token_age_hours"))
    if age is not None and age < TOO_NEW_HOURS:
        threshold = float(TOO_NEW_HOURS)
        return Refusal(
            "screen:too_new",
            (),
            (f"token_age_hours={_shown(age)}",),
            {f"token_age_hours>={threshold:g}": (threshold, age - threshold)},
        )
    return None


def _memory_refusal(case: Case, visible: VisibleAt) -> tuple[Refusal | None, bool]:
    """What recall refused it with, and whether recall refused it at all.

    The second half is what keeps a memory refusal from being blamed on the price
    gate when the memory that skipped it cannot be named: an unattributed skip
    stays unattributed rather than taking a wrong name.
    """

    from prior.recall import recall

    clock = as_utc(case.decided_at)
    try:
        result = recall(
            visible,
            case.snapshot,
            clock,
            agent_id=case.agent_id,
            subject_id=case.subject_id,
            mint=case.instrument.mint,
        )
    except PriorError:
        return None, False
    if result.decision_hint != "skip":
        return None, False
    versions = {version.id: version for version in visible.rule_versions}
    for view in (*result.rules, *result.playbooks):
        effect = view.get("effect") or {}
        if not view.get("matched") or effect.get("type") not in {"skip", "decline"}:
            continue
        version = versions.get(str(view.get("id")))
        named = version.handle if version is not None else str(view.get("id"))
        evidence = (version.id, *version.evidence) if version is not None else (str(view.get("id")),)
        cited = (f"condition={view.get('condition')}",)
        return Refusal(f"rule:{named}", evidence, cited), True
    losing = tuple(
        str(item["id"]) for item in result.similar_cases if item.get("label") in LOSS_LABELS
    )
    if losing:
        return Refusal("neighbour:loss", losing, (f"losses={len(losing)}",)), True
    return None, True


def _priced(case: Case, facts: dict[str, Any]) -> Refusal | None:
    low, high = PREDICTION_BAND
    price = _number(facts.get("yes_price_usd"))
    if price is None or not 0 < price < 1:
        return Refusal("screen:missing_price", (), (f"yes_price_usd={_shown(price)}",))
    if low < price < high:
        return Refusal(
            "screen:prediction_price_band",
            (),
            (f"yes_price_usd={_shown(price)}", f"band={low}-{high}"),
            {
                f"yes_price_usd>={low:g}": (low, price - low),
                f"yes_price_usd<={high:g}": (high, high - price),
            },
        )
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _shown(value: float | None) -> str:
    return "missing" if value is None else f"{value:.6g}"
