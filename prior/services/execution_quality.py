"""Execution quality: what one fill paid, against CoinGecko's price for the minute it landed in.

One read per fill: the minute candle that contains the moment the execution finished, from the
token's most liquid pool (`/onchain/networks/{network}/tokens/{address}/ohlcv/minute`, checked
against https://docs.coingecko.com/reference/onchain-ohlcv-token). Slippage is signed from the
trader's side, so a positive number always means the fill was worse than the market: paid more as
a buyer, received less as a seller. Fees are counted next to it and never folded into the
reference price, which is why a total cost can be read on its own.

A minute with no candle, a refused read or a fill with no usable size stores `not_measured` with
the reason and no number at all. This module never borrows the close of a neighbouring minute and
never estimates one: a reference price is either the stored CoinGecko candle or it does not exist.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from statistics import median
from typing import Any, Mapping, Protocol, Sequence

from prior.adapters.prices.coingecko import SOURCE, CoinGeckoOnchainPrice, MinuteCandle, PriceSourceError
from prior.core.errors import PriorError
from prior.core.models import Case, Execution, ExecutionQuality
from prior.core.time import as_utc
from prior.store import Store

BUY_ACTIONS = frozenset({"buy", "open_long"})
SELL_ACTIONS = frozenset({"sell", "close", "open_short"})
FILLED = frozenset({"filled", "partial"})
KEY_ENV = "COINGECKO_API_KEY"
TIER_ENV = "COINGECKO_TIER"
TIERS = frozenset({"pro", "demo"})


class CandleSource(Protocol):
    """The one read this needs: the minute candle around an instant, or None when there is none."""

    def fetch_minute_candle(self, *, chain: str, mint: str, at: datetime) -> MinuteCandle | None: ...


def prices_from_env(environ: Mapping[str, str] | None = None) -> CoinGeckoOnchainPrice | None:
    """The live candle source, or None when this deployment holds no CoinGecko key.

    A key of blank spaces counts as no key, and the leading newline a pasted key often keeps is
    stripped here: an unstripped key is a 401 on every read. The tier is never guessed: a key sent
    to the other tier's host is refused, and that refusal is indistinguishable from a feed with no
    candle for the minute, so a wrong guess would store `not_measured` for every fill.
    """
    source = os.environ if environ is None else environ
    key = (source.get(KEY_ENV) or "").strip()
    if not key:
        return None
    tier = (source.get(TIER_ENV) or "").strip()
    if tier not in TIERS:
        raise PriorError(
            "invalid_request",
            f"set {TIER_ENV} to pro or demo: a Pro key against the demo host is refused, and every "
            "fill would store as not_measured",
            field=TIER_ENV,
        )
    return CoinGeckoOnchainPrice(key, tier=tier)


def side_of(case: Case) -> str | None:
    """Which way the fill moved the book. A skip or a prediction has no slippage to measure."""
    if case.action in BUY_ACTIONS:
        return "buy"
    if case.action in SELL_ACTIONS:
        return "sell"
    return None


def measure(
    case: Case,
    execution: Execution,
    prices: CandleSource,
    *,
    now: datetime | None = None,
) -> ExecutionQuality:
    """One measurement of one execution version. Returns the record; the caller stores it."""
    read_at = as_utc(now) if now is not None else datetime.now(timezone.utc)
    side = side_of(case)
    fill_price, fill_at, qty = _fill(execution)
    fields: dict[str, Any] = {
        "case_id": case.id,
        "execution_version": execution.version,
        "version": 1,
        "known_at": read_at,
        "side": side,
        "fill_price": fill_price,
        "fill_at": fill_at,
        "qty": qty,
        "fees_usd": execution.fees_usd,
        "notional_usd": None if qty is None or fill_price is None else qty * fill_price,
    }

    def unmeasured(reason: str) -> ExecutionQuality:
        return ExecutionQuality(**fields, status="not_measured", reason=reason)

    if side is None:
        return unmeasured(f"{case.action} has no fill side to measure")
    if fill_price is None or fill_at is None:
        return unmeasured("the execution carries no fill price and time")
    try:
        candle = prices.fetch_minute_candle(chain=case.instrument.chain, mint=case.instrument.mint, at=fill_at)
    except PriceSourceError as exc:
        return unmeasured(f"coingecko answered {exc.status}")
    except OSError as exc:
        # A refused connection, a DNS failure or the read timeout: the fill is stored, unmeasured.
        return unmeasured(f"coingecko read failed: {exc}")
    if candle is None:
        return unmeasured("coingecko has no minute candle for the fill minute")
    if candle.close <= 0:
        return unmeasured("coingecko returned a non-positive candle close")

    sign = 1.0 if side == "buy" else -1.0
    slippage_bps = (fill_price - candle.close) / candle.close * 10_000 * sign
    slippage_usd = None if qty is None else (fill_price - candle.close) * qty * sign
    return ExecutionQuality(
        **fields,
        status="measured",
        source=SOURCE,
        endpoint=candle.endpoint,
        candle_time=datetime.fromtimestamp(candle.start, tz=timezone.utc),
        reference_price=candle.close,
        slippage_bps=slippage_bps,
        slippage_usd=slippage_usd,
        total_cost_usd=None if slippage_usd is None else slippage_usd + (execution.fees_usd or 0.0),
    )


def measure_case(
    store: Store,
    case: Case,
    *,
    prices: CandleSource | None = None,
    now: datetime | None = None,
) -> ExecutionQuality | None:
    """Measure the case's newest execution and store it. None when there is no fill or no source.

    A re-measure of the same execution version appends the next version: the first reading stays
    readable, so a candle that filled in later never rewrites what was known at the time.
    """
    execution = case.execution or store.latest_execution(case.id)
    if not _is_fill(execution):
        return None
    try:
        source = prices if prices is not None else prices_from_env()
    except PriorError:
        return None
    if source is None:
        return None
    return store.record_execution_quality(measure(case, execution, source, now=now))


def quality_out(store: Store, case: Case, *, cutoff: datetime | None = None) -> dict[str, Any] | None:
    """The case's execution quality: None without a fill, pending until the fill has been measured.

    `cutoff` keeps a read at an `as_of` honest: a measurement stored after that instant is not
    visible in it, exactly as a later execution or outcome is not.
    """
    execution = case.execution
    if not _is_fill(execution):
        return None
    latest = store.execution_quality(case.id, as_of=cutoff)
    if latest is None or latest.execution_version != execution.version:
        return {"status": "pending"}
    return latest.model_dump(mode="json")


def window_summary(
    store: Store, cases: Sequence[Case], *, name: str, cutoff: datetime | None = None
) -> dict[str, Any]:
    """The fills in this slice and what they cost, from the stored measurements only.

    A fill counts in `fills` whether or not it has been measured; only measured fills carry a
    slippage, so the median and the totals are over those and `measured`/`pending` say how many
    the rest are.
    """
    filled = [case for case in cases if _is_fill(case.execution)]
    stored = store.execution_qualities([case.id for case in filled], as_of=cutoff)
    measured: list[tuple[Case, ExecutionQuality]] = []
    failed = 0
    pending = 0
    for case in filled:
        execution = case.execution
        assert execution is not None  # _is_fill said so
        quality = stored.get(case.id)
        if quality is None or quality.execution_version != execution.version:
            pending += 1
        elif quality.status == "measured":
            measured.append((case, quality))
        else:
            failed += 1
    slippages = [quality.slippage_bps for _, quality in measured if quality.slippage_bps is not None]
    slippage_usd = _total([quality.slippage_usd for _, quality in measured])
    fees_usd = _total([case.execution.fees_usd for case, _ in measured])
    return {
        "window": name,
        "fills": len(filled),
        "measured": len(measured),
        "not_measured": failed,
        "pending": pending,
        "median_slippage_bps": round(median(slippages), 1) if slippages else None,
        "total_slippage_usd": slippage_usd,
        "total_fees_usd": fees_usd,
        "total_hidden_cost_usd": None if slippage_usd is None else round(slippage_usd + (fees_usd or 0.0), 6),
    }


def _fill(execution: Execution) -> tuple[float | None, datetime | None, float | None]:
    """The price paid, the minute it was paid in, and the size: the last fill closes the order."""
    fills = execution.fills
    if not fills:
        return execution.fill_price, None, None
    qty = sum(fill.qty for fill in fills) or None
    price = execution.fill_price if execution.fill_price is not None else fills[-1].price
    return price, as_utc(fills[-1].at), qty


def _is_fill(execution: Execution | None) -> bool:
    if execution is None or execution.status not in FILLED:
        return False
    return bool(execution.fills) or execution.fill_price is not None


def _total(values: Sequence[float | None]) -> float | None:
    known = [value for value in values if value is not None]
    return round(sum(known), 6) if known else None
