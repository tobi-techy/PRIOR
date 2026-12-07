"""The seven steps a judge walks in the console, run against one deployed API.

Every step is a request a person can make with `curl` against the same base URL, so a
failure here is a failure the console would show too. A step prints `PASS` with what it
measured or `FAIL` with why, and the process exits non-zero as soon as one fails.

`BASE` and `PRIOR_SMOKE_KEY` come from the environment:

    BASE=https://prior-api.fly.dev PRIOR_SMOKE_KEY=pr_test_... python -m scripts.smoke_e2e

The case it records is synthetic and short-horizon, so the check-back settles in minutes
rather than the day a real 24h case takes. `TX_SIG` pins the devnet signature step 4
records; without it the script asks `https://api.devnet.solana.com` for a fresh one.

`PRIOR_SMOKE_ADMIN_KEY` is a second key for the one admin call: `POST /distill/run` needs
`admin` scope, which the smoke key deliberately does not carry, and the pass it runs is scoped
to the calling key's own agent — so this key must belong to the same agent as `PRIOR_SMOKE_KEY`,
with `admin` beside record, recall and read. Without it the rules step fails naming the scope.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

DEFAULT_BASE = "https://prior-api.fly.dev"
TIMEOUT_SECONDS = 30.0
CHECKBACK_TIMEOUT = 600.0
RULE_TIMEOUT = 900.0
POLL_SECONDS = 10.0
# The distill screens a snapshot before it judges anything, which is minutes of reading on a
# large store, so this one call waits longer than the rest.
DISTILL_TIMEOUT = 180.0
DEVNET_RPC = "https://api.devnet.solana.com"
PRICE_URL = "https://lite-api.jup.ag/price/v3"
SMOKE_MINT = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
SMOKE_SYMBOL = "BONK"


class SmokeFail(Exception):
    """One step's expectation did not hold. The message is what the run prints."""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the seven-step live smoke against one Prior API.")
    parser.add_argument("--base", default=os.environ.get("BASE", DEFAULT_BASE), help="API base URL")
    parser.add_argument(
        "--key",
        default=os.environ.get("PRIOR_SMOKE_KEY") or os.environ.get("KEY"),
        help="a pr_live_ or pr_test_ key (defaults to $PRIOR_SMOKE_KEY)",
    )
    parser.add_argument("--checkback-timeout", type=float, default=CHECKBACK_TIMEOUT)
    parser.add_argument("--rule-timeout", type=float, default=RULE_TIMEOUT)
    args = parser.parse_args(argv)
    if not args.key:
        print("FAIL 0 no key: set PRIOR_SMOKE_KEY to a pr_live_ or pr_test_ key", file=sys.stderr)
        return 2
    api = Api(args.base.rstrip("/"), args.key)
    steps = [
        ("GET /health reports a fresh worker", lambda: step_health(api)),
        ("POST /cases records a short-horizon case", lambda: step_record_case(api)),
        ("recall and GET /cases honour two cutoffs", lambda: step_two_cutoffs(api)),
        ("POST /cases/{id}/execution stores one real signature once", lambda: step_execution(api)),
        ("the short check-back settles", lambda: step_checkback_settles(api, args.checkback_timeout)),
        ("the distill pass screens a seeded losing case and its rules cite readable cases", lambda: step_rules(api, args.rule_timeout)),
        ("a bad key is 401 and a foreign agent_id is 403", lambda: step_refusals(api)),
    ]
    for number, (title, run) in enumerate(steps, start=1):
        try:
            detail = run()
        except SmokeFail as exc:
            print(f"FAIL {number} {title}: {exc}")
            return 1
        except PriorReply as exc:
            print(f"FAIL {number} {title}: {exc}")
            return 1
        print(f"PASS {number} {title}: {detail}")
    print(f"PASS all {len(steps)} steps against {api.base}")
    return 0


class PriorReply(Exception):
    """The API answered something no step expected: a status, an error body, or a shape."""


