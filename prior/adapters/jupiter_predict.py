"""Jupiter Predict reader. Records paper Cases. Never signs, never invents a market."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from prior.adapters.prices.coingecko import DEMO_BASE, PRO_BASE
from prior.core.errors import PriorError
from prior.core.models import (
    Attribution,
    Case,
    Instrument,
    Outcome,
    OutcomePending,
    RecallResult,
    Recalled,
    Snapshot,
)
from prior.core.time import as_utc, parse_utc
from prior.recall import recall
from prior.store.sqlite import Store

JUPITER_BASE = "https://api.jup.ag/prediction/v1"
COINGECKO_SPOT = "https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd"
COINGECKO_SPOT_PATH = "/simple/price?ids=solana&vs_currencies=usd"
COINGECKO_KEY_ENV = "COINGECKO_API_KEY"
COINGECKO_TIER_ENV = "COINGECKO_TIER"
MICRO_USD = 1_000_000
USER_AGENT = "prior-jupiter-predict/0.1"
# Default cutoff: the last second of Tuesday 8 Dec 2026 in Africa/Lagos (UTC+1), 22:59:59Z.
WINDOW_END = datetime(2026, 12, 8, 22, 59, 59, tzinfo=timezone.utc)
WINDOW_END_ENV = "PRIOR_JUPITER_WINDOW_END"
RESOLUTION_GRACE = timedelta(days=7)
YES_BET_AT = 0.65
NO_BET_AT = 0.35
MAX_NEW_MARKETS = 8
CATEGORIES = ("crypto", "sports", "esports")
RECALL_AGENT = "ag_jupiter_predict_recall"
BASELINE_AGENT = "ag_jupiter_predict_baseline"
DEFAULT_DB = Path.home() / ".capy/work/jupiter-predict/prior.db"
COINGECKO_ATTRIBUTION = "Data by Coingecko API"
# settle._RUNNER (2.0) and settle._DUMP (0.50) as percentage moves on $1 entered.
_RUNNER_PCT = 100.0
_DUMP_PCT = -50.0

Transport = Callable[[str], Any]
KeyedTransport = Callable[[str, dict[str, str]], Any]
Clock = Callable[[], datetime]


@dataclass(frozen=True)
class Market:
    market_id: str
    event_id: str | None
    title: str
    event_title: str | None
    category: str | None
    status: str | None
    result: str | None
    close_time: datetime | None
    resolve_at: datetime | None
    resolve_at_raw: Any
    buy_yes_micro: int | float | None
    buy_no_micro: int | float | None
    provider: str | None
    rules_primary: str | None
    raw_status_present: bool
    raw_result_present: bool


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    return None


def _micro_usd(value: int | float | None) -> float | None:
    if value is None:
        return None
    return value / MICRO_USD


def _valid_price(value: int | float | None) -> float | None:
    """A quoted side price inside the contract, in USD. Zero means unquoted, not free."""

    price = _micro_usd(value)
    if price is None or not 0 < price < 1:
        return None
    return price


def _close_time(value: Any) -> datetime | None:
    number = _number(value)
    if number is None:
        return None
    return datetime.fromtimestamp(number, timezone.utc)


def _resolve_at(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return parse_utc(value)
    except ValueError:
        return None


def window_end() -> datetime:
    raw = os.environ.get(WINDOW_END_ENV)
    if not raw:
        return WINDOW_END
    return as_utc(parse_utc(raw))


def parse_market(
    payload: Any,
    *,
    event_id: str | None = None,
    event_title: str | None = None,
    category: str | None = None,
) -> Market | None:
    if not isinstance(payload, dict):
        return None
    market_id = payload.get("marketId")
    title = payload.get("title")
    if not isinstance(market_id, str) or not market_id:
        return None
    if not isinstance(title, str) or not title:
        title = market_id
    pricing = payload.get("pricing")
    buy_yes = None
    buy_no = None
    if isinstance(pricing, dict):
        buy_yes = _number(pricing.get("buyYesPriceUsd"))
        buy_no = _number(pricing.get("buyNoPriceUsd"))
    parent = payload.get("eventId")
    if not isinstance(parent, str) or not parent:
        parent = event_id
    rules = payload.get("rulesPrimary")
    provider = payload.get("provider")
    status = payload.get("status")
    result = payload.get("result")
    return Market(
        market_id=market_id,
        event_id=parent if isinstance(parent, str) else None,
        title=title,
        event_title=event_title,
        category=category,
        status=status if isinstance(status, str) else None,
        result=result if isinstance(result, str) else None,
        close_time=_close_time(payload.get("closeTime")),
        resolve_at=_resolve_at(payload.get("resolveAt")),
        resolve_at_raw=payload.get("resolveAt"),
        buy_yes_micro=buy_yes,
        buy_no_micro=buy_no,
        provider=provider if isinstance(provider, str) else None,
        rules_primary=rules if isinstance(rules, str) else None,
        raw_status_present="status" in payload,
        raw_result_present="result" in payload,
    )


def markets_from_events(payload: Any, *, category: str | None = None) -> tuple[Market, ...]:
    if not isinstance(payload, dict):
        return ()
    events = payload.get("data")
    if not isinstance(events, list):
        return ()
    found: list[Market] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        event_id = event.get("eventId")
        meta = event.get("metadata")
        event_title = None
        if isinstance(meta, dict) and isinstance(meta.get("title"), str):
            event_title = meta["title"]
        markets = event.get("markets")
        if not isinstance(markets, list):
            continue
        for raw in markets:
            market = parse_market(
                raw,
                event_id=event_id if isinstance(event_id, str) else None,
                event_title=event_title,
                category=category,
            )
            if market is not None:
                found.append(market)
    return tuple(found)


def sol_price_from_coingecko(payload: Any) -> float | None:
    if not isinstance(payload, dict):
        return None
    solana = payload.get("solana")
    if not isinstance(solana, dict):
        return None
    price = _number(solana.get("usd"))
    if price is None or price <= 0:
        return None
    return float(price)


def decide(yes_price_usd: float | None, recall_hint: str | None) -> tuple[str, str]:
    """Same checklist for both arms. Recall can only add a skip."""

    if recall_hint == "skip":
        return "skip", "Prior recall matched a skip rule. Same checklist otherwise."
    if yes_price_usd is None:
        return "skip", "YES buy price is missing. Checklist does not invent a price."
    if not 0 < yes_price_usd < 1:
        return "skip", f"YES buy price {yes_price_usd:.4f} is outside 0 to 1. No edge to take."
    if yes_price_usd >= YES_BET_AT:
        return "bet_yes", f"YES buy price {yes_price_usd:.4f} is at or above {YES_BET_AT}."
    if 1 - yes_price_usd >= YES_BET_AT:
        return "bet_no", f"NO buy price {1 - yes_price_usd:.4f} is at or above {YES_BET_AT}."
    return "skip", f"YES buy price {yes_price_usd:.4f} is inside {NO_BET_AT} to {YES_BET_AT}."


def facts_for(market: Market, sol_price_usd: float | None) -> dict[str, Any]:
    yes = _valid_price(market.buy_yes_micro)
    quoted_no = _valid_price(market.buy_no_micro)
    if quoted_no is not None:
        no = quoted_no
        no_source = "quote"
    elif yes is not None:
        no = 1.0 - yes
        no_source = "derived"
    else:
        no = None
        no_source = "missing"
    facts: dict[str, Any] = {
        "price_usd": yes,
        "price_usd_status": "present" if yes is not None else "missing",
        "yes_price_usd": yes,
        "yes_price_usd_status": "present" if yes is not None else "missing",
        "no_price_usd": no,
        "no_price_usd_status": "present" if no is not None else "missing",
        "no_price_usd_source": no_source,
        "implied_probability": yes,
        "sol_price_usd": sol_price_usd,
        "sol_price_usd_status": "present" if sol_price_usd is not None else "missing",
        "price_usd_meaning": "jupiter_predict_yes_buy_usd",
        "execution": "paper",
        "market_status": market.status,
        "market_result": market.result,
    }
    if market.close_time is not None:
        facts["close_time"] = market.close_time.isoformat().replace("+00:00", "Z")
    if market.event_title:
        facts["event_title"] = market.event_title
    if market.category:
        facts["category"] = market.category
    if market.provider:
        facts["provider"] = market.provider
    if market.rules_primary:
        facts["rules_primary"] = market.rules_primary
    if sol_price_usd is not None:
        facts["sol_price_source"] = "coingecko"
        facts["sol_price_attribution"] = COINGECKO_ATTRIBUTION
    return facts


def select_markets(
    markets: tuple[Market, ...],
    now: datetime,
    *,
    limit: int = MAX_NEW_MARKETS,
    window_end_at: datetime | None = None,
    categories: tuple[str, ...] = CATEGORIES,
) -> tuple[Market, ...]:
    """Open markets inside the window, with a per-category share so one listing cannot take every slot."""

    cutoff = as_utc(now)
    end = as_utc(window_end_at) if window_end_at is not None else window_end()
    window = [
        market
        for market in markets
        if market.status == "open"
        and market.close_time is not None
        and cutoff < market.close_time <= end
    ]
    window.sort(key=lambda market: (market.close_time, market.market_id))
    share = max(1, limit // max(1, len(categories)))
    chosen: list[Market] = []
    chosen_ids: set[str] = set()
    seen_events: set[str] = set()
    per_category: dict[str, int] = {}
    for market in window:
        if len(chosen) >= limit:
            break
        key = market.category or ""
        if per_category.get(key, 0) >= share:
            continue
        event_key = market.event_id or market.market_id
        if event_key in seen_events:
            continue
        seen_events.add(event_key)
        per_category[key] = per_category.get(key, 0) + 1
        chosen.append(market)
        chosen_ids.add(market.market_id)
    for market in window:
        if len(chosen) >= limit:
            break
        if market.market_id in chosen_ids:
            continue
        event_key = market.event_id or market.market_id
        if event_key in seen_events:
            continue
        seen_events.add(event_key)
        chosen.append(market)
        chosen_ids.add(market.market_id)
    return tuple(chosen)


def paper_pnl_pct(action: str, yes_price_usd: float | None, result: str) -> float | None:
    """Return on a $1 paper contract. NO cost is 1 minus the stored YES price, not a second quote."""

    if action not in ("bet_yes", "bet_no"):
        return None
    if not isinstance(yes_price_usd, (int, float)) or isinstance(yes_price_usd, bool):
        return None
    if not 0 < yes_price_usd < 1:
        return None
    if action == "bet_yes":
        payout = 1.0 if result == "yes" else 0.0
        cost = float(yes_price_usd)
    else:
        payout = 1.0 if result == "no" else 0.0
        cost = 1.0 - float(yes_price_usd)
    return (payout - cost) / cost * 100.0


def brier_score(yes_price_usd: float | None, result: str) -> float | None:
    if not isinstance(yes_price_usd, (int, float)) or isinstance(yes_price_usd, bool):
        return None
    if not 0 < yes_price_usd < 1:
        return None
    actual = 1.0 if result == "yes" else 0.0
    return (float(yes_price_usd) - actual) ** 2


def skip_label(benchmark_return_pct: float | None) -> str | None:
    """Label a skip from the benchmark, using the same thresholds as settle._label.

    The benchmark holds the side the market priced as more likely, so a 0.90
    favourite winning 11% is flat here, not a missed runner. Only a move past
    settle's 2x entry or below half of it takes a label.
    """

    if benchmark_return_pct is None:
        return None
    if benchmark_return_pct < _DUMP_PCT:
        return "dump_avoided"
    if benchmark_return_pct > _RUNNER_PCT:
        return "runner_missed"
    return None


def _with_entry_implied(case: Case) -> Case:
    """Fills `implied_probability` from the stored YES price for cases recorded before it was kept.

    The YES buy price is the entry implied probability, so this reads stored data rather than
    inventing a benchmark. A quoted price outside the contract stays as it is and still fails.
    """

    facts = dict(case.snapshot.facts)
    raw = facts.get("implied_probability")
    quoted = isinstance(raw, (int, float)) and not isinstance(raw, bool)
    price = _number(facts.get("yes_price_usd"))
    if quoted or price is None or not 0 < price < 1:
        return case
    facts["implied_probability"] = price
    return case.model_copy(update={"snapshot": case.snapshot.model_copy(update={"facts": facts})})


def attribution_for(case: Case, result: str | None) -> Attribution:
    """Uses the store branch's prediction benchmark at the stored YES price."""

    from prior.services.benchmark import attribute

    case = _with_entry_implied(case)
    yes = _number(case.snapshot.facts.get("yes_price_usd"))
    inside = yes is not None and 0 < yes < 1
    return attribute(
        case,
        None,
        entry_price=None,
        exit_price=None,
        sol_exit=None,
        resolution=result if inside else None,
    )


