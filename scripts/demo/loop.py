"""One live tick: the same feed, two arms, Prior on and off.

Each tick opens a `case_without_*` / `case_with_*` pair per subject from the live
Jupiter prediction feed, records the pair into the store, and then runs the
check-backs that are due. The baseline arm is the same policy with an empty
memory set. No price, fill, or outcome is invented: a feed that cannot be read
is reported, and a market that is not resolved stays pending.

The Prior arm's recall and record go through one of two transports, picked with
`--transport`: the core functions in this process, or the hosted `/mcp` endpoint
over a `pr_` key. The baseline arm never leaves the process either way.

Data by Coingecko API.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from prior.adapters.jupiter_predict import (
    CATEGORIES,
    COINGECKO_ATTRIBUTION,
    CoinGeckoSpot,
    JupiterClient,
    Market,
    UrlTransport,
    decide as prediction_decide,
    facts_for,
    markets_from_events,
    parse_market,
    select_markets,
    spot_from_env,
    tier_from_env,
    window_end,
)
from prior.adapters.prices.coingecko import CoinGeckoOnchainPrice
from prior.checklist.decision import decide as checklist_decide
from prior.checklist.models import Context, Fact
from prior.core.errors import PriorError
from prior.core.models import Case, Instrument, RecallResult, Recalled, RetrievedItem, Size, Snapshot
from prior.core.time import as_utc
from prior.recall import recall as prior_recall
from prior.services.runner import RunResult, SpotPriceSource, run_due
from prior.store.sqlite import Store
from scripts.demo.mcp import McpClient

PREDICTION_AGENT = "ag_prediction"
MEMECOIN_AGENT = "ag_memecoin"
PRIOR_ARM = "prior"
BASELINE_ARM = "no_memory"
ARM_PREFIX = {PRIOR_ARM: "case_with", BASELINE_ARM: "case_without"}
PAPER_QUOTE_CCY = "SOL"
PAPER_QUOTE_AMOUNT = 0.01
DEFAULT_MEMECOIN_MINT = "BB843oCDKgqZyQXiGfF5RAHF1ZYsEBQx8oxGq5dPZqHq"
DEFAULT_MEMECOIN_SYMBOL = "BB84"
MEMECOIN_MINT_ENV = "PRIOR_DEMO_MINT"
MEMECOIN_SYMBOL_ENV = "PRIOR_DEMO_SYMBOL"
COHORT_ENV = "PRIOR_DEMO_COHORT"
COHORT_PER_TICK = 4
DB_ENV = "PRIOR_DEMO_DB"
DEFAULT_DB = Path.home() / ".capy/work/demo-loop/prior.db"
AGENT_FOR = {"prediction": PREDICTION_AGENT, "spot": MEMECOIN_AGENT}
TRANSPORTS = ("in-process", "mcp")
MCP_URL_ENV = "PRIOR_MCP_URL"
MCP_KEY_ENV_PREFIX = "PRIOR_MCP_KEY_"


@dataclass(frozen=True)
class TickResult:
    tick_at: datetime
    window_end: datetime
    window_closed: bool
    sol_price_usd: float | None
    markets_seen: int
    markets_selected: tuple[str, ...]
    recorded: tuple[str, ...]
    already_recorded: tuple[str, ...]
    spot_subjects: tuple[str, ...]
    spot_status: str
    spot_cases: tuple[str, ...]
    run: RunResult
    errors: tuple[str, ...] = ()
    transport: str = "in-process"
    checkbacks_scope: str = "both_arms"
    mcp_trace_ids: tuple[str, ...] = ()
    tier: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "tick_at": _stamp(self.tick_at),
            "window_end": _stamp(self.window_end),
            "window_closed": self.window_closed,
            "sol_price_usd": self.sol_price_usd,
            "sol_price_attribution": COINGECKO_ATTRIBUTION if self.sol_price_usd is not None else None,
            "markets_seen": self.markets_seen,
            "markets_selected": list(self.markets_selected),
            "recorded": list(self.recorded),
            "already_recorded": list(self.already_recorded),
            "spot_subjects": list(self.spot_subjects),
            "spot_status": self.spot_status,
            "spot_cases": list(self.spot_cases),
            "tier": self.tier,
            "ran": self.run.ran,
            "settled": self.run.settled,
            "failed": self.run.failed,
            "skipped": self.run.skipped,
            "errors": list(self.errors),
            "transport": self.transport,
            "checkbacks_scope": self.checkbacks_scope,
            "mcp_trace_ids": list(self.mcp_trace_ids),
            "attribution": COINGECKO_ATTRIBUTION,
        }

    def line(self) -> str:
        data = self.as_dict()
        parts = ["tick", _stamp(self.tick_at)]
        for key in (
            "transport",
            "checkbacks_scope",
            "markets_seen",
            "markets_selected",
            "recorded",
            "already_recorded",
            "spot_subjects",
            "spot_status",
            "spot_cases",
            "tier",
            "ran",
            "settled",
            "failed",
            "skipped",
            "sol_price_usd",
            "window_closed",
            "mcp_trace_ids",
        ):
            value = data[key]
            parts.extend([key, ",".join(value) if isinstance(value, list) else _text(value)])
        for error in self.errors:
            parts.extend(["error", error])
        parts.extend(["attribution", COINGECKO_ATTRIBUTION])
        return "\t".join(parts)


@dataclass(frozen=True)
class Resolution:
    resolved: bool
    outcome: str | None
    source: str


class JupiterResolution:
    """A resolution source over the Jupiter market endpoint, live only."""

    def __init__(self, jupiter: JupiterClient) -> None:
        self._jupiter = jupiter

    def fetch_resolution(self, *, market_id: str) -> Resolution:
        payload, _ = self._jupiter.market(market_id)
        market = parse_market(payload)
        if market is None or market.market_id != market_id:
            return Resolution(False, None, "jupiter_predict")
        outcome = market.result if market.result in {"yes", "no"} else None
        return Resolution(outcome is not None, outcome, "jupiter_predict")


class SpotMemecoin:
    """The memecoin subject's spot quote from the CoinGecko onchain endpoint."""

    def __init__(self, source: SpotPriceSource, *, chain: str, mint: str, symbol: str) -> None:
        self.source = source
        self.chain = chain
        self.mint = mint
        self.symbol = symbol

    def quote(self) -> Any:
        return self.source.fetch_spot_price(chain=self.chain, mint=self.mint)


