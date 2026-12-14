"""The price sanity gate: a venue's quote is checked against CoinGecko's read of the same token.

A quote is what one venue says a token costs. A stale pool, a thin book or a honeypot can say
something quite different from every other source, and a price taken from it quietly poisons
everything downstream. The gate compares the price an execution reports against the price in the
case snapshot, which was read independently at decision time, and writes a warning when the two
sit further apart than the limit.

It never rewrites the quote, never invents a reference price, and never blocks the record: the
case keeps what happened, and the warning is what a reader sees. A quote with no reference to
check against earns nothing, because a missing fact is not evidence of drift.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Mapping

from prior.core.models import CaseWarning, warning_id

QUOTE_DRIFT_LIMIT_PCT = 5.0
REFERENCE_FACT = "price_usd"


def quote_drift(quote_price: float | None, reference_price: float | None) -> float | None:
    """How far the quote sits from the reference, in percent, or None when it cannot be told."""
    if quote_price is None or reference_price is None:
        return None
    try:
        quote, reference = float(quote_price), float(reference_price)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(quote) or not math.isfinite(reference) or reference <= 0 or quote < 0:
        return None
    return (quote / reference - 1.0) * 100.0


def quote_warning(
    *,
    case_id: str,
    price_usd: float | None,
    filled: bool,
    facts: Mapping[str, Any],
    known_at: datetime,
    synthetic: bool,
    limit_pct: float = QUOTE_DRIFT_LIMIT_PCT,
) -> CaseWarning | None:
    """The warning a quote earns, or None when it is inside the limit or has no reference."""
    reference = facts.get(REFERENCE_FACT)
    drift = quote_drift(price_usd, reference)
    if drift is None or abs(drift) <= limit_pct:
        return None
    source = str(facts.get("price_usd_source") or "")
    named = "CoinGecko" if source.startswith("coingecko") else "the snapshot"
    verb = "filled at" if filled else "quoted"
    text = (
        f"the venue {verb} {_usd(price_usd)} while {named} put the price at "
        f"{_usd(reference)} at decision, {drift:+.1f}% apart (limit {limit_pct:g}%): "
        f"the quote is kept as recorded"
    )
    return CaseWarning(
        id=warning_id(case_id, "record", text),
        case_id=case_id,
        stage="record",
        text=text,
        known_at=known_at,
        synthetic=synthetic,
    )


def _usd(value: float | None) -> str:
    """A price as a plain decimal string: memecoin prices are small and exponent notation hides them."""
    amount = float(value or 0.0)
    if amount == 0:
        return "$0"
    digits = 4 if abs(amount) >= 0.01 else 12
    return f"${amount:.{digits}f}".rstrip("0").rstrip(".")