def _stored_close(case: Case) -> datetime | None:
    raw = case.snapshot.facts.get("close_time")
    if not isinstance(raw, str):
        return None
    try:
        return parse_utc(raw)
    except ValueError:
        return None


def _settled_outcome(
    case: Case,
    result: str,
    fetched_at: datetime,
    *,
    settled_at: datetime,
    version: int,
    settled_by: str,
) -> Outcome | None:
    if result not in ("yes", "no"):
        return None
    yes = _number(case.snapshot.facts.get("yes_price_usd"))
    yes_price = float(yes) if yes is not None and 0 < yes < 1 else None
    attribution = attribution_for(case, result)
    pnl_pct = 0.0 if case.action == "skip" else paper_pnl_pct(case.action, yes_price, result)
    label = "resolved_yes" if result == "yes" else "resolved_no"
    if case.action == "skip":
        upgraded = skip_label(attribution.benchmark_return_pct)
        if upgraded is not None:
            label = upgraded
    return Outcome(
        case_id=case.id,
        version=version,
        settled_at=settled_at,
        settled_by=settled_by,
        label=label,
        pnl_usd=None,
        pnl_pct=pnl_pct,
        brier=brier_score(yes_price, result),
        price_path={},
        known_at=fetched_at,
        status="settled",
        attribution=attribution,
        inputs=(),
        synthetic=case.synthetic,
    )