class Api:
    """One base URL and one key, with the two calls every step makes."""

    def __init__(self, base: str, key: str) -> None:
        self.base = base
        self.key = key
        self.state: dict[str, Any] = {}

    def get(
        self, path: str, *, key: str | None = None, timeout: float = TIMEOUT_SECONDS
    ) -> tuple[int, dict[str, Any] | None, dict[str, str]]:
        return self._request("GET", path, key=key, timeout=timeout)

    def post(
        self,
        path: str,
        body: dict[str, Any],
        *,
        key: str | None = None,
        timeout: float = TIMEOUT_SECONDS,
    ) -> tuple[int, dict[str, Any] | None, dict[str, str]]:
        return self._request("POST", path, body=body, key=key, timeout=timeout)

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        key: str | None = None,
        timeout: float = TIMEOUT_SECONDS,
    ) -> tuple[int, dict[str, Any] | None, dict[str, str]]:
        url = f"{self.base}{path}"
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(url, data=data, method=method)
        token = self.key if key is None else key
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status, raw, headers = response.status, response.read(), dict(response.headers)
        except urllib.error.HTTPError as exc:
            status, raw, headers = exc.code, exc.read(), dict(exc.headers or {})
        except (urllib.error.URLError, OSError) as exc:
            raise PriorReply(f"{method} {url} did not answer: {exc}") from exc
        headers = {name.lower(): value for name, value in headers.items()}
        payload: dict[str, Any] | None
        try:
            parsed = json.loads(raw or b"null")
        except ValueError:
            parsed = None
        payload = parsed if isinstance(parsed, dict) else None
        return status, payload, headers


def _expect(
    status: int,
    payload: dict[str, Any] | None,
    *,
    want: int | tuple[int, ...],
    what: str,
) -> dict[str, Any]:
    allowed = (want,) if isinstance(want, int) else want
    if status not in allowed:
        detail = "" if payload is None else f" {json.dumps(payload)[:300]}"
        raise SmokeFail(f"{what} answered {status}, wanted {'/'.join(str(code) for code in allowed)}{detail}")
    return payload or {}


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _seconds_since(raw: Any) -> float:
    """How stale an RFC 3339 stamp is, so a heartbeat says whether the loop is running."""

    if not isinstance(raw, str):
        raise SmokeFail(f"no timestamp in the heartbeat, got {raw!r}")
    text = raw.replace("Z", "+00:00")
    try:
        seen = datetime.fromisoformat(text)
    except ValueError as exc:
        raise SmokeFail(f"{raw!r} is not an RFC 3339 stamp") from exc
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - seen).total_seconds()


def step_health(api: Api) -> str:
    status, payload, _ = api.get("/health")
    health = _expect(status, payload, want=200, what="GET /health")
    if health.get("worker_alive") is not True:
        raise SmokeFail(f"worker_alive is {health.get('worker_alive')!r}: the loop is not taking passes")
    stale_after = float(health.get("stale_after_seconds") or 180.0)
    age = _seconds_since(health.get("last_cycle_at"))
    if age > stale_after:
        raise SmokeFail(f"the last cycle was {age:.0f}s ago, past its own {stale_after:.0f}s staleness line")
    return f"worker_alive true, last cycle {age:.0f}s ago, {health.get('cases_recorded')} cases recorded"


def step_record_case(api: Api) -> str:
    now = datetime.now(timezone.utc)
    case_id = f"case_smoke_{int(now.timestamp())}"
    body = {
        "id": case_id,
        "action": "skip",
        "reasoning": "Live smoke: hold the short horizon so the check-back settles inside ten minutes.",
        "synthetic": True,
        "decided_at": _stamp(now),
        "recorded_at": _stamp(now),
        "horizons": ["3m", "24h"],
        "instrument": {"mint": SMOKE_MINT, "symbol": SMOKE_SYMBOL, "venue": "jupiter"},
        "snapshot": {"seen_at": _stamp(now - timedelta(seconds=30)), "facts": {"price_usd": 2.31e-05}},
    }
    status, payload, _ = api.post("/cases", body)
    stored = _expect(status, payload, want=201, what="POST /cases")
    if stored.get("id") != case_id:
        raise SmokeFail(f"the API stored {stored.get('id')!r} instead of the id it was handed")
    horizons = sorted(item.get("horizon") for item in stored.get("check_backs") or [])
    if horizons != ["24h", "3m"]:
        raise SmokeFail(f"the case carries horizons {horizons}, wanted ['24h', '3m']")
    if stored.get("synthetic") is not True or stored.get("env") != "test":
        raise SmokeFail(
            f"the case is stored synthetic={stored.get('synthetic')!r} env={stored.get('env')!r}:"
            " a smoke writes into a test-env key so nothing it records reads as real on the console"
        )
    api.state["case"] = stored
    api.state["before"] = _stamp(now - timedelta(minutes=1))
    api.state["after"] = _stamp(now + timedelta(seconds=1))
    return f"{case_id} on {SMOKE_SYMBOL} with check-backs {', '.join(horizons)}"


