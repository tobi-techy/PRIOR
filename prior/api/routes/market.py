"""The market a case was decided in, as the snapshot recorded it.

Every value here was on the snapshot when the case was recorded; nothing is read now and
nothing is filled in. A fact the snapshot does not carry is `null` with `status: "missing"`
so the console can print a dash and say it was not read rather than showing a plausible number.

Regime tags are the stored ones when the writer derived them at record time. A case recorded
before tags were written gets them derived here from the same facts and the same `seen_at`,
which is what `prior/core/regime.py` does at record time; `regime_derived` says which happened.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from prior.core.models import Case
from prior.core.regime import regime_tags
from prior.core.time import as_utc, format_utc

# key, label, unit. The unit is what the console formats with; the value is always the raw number.
MARKET_FACTS: tuple[tuple[str, str, str], ...] = (
    ("price_usd", "Price", "usd"),
    ("liquidity_usd", "Pool liquidity", "usd"),
    ("volume_usd", "24h volume", "usd"),
    ("pool_age_min", "Pool age", "minutes"),
    ("buys_24h", "Buys 24h", "count"),
    ("sells_24h", "Sells 24h", "count"),
)

ONCHAIN = "coingecko_onchain"
COINGECKO = "coingecko"


def market_at_decision(case: Case) -> dict[str, Any]:
    facts = case.snapshot.facts
    seen_at = case.snapshot.seen_at
    return {
        "seen_at": format_utc(seen_at),
        "facts": [
            _fact(facts, key, label, unit, seen_at=seen_at) for key, label, unit in MARKET_FACTS
        ],
        **_regime(facts),
    }


def _fact(facts: Mapping[str, Any], key: str, label: str, unit: str, *, seen_at: datetime) -> dict[str, Any]:
    value = facts.get(key)
    present = isinstance(value, (int, float)) and not isinstance(value, bool)
    read_at = _read_at(facts, key) or (seen_at if present else None)
    return {
        "key": key,
        "label": label,
        "unit": unit,
        "value": float(value) if present else None,
        "source": _source(facts, key),
        "known_at": None if read_at is None else format_utc(read_at),
        "status": "present" if present else "missing",
    }


def _source(facts: Mapping[str, Any], key: str) -> str:
    """The source the writer named for this fact, else the one its read belongs to.

    `volume_usd` written by the eval builder comes from CoinGecko's hourly OHLCV buckets and
    says so in `volume_usd_meaning`; the live reads come from the onchain endpoints.
    """
    named = facts.get(f"{key}_source")
    if isinstance(named, str) and named.strip():
        return named.strip()
    meaning = facts.get(f"{key}_meaning")
    if isinstance(meaning, str) and "hourly bucket" in meaning:
        return COINGECKO
    return ONCHAIN


def _read_at(facts: Mapping[str, Any], key: str) -> datetime | None:
    """When this fact was read, from `<key>_at` or `<key>_as_of`; the snapshot's `seen_at` otherwise."""
    for name in (f"{key}_at", f"{key}_as_of"):
        raw = facts.get(name)
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            return as_utc(datetime.fromisoformat(raw.strip().replace("Z", "+00:00")))
        except ValueError:
            continue
    return None


def _regime(facts: Mapping[str, Any]) -> dict[str, Any]:
    stored = facts.get("regime_tags")
    if isinstance(stored, list) and stored:
        return {"regime_tags": [str(tag) for tag in stored], "regime_derived": False}
    return {"regime_tags": list(regime_tags(facts)), "regime_derived": True}
