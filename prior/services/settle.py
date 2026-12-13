"""Turn check-back readings into a new outcome version. Never updates an old one."""

from __future__ import annotations

from datetime import datetime

from prior.core.models import Case, CheckBack, CheckBackReading, Outcome
from prior.core.time import as_utc
from prior.services.benchmark import attribute
from prior.services.checkback import PRIMARY_HORIZON, Refusal

_DUMP = 0.50
_RUNNER = 2.0
_FLAT_BAND = 0.01


def _primary_name(case: Case) -> str:
    """The horizon the outcome settles at: the case's stated intent horizon when it was read.

    Falls back to the kind default (24h for spot skips). A stated intent horizon settles the
    label only if its check-back exists — `stated_horizons` guarantees the primary is kept, and
    `settle_from_readings` only sees usable readings, so an intent horizon with no reading yet
    yields a partially_settled version rather than an early label at the wrong horizon.
    """
    if case.action == "skip" and case.kind != "prediction":
        intent = case.intent.horizon if case.intent is not None else None
        return intent or "24h"
    if case.kind != "prediction" and case.intent is not None:
        return case.intent.horizon
    return PRIMARY_HORIZON[case.kind]


def _funding(case: Case) -> float | None:
    if case.diagnostics is not None and case.diagnostics.funding_paid_usd is not None:
        return case.diagnostics.funding_paid_usd
    raw = case.snapshot.facts.get("funding_paid_usd")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return None


def _skip_thresholds(case: Case) -> tuple[float, float]:
    """(dump_fraction, runner_ratio) from diagnostics, then numeric facts, then spec defaults."""
    dump, runner = _DUMP, _RUNNER
    diag = case.diagnostics
    if diag is not None:
        if diag.dump_threshold_pct is not None and 0.0 < diag.dump_threshold_pct < 100.0:
            dump = diag.dump_threshold_pct / 100.0
        if diag.runner_threshold_pct is not None and diag.runner_threshold_pct > 0:
            runner = diag.runner_threshold_pct
    facts = case.snapshot.facts
    raw_dump = facts.get("skip_dump_threshold_pct")
    if isinstance(raw_dump, (int, float)) and not isinstance(raw_dump, bool) and 0.0 < float(raw_dump) < 100.0:
        dump = float(raw_dump) / 100.0
    raw_runner = facts.get("skip_runner_threshold_pct")
    if isinstance(raw_runner, (int, float)) and not isinstance(raw_runner, bool) and float(raw_runner) > 0:
        runner = float(raw_runner)
    return dump, runner


class NotSettleable(Exception):
    pass


def settle_from_readings(
    case: Case,
    readings: tuple[CheckBackReading, ...],
    *,
    previous: Outcome | None,
    refusal: Refusal | None = None,
) -> Outcome | None:
    usable = [row for row in readings if row.status == "settled" and row.case_id == case.id]
    if not usable:
        return None
    views = tuple(_as_checkback(case, row) for row in usable)
    primary_name = _primary_name(case)
    primary_reading = next((row for row in reversed(usable) if row.horizon == primary_name), None)
    primary = next((row for row in reversed(views) if row.horizon == primary_name), None)
    if primary is None and case.kind == "perp" and any(v.horizon == "close" for v in views) is False:
        # A perp with timed readings but no close yet: settle partially below via
        # primary None. A perp whose stated horizons include a timed primary
        # (intent horizon) with a reading settles there through _primary_name.
        pass
    if primary is None and case.intent is not None and case.kind != "prediction":
        # Intent horizon never read: keep partially_settled (no early label).
        pass
    path = {row.horizon: row.price_usd for row in views if row.price_usd is not None}
    known_at = max(as_utc(row.known_at) for row in usable)
    blame = {
        "refused_by": refusal.refused_by if refusal is not None else None,
        "refusal_evidence": refusal.evidence if refusal is not None else (),
        "screen_margins": refusal.screen if refusal is not None else {},
    }
    version = 1 if previous is None else previous.version + 1
    inputs = tuple(row.id for row in usable)
    if primary is None:
        return Outcome(
            case_id=case.id,
            version=version,
            settled_at=known_at,
            settled_by=f"checkback:{usable[-1].horizon}",
            label="flat",
            funding_paid_usd=_funding(case),
            price_path=path,
            known_at=known_at,
            status="partially_settled",
            attribution=attribute(
                case,
                None,
                entry_price=_entry(case),
                exit_price=None,
                sol_exit=usable[-1].sol_price_usd,
                resolution=None,
                path=path,
                outcome_known=False,
                **blame,
            ),
            inputs=inputs,
            synthetic=case.synthetic,
        )
    if case.kind == "perp" and primary.horizon != "close":
        # still settle from the latest usable reading (funding horizon), label from its path
        pass
    label = _label(case, primary, path)
    entry = _entry(case)
    exit_price = primary.price_usd
    pnl_pct = None
    if case.action != "skip" and entry is not None and exit_price is not None and entry > 0:
        pnl_pct = (exit_price - entry) / entry * 100.0
        if case.action in {"sell", "open_short", "close"}:
            pnl_pct = -pnl_pct
    counterfactual = None
    if case.action == "skip" and entry is not None and exit_price is not None and entry > 0:
        move = (exit_price - entry) / entry
        notional = case.size.quote_amount if case.size is not None else None
        if notional is not None:
            counterfactual = notional * move
    settled_at = _settled_at(case, primary_reading)
    if known_at < settled_at:
        raise NotSettleable("known_at cannot be earlier than the horizon")
    return Outcome(
        case_id=case.id,
        version=version,
        settled_at=settled_at,
        settled_by=f"checkback:{primary.horizon}",
        label=label,
        brier=_brier(case, label),
        pnl_pct=pnl_pct,
        funding_paid_usd=_funding(case),
        counterfactual_pnl_usd=counterfactual,
        price_path=path,
        known_at=known_at,
        status="settled",
        attribution=attribute(
            case,
            primary,
            entry_price=entry,
            exit_price=exit_price,
            sol_exit=primary.sol_price_usd,
            resolution=primary.resolution,
            path=path,
            **blame,
        ),
        inputs=inputs,
        synthetic=case.synthetic,
    )


