"""Record one memecoin decision twice: with Prior recall, and without.

The checklist is prior.checklist.decide in both arms. The prior arm passes the
rules recall returned at the decision time; the no-memory arm passes nothing.
This script does not sign, does not send a transaction, and does not invent a
price. A Jupiter order is requested without ``taker``, so the response has no
transaction and nothing executes. The quote's ``outUsdValue`` over whole
tokens is the ``quote_price`` on the execution, not the case entry price.
``price_usd`` on a case comes only from an executed fill (``fill_price``). A
case with no fill keeps no ``price_usd`` fact and says so in its warnings.

The snapshot carries the facts the checklist reads at decision time, each stamped
at the read it came from: mint and freeze authority from the mint account,
``liquidity_usd`` and ``token_age_hours`` from the Jupiter price, ``pool_age_min``
from the pool's ``pool_created_at``, ``top10_holders_pct`` from GeckoTerminal's
holder distribution, and the pool's locked-liquidity share (``lp_locked`` only
when all of it is locked, else ``lp_locked_pct``). A read that fails leaves its
fact out and names the reason in the case warnings. Nothing is backfilled from a
later read. ``Data by Coingecko API`` applies to the GeckoTerminal facts.

Check-backs for a decision made now are left pending. A separate read of pool
hour candles shows a late read using the due candle, or marking the horizon
late when that candle is absent. It does not stamp 1h, 6h, and 24h with one
now-price. The store's check-back runner is not modified.
"""

from __future__ import annotations

import argparse
import base64
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from prior.adapters.horizons import read_horizons
from prior.adapters.jupiter import extract_jupiter
from prior.checklist import Clause, Context, Fact, Skill, decide
from prior.core.models import Case, Instrument, Recalled, RuleVersion, Snapshot
from prior.core.time import as_utc
from prior.recall import recall
from prior.store.sqlite import Store

SOL_MINT = "So11111111111111111111111111111111111111112"
TOKEN_PROGRAMS = {
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
}
USER_AGENT = "prior-memecoin-record/0.1"
QUOTE_LAMPORTS = 10_000_000
HOST_GAP_SECONDS = {
    "api.jup.ag": 2.1,
    "api.geckoterminal.com": 2.1,
}
LIMIT_ATTEMPTS = 3
LIMIT_BACKOFF_SECONDS = 20.0
DEMO_CADENCE = ("1h", "24h", "72h")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=8)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc)
    client = Http()
    _, pools = trending_pools(client)
    checked: list[dict[str, Any]] = []
    accepted: dict[str, Any] | None = None
    for pool in pools:
        if len(checked) >= args.limit:
            break
        row = inspect_pool(client, pool, started)
        checked.append(row)
        if row.get("decision") == "accept" and accepted is None:
            accepted = row
    recorded = None
    if accepted is not None:
        recorded = record_pair(args.out / "cases.sqlite", accepted, client)
    horizon_demo = None
    if accepted is not None and accepted.get("pool"):
        try:
            horizon_demo = demonstrate_horizons(client, accepted["pool"], started)
        except Exception as exc:
            horizon_demo = {"status": "unreadable", "reason": f"candle read failed: {exc.__class__.__name__}"}
    summary = {
        "started_at": started.isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "quote_lamports": QUOTE_LAMPORTS,
        "signed": False,
        "tokens_checked": checked,
        "accepted": accepted["mint"] if accepted else None,
        "recorded": recorded,
        "horizon_demo": horizon_demo,
        "price_usd": None if not recorded else recorded.get("price_usd"),
        "sol_price_usd": None if not recorded else recorded.get("sol_price_usd"),
        "fact_keys": [] if not recorded else recorded.get("fact_keys", []),
        "fact_values": {} if not recorded else recorded.get("fact_values", {}),
        "warnings": [] if not recorded else recorded.get("warnings", []),
    }
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n")
    print(json.dumps({"accepted": summary["accepted"], "checked": len(checked), "out": str(args.out)}))
    return 0