def step_two_cutoffs(api: Api) -> str:
    case_id = api.state["case"]["id"]
    before, after = api.state["before"], api.state["after"]
    facts = {"price_usd": 2.31e-05}
    hints = []
    for label, cutoff in (("before", before), ("after", after)):
        status, payload, _ = api.post(
            "/recall", {"as_of": cutoff, "snapshot": {"seen_at": cutoff, "facts": facts}}
        )
        recalled = _expect(status, payload, want=200, what=f"POST /recall as_of={label}")
        if not recalled.get("trace_id"):
            raise SmokeFail(f"recall as_of={label} returned no trace_id")
        hints.append(str(recalled.get("decision_hint")))
    status, payload, _ = api.get(f"/cases/{case_id}?as_of={urllib.parse.quote(before)}")
    _expect(status, payload, want=404, what=f"GET /cases/{case_id} before it was decided")
    status, payload, _ = api.get(f"/cases/{case_id}?as_of={urllib.parse.quote(after)}")
    found = _expect(status, payload, want=200, what=f"GET /cases/{case_id} after it was decided")
    if found.get("id") != case_id:
        raise SmokeFail("the later cutoff returned a different case")
    return f"hidden at {before}, visible at {after}, recall hints {' and '.join(hints)}"


def devnet_signature(attempts: int = 3) -> str | None:
    """One signature from a recent devnet block: real, and not one the store already holds."""

    for attempt in range(attempts):
        try:
            slot = _rpc("getSlot", [])
            signed = _rpc(
                "getBlock", [slot - 5 - attempt, {"transactionDetails": "signatures", "rewards": False}]
            )
        except PriorReply:
            continue
        signatures = signed.get("signatures") if isinstance(signed, dict) else None
        for signature in signatures or []:
            if isinstance(signature, str) and len(signature) in (87, 88):
                return signature
    return None