def _as_checkback(case: Case, reading: CheckBackReading) -> CheckBack:
    return CheckBack(
        id=reading.checkback_id,
        case_id=case.id,
        horizon=reading.horizon,
        due_at=reading.due_at,
        status="settled",
        known_at=reading.known_at,
        price_usd=reading.price_usd,
        liquidity_usd=reading.liquidity_usd,
        sol_price_usd=reading.sol_price_usd,
        resolution=reading.resolution,
        source=reading.source,
        synthetic=reading.synthetic,
    )


def _settled_at(case: Case, reading: CheckBackReading) -> datetime:
    observed = as_utc(reading.known_at)
    if case.kind != "prediction":
        return as_utc(reading.due_at)
    if reading.resolve_at is None:
        return observed
    resolved = as_utc(reading.resolve_at)
    return resolved if resolved <= observed else observed


def _brier(case: Case, label: str) -> float | None:
    """The Brier score of a prediction case's stated probability, when the case carries one."""
    if case.kind != "prediction" or label not in {"resolved_yes", "resolved_no"}:
        return None
    raw = case.size.probability if case.size is not None else None
    if raw is None:
        raw = case.snapshot.facts.get("implied_probability")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    probability = min(1.0, max(0.0, float(raw)))
    actual = 1.0 if label == "resolved_yes" else 0.0
    return (probability - actual) ** 2


def _entry(case: Case) -> float | None:
    if case.execution is not None and case.execution.fill_price is not None:
        return case.execution.fill_price
    raw = case.snapshot.facts.get("price_usd")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return None


def _label(case: Case, primary: CheckBack, path: dict[str, float]) -> str:
    if case.kind == "prediction":
        if primary.resolution == "yes":
            return "resolved_yes"
        if primary.resolution == "no":
            return "resolved_no"
        raise NotSettleable(case.id)
    entry = _entry(case)
    exit_price = path.get(_primary_name(case), primary.price_usd) if case.action == "skip" else primary.price_usd
    if entry is None or exit_price is None or entry <= 0:
        raise NotSettleable(case.id)
    if case.action == "skip":
        if exit_price == 0:
            return "dump_avoided"
        dump, runner = _skip_thresholds(case)
        ratio = exit_price / entry
        if ratio < (1 - dump):
            return "dump_avoided"
        if ratio > runner:
            return "runner_missed"
        return "flat"
    if primary.liquidity_usd == 0 or exit_price == 0:
        return "rug"
    signed = (exit_price - entry) / entry
    if case.action in {"sell", "open_short", "close"}:
        signed = -signed
    if abs(signed) < _FLAT_BAND:
        return "flat"
    if signed > 0:
        return "win"
    return "loss"
