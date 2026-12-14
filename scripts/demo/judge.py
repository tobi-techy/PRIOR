"""One command a judge can run: a live fill measured against CoinGecko's own minute bars.

Steps, printed as they run:

1. Seed the demo agent into a fresh store from the bundled replay set, so the console has a
   memory and a case list to show.
2. Read the newest minute bars CoinGecko has for the token. Two consecutive bars are what this
   needs: the minute the decision was made in, and the minute the fill landed in.
3. Record one paper fill at the open of the next minute CoinGecko has a bar for — the price an
   order pays when it lands late. Both numbers are CoinGecko's bars; only the fill is simulated,
   so the case is stored `synthetic`.
4. Measure it through the same service the API runs (`prior.services.execution_quality`): the
   fill against the close of the minute it landed in, signed from the trader's side.
5. Print every figure with the candle it came from, and how to open the case in the console.

Data by Coingecko API. Without `COINGECKO_API_KEY`, or without two bars to price against, this
exits 2 and measures nothing: a reference price is either CoinGecko's candle or it does not exist.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

from prior.adapters.prices.coingecko import MinuteBar, PriceSourceError
from prior.core.errors import PriorError
from prior.core.models import Case, ExecutionQuality, Instrument, Size, Snapshot
from prior.core.time import as_utc
from prior.demo.seed import DEMO_AGENT, seed
from prior.sdk.models import new_id
from prior.sdk.time import utc_now
from prior.services.decisions import record_decision
from prior.services.execution_quality import measure_case, prices_from_env
from prior.services.executions import append_execution
from prior.store.sqlite import Store

TOKENS = {
    "SOL": ("So11111111111111111111111111111111111111112", "wSOL"),
    "JUP": ("JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN", "JUP"),
    "USDC": ("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "USDC"),
}
DEFAULT_TOKEN = "SOL"
SIZE_USD = 250.0
FEES_USD = 0.42
BARS = 6
ATTRIBUTION = "Data by Coingecko API"


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        prices = prices_from_env()
    except PriorError as exc:
        print(exc, file=sys.stderr)
        return 2
    if prices is None:
        _missing_key()
        return 2
    symbol = args.token.upper()
    mint, name = TOKENS[symbol]
    clock = as_utc(datetime.fromisoformat(args.now.replace("Z", "+00:00"))) if args.now else utc_now()

    try:
        bars = prices.fetch_minute_bars(chain="solana", mint=mint, limit=BARS)
    except PriceSourceError as exc:
        print(f"coingecko answered {exc.status} for {name}'s minute bars: nothing measured", file=sys.stderr)
        return 2
    if len(bars) < 2:
        print(
            f"coingecko has {len(bars)} minute bar(s) for {name}, and a measured fill needs the "
            "minute it landed in and the one before it: nothing measured",
            file=sys.stderr,
        )
        return 2

    temporary = tempfile.TemporaryDirectory(prefix="prior-judge-") if args.db is None else None
    path = Path(args.db) if args.db else Path(temporary.name) / "demo.db"  # type: ignore[union-attr]
    store = Store(path)
    try:
        report = seed(store, agent=DEMO_AGENT, now=clock, template="full" if args.full else "lite")
        stored, quality = _fill_and_measure(store, prices, bars[-2], bars[-1], mint=mint, name=name, clock=clock)
        out = _report(path, report.as_dict(), stored, quality, bars[-2], bars[-1], name)
        if args.json:
            print(json.dumps(out, indent=2, sort_keys=True))
        else:
            _print(out, serving=bool(args.serve))
        if args.serve:
            return _serve(store, prices, args)
        return 0
    finally:
        store.close()
        if temporary is not None:
            temporary.cleanup()


def _fill_and_measure(
    store: Store,
    prices: Any,
    decided: MinuteBar,
    landed: MinuteBar,
    *,
    mint: str,
    name: str,
    clock: datetime,
) -> tuple[Case, ExecutionQuality | None]:
    """One paper buy that landed in `landed`, priced at that minute's open, then measured."""

    decided_at = _utc(decided.start)
    fill_at = _utc(landed.start) + timedelta(seconds=30)
    fill_price = landed.open
    qty = round(SIZE_USD / fill_price, 9)
    case = Case(
        id=new_id("case"),
        agent_id=DEMO_AGENT,
        kind="spot",
        action="buy",
        instrument=Instrument(chain="solana", mint=mint, symbol=name, venue="jupiter"),
        decided_at=decided_at,
        recorded_at=min(fill_at, clock),
        known_at=min(fill_at, clock),
        snapshot=Snapshot(
            seen_at=decided_at,
            facts={
                "price_usd": decided.close,
                "price_usd_status": "present",
                "price_usd_source": "coingecko minute candle",
                "execution": "paper",
                "sol_price_attribution": ATTRIBUTION,
            },
        ),
        size=Size(quote_ccy="USDC", quote_amount=SIZE_USD),
        reasoning=(
            f"Judge demo: buy {name} on the minute that decided, filled late at the opening price "
            "of the next minute CoinGecko has a bar for. Both prices are CoinGecko's bars."
        ),
        synthetic=True,
    )
    stored = record_decision(store, case)
    append_execution(
        store,
        case_id=stored.id,
        agent_id=DEMO_AGENT,
        body={
            "status": "filled",
            "fills": [{"qty": qty, "price": fill_price, "at": fill_at.isoformat()}],
            "fill_price": fill_price,
            "fees_usd": FEES_USD,
            "filled_pct": 100.0,
        },
        synthetic=True,
    )
    with_fill = store.decision_record(stored.id)
    return with_fill, measure_case(store, with_fill, prices=prices)