def outcome_for(case: Case, market: Market, fetched_at: datetime, *, version: int = 1) -> Outcome | None:
    """A settled outcome for one case, known at the fetch time that observed the result."""

    if market.result not in ("yes", "no"):
        return None
    fetched = as_utc(fetched_at)
    if market.resolve_at is not None and market.resolve_at <= fetched:
        settled_at = market.resolve_at
    else:
        settled_at = fetched
    return _settled_outcome(
        case,
        market.result,
        fetched,
        settled_at=settled_at,
        version=version,
        settled_by="resolution",
    )


def case_id_for(arm: str, market_id: str) -> str:
    return f"case_jpx_{arm}_{market_id}"


def _has_case(store: Store, case_id: str) -> bool:
    try:
        store.decision_record(case_id)
    except PriorError as exc:
        if exc.type == "not_found":
            return False
        raise
    return True


class UrlTransport:
    def __init__(self, timeout: float = 20.0) -> None:
        self.timeout = timeout

    def __call__(self, url: str, headers: dict[str, str] | None = None) -> Any:
        request = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": USER_AGENT, **(headers or {})},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode())
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RuntimeError(f"upstream_unavailable: {url}") from exc


class JupiterClient:
    def __init__(self, transport: Transport, now: Clock) -> None:
        self._transport = transport
        self._now = now

    def get(self, path: str, params: dict[str, str] | None = None) -> tuple[Any, datetime]:
        query = urllib.parse.urlencode(params or {})
        url = JUPITER_BASE + path + (("?" + query) if query else "")
        payload = self._transport(url)
        return payload, self._now()

    def list_events(self, *, provider: str, category: str) -> tuple[Any, datetime]:
        return self.get(
            "/events",
            {
                "provider": provider,
                "category": category,
                "includeMarkets": "true",
                "filter": "live",
                "sortBy": "beginAt",
                "sortDirection": "desc",
                "start": "0",
                "end": "40",
            },
        )

    def market(self, market_id: str) -> tuple[Any, datetime]:
        return self.get("/markets/" + urllib.parse.quote(market_id, safe=""))


