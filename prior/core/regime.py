"""Regime tags derived from the facts an agent read at decision time.

The inputs are the CoinGecko-derived facts already on the snapshot (`volume_usd`,
`market_cap_usd`, `liquidity_usd`, `history_points_7d`, `return_7d_pct`,
`return_24h_pct`, `sol_return_24h_pct`). A tag is written only when its inputs are
present, so a missing read is absent rather than a guessed regime.

Tags land in two shapes on the snapshot facts:

- `regime_tags`: a sorted list of tag names, for display and JSON.
- one boolean per tag, for example `regime_low_liquidity: true`, so a Rule
  condition can gate on it with `{"fact": "regime_low_liquidity", "op": "==", "value": true}`.

The tags describe what was knowable at `seen_at`. They are never rewritten later.
"""

from __future__ import annotations

from typing import Any, Mapping

LOW_LIQUIDITY_USD = 50_000.0
THIN_VOLUME_USD = 250_000.0
# 24h volume over market cap. A memecoin trading half its cap in a day is a spike.
VOLUME_SPIKE_TURNOVER = 0.5
HOURS_IN_A_WEEK = 168.0
SOL_TREND_PCT = 2.0
DRAWDOWN_7D_PCT = -20.0
SURGE_24H_PCT = 50.0


def _number(facts: Mapping[str, Any], key: str) -> float | None:
    value = facts.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def regime_tags(facts: Mapping[str, Any]) -> tuple[str, ...]:
    """Every regime the facts support, sorted. An absent input contributes no tag."""

    tags: list[str] = []
    liquidity = _number(facts, "liquidity_usd")
    volume = _number(facts, "volume_usd")
    market_cap = _number(facts, "market_cap_usd")
    history = _number(facts, "history_points_7d")
    return_7d = _number(facts, "return_7d_pct")
    return_24h = _number(facts, "return_24h_pct")
    sol_return = _number(facts, "sol_return_24h_pct")

    if liquidity is not None and liquidity < LOW_LIQUIDITY_USD:
        tags.append("low_liquidity")
    if volume is not None and volume < THIN_VOLUME_USD:
        tags.append("thin_volume")
    if volume is not None and market_cap is not None and market_cap > 0 and volume / market_cap >= VOLUME_SPIKE_TURNOVER:
        tags.append("volume_spike")
    if history is not None and history < HOURS_IN_A_WEEK:
        tags.append("new_listing")
    if return_7d is not None and return_7d <= DRAWDOWN_7D_PCT:
        tags.append("drawdown_7d")
    if return_24h is not None and return_24h >= SURGE_24H_PCT:
        tags.append("surge_24h")
    if sol_return is not None and sol_return >= SOL_TREND_PCT:
        tags.append("sol_uptrend")
    if sol_return is not None and sol_return <= -SOL_TREND_PCT:
        tags.append("sol_downtrend")
    return tuple(sorted(tags))


def with_regime(facts: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of `facts` with the regime tags added. Existing facts are never changed.

    A snapshot that already carries tags keeps them: they describe the read that
    produced the case, and a later derivation must not rewrite history.
    """

    merged = dict(facts)
    if "regime_tags" in merged:
        return merged
    tags = regime_tags(merged)
    if not tags:
        return merged
    merged["regime_tags"] = list(tags)
    for tag in tags:
        merged[f"regime_{tag}"] = True
    return merged