class PriorArm(Protocol):
    """What a tick needs from the Prior arm: its recall, its record, and its traces."""

    transport: str
    checkbacks_scope: str

    def recall(
        self, snapshot: Snapshot, as_of: datetime, *, agent_id: str, mint: str | None = None
    ) -> RecallResult: ...

    def record(self, case: Case) -> str: ...

    def traces(self) -> tuple[str, ...]: ...

    def held(self, kind: str, instrument: Instrument, *, at: datetime) -> tuple[str, ...]:
        """The cases this arm already holds for the instrument decided at `at`, before anything is written."""
        ...


class LocalPrior:
    """The Prior arm over the core functions, in this process."""

    transport = "in-process"
    checkbacks_scope = "both_arms"

    def __init__(self, store: Store, *, recall_at: Callable[..., Any] | None = None) -> None:
        self._store = store
        self._recall_at = recall_at if recall_at is not None else recall_via(store)

    def recall(
        self, snapshot: Snapshot, as_of: datetime, *, agent_id: str, mint: str | None = None
    ) -> RecallResult:
        return self._recall_at(snapshot, as_of, agent_id=agent_id, mint=mint)

    def record(self, case: Case) -> str:
        self._store.record_case(case)
        return case.id

    def traces(self) -> tuple[str, ...]:
        return ()

    def held(self, kind: str, instrument: Instrument, *, at: datetime) -> tuple[str, ...]:
        """The store this arm reads is the store the tick checks, so it answers nothing extra."""

        return ()