class CoinGeckoSpot:
    """SOL/USD entry price for the spot benchmark. Keyed tier when a key is configured."""

    def __init__(
        self,
        transport: Transport | KeyedTransport,
        now: Clock,
        *,
        api_key: str = "",
        tier: str = "pro",
    ) -> None:
        if tier not in {"pro", "demo"}:
            raise ValueError("tier must be pro or demo")
        self._transport = transport
        self._now = now
        self._api_key = api_key.strip()
        self._tier = tier

    @property
    def tier(self) -> str:
        """The host the fetch uses: the keyed tier, or the public host when no key is set."""

        return self._tier if self._api_key else "public"

    def sol_usd(self) -> tuple[float | None, datetime]:
        if not self._api_key:
            payload = self._transport(COINGECKO_SPOT)
        else:
            payload = self._transport(
                coingecko_spot_url(self._tier),
                coingecko_spot_headers(self._tier, self._api_key),
            )
        return sol_price_from_coingecko(payload), self._now()


def coingecko_spot_url(tier: str) -> str:
    return (PRO_BASE if tier == "pro" else DEMO_BASE) + COINGECKO_SPOT_PATH


def coingecko_spot_headers(tier: str, api_key: str) -> dict[str, str]:
    name = "x-cg-pro-api-key" if tier == "pro" else "x-cg-demo-api-key"
    return {name: api_key}