def _rpc(method: str, params: list[Any]) -> Any:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    request = urllib.request.Request(DEVNET_RPC, data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            envelope = json.loads(response.read() or b"null")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise PriorReply(f"devnet {method} did not answer: {exc}") from exc
    if not isinstance(envelope, dict) or "result" not in envelope:
        raise PriorReply(f"devnet {method} answered no result")
    return envelope["result"]


def step_execution(api: Api) -> str:
    case_id = api.state["case"]["id"]
    signature = os.environ.get("TX_SIG") or devnet_signature()
    if signature is None:
        raise SmokeFail("no devnet signature came back; set TX_SIG to one to record")
    body = {
        "tx_sig": signature,
        "status": "filled",
        "fills": [{"qty": 1.0, "price": 2.31e-05, "at": _stamp(datetime.now(timezone.utc))}],
        "filled_pct": 100.0,
        "quote_price": 2.31e-05,
        "fill_price": 2.32e-05,
        "slippage_pct": 0.43,
        "fees_usd": 0.05,
        "recorded_by": "scripts/smoke_e2e.py",
    }
    status, payload, _ = api.post(f"/cases/{case_id}/execution", body)
    first = _expect(status, payload, want=(200, 201), what="POST /cases/{id}/execution")
    status, payload, _ = api.post(f"/cases/{case_id}/execution", body)
    second = _expect(status, payload, want=(200, 201), what="POST /cases/{id}/execution again")
    if second.get("tx_sig") != signature:
        raise SmokeFail(f"the row carries {second.get('tx_sig')!r} instead of the signature it was handed")
    if second.get("version") != first.get("version"):
        raise SmokeFail("a repeated signature bumped the execution version instead of returning the stored row")
    api.state["execution"] = second
    return f"{signature[:8]}… stored once as version {first.get('version')}"


def step_checkback_settles(api: Api, timeout: float, as_of: str | None = None) -> str:
    case_id = api.state["case"]["id"]
    window = "" if as_of is None else f"&as_of={urllib.parse.quote(as_of)}"
    deadline = time.monotonic() + timeout
    seen: list[str] = []
    while True:
        status, payload, _ = api.get(f"/checkbacks?view=joined&case_id={case_id}{window}")
        listed = _expect(status, payload, want=200, what="GET /checkbacks")
        short = [item for item in listed.get("items") or [] if item.get("horizon") == "3m"]
        if not short:
            raise SmokeFail("the 3m check-back is gone from the case")
        state = str(short[0].get("status"))
        seen.append(state)
        if state == "settled":
            return f"3m check-back settled after {len(seen)} polls, price {short[0].get('price')}"
        if state in {"failed", "deferred"}:
            raise SmokeFail(f"the 3m check-back ended {state}: {short[0].get('error') or state}")
        if time.monotonic() > deadline:
            raise SmokeFail(f"the 3m check-back is still {state} after {timeout:.0f}s")
        time.sleep(min(POLL_SECONDS, max(1.0, deadline - time.monotonic())))


def step_seed_losing_case(api: Api) -> str:
    """One take at today's price, so the outcome it settles to is a real return, not a guess."""
    now = datetime.now(timezone.utc)
    case_id = f"case_smoke_loss_{int(now.timestamp())}"
    body = {
        "id": case_id,
        "action": "buy",
        "reasoning": "Live smoke: one take at the market's own price, so the gate has a scored case to screen.",
        "synthetic": True,
        "decided_at": _stamp(now),
        "recorded_at": _stamp(now),
        "horizons": ["1m", "24h"],
        "instrument": {"mint": SMOKE_MINT, "symbol": SMOKE_SYMBOL, "venue": "jupiter"},
        "snapshot": {"seen_at": _stamp(now - timedelta(seconds=30)), "facts": {"price_usd": spot_price(SMOKE_MINT)}},
        "size": {"quote_ccy": "USDC", "quote_amount": 100.0},
    }
    status, payload, _ = api.post("/cases", body)
    stored = _expect(status, payload, want=201, what=f"POST /cases for {case_id}")
    if stored.get("synthetic") is not True or stored.get("env") != "test":
        raise SmokeFail(
            f"the losing case is stored synthetic={stored.get('synthetic')!r} env={stored.get('env')!r}"
        )
    api.state["losing"] = stored
    return case_id


def spot_price(mint: str) -> float:
    """The mint's price now, from the same public feed the worker's own arm quotes."""
    request = urllib.request.Request(f"{PRICE_URL}?ids={mint}", headers={"accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            body = json.loads(response.read())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise SmokeFail(f"no price for {mint} from {PRICE_URL}: {exc}") from exc
    quoted = body.get(mint) or {}
    price = quoted.get("usdPrice")
    if not isinstance(price, (int, float)) or price <= 0:
        raise SmokeFail(f"{PRICE_URL} quoted {quoted!r} for {mint}, which is not a price")
    return float(price)


def step_rules(api: Api, timeout: float) -> str:
    """Seed a losing trade, run the distill pass, and read back the rules it wrote.

    The trade is recorded now, so its own outcome settles at its 24h horizon and it cannot be
    evidence inside this run. What the step proves is the pass itself: `POST /distill/run`
    screens this agent's settled cases and writes what the gate accepts. A corpus with too
    little settled evidence legitimately yields no rule, so the step fails only when the pass
    disagrees with `GET /rules`; when a rule does exist, every case id it cites must still be a
    case this key can read.
    """
    case_id = step_seed_losing_case(api)
    admin = os.environ.get("PRIOR_SMOKE_ADMIN_KEY") or None
    status, payload, _ = api.post("/distill/run", {}, key=admin, timeout=DISTILL_TIMEOUT)
    if status == 403:
        raise SmokeFail(
            f"POST /distill/run answered 403 {payload}: the distill needs a key with admin scope,"
            " so set PRIOR_SMOKE_ADMIN_KEY beside PRIOR_SMOKE_KEY"
        )
    run = _expect(status, payload, want=200, what="POST /distill/run")
    if run.get("agent_id") != api.state["losing"].get("agent_id"):
        raise SmokeFail(f"the distill screened {run.get('agent_id')!r} instead of this key's own agent")
    if run.get("errors"):
        raise SmokeFail(f"the distill reported {run['errors']}")

    written = run.get("written") or []
    proposed = run.get("proposed") or []
    deadline = time.monotonic() + timeout
    while True:
        status, payload, _ = api.get("/rules")
        listed = _expect(status, payload, want=200, what="GET /rules")
        rules = listed.get("items") or []
        if not written or set(written) <= _version_ids(rules):
            break
        if time.monotonic() > deadline:
            raise SmokeFail(
                f"the distill wrote {written}, and after {timeout:.0f}s GET /rules does not list them"
            )
        time.sleep(min(POLL_SECONDS, max(1.0, deadline - time.monotonic())))

    cited: list[str] = []
    for rule in rules if written else []:
        evidence = rule.get("evidence") or []
        if rule.get("evidence_count") != len(evidence):
            raise SmokeFail(
                f"{rule.get('rule_id')} counts {rule.get('evidence_count')} evidence rows and lists {len(evidence)}"
            )
        for cited_case in evidence:
            status, payload, _ = api.get(f"/cases/{cited_case}")
            _expect(status, payload, want=200, what=f"GET /cases/{cited_case}, cited by {rule.get('rule_id')}")
            cited.append(cited_case)
    screened = run.get("considered")
    if not written:
        return (
            f"the distill screened {screened} cases over {run.get('family')} families, tried"
            f" {run.get('candidates_tried')} candidate conditions, accepted none, and GET /rules holds"
            f" {len(rules)} from earlier passes; {case_id} seeded for the next pass"
        )
    named = ", ".join(str(version_id) for version_id in written[:5])
    return (
        f"the distill screened {screened} cases and wrote {len(written)} ({len(proposed)} proposed);"
        f" versions {named} are listed by GET /rules and cite {len(set(cited))} readable cases;"
        f" {case_id} seeded for the next pass"
    )


def _version_ids(rules: list[dict[str, Any]]) -> set[str]:
    """The version ids `GET /rules` lists: `written` holds version ids, not lineage `rule_id`s."""

    return {
        version.get("id")
        for rule in rules
        for version in (rule.get("versions") or ())
        if isinstance(version, dict) and isinstance(version.get("id"), str)
    }


def step_refusals(api: Api) -> str:
    status, payload, _ = api.get("/cases", key="pr_test_not_a_real_key")
    _expect(status, payload, want=401, what="GET /cases with a wrong key")
    status, _, _ = api.get("/cases", key="")
    if status != 401:
        raise SmokeFail(f"GET /cases with no key answered {status}, wanted 401")
    body = {
        "agent_id": "ag_someone_else",
        "action": "skip",
        "synthetic": True,
        "decided_at": _stamp(datetime.now(timezone.utc)),
        "recorded_at": _stamp(datetime.now(timezone.utc)),
        "instrument": {"mint": SMOKE_MINT, "symbol": SMOKE_SYMBOL, "venue": "jupiter"},
        "snapshot": {"seen_at": _stamp(datetime.now(timezone.utc)), "facts": {}},
    }
    status, payload, _ = api.post("/cases", body)
    refused = _expect(status, payload, want=403, what="POST /cases for a foreign agent_id")
    if refused.get("error", {}).get("type") != "forbidden_scope":
        raise SmokeFail(f"the foreign agent_id refusal carries {refused.get('error')!r}")
    return "wrong key 401, no key 401, foreign agent_id 403 forbidden_scope"


if __name__ == "__main__":
    sys.exit(main())
