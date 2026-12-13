"""Attribution versus a benchmark the runner measured. Not a caller-supplied number."""

from __future__ import annotations

from prior.core.models import Attribution, Case, CheckBack
from prior.services.checkback import TIMED_HORIZONS

SOL_MINT = "So11111111111111111111111111111111111111112"
_SHORT = frozenset({"sell", "open_short", "close"})


def spot_benchmark_return(entry_sol: float, exit_sol: float) -> float:
    if entry_sol <= 0 or exit_sol < 0:
        raise ValueError("SOL prices must be positive to compute a window return")
    return (exit_sol - entry_sol) / entry_sol * 100.0


def prediction_benchmark_return(implied: float, resolution: str) -> float:
    """Return of holding the side the market priced as more likely, at that price."""

    if not 0 < implied < 1:
        raise ValueError("implied probability must be between 0 and 1")
    if resolution not in {"yes", "no"}:
        raise ValueError("resolution must be yes or no")
    if implied >= 0.5:
        entry = implied
        payoff = 1.0 if resolution == "yes" else 0.0
    else:
        entry = 1.0 - implied
        payoff = 1.0 if resolution == "no" else 0.0
    return (payoff - entry) / entry * 100.0


def attribute(
    case: Case,
    primary: CheckBack | None,
    *,
    entry_price: float | None,
    exit_price: float | None,
    sol_exit: float | None,
    resolution: str | None,
    path: dict[str, float] | None = None,
    outcome_known: bool = True,
    refused_by: str | None = None,
    refusal_evidence: tuple[str, ...] = (),
    screen_margins: dict[str, tuple[float, float]] | None = None,
) -> Attribution:
    benchmark_name: str | None = None
    benchmark_return: float | None = None
    if case.kind == "spot":
        benchmark_name = "SOL"
        raw_entry = case.snapshot.facts.get("sol_price_usd")
        if isinstance(raw_entry, (int, float)) and not isinstance(raw_entry, bool) and raw_entry > 0 and sol_exit is not None and sol_exit > 0:
            benchmark_return = spot_benchmark_return(float(raw_entry), sol_exit)
    elif case.kind == "prediction" and resolution is not None:
        benchmark_name = "implied_probability"
        implied = _implied(case)
        if implied is not None:
            benchmark_return = prediction_benchmark_return(implied, resolution)

    decision_return = _decision_return(case, entry_price, exit_price, resolution)
    excess = None
    if outcome_known and benchmark_return is not None:
        held = 0.0 if case.action == "skip" else decision_return
        if held is not None:
            excess = held - benchmark_return
    intent_met = _intent_met(case, primary, entry=entry_price, path=path)
    quality = _quality(excess, intent_met)
    skipped = -benchmark_return if case.action == "skip" and benchmark_return is not None else None
    return Attribution(
        benchmark=benchmark_name,
        benchmark_return_pct=benchmark_return,
        excess_return_pct=excess,
        execution_cost_pct=_execution_cost(case),
        decision_return_pct=decision_return,
        intent_met=intent_met,
        luck_flag=_luck(excess, intent_met, case.action),
        decision_quality=quality,
        refused_by=refused_by,
        refusal_evidence=refusal_evidence,
        counterfactual_pct=skipped,
        screen_margins=screen_margins or {},
    )


def _quality(excess: float | None, intent_met: bool | None) -> float | None:
    """Decision quality in [-1, 1]: excess return, halved when intent disagrees.

    Pure excess made luck indistinguishable from a good decision. When the runner measured
    whether the move the case meant to make happened, agreement keeps the score and
    disagreement halves it toward zero — that disagreement is the luck the gate down-weights.
    """
    if excess is None:
        return None
    score = max(-1.0, min(1.0, excess / 100.0))
    if intent_met is None:
        return score
    agrees = (score > 0) == intent_met or score == 0.0
    return score if agrees else score * 0.5


def _luck(excess: float | None, intent_met: bool | None, action: str) -> str:
    """Intent met with negative excess is a good decision with a bad outcome, and the mirror.

    `unclear` when intent was never measured, excess is absent/zero, or the case is a skip
    (a skip has no position to be lucky with). Never guessed."""
    if intent_met is None or excess is None or excess == 0.0 or action == "skip":
        return "unclear"
    if intent_met and excess < 0:
        return "good_decision_bad_outcome"
    if not intent_met and excess > 0:
        return "bad_decision_good_outcome"
    return "consistent" if (excess > 0) == intent_met else "unclear"


def _intent_met(
    case: Case,
    primary: CheckBack | None,
    *,
    entry: float | None,
    path: dict[str, float] | None,
) -> bool | None:
    """Whether the settled path touched the target before the stop, inside the horizon the case meant."""

    intent = case.intent
    if intent is None or entry is None or entry <= 0:
        return None
    window = _intent_window(intent.horizon, primary=primary, path=path or {})
    if not window:
        return None
    target = entry * (1.0 + intent.target_pct / 100.0)
    stop = entry * (1.0 + intent.stop_pct / 100.0)
    for price in window:
        if price >= target:
            return True
        if price <= stop:
            return False
    return False


def _intent_window(horizon: str, *, primary: CheckBack | None, path: dict[str, float]) -> tuple[float, ...]:
    """Priced points in the order they were read, cut at the intent horizon. Empty when that window was never read."""

    timed = sorted((TIMED_HORIZONS[name], price) for name, price in path.items() if name in TIMED_HORIZONS)
    end = TIMED_HORIZONS.get(horizon)
    if end is not None:
        if horizon not in path:
            return ()
        return tuple(price for delta, price in timed if delta <= end)
    if primary is None or primary.horizon != horizon:
        return ()
    window = [price for _, price in timed]
    if primary.price_usd is not None:
        window.append(primary.price_usd)
    return tuple(window)


def _implied(case: Case) -> float | None:
    if case.size is not None and case.size.probability is not None:
        return case.size.probability
    raw = case.snapshot.facts.get("implied_probability")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return None


def _decision_return(
    case: Case,
    entry: float | None,
    exit_price: float | None,
    resolution: str | None,
) -> float | None:
    if case.kind == "prediction":
        implied = _implied(case)
        if implied is None or resolution is None:
            return None
        side_yes = case.action != "bet_no"
        payoff = 1.0 if (resolution == "yes") == side_yes else 0.0
        price = implied if side_yes else 1.0 - implied
        if price <= 0:
            return None
        return (payoff - price) / price * 100.0
    if entry is None or exit_price is None or entry <= 0:
        return None
    raw = (exit_price - entry) / entry * 100.0
    if case.action in _SHORT:
        return -raw
    return raw


def _execution_cost(case: Case) -> float | None:
    execution = case.execution
    if execution is None:
        return None
    slippage_pct: float | None = None
    if execution.quote_price is not None and execution.fill_price is not None and execution.quote_price != 0:
        slippage_pct = (execution.fill_price - execution.quote_price) / execution.quote_price * 100.0
    fees_pct: float | None = None
    if execution.fees_usd is not None:
        notional = case.size.quote_amount if case.size is not None else None
        if notional is None or notional <= 0:
            return None
        fees_pct = execution.fees_usd / notional * 100.0
    if slippage_pct is None:
        return fees_pct
    if fees_pct is None:
        return slippage_pct
    return slippage_pct + fees_pct