def tier_from_env(default: str = "pro") -> str:
    """The configured CoinGecko tier, or the caller's default when it is unset or blank."""

    return os.environ.get(COINGECKO_TIER_ENV, "").strip() or default


def spot_from_env(
    transport: Transport | KeyedTransport,
    now: Clock,
    *,
    tier: str | None = None,
) -> CoinGeckoSpot:
    """Spot source wired to the configured key. Falls back to the keyless public host."""

    return CoinGeckoSpot(
        transport,
        now,
        api_key=os.environ.get(COINGECKO_KEY_ENV, ""),
        tier=tier_from_env() if tier is None else tier,
    )


def _decided_cases(
    market: Market,
    seen_at: datetime,
    decided_at: datetime,
    sol_price_usd: float | None,
    recall_hint: str | None,
    recalled: Recalled | None,
) -> tuple[Case, Case]:
    facts = facts_for(market, sol_price_usd)
    yes = facts["yes_price_usd"]
    yes_price = float(yes) if isinstance(yes, float) else None
    recall_action, recall_why = decide(yes_price, recall_hint)
    base_action, base_why = decide(yes_price, None)
    instrument = Instrument(
        chain="solana",
        mint=market.market_id,
        symbol=market.title,
        market_id=market.market_id,
        venue="jupiter_predict",
    )
    snapshot = Snapshot(seen_at=seen_at, facts=facts)
    recall_case = Case(
        id=case_id_for("recall", market.market_id),
        agent_id=RECALL_AGENT,
        env="test",
        kind="prediction",
        action=recall_action,
        instrument=instrument,
        decided_at=decided_at,
        snapshot=snapshot,
        reasoning=recall_why + " Paper decision, not a fill.",
        recalled=recalled,
        recorded_at=decided_at,
        known_at=decided_at,
        inputs=(),
        synthetic=False,
    )
    baseline = Case(
        id=case_id_for("baseline", market.market_id),
        agent_id=BASELINE_AGENT,
        env="test",
        kind="prediction",
        action=base_action,
        instrument=instrument,
        decided_at=decided_at,
        snapshot=snapshot,
        reasoning=base_why + " No Prior recall. Paper decision, not a fill.",
        recalled=None,
        recorded_at=decided_at,
        known_at=decided_at,
        inputs=(),
        synthetic=False,
    )
    return recall_case, baseline