def _report(
    path: Path,
    seeded: dict[str, Any],
    case: Case,
    quality: ExecutionQuality | None,
    decided: MinuteBar,
    landed: MinuteBar,
    name: str,
) -> dict[str, Any]:
    measured = quality is not None and quality.status == "measured"
    return {
        "store": str(path),
        "agent": DEMO_AGENT,
        "seeded": seeded,
        "case_id": case.id,
        "token": {"symbol": name, "mint": case.instrument.mint, "chain": case.instrument.chain},
        "size_usd": SIZE_USD,
        "fees_usd": FEES_USD,
        "decision_candle": {
            "minute": _stamp(_utc(decided.start)),
            "close": decided.close,
            "source": ATTRIBUTION,
        },
        "late_by_minutes": (landed.start - decided.start) // 60,
        "fill_candle": {
            "minute": _stamp(_utc(landed.start)),
            "open": landed.open,
            "close": landed.close,
            "source": ATTRIBUTION,
        },
        "quality": None if quality is None else quality.model_dump(mode="json"),
        "measured": measured,
        "reason": None if quality is None else quality.reason,
        "console": {
            "cases": "http://127.0.0.1:3000/console/cases",
            "share": "/share/case/<id>?t=... (the console's Share button mints it, single mode only)",
        },
    }


def _print(out: dict[str, Any], *, serving: bool) -> None:
    seeded = out["seeded"]
    decided = out["decision_candle"]
    landed = out["fill_candle"]
    quality = out["quality"] or {}
    print("Prior judge demo — one live fill, measured against CoinGecko's minute bars\n")
    _line("store", out["store"])
    _line("agent", f"{out['agent']} ({seeded['replay_cases'] + seeded['recorded_cases']} cases seeded)")
    _line("token", f"{out['token']['symbol']} {out['token']['mint']}")
    print()
    _line("decision", f"{decided['minute']}  close ${_price(decided['close'])}  (the minute it decided in)")
    _line("fill", f"{landed['minute']}  open  ${_price(landed['open'])}  ({out['late_by_minutes']} min later: the fill's own bar)")
    _line("reference", f"close ${_price(landed['close'])} of the minute the fill landed in")
    print()
    _line("case", out["case_id"])
    if out["measured"]:
        _line("slippage", f"{_signed(quality['slippage_bps'])} bps worse than the market")
        _line("fees", f"${quality['fees_usd']:.2f} on a ${quality['notional_usd']:.2f} order")
        total = quality["total_cost_usd"]
        slip = quality["slippage_usd"]
        fees = quality["fees_usd"]
        _line("total cost", f"${total:.2f} = ${slip:.2f} slippage + ${fees:.2f} fees")
        _line("candle read", f"{quality['candle_time']}  {quality['endpoint']}")
    else:
        _line("quality", f"not_measured — {out['reason']}")
    _line("source", ATTRIBUTION)
    if serving:
        return
    print()
    print("Open the case in the console:")
    print("  re-run this command with --serve 8000: it leaves the API up and mints the console's key.")
    print(f"  or, by hand: prior keys create --db {out['store']} --agent {out['agent']} \\")
    print("       --name judge-demo --scopes read,record --env test, then prior serve --db <store> --port 8000")
    print("  prior-web .env.local: PRIOR_API_URL=http://127.0.0.1:8000, PRIOR_API_KEY=<that key>,")
    print("    AUTH_MODE=single, then pnpm dev → http://127.0.0.1:3000/console/cases")
    sys.stdout.flush()