class Http:
    def __init__(self) -> None:
        self._last: dict[str, float] = {}

    def get_json(self, url: str) -> tuple[datetime, Any]:
        host = urlsplit(url).hostname or ""
        for attempt in range(LIMIT_ATTEMPTS):
            self._pace(host)
            fetched_at = datetime.now(timezone.utc)
            request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(request, timeout=25) as response:
                    body = json.load(response)
            except urllib.error.HTTPError as exc:
                detail = exc.read()[:300].decode("utf-8", errors="replace")
                if exc.code != 429 or attempt + 1 == LIMIT_ATTEMPTS:
                    raise RuntimeError(f"{exc.code} {url} {detail}") from exc
                time.sleep(LIMIT_BACKOFF_SECONDS * (attempt + 1))
                continue
            finally:
                self._last[host] = time.monotonic()
            return fetched_at, body
        raise AssertionError("unreachable: the last attempt either returned or raised")

    def _pace(self, host: str) -> None:
        gap = HOST_GAP_SECONDS.get(host)
        if gap is None:
            return
        wait = gap - (time.monotonic() - self._last.get(host, 0.0))
        if wait > 0:
            time.sleep(wait)

    def rpc(self, method: str, params: list[Any]) -> tuple[datetime, Any]:
        fetched_at = datetime.now(timezone.utc)
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        request = urllib.request.Request(
            "https://api.mainnet-beta.solana.com",
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        with urllib.request.urlopen(request, timeout=25) as response:
            body = json.load(response)
        return fetched_at, body


def trending_pools(client: Http) -> tuple[datetime, list[dict[str, Any]]]:
    fetched_at, body = client.get_json(
        "https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?page=1&include=base_token"
    )
    tokens = {
        item["id"]: item
        for item in body.get("included") or []
        if item.get("type") == "token"
    }
    rows = []
    for pool in body.get("data") or []:
        base_id = ((pool.get("relationships") or {}).get("base_token") or {}).get("data", {}).get("id")
        token = tokens.get(base_id) or {}
        rows.append({"pool": pool, "token": token, "as_of": fetched_at})
    return fetched_at, rows


def inspect_pool(client: Http, row: dict[str, Any], started: datetime) -> dict[str, Any]:
    pool = row["pool"]["attributes"]
    token = (row["token"].get("attributes") or {})
    mint = token.get("address")
    symbol = token.get("symbol") or "?"
    finding: dict[str, Any] = {
        "symbol": symbol,
        "mint": mint,
        "pool": pool.get("address"),
        "pool_created_at": pool.get("pool_created_at"),
        "geckoterminal_reserve_usd": _float(pool.get("reserve_in_usd")),
    }
    if not isinstance(mint, str) or not mint:
        finding["decision"] = "unchecked"
        finding["reason"] = "trending pool had no base token address"
        return finding
    try:
        authority_at, authority = mint_authorities(client, mint)
    except Exception as exc:
        finding["decision"] = "unchecked"
        finding["reason"] = f"mint account unreadable: {exc.__class__.__name__}"
        return finding
    finding["authority"] = authority
    if authority.get("readable") is not True:
        finding["decision"] = "unchecked"
        finding["reason"] = authority.get("reason", "mint account unreadable")
        return finding
    try:
        price_at, prices = jupiter_prices(client, [mint, SOL_MINT])
    except Exception as exc:
        finding["decision"] = "unchecked"
        finding["reason"] = f"price source failed: {exc.__class__.__name__}"
        return finding
    token_price = prices.get(mint)
    sol_price = prices.get(SOL_MINT)
    finding["price_api"] = token_price
    finding["sol_price_usd"] = None if sol_price is None else sol_price.get("usdPrice")
    if token_price is None:
        finding["decision"] = "unchecked"
        finding["reason"] = "Jupiter price response omitted this mint; no liquidity or age invented"
        return finding
    created = _parse_time(token_price.get("createdAt"))
    finding["token_age_hours"] = None if created is None else (price_at - created).total_seconds() / 3600
    if created is None:
        finding["token_age_hours_reason"] = "Jupiter price response carried no createdAt"
    liquidity = token_price.get("liquidity")
    finding["liquidity_usd"] = liquidity if _number(liquidity) else None

    pool_created = _parse_time(pool.get("pool_created_at"))
    if pool_created is None or pool_created > row["as_of"]:
        finding["pool_age_min_reason"] = "pool_created_at is missing or later than the read"
    else:
        finding["pool_as_of"] = row["as_of"]
        finding["pool_age_min"] = (row["as_of"] - pool_created).total_seconds() / 60

    try:
        holders_at, holders = token_holders(client, mint)
    except Exception as exc:
        finding["top10_holders_pct_reason"] = f"holder read failed: {exc.__class__.__name__}"
    else:
        if holders.get("readable") is True:
            finding["holders_as_of"] = holders_at
            finding["top10_holders_pct"] = holders["top10_holders_pct"]
            finding["holders"] = holders.get("holders")
        else:
            finding["top10_holders_pct_reason"] = holders.get("reason") or "holder distribution unreadable"

    try:
        lp_at, lp = lp_state(client, pool.get("address"))
    except Exception as exc:
        finding["lp_reason"] = f"pool detail read failed: {exc.__class__.__name__}"
    else:
        if lp.get("readable") is True:
            finding["lp_as_of"] = lp_at
            for name in ("lp_locked", "lp_locked_pct"):
                if name in lp:
                    finding[name] = lp[name]
        else:
            finding["lp_reason"] = lp.get("reason") or "pool detail unreadable"

    finding["authority_as_of"] = authority_at
    finding["price_as_of"] = price_at
    facts = _facts(finding)
    decision_time = max([authority_at, price_at, started] + [fact.as_of for fact in facts.values()])
    context = Context(mint=mint, synthetic=False, facts=facts, decision_time=decision_time)
    without = decide(context, [])
    finding["decision"] = without.action
    finding["reason"] = without.reason
    finding["decision_time"] = decision_time
    finding["fact_keys"] = sorted(facts)
    finding["decimals"] = token_price.get("decimals")
    finding["symbol"] = symbol
    return finding


def record_pair(path: Path, accepted: dict[str, Any], client: Http) -> dict[str, Any]:
    mint = accepted["mint"]
    order_at, order = client.get_json(
        "https://api.jup.ag/swap/v2/order"
        f"?inputMint={SOL_MINT}&outputMint={mint}&amount={QUOTE_LAMPORTS}",
    )
    order = dict(order)
    transaction = order.get("transaction")
    decimals = accepted.get("decimals")
    if isinstance(decimals, int) and not isinstance(decimals, bool):
        order["outputDecimals"] = decimals
    fields = extract_jupiter(order)
    fill_price = fields.get("fill_price")
    sol_price = accepted.get("sol_price_usd")
    facts: dict[str, Any] = {name: fact.value for name, fact in _facts(accepted).items()}
    facts.update(
        {
            "quote_in_amount": order.get("inAmount"),
            "quote_out_amount": order.get("outAmount"),
            "quote_out_usd": order.get("outUsdValue"),
            "quote_request_id": order.get("requestId"),
        }
    )
    warnings: list[str] = []
    if isinstance(fill_price, float):
        facts["price_usd"] = fill_price
    else:
        warnings.append("no fill executed; price_usd is null until a swap fills")
    if isinstance(sol_price, (int, float)) and not isinstance(sol_price, bool):
        facts["sol_price_usd"] = sol_price
    if "top10_holders_pct" not in facts:
        warnings.append(f"top10_holders_pct left out: {accepted.get('top10_holders_pct_reason') or 'unreadable'}")
    if "pool_age_min" not in facts:
        warnings.append(f"pool_age_min left out: {accepted.get('pool_age_min_reason') or 'unreadable'}")
    if "lp_locked" not in facts:
        if "lp_locked_pct" in facts:
            warnings.append(f"lp_locked left out: liquidity is {facts['lp_locked_pct']}% locked, not all of it")
        else:
            warnings.append(f"lp state left out: {accepted.get('lp_reason') or 'unreadable'}")
    price_note = (
        f"price_usd is the fill {fill_price}"
        if isinstance(fill_price, float)
        else "price_usd null, nothing executed"
    )
    decided_at = order_at
    store = Store(path)
    try:
        visible = store.visible_at(decided_at, agent_id="memecoin-spot")
        recalled_raw = recall(
            visible,
            Snapshot(seen_at=decided_at, facts=facts),
            decided_at,
            agent_id="memecoin-spot",
        )
        memories = _memories(visible, recalled_raw, warnings)
        with_memory = decide(_context(accepted, decided_at), memories)
        without_memory = decide(_context(accepted, decided_at), [])
        instrument = Instrument(mint=mint, symbol=str(accepted["symbol"]), venue="jupiter")
        without_case = _case(
            arm="no_memory",
            instrument=instrument,
            facts=facts,
            seen_at=decided_at,
            action="buy" if without_memory.action == "accept" else "skip",
            recalled=None,
            reasoning=f"arm=no_memory; empty memory list; {price_note}",
        )
        with_case = _case(
            arm="prior",
            instrument=instrument,
            facts=facts,
            seen_at=decided_at,
            action="buy" if with_memory.action == "accept" else "skip",
            recalled=Recalled(
                trace_id=recalled_raw.trace_id,
                cutoff=recalled_raw.as_of,
                retrieved=recalled_raw.retrieved,
                max_known_at=recalled_raw.max_known_at,
            ),
            reasoning=(
                f"arm=prior; recall returned {len(recalled_raw.rules)} rule(s), "
                f"{len(memories)} passed to decide as skills, hint {recalled_raw.decision_hint}; {price_note}"
            ),
        )
        store.record_case(without_case, horizons=DEMO_CADENCE)
        store.record_case(with_case, horizons=DEMO_CADENCE)
        checkbacks = [cb.horizon for cb in store.case_checkbacks(with_case.id)]
    finally:
        store.close()
    execution = {
        "quote_price": fields.get("quote_price"),
        "fill_price": fields.get("fill_price"),
        "slippage_pct": fields.get("slippage_pct"),
        "fees_usd": fields.get("fees_usd"),
        "status": "not_sent",
        "signed": False,
        "tx_sig": None,
    }
    return {
        "without_case_id": without_case.id,
        "with_case_id": with_case.id,
        "arms": {"without_memory": "no_memory", "with_memory": "prior"},
        "cadence": list(DEMO_CADENCE),
        "checkbacks": checkbacks,
        "without_action": without_case.action,
        "with_action": with_case.action,
        "without_decision": without_memory.action,
        "with_decision": with_memory.action,
        "recall_hint": recalled_raw.decision_hint,
        "recall_rules": len(recalled_raw.rules),
        "decide_memories": len(memories),
        "price_usd": facts.get("price_usd"),
        "sol_price_usd": facts.get("sol_price_usd"),
        "fact_keys": sorted(facts),
        "fact_values": facts,
        "fact_as_of": {name: fact.as_of.isoformat() for name, fact in _facts(accepted).items()},
        "warnings": warnings,
        "price_usd_source": "fill_price from executed swap amounts" if "price_usd" in facts else "absent",
        "sol_price_usd_source": "jupiter /price/v3" if "sol_price_usd" in facts else "absent",
        "fill_price": execution["fill_price"],
        "execution": execution,
        "order_mode": order.get("mode"),
        "router": order.get("router"),
        "transaction_present": transaction not in (None, ""),
    }


def demonstrate_horizons(client: Http, pool: str, now: datetime) -> dict[str, Any]:
    fetched_at, body = client.get_json(
        f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/hour?aggregate=1&limit=48&currency=usd"
    )
    raw = ((body.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
    candles = []
    for item in raw:
        if not isinstance(item, list) or len(item) < 5:
            continue
        candles.append(
            {
                "open_time": datetime.fromtimestamp(int(item[0]), timezone.utc),
                "close": item[4],
            }
        )
    candles.sort(key=lambda candle: candle["open_time"])
    if len(candles) < 25:
        return {"status": "unreadable", "candles": len(candles), "known_at": fetched_at}
    newest = candles[-1]["open_time"]
    decided_at = newest - timedelta(hours=24)
    readings = read_horizons(
        decided_at=decided_at,
        fetched_at=fetched_at,
        candles=candles,
        now_price=candles[-1]["close"],
    )
    return {
        "pool": pool,
        "decided_at": decided_at,
        "known_at": fetched_at,
        "now_price_not_used": candles[-1]["close"],
        "readings": readings,
        "prices_distinct": len({item["price_usd"] for item in readings}) == 3,
        "pending_for_a_decision_now": read_horizons(
            decided_at=now,
            fetched_at=fetched_at,
            candles=candles,
            now_price=candles[-1]["close"],
        ),
    }


_CLAUSE_OPS = {"==": "eq", "!=": "ne", "<": "lt", "<=": "lte", ">": "gt", ">=": "gte"}


def _memories(visible: Any, recalled: Any, warnings: list[str]) -> list[Skill]:
    """The skills decide sees in the prior arm: exactly the rules recall returned, nothing invented."""

    recalled_ids = {rule.get("id") for rule in recalled.rules}
    skills: list[Skill] = []
    seen: set[str] = set()
    for version in visible.rule_versions:
        if version.id not in recalled_ids or version.rule_id in seen:
            continue
        skill = _skill(version, warnings)
        if skill is None:
            continue
        seen.add(version.rule_id)
        skills.append(skill)
    skills.sort(key=lambda skill: skill.id)
    return skills


def _skill(version: RuleVersion, warnings: list[str]) -> Skill | None:
    clauses = _clauses(version.condition)
    if clauses is None:
        warnings.append(f"rule {version.id} condition is not a flat conjunction; decide could not apply it")
        return None
    return Skill(
        id=version.rule_id,
        version=version.version,
        valid_from=version.valid_from,
        action="decline" if version.effect.type == "skip" else "accept",
        applies_when=clauses,
    )


def _clauses(condition: Any) -> list[Clause] | None:
    if not isinstance(condition, dict):
        return None
    if "all" in condition:
        parts = condition["all"]
        if not isinstance(parts, list) or not parts:
            return None
        clauses: list[Clause] = []
        for part in parts:
            got = _clauses(part)
            if got is None:
                return None
            clauses.extend(got)
        return clauses
    field = condition.get("fact")
    op = _CLAUSE_OPS.get(condition.get("op"))
    if not isinstance(field, str) or not field or op is None:
        return None
    return [Clause(field=field, op=op, value=condition.get("value"))]


def _case(
    *,
    arm: str,
    instrument: Instrument,
    facts: dict[str, Any],
    seen_at: datetime,
    action: str,
    recalled: Recalled | None,
    reasoning: str,
) -> Case:
    return Case(
        id=f"case_{arm}_{uuid4().hex[:12]}",
        agent_id="memecoin-spot",
        env="test",
        kind="spot",
        action=action,
        instrument=instrument,
        decided_at=seen_at,
        snapshot=Snapshot(seen_at=seen_at, facts=dict(facts, arm=arm)),
        reasoning=reasoning,
        recalled=recalled,
        recorded_at=seen_at,
        known_at=seen_at,
        synthetic=False,
    )


_FACT_READS = (
    ("liquidity_usd", "price_as_of", "https://api.jup.ag/price/v3 liquidity"),
    ("token_age_hours", "price_as_of", "https://api.jup.ag/price/v3 createdAt"),
    ("pool_age_min", "pool_as_of", "geckoterminal pool_created_at"),
    ("top10_holders_pct", "holders_as_of", "geckoterminal token info holders (Data by Coingecko API)"),
    ("lp_locked_pct", "lp_as_of", "geckoterminal locked_liquidity_percentage (Data by Coingecko API)"),
)


def _facts(reading: dict[str, Any]) -> dict[str, Fact]:
    """Every fact the checklist reads, each stamped at the read it came from.

    A fact whose read failed is absent here, with its reason left in the reading.
    """

    authority = reading["authority"]
    authority_as_of = reading.get("authority_as_of")
    if authority_as_of is None:
        raise ValueError("a reading needs the authority_as_of its authority came from")
    facts = {
        "mint_authority_active": Fact(
            value=authority["mint_authority_active"],
            as_of=authority_as_of,
            source="solana getAccountInfo mint COption",
        ),
        "freeze_authority_active": Fact(
            value=authority["freeze_authority_active"],
            as_of=authority_as_of,
            source="solana getAccountInfo mint COption",
        ),
    }
    for name, as_of_key, source in _FACT_READS:
        value = reading.get(name)
        as_of = reading.get(as_of_key)
        if as_of is None or not _number(value):
            continue
        facts[name] = Fact(value=value, as_of=as_of, source=source)
    if isinstance(reading.get("lp_locked"), bool) and reading.get("lp_as_of") is not None:
        facts["lp_locked"] = Fact(
            value=reading["lp_locked"],
            as_of=reading["lp_as_of"],
            source="geckoterminal locked_liquidity_percentage (Data by Coingecko API)",
        )
    return facts


def _context(accepted: dict[str, Any], decision_time: datetime) -> Context:
    return Context(
        mint=accepted["mint"],
        synthetic=False,
        facts=_facts(accepted),
        decision_time=decision_time,
    )


def token_holders(client: Http, mint: str) -> tuple[datetime, dict[str, Any]]:
    fetched_at, body = client.get_json(
        f"https://api.geckoterminal.com/api/v2/networks/solana/tokens/{mint}/info"
    )
    attributes = ((body.get("data") or {}).get("attributes") or {})
    holders = attributes.get("holders") or {}
    distribution = holders.get("distribution_percentage") or {}
    top_10 = _float(distribution.get("top_10"))
    if top_10 is None:
        return fetched_at, {"readable": False, "reason": "token info carried no top_10 holder share"}
    return fetched_at, {
        "readable": True,
        "top10_holders_pct": top_10,
        "holders": holders.get("count"),
    }


def lp_state(client: Http, pool: Any) -> tuple[datetime, dict[str, Any]]:
    if not isinstance(pool, str) or not pool:
        return datetime.now(timezone.utc), {"readable": False, "reason": "trending pool had no address"}
    fetched_at, body = client.get_json(
        f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}"
    )
    attributes = ((body.get("data") or {}).get("attributes") or {})
    locked = _float(attributes.get("locked_liquidity_percentage"))
    if locked is None:
        return fetched_at, {"readable": False, "reason": "pool carried no locked_liquidity_percentage"}
    if locked >= 100:
        return fetched_at, {"readable": True, "lp_locked": True, "lp_locked_pct": locked}
    if locked <= 0:
        return fetched_at, {"readable": True, "lp_locked": False, "lp_locked_pct": locked}
    return fetched_at, {"readable": True, "lp_locked_pct": locked}


def mint_authorities(client: Http, mint: str) -> tuple[datetime, dict[str, Any]]:
    fetched_at, body = client.rpc("getAccountInfo", [mint, {"encoding": "base64"}])
    value = (body.get("result") or {}).get("value")
    if not value:
        return fetched_at, {"readable": False, "reason": "mint account missing"}
    owner = value.get("owner")
    if owner not in TOKEN_PROGRAMS:
        return fetched_at, {"readable": False, "reason": f"owner {owner} is not an SPL mint program"}
    raw = base64.b64decode(value["data"][0])
    if len(raw) < 82:
        return fetched_at, {"readable": False, "reason": f"mint data length {len(raw)}"}
    mint_option = int.from_bytes(raw[0:4], "little")
    freeze_option = int.from_bytes(raw[46:50], "little")
    if mint_option not in (0, 1) or freeze_option not in (0, 1):
        return fetched_at, {"readable": False, "reason": "COption was neither none nor some"}
    return fetched_at, {
        "readable": True,
        "owner": owner,
        "decimals": raw[44],
        "mint_authority_active": mint_option == 1,
        "freeze_authority_active": freeze_option == 1,
    }


def jupiter_prices(client: Http, mints: list[str]) -> tuple[datetime, dict[str, Any]]:
    fetched_at, body = client.get_json("https://api.jup.ag/price/v3?ids=" + ",".join(mints))
    if not isinstance(body, dict):
        raise RuntimeError("price response was not an object")
    return fetched_at, body


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return as_utc(parsed)


if __name__ == "__main__":
    raise SystemExit(main())