def run_cycle(
    store: Store,
    jupiter: JupiterClient,
    spot: CoinGeckoSpot,
    *,
    now: Clock,
    recall_at: Callable[..., Any],
) -> dict[str, Any]:
    errors: list[str] = []
    seen: list[Market] = []
    fetched_times: list[datetime] = []
    for category in CATEGORIES:
        try:
            payload, fetched = jupiter.list_events(provider="polymarket", category=category)
        except RuntimeError as exc:
            errors.append(str(exc))
            continue
        fetched_times.append(as_utc(fetched))
        seen.extend(markets_from_events(payload, category=category))
    sol_price: float | None
    try:
        sol_price, spot_fetched = spot.sol_usd()
    except RuntimeError as exc:
        errors.append(str(exc))
        sol_price = None
    else:
        fetched_times.append(as_utc(spot_fetched))
    decided_at = now()
    fetched_at = min(fetched_times) if fetched_times else decided_at
    end = window_end()
    window_closed = decided_at > end
    if window_closed:
        errors.append(f"window_closed: the recording window ended at {end.isoformat()}.")
    chosen = () if window_closed else select_markets(tuple(seen), decided_at, window_end_at=end)
    recorded: list[str] = []
    recorded_markets: list[str] = []
    for market in chosen:
        recall_id = case_id_for("recall", market.market_id)
        base_id = case_id_for("baseline", market.market_id)
        has_recall = _has_case(store, recall_id)
        has_base = _has_case(store, base_id)
        if has_recall and has_base:
            continue
        hint = recall_at(
            store,
            Snapshot(seen_at=fetched_at, facts=facts_for(market, sol_price)),
            decided_at,
            agent_id=RECALL_AGENT,
        )
        recalled = Recalled(
            trace_id=hint.trace_id,
            cutoff=hint.as_of,
            retrieved=hint.retrieved,
            max_known_at=hint.max_known_at,
        )
        recall_case, base_case = _decided_cases(
            market,
            fetched_at,
            decided_at,
            sol_price,
            hint.decision_hint,
            recalled,
        )
        if not has_recall:
            store.record_case(recall_case)
            recorded.append(recall_id)
        if not has_base:
            store.record_case(base_case)
            recorded.append(base_id)
        recorded_markets.append(market.market_id)
    outcomes = _pull_resolutions(store, jupiter, decided_at)
    returns = backfill_returns(store, now())
    closes = [market.close_time for market in seen if market.close_time is not None and market.close_time > decided_at]
    soonest = min(closes) if closes else None
    in_window = [
        market
        for market in seen
        if market.status == "open" and market.close_time is not None and decided_at < market.close_time <= end
    ]
    return {
        "fetched_at": fetched_at.isoformat().replace("+00:00", "Z"),
        "decided_at": decided_at.isoformat().replace("+00:00", "Z"),
        "markets_seen": len(seen),
        "markets_open_in_window": len(in_window),
        "soonest_close": None if soonest is None else soonest.isoformat().replace("+00:00", "Z"),
        "recorded_markets": recorded_markets,
        "recorded_cases": len(recorded),
        "outcomes_written": outcomes,
        "return_versions_written_total": returns["return_versions_written"],
        "returns_missing_no_price_total": returns["returns_missing_no_price"],
        "sol_price_usd": sol_price,
        "sol_price_usd_status": "present" if sol_price is not None else "missing",
        "sol_price_attribution": COINGECKO_ATTRIBUTION if sol_price is not None else None,
        "window_closed": window_closed,
        "errors": errors,
        "window_end": end.isoformat().replace("+00:00", "Z"),
    }