def _serve(store: Store, prices: Any, args: argparse.Namespace) -> int:
    """Leave this store's API up, with a read key the console can use, so the case is openable."""

    import uvicorn

    from prior.api.app import create_app

    token = args.key or _mint_key(store)
    stream = sys.stderr
    print(f"\nServing the store's API for the console — Ctrl-C to stop.", file=stream)
    print(f"  API         \thttp://127.0.0.1:{args.serve}", file=stream)
    print(f"  console key \t{token}", file=stream)
    print(
        f"  prior-web   \tPRIOR_API_URL=http://127.0.0.1:{args.serve}, PRIOR_API_KEY=<the key above>, "
        "AUTH_MODE=single; pnpm dev",
        file=stream,
    )
    print("  open        \thttp://127.0.0.1:3000/console/cases — Share there mints a read-only link", file=stream)
    stream.flush()
    uvicorn.run(
        create_app(store, prices=prices),
        host="127.0.0.1",
        port=args.serve,
        log_level="warning",
    )
    return 0


def _mint_key(store: Store) -> str:
    """A test read key for this demo store, printed once: the console needs one to read a case."""

    from prior.core.models import KeyCreator

    _, token = store.issue_key(
        name="judge-demo",
        env="test",
        scopes=("read", "record"),
        agent_id=DEMO_AGENT,
        synthetic=False,
        now=datetime.now(timezone.utc),
        created_by=KeyCreator(cli=True),
    )
    return token


def _missing_key() -> None:
    print("COINGECKO_API_KEY is not set, and this demo prices a fill against CoinGecko's own", file=sys.stderr)
    print("minute bars: it will not invent a reference price without them.", file=sys.stderr)
    print("", file=sys.stderr)
    print("  export COINGECKO_API_KEY=<your key> COINGECKO_TIER=pro   # or demo", file=sys.stderr)
    print("  keys: https://www.coingecko.com/en/developers/dashboard", file=sys.stderr)
    print("", file=sys.stderr)
    print("Everything else in the repo runs without a key: python -m scripts.demo.e2e", file=sys.stderr)


def _line(label: str, text: str) -> None:
    print(f"{label:<13}\t{text}", flush=True)


def _price(value: float) -> str:
    return f"{value:,.8f}".rstrip("0").rstrip(".")


def _signed(value: float) -> str:
    return f"{value:+.1f}"


def _utc(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.demo.judge",
        description="Seed a store, record one paper fill at a real CoinGecko bar, and measure it.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="where to build the demo store (default: a temporary file, printed when done)",
    )
    parser.add_argument(
        "--token",
        default=DEFAULT_TOKEN,
        choices=sorted(TOKENS),
        help="which Solana token to price the fill on",
    )
    parser.add_argument(
        "--now",
        default=None,
        help="the instant the demo runs at (ISO-8601); the stored clock, not the bar times",
    )
    parser.add_argument("--full", action="store_true", help="seed the whole replay set instead of the lite book")
    parser.add_argument(
        "--serve",
        type=int,
        default=0,
        help="after measuring, serve the store's API on this port for the console",
    )
    parser.add_argument(
        "--key",
        default=None,
        help="with --serve, use this existing console key instead of minting one",
    )
    parser.add_argument("--json", action="store_true", help="print the run as JSON")
    return parser


if __name__ == "__main__":
    sys.exit(main())