class HostedPrior:
    """The Prior arm over the hosted `/mcp` endpoint, one `pr_` key per agent.

    Every call names the agent it is made for, so a key swapped between agents is
    refused (`forbidden_scope`) instead of being adopted under a new agent id. Its
    recall gives the hint, `prior_check` records the decision with that recall
    attached, and `prior_list_cases` is asked before a write so a repeated tick
    cannot write a second case for a market the endpoint already holds. The
    endpoint has no check-back runner, so settling stays with the local baseline.
    """

    transport = "mcp"
    checkbacks_scope = "baseline_only"

    def __init__(self, url: str, keys: Mapping[str, str]) -> None:
        self._url = url
        self._keys = dict(keys)
        self._clients: dict[str, McpClient] = {}
        self._traces: list[str] = []

    def close(self) -> None:
        for client in self._clients.values():
            client.close()
        self._clients.clear()

    def recall(
        self, snapshot: Snapshot, as_of: datetime, *, agent_id: str, mint: str | None = None
    ) -> RecallResult:
        payload, _ = self._call(
            agent_id,
            "prior_recall",
            {"snapshot": snapshot.model_dump(mode="json"), "as_of": _stamp(as_of), "mint": mint},
        )
        return RecallResult.model_validate(payload)

    def record(self, case: Case) -> str:
        payload, _ = self._call(case.agent_id, "prior_check", self._trade(case))
        written = payload.get("case_id")
        if not isinstance(written, str) or not written:
            raise PriorError("mcp_invalid", "prior_check answered without a case id", field="case_id")
        return written

    def traces(self) -> tuple[str, ...]:
        return tuple(self._traces)

    def held(self, kind: str, instrument: Instrument, *, at: datetime) -> tuple[str, ...]:
        """The cases the endpoint holds for this instrument whose own decision is this one.

        The window is pinned to `at` on both ends, so a later tick over the same mint
        is a new decision rather than a repeat of this one.
        """

        agent_id = AGENT_FOR[kind]
        payload, _ = self._call(
            agent_id,
            "prior_list_cases",
            {
                "as_of": _stamp(at),
                "kind": kind,
                "mint": instrument.mint,
                "from_time": _stamp(at),
                "to_time": _stamp(at),
                "limit": 1,
            },
        )
        items = payload.get("items")
        if not isinstance(items, list):
            raise PriorError("mcp_invalid", "prior_list_cases answered without items", field="items")
        return tuple(item["id"] for item in items if isinstance(item, dict) and isinstance(item.get("id"), str))

    def _trade(self, case: Case) -> dict[str, Any]:
        return {
            "trade": {
                "action": case.action,
                "instrument": case.instrument.model_dump(mode="json"),
                "snapshot": case.snapshot.model_dump(mode="json"),
                "decided_at": _stamp(case.decided_at),
                "size": case.size.model_dump(mode="json") if case.size is not None else None,
                "reasoning": case.reasoning,
                "subject_id": case.subject_id,
                "kind": case.kind,
                "env": case.env,
            },
            "as_of": _stamp(case.decided_at),
        }

    def _call(self, agent_id: str, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        result = self._client(agent_id).call(name, {**arguments, "agent_id": agent_id})
        if result.trace_id is not None:
            self._traces.append(result.trace_id)
        return result.payload, result.trace_id

    def _client(self, agent_id: str) -> McpClient:
        client = self._clients.get(agent_id)
        if client is None:
            key = self._keys.get(agent_id)
            if key is None:
                raise PriorError(
                    "invalid_request",
                    f"the mcp transport needs a key for {agent_id} in {mcp_key_env(agent_id)}",
                    field="key",
                )
            client = self._clients[agent_id] = McpClient(self._url, key)
        return client


def mcp_key_env(agent_id: str) -> str:
    return f"{MCP_KEY_ENV_PREFIX}{agent_id.upper()}"


def open_hosted_prior(url: str | None = None) -> HostedPrior:
    target = (url or os.environ.get(MCP_URL_ENV) or "").strip()
    if not target:
        raise PriorError("invalid_request", f"--mcp-url or {MCP_URL_ENV} is required for --transport mcp", field="url")
    keys = {
        agent: value
        for agent in (PREDICTION_AGENT, MEMECOIN_AGENT)
        if (value := os.environ.get(mcp_key_env(agent), "").strip())
    }
    if not keys:
        raise PriorError(
            "invalid_request",
            f"--transport mcp needs {mcp_key_env(PREDICTION_AGENT)} or {mcp_key_env(MEMECOIN_AGENT)}",
            field="key",
        )
    return HostedPrior(target, keys)


def case_id(arm: str, subject: str, *, stamp: datetime | None = None) -> str:
    if arm not in ARM_PREFIX:
        raise PriorError("invalid_request", f"unknown arm {arm!r}; the demo has {tuple(ARM_PREFIX)}", field="arm")
    key = f"{arm}:{subject}" if stamp is None else f"{arm}:{subject}:{_stamp(stamp)}"
    digest = hashlib.sha256(key.encode()).hexdigest()[:12]
    return f"{ARM_PREFIX[arm]}_{digest}"


def coin_gecko_tier() -> str:
    """One tier for both CoinGecko sources in a tick; the demo loop keeps its demo default."""

    return tier_from_env("demo")


def open_memecoin_source() -> CoinGeckoOnchainPrice | None:
    api_key = os.environ.get("COINGECKO_API_KEY", "").strip()
    if not api_key:
        return None
    return CoinGeckoOnchainPrice(api_key, tier=coin_gecko_tier())


@dataclass(frozen=True)
class CohortToken:
    mint: str
    symbol: str


def read_cohort(path: Path) -> tuple[CohortToken, ...]:
    """The mints a cohort file lists, in file order, one entry per distinct mint."""

    try:
        payload = json.loads(path.read_text())
    except OSError as exc:
        raise PriorError("invalid_request", f"cohort {path}: {exc.strerror or exc}", field="cohort") from exc
    except json.JSONDecodeError as exc:
        raise PriorError("invalid_request", f"cohort {path}: not JSON: {exc.msg}", field="cohort") from exc
    tokens = payload.get("tokens") if isinstance(payload, dict) else None
    if not isinstance(tokens, list) or not tokens:
        raise PriorError("invalid_request", f"cohort {path}: needs a non-empty tokens list", field="tokens")
    found: list[CohortToken] = []
    seen: set[str] = set()
    for index, token in enumerate(tokens):
        mint = token.get("mint") if isinstance(token, dict) else None
        symbol = token.get("symbol") if isinstance(token, dict) else None
        if not isinstance(mint, str) or not mint.strip():
            raise PriorError("invalid_request", f"cohort {path}: tokens[{index}].mint must be a mint", field="mint")
        if not isinstance(symbol, str) or not symbol.strip():
            raise PriorError("invalid_request", f"cohort {path}: tokens[{index}].symbol must be a symbol", field="symbol")
        if mint.strip() in seen:
            continue
        seen.add(mint.strip())
        found.append(CohortToken(mint=mint.strip(), symbol=symbol.strip()))
    return tuple(found)


def spot_cohort(path: Path | None = None) -> tuple[SpotMemecoin, ...] | None:
    """The memecoins this tick quotes: a cohort file, one env mint, or the default mint.

    A cohort file wins over `PRIOR_DEMO_MINT`, which wins over the built-in default,
    so a tick with nothing configured quotes exactly the one mint it always did.
    """

    source = open_memecoin_source()
    if source is None:
        return None
    configured = path if path is not None else os.environ.get(COHORT_ENV, "").strip()
    if configured:
        tokens = read_cohort(Path(configured))
    elif os.environ.get(MEMECOIN_MINT_ENV, "").strip():
        symbol = os.environ.get(MEMECOIN_SYMBOL_ENV, "").strip()
        if not symbol:
            raise PriorError(
                "invalid_request",
                f"{MEMECOIN_MINT_ENV} needs {MEMECOIN_SYMBOL_ENV} beside it; no symbol is invented",
                field="symbol",
            )
        tokens = (CohortToken(mint=os.environ[MEMECOIN_MINT_ENV].strip(), symbol=symbol),)
    else:
        tokens = (CohortToken(mint=DEFAULT_MEMECOIN_MINT, symbol=DEFAULT_MEMECOIN_SYMBOL),)
    return tuple(SpotMemecoin(source, chain="solana", mint=token.mint, symbol=token.symbol) for token in tokens)


def tick(
    store: Store,
    jupiter: JupiterClient,
    *,
    now: datetime,
    sol: CoinGeckoSpot | None = None,
    spot: SpotMemecoin | Sequence[SpotMemecoin] | None = None,
    tier: str | None = None,
    prior: PriorArm,
) -> TickResult:
    started = as_utc(now)
    end = window_end()
    errors: list[str] = []
    fetched: list[datetime] = []
    seen: list[Market] = []
    for category in CATEGORIES:
        try:
            payload, at = jupiter.list_events(provider="polymarket", category=category)
        except RuntimeError as exc:
            errors.append(str(exc))
            continue
        fetched.append(as_utc(at))
        for market in markets_from_events(payload, category=category):
            if market.market_id not in {found.market_id for found in seen}:
                seen.append(market)
    sol_price: float | None = None
    if sol is not None:
        try:
            sol_price, at = sol.sol_usd()
        except RuntimeError as exc:
            errors.append(str(exc))
        else:
            fetched.append(as_utc(at))
    seen_at = min(fetched) if fetched else started
    decided_at = max(started, seen_at)
    window_closed = started > end
    if window_closed:
        errors.append(f"window_closed: the recording window ended at {_stamp(end)}")
    selected = () if window_closed else select_markets(tuple(seen), started, window_end_at=end)
    recorded: list[str] = []
    already: list[str] = []
    for market in selected:
        try:
            pair, existing = _prediction_pair(
                store,
                market,
                seen_at=seen_at,
                decided_at=decided_at,
                sol_price=sol_price,
                prior=prior,
            )
        except PriorError as exc:
            errors.append(f"{prior.transport} {market.market_id}: {exc.type}: {exc}")
            continue
        if pair is None:
            already.extend(existing)
            continue
        written, existed, failure = _record_pair(prior, store, pair)
        recorded.extend(written)
        already.extend(existed)
        if failure is not None:
            errors.append(failure)
    subjects = _spot_window(_as_subjects(spot), store, before=decided_at)
    spot_ids: list[str] = []
    spot_subjects: list[str] = []
    spot_statuses: list[str] = []
    for subject in subjects:
        status, written_ids, spot_errors = _record_spot(
            prior,
            store,
            subject,
            seen_at=seen_at,
            decided_at=decided_at,
            sol_price=sol_price,
        )
        spot_statuses.append(status)
        spot_ids.extend(written_ids)
        errors.extend(spot_errors)
        if written_ids:
            spot_subjects.append(subject.mint)
        elif len(subjects) > 1 and status != "already_recorded":
            errors.append(f"spot {subject.mint}: {status}")
    spot_status = _spot_status(spot is None, spot_statuses)
    run = run_due(
        store,
        now=started,
        spot=subjects[0].source if subjects else None,
        resolution=JupiterResolution(jupiter),
        clock=lambda: started,
    )
    return TickResult(
        tick_at=started,
        window_end=end,
        window_closed=window_closed,
        sol_price_usd=sol_price,
        markets_seen=len(seen),
        markets_selected=tuple(market.market_id for market in selected),
        recorded=tuple(recorded),
        already_recorded=tuple(already),
        spot_subjects=tuple(spot_subjects),
        spot_status=spot_status,
        spot_cases=tuple(spot_ids),
        tier=tier,
        run=run,
        errors=tuple(errors),
        transport=prior.transport,
        checkbacks_scope=prior.checkbacks_scope,
        mcp_trace_ids=prior.traces(),
    )


def recall_via(store: Store) -> Callable[..., Any]:
    """Recall through the core path the store's replay recomputes, so a live case replays."""

    def recall(
        snapshot: Snapshot,
        as_of: datetime,
        *,
        agent_id: str,
        subject_id: str | None = None,
        mint: str | None = None,
    ) -> RecallResult:
        cutoff = as_utc(as_of)
        return prior_recall(
            store.visible_at(cutoff),
            snapshot,
            cutoff,
            agent_id=agent_id,
            subject_id=subject_id,
            mint=mint,
        )

    return recall


def _record_pair(
    prior: PriorArm,
    store: Store,
    cases: tuple[Case, Case],
) -> tuple[list[str], list[str], str | None]:
    """Write the Prior arm through its transport, then the baseline into the store.

    Returns the ids written, the ids that already existed, and the error line when
    the Prior arm refused. A refused Prior write leaves no unpaired baseline.
    """

    written: list[str] = []
    already: list[str] = []
    try:
        written.append(prior.record(cases[0]))
    except PriorError as exc:
        if exc.type == "conflict":
            already.append(cases[0].id)
        else:
            return written, already, f"{prior.transport} {cases[0].id}: {exc.type}: {exc}"
    try:
        store.record_case(cases[1])
    except PriorError as exc:
        if exc.type != "conflict":
            raise
        already.append(cases[1].id)
    else:
        written.append(cases[1].id)
    return written, already, None


def _hint(
    prior: PriorArm,
    kind: str,
    instrument: Instrument,
    facts: dict[str, Any],
    *,
    seen_at: datetime,
    decided_at: datetime,
) -> tuple[RecallResult | None, tuple[str, ...]]:
    """The arm's recall for this instrument, or the cases it already holds instead of one."""

    held = prior.held(kind, instrument, at=decided_at)
    if held:
        return None, held
    snapshot = Snapshot(seen_at=seen_at, facts=facts)
    return prior.recall(snapshot, decided_at, agent_id=AGENT_FOR[kind], mint=instrument.mint), ()


def _prediction_pair(
    store: Store,
    market: Market,
    *,
    seen_at: datetime,
    decided_at: datetime,
    sol_price: float | None,
    prior: PriorArm,
) -> tuple[tuple[Case, Case] | None, tuple[str, ...]]:
    ids = (case_id(PRIOR_ARM, market.market_id), case_id(BASELINE_ARM, market.market_id))
    existing = tuple(item for item in ids if _has_case(store, item))
    if existing:
        return None, existing
    facts = facts_for(market, sol_price)
    facts["attribution"] = COINGECKO_ATTRIBUTION
    agent = AGENT_FOR["prediction"]
    instrument = Instrument(
        chain="solana",
        mint=market.market_id,
        symbol=market.title,
        market_id=market.market_id,
        venue="jupiter_predict",
    )
    hint, held = _hint(prior, "prediction", instrument, facts, seen_at=seen_at, decided_at=decided_at)
    if hint is None:
        return None, held
    recalled = Recalled(
        trace_id=hint.trace_id,
        cutoff=hint.as_of,
        retrieved=hint.retrieved,
        max_known_at=hint.max_known_at,
    )
    snapshot = Snapshot(seen_at=seen_at, facts=facts)
    prior_action, prior_why = prediction_decide(facts["yes_price_usd"], hint.decision_hint)
    base_action, base_why = prediction_decide(facts["yes_price_usd"], None)
    prior_case = _case(
        ids[0],
        agent,
        PRIOR_ARM,
        prior_action,
        instrument,
        decided_at,
        snapshot,
        prior_why,
        recalled,
    )
    base_case = _case(
        ids[1],
        agent,
        BASELINE_ARM,
        base_action,
        instrument,
        decided_at,
        snapshot,
        base_why + " No Prior recall.",
        None,
    )
    return (prior_case, base_case), ()


def _record_spot(
    prior: PriorArm,
    store: Store,
    spot: SpotMemecoin,
    *,
    seen_at: datetime,
    decided_at: datetime,
    sol_price: float | None,
) -> tuple[str, list[str], list[str]]:
    ids = (
        case_id(PRIOR_ARM, spot.mint, stamp=decided_at),
        case_id(BASELINE_ARM, spot.mint, stamp=decided_at),
    )
    existing = tuple(item for item in ids if _has_case(store, item))
    if existing:
        return "already_recorded", [], []
    try:
        quote = spot.quote()
    except Exception as exc:
        return f"no_price: {exc}" if str(exc) else f"no_price: {type(exc).__name__}", [], []
    if quote.price_usd is None:
        return "no_price", [], []
    facts = _spot_facts(quote, sol_price)
    agent = AGENT_FOR["spot"]
    instrument = Instrument(chain=spot.chain, mint=spot.mint, symbol=spot.symbol)
    try:
        hint, held = _hint(prior, "spot", instrument, facts, seen_at=seen_at, decided_at=decided_at)
    except PriorError as exc:
        return "prior_refused", [], [f"{prior.transport} {spot.mint}: {exc.type}: {exc}"]
    if hint is None:
        return "already_recorded", list(held), []
    recalled = Recalled(
        trace_id=hint.trace_id,
        cutoff=hint.as_of,
        retrieved=hint.retrieved,
        max_known_at=hint.max_known_at,
    )
    context = _context(spot.mint, facts, decided_at)
    prior_decision = checklist_decide(context, hint.rules)
    base_decision = checklist_decide(context, [])
    snapshot = Snapshot(seen_at=seen_at, facts=facts)
    prior_case = _case(
        ids[0],
        agent,
        PRIOR_ARM,
        "buy" if prior_decision.action == "accept" else "skip",
        instrument,
        decided_at,
        snapshot,
        prior_decision.reason or "Checklist accepted with Prior memory.",
        recalled,
    )
    base_case = _case(
        ids[1],
        agent,
        BASELINE_ARM,
        "buy" if base_decision.action == "accept" else "skip",
        instrument,
        decided_at,
        snapshot,
        (base_decision.reason or "Checklist accepted.") + " No Prior recall.",
        None,
    )
    written, _existed, failure = _record_pair(prior, store, (prior_case, base_case))
    if failure is not None:
        return "prior_refused", written, [failure]
    return "recorded", written, []


def _as_subjects(spot: SpotMemecoin | Sequence[SpotMemecoin] | None) -> tuple[SpotMemecoin, ...]:
    if spot is None:
        return ()
    if isinstance(spot, SpotMemecoin):
        return (spot,)
    return tuple(spot)


def _spot_window(
    subjects: tuple[SpotMemecoin, ...],
    store: Store,
    *,
    before: datetime,
) -> tuple[SpotMemecoin, ...]:
    """The cohort slice this tick decides: one window per spot decision round.

    Only rounds decided strictly before this tick's own stamp count, so two ticks
    at the same instant quote the same window and the second writes nothing, while
    a cohort larger than `COHORT_PER_TICK` is still covered over several ticks
    instead of starving the tail.
    """

    size = min(len(subjects), COHORT_PER_TICK)
    if len(subjects) <= size:
        return subjects
    rounds = store.decided_rounds(MEMECOIN_AGENT, before=before, arm=BASELINE_ARM)
    offset = (rounds * size) % len(subjects)
    return tuple(subjects[(offset + step) % len(subjects)] for step in range(size))


def _spot_status(no_source: bool, statuses: Sequence[str]) -> str:
    if "recorded" in statuses:
        return "recorded"
    if statuses:
        return statuses[0]
    return "no_price_source" if no_source else "no_price"


def _spot_facts(quote: Any, sol_price: float | None) -> dict[str, Any]:
    price = quote.price_usd
    liquidity = quote.liquidity_usd
    return {
        "price_usd": price,
        "price_usd_status": "present" if price is not None else "missing",
        "liquidity_usd": liquidity,
        "liquidity_usd_status": "present" if liquidity is not None else "missing",
        "dead": bool(quote.dead),
        "price_usd_meaning": "coingecko_onchain_spot_usd",
        "price_usd_source": quote.source,
        "sol_price_usd": sol_price,
        "sol_price_usd_status": "present" if sol_price is not None else "missing",
        "execution": "paper",
        "attribution": COINGECKO_ATTRIBUTION,
    }


def _context(mint: str, facts: dict[str, Any], decided_at: datetime) -> Context:
    return Context(
        mint=mint,
        synthetic=False,
        decision_time=decided_at,
        facts={
            key: Fact(value=value, as_of=decided_at)
            for key, value in facts.items()
            if not isinstance(value, (dict, list))
        },
    )


def _case(
    case_id: str,
    agent_id: str,
    arm: str,
    action: str,
    instrument: Instrument,
    decided_at: datetime,
    snapshot: Snapshot,
    reasoning: str,
    recalled: Recalled | None,
) -> Case:
    return Case(
        id=case_id,
        agent_id=agent_id,
        env="live",
        kind="prediction" if instrument.venue == "jupiter_predict" else "spot",
        action=action,
        arm=arm,
        instrument=instrument,
        decided_at=decided_at,
        snapshot=snapshot,
        reasoning=reasoning + " Paper decision, not a fill.",
        recalled=recalled,
        recorded_at=decided_at,
        known_at=decided_at,
        size=Size(quote_ccy=PAPER_QUOTE_CCY, quote_amount=PAPER_QUOTE_AMOUNT),
        synthetic=False,
    )


def _has_case(store: Store, item: str) -> bool:
    try:
        store.decision_record(item)
    except PriorError as exc:
        if exc.type == "not_found":
            return False
        raise
    return True


def _stamp(at: datetime) -> str:
    return as_utc(at).isoformat().replace("+00:00", "Z")


def _text(value: Any) -> str:
    if value is None:
        return "missing"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def run_tick(
    db_path: Path | None = None,
    *,
    transport: str = "in-process",
    mcp_url: str | None = None,
    cohort: Path | None = None,
) -> TickResult:
    if transport not in TRANSPORTS:
        raise PriorError("invalid_request", f"unknown transport {transport!r}; the demo has {TRANSPORTS}", field="transport")
    path = db_path or Path(os.environ.get(DB_ENV) or DEFAULT_DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    store = Store(path)
    clock = lambda: datetime.now(timezone.utc)
    hosted = open_hosted_prior(mcp_url) if transport == "mcp" else None
    try:
        jupiter = JupiterClient(UrlTransport(), clock)
        spot = spot_cohort(cohort)
        sol = spot_from_env(UrlTransport(), clock, tier=coin_gecko_tier())
        return tick(
            store,
            jupiter,
            now=clock(),
            sol=sol,
            spot=spot,
            tier=sol.tier,
            prior=hosted if hosted is not None else LocalPrior(store),
        )
    finally:
        if hosted is not None:
            hosted.close()
        store.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = run_tick(args.db, transport=args.transport, mcp_url=args.mcp_url, cohort=args.cohort)
    except PriorError as exc:
        print(f"error {exc.type}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result.as_dict(), sort_keys=True) if args.json else result.line())
    return 2 if result.window_closed else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.demo.loop",
        description="Run one live tick of the two-arm demo loop: record the pair, then run due check-backs.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help=f"SQLite store to extend (default: {DEFAULT_DB})",
    )
    parser.add_argument(
        "--transport",
        choices=TRANSPORTS,
        default="in-process",
        help="how the Prior arm recalls and records: the core functions here, or the hosted /mcp endpoint",
    )
    parser.add_argument(
        "--mcp-url",
        default=None,
        help=f"the hosted endpoint's /mcp URL (default: {MCP_URL_ENV}); needs {MCP_KEY_ENV_PREFIX}<AGENT_ID>",
    )
    parser.add_argument(
        "--cohort",
        type=Path,
        default=None,
        help=f"JSON cohort of mints to quote, {COHORT_PER_TICK} per tick (default: {COHORT_ENV}, else one mint)",
    )
    parser.add_argument("--json", action="store_true", help="print the tick as JSON")
    return parser


if __name__ == "__main__":
    sys.exit(main())