def _pull_resolutions(store: Store, jupiter: JupiterClient, as_of: datetime) -> int:
    """Settle cases whose market has closed, once, with a bounded retry window."""

    written = 0
    seen_markets: dict[str, tuple[Any, datetime] | None] = {}
    for case in store.cases(as_of):
        if case.instrument.venue != "jupiter_predict" or not case.instrument.market_id:
            continue
        if case.outcome is not None and not isinstance(case.outcome, OutcomePending):
            continue
        closed = _stored_close(case)
        if closed is not None:
            if closed > as_of:
                continue
            if as_of - closed > RESOLUTION_GRACE:
                continue
        market_id = case.instrument.market_id
        if market_id not in seen_markets:
            try:
                seen_markets[market_id] = jupiter.market(market_id)
            except RuntimeError:
                seen_markets[market_id] = None
        fetched = seen_markets[market_id]
        if fetched is None:
            continue
        payload, fetched_at = fetched
        market = parse_market(payload)
        if market is None or market.market_id != market_id:
            continue
        try:
            outcome = outcome_for(case, market, fetched_at)
        except (PriorError, ValueError):
            continue
        if outcome is None:
            continue
        store.record_outcome(outcome)
        written += 1
    return written


_SETTLED_LABELS = ("resolved_yes", "resolved_no", "runner_missed", "dump_avoided")


def _result_from_label(label: str) -> str:
    return "yes" if label in ("resolved_yes", "runner_missed") else "no"


def backfill_returns(store: Store, now: datetime) -> dict[str, int]:
    """Append one version with the return for a settled case that has none.

    The stored YES price and the resolution are enough: no second quote, no
    separate label pass. A case whose price is degenerate stays missing and is
    named in the cycle summary, and a case whose stored price cannot fill the
    benchmark is left as it is rather than rewritten every cycle.
    """

    written = 0
    missing = 0
    fetched = as_utc(now)
    for case in store.cases(fetched):
        outcome = case.outcome
        if case.instrument.venue != "jupiter_predict" or not isinstance(outcome, Outcome):
            continue
        if outcome.status != "settled":
            continue
        if outcome.label not in _SETTLED_LABELS:
            continue
        needs_return = outcome.pnl_pct is None
        attribution = outcome.attribution
        needs_excess = attribution is None or attribution.excess_return_pct is None
        if not needs_return and not needs_excess:
            continue
        yes = _number(case.snapshot.facts.get("yes_price_usd"))
        if case.action != "skip" and (yes is None or not 0 < yes < 1):
            missing += 1
            continue
        try:
            fixed = _settled_outcome(
                case,
                _result_from_label(outcome.label),
                fetched,
                settled_at=as_utc(outcome.settled_at),
                version=outcome.version + 1,
                settled_by=outcome.settled_by,
            )
        except (PriorError, ValueError):
            fixed = None
        if fixed is None:
            missing += 1
            continue
        if not needs_return and fixed.attribution.excess_return_pct is None:
            missing += 1
            continue
        store.record_outcome(fixed)
        written += 1
    return {"return_versions_written": written, "returns_missing_no_price": missing}


def _default_recall(
    store: Store,
    snapshot: Snapshot,
    as_of: datetime,
    *,
    agent_id: str,
    subject_id: str | None = None,
) -> RecallResult:
    cutoff = as_utc(as_of)
    return recall(
        store.visible_at(cutoff, agent_id=agent_id),
        snapshot,
        cutoff,
        agent_id=agent_id,
        subject_id=subject_id,
    )


def live_cycle(
    db_path: Path | None = None,
    *,
    transport: Transport | None = None,
    api_key: str | None = None,
    tier: str | None = None,
) -> dict[str, Any]:
    path = db_path or Path(os.environ.get("PRIOR_JUPITER_DB", DEFAULT_DB))
    clock = lambda: datetime.now(timezone.utc)
    transport = transport or UrlTransport()
    spot = CoinGeckoSpot(
        transport,
        clock,
        api_key=os.environ.get(COINGECKO_KEY_ENV, "") if api_key is None else api_key,
        tier=tier_from_env() if tier is None else tier,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    store = Store(path)
    try:
        summary = run_cycle(
            store,
            JupiterClient(transport, clock),
            spot,
            now=clock,
            recall_at=_default_recall,
        )
    finally:
        store.close()
    summary["db_path"] = str(path)
    log = path.parent / "cycles.jsonl"
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(summary) + "\n")
    return summary


def main() -> None:
    summary = live_cycle()
    print(json.dumps(summary))
    if summary["window_closed"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
