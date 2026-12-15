"""CLI for this slice: cases list, cases show, recall, replay --audit, leak-test."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from prior.adapters.solana.mint import MintState
from prior.adapters.solana.mint import read_mint
from prior.core.errors import PriorError as StoreError
from prior.core.models import Agent, Case, EvalSummary, KeyCreator
from prior.core.time import as_utc
from prior.sdk import Prior
from prior.sdk.errors import PriorError
from prior.sdk.models import CasePage, CaseView, LeakTestReport, RecallResult, ReplayAudit
from prior.sdk.time import parse_cutoff

_DEFAULT_BASE = "https://api.prior.dev/v1"


def main(argv: list[str] | None = None, *, client: Prior | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command in {"keys", "serve", "worker", "demo"}:
        return _runtime(args)
    if args.command == "mint":
        return _mint(args)
    try:
        prior = client if client is not None else _client(args)
    except PriorError as exc:
        print(exc, file=sys.stderr)
        return 1
    try:
        if args.command == "cases" and args.cases_command == "list":
            page = prior.cases.list(
                outcome=args.outcome,
                subject=args.subject,
                as_of=args.as_of,
                since=args.since,
            )
            _emit(page, json_out=args.json, human=_cases_table)
            return 0
        if args.command == "cases" and args.cases_command == "show":
            view = prior.cases.show(args.case_id, as_of=args.as_of)
            _emit(view, json_out=args.json, human=_dump)
            return 0
        if args.command == "recall":
            facts = _load_facts(args.facts)
            result = prior.recall(
                subject=args.subject,
                facts=facts,
                as_of=args.as_of,
                seen_at=args.seen_at,
                agent_id=args.agent,
            )
            _emit(result, json_out=args.json, human=_recall_lines)
            return 0
        if args.command == "replay":
            audit = prior.replay(args.case_id)
            _emit(audit, json_out=args.json, human=_audit_lines)
            failed = not audit.replay_match or bool(audit.violations) or audit.passed is False
            return 1 if failed else 0
        if args.command == "leak-test":
            report = prior.leak_test()
            _emit(report, json_out=args.json, human=_leak_lines)
            return 0 if report.passed else 1
        if args.command == "eval":
            return _eval(args)
        if args.command == "checkbacks":
            return _checkbacks(args)
        raise PriorError(f"unknown command: {args.command}")
    except (PriorError, ValidationError, OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        if client is None:
            prior.close()


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print JSON for scripts")
    common.add_argument("--db", default=os.environ.get("PRIOR_DB"), help="SQLite path for local mode")
    common.add_argument("--api-key", default=os.environ.get("PRIOR_API_KEY"), help="defaults to PRIOR_API_KEY")
    common.add_argument("--base-url", default=os.environ.get("PRIOR_BASE_URL", _DEFAULT_BASE))
    common.add_argument("--strict", action="store_true", help="raise on a failed record")
    common.add_argument("--agent", default=os.environ.get("PRIOR_AGENT_ID"), help="local agent id")

    parser = argparse.ArgumentParser(
        prog="prior",
        description="Prior client. Does not place trades. Local mode calls the store; it does not open one.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    cases = sub.add_parser("cases", help="list or show cases")
    cases_sub = cases.add_subparsers(dest="cases_command", required=True)
    listed = cases_sub.add_parser("list", parents=[common], help="list cases")
    listed.add_argument("--outcome")
    listed.add_argument("--since", help="7d, 24h, 30m, or an ISO-8601 cutoff")
    listed.add_argument("--subject")
    listed.add_argument("--as-of", help="ISO-8601 cutoff, or a UTC date")

    show = cases_sub.add_parser("show", parents=[common], help="show one case")
    show.add_argument("case_id")
    show.add_argument("--as-of")

    recall = sub.add_parser("recall", parents=[common], help="recall as of a cutoff")
    recall.add_argument("--facts", required=True, help="JSON object of snapshot facts")
    recall.add_argument("--subject")
    recall.add_argument("--as-of")
    recall.add_argument("--seen-at")

    replay = sub.add_parser("replay", parents=[common], help="lookahead audit of one case")
    replay.add_argument("case_id")
    replay.add_argument("--audit", action="store_true", required=True, help="required; this slice only runs the audit")

    sub.add_parser("leak-test", parents=[common], help="run the store time-honesty suite")

    mint = sub.add_parser("mint", parents=[common], help="read one Solana mint account from an RPC node")
    mint.add_argument("address", help="base58 mint address")

    evalp = sub.add_parser("eval", help="run or read the walk-forward eval")
    eval_sub = evalp.add_subparsers(dest="eval_command", required=True)
    evrun = eval_sub.add_parser("run", parents=[common], help="run all five arms over a dataset file")
    evrun.add_argument("dataset", help="JSON list of case payloads, or an object with cases")
    evrun.add_argument("--arms", help="comma-separated arm names to print; defaults to all five")
    evrun.add_argument("--seed", type=int, default=0, help="seed for the derangement and bootstrap")
    evrun.add_argument("--as-of", help="ISO-8601 cutoff, or a UTC date")
    evrun.add_argument("--gate", action="store_true", help="exit non-zero unless prior beats no_memory")
    evshow = eval_sub.add_parser("show", parents=[common], help="read the latest eval report")
    evshow.add_argument("--as-of", help="ISO-8601 cutoff, or a UTC date")
    evshow.add_argument("--arms", help="comma-separated arm names to print; defaults to all five")

    checkbacks = sub.add_parser("checkbacks", help="read due check-backs")
    check_sub = checkbacks.add_subparsers(dest="checkbacks_command", required=True)
    run = check_sub.add_parser("run", parents=[common], help="read check-backs that are due now")
    run.add_argument("--once", action="store_true", help="one pass; this is the default")
    watch = check_sub.add_parser("watch", parents=[common], help="read due check-backs every minute")
    watch.add_argument("--interval", type=int, default=60)

    keys = sub.add_parser("keys", help="issue, list or revoke API keys")
    keys_sub = keys.add_subparsers(dest="keys_command", required=True)
    create = keys_sub.add_parser("create", parents=[common], help="issue a key; the token is printed once")
    create.add_argument("--name", required=True, help="what the key is for")
    create.add_argument("--scopes", default="read", help="comma-separated: record, recall, read, admin")
    create.add_argument("--env", default="test", choices=["test", "live"])
    create.add_argument("--agent-name", help="name the agent in the store, for whoami and the console")
    create.add_argument("--owner", help="the agent's owner, as 'Name <email>' or a plain name")
    listed = keys_sub.add_parser("list", parents=[common], help="list keys, never their tokens")
    listed.add_argument("--as-of", help="ISO-8601 cutoff, or a UTC date")
    revoke = keys_sub.add_parser("revoke", parents=[common], help="revoke one key")
    revoke.add_argument("key_id")

    serve = sub.add_parser("serve", parents=[common], help="serve the REST API over a local store")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    worker = sub.add_parser("worker", parents=[common], help="settle due check-backs and distill, on a cadence")
    worker.add_argument("--once", action="store_true", help="one pass, then exit")
    worker.add_argument("--interval", type=int, default=60, help="seconds between check-back passes")
    worker.add_argument("--distill-interval", type=int, default=900, help="seconds between distillation passes")
    worker.add_argument("--live", action="store_true", help="record from the demo feed before settling")

    demo = sub.add_parser("demo", help="prepare the demo agent, or close expired guest sandboxes")
    demo_sub = demo.add_subparsers(dest="demo_command", required=True)
    demoseed = demo_sub.add_parser("seed", help="write the canonical demo agent into a database")
    demoseed.add_argument("--db", required=True, help="the database to write; there is no default")
    demoseed.add_argument("--agent", default="ag_demo", help="the agent id to write it under")
    demoseed.add_argument("--dataset", default="evals/dataset.json", help="the frozen replay set")
    demoseed.add_argument("--fixture", default="scripts/demo/fixtures/memecoin-bb84.json", help="the recorded cases")
    demoseed.add_argument("--now", default=None, help="the instant the seed is known at")
    demoseed.add_argument("--template", default="full", choices=("full", "lite"), help="how much of the book to seed")
    demoseed.add_argument("--json", action="store_true", help="print JSON for scripts")
    demowarm = demo_sub.add_parser("warm", help="keep a pool of guest sandboxes built ahead of a guest")
    demowarm.add_argument("--db", required=True, help="the database the demo agent lives in; there is no default")
    demowarm.add_argument("--pool", type=int, required=True, help="how many ready sandboxes to hold")
    demowarm.add_argument("--agent", default=None, help="the demo agent to clone; PRIOR_DEMO_AGENT_ID wins, then ag_demo")
    demowarm.add_argument("--now", default=None, help="the instant the sandboxes are known at")
    demowarm.add_argument("--json", action="store_true", help="print JSON for scripts")
    demoreap = demo_sub.add_parser("reap", help="revoke the keys of expired guest sandboxes")
    demoreap.add_argument("--db", required=True, help="the database to read; there is no default")
    demoreap.add_argument("--now", default=None, help="the instant to reap at")
    demoreap.add_argument("--json", action="store_true", help="print JSON for scripts")
    return parser


def _runtime(args: argparse.Namespace) -> int:
    if args.command == "keys":
        return _keys(args)
    if args.command == "serve":
        return _serve(args)
    if args.command == "demo":
        return _demo(args)
    return _worker(args)


def _demo(args: argparse.Namespace) -> int:
    """Seed, reap, or warm an explicit database. The demo never opens a path it was not handed."""
    from datetime import datetime, timezone

    from prior.demo import reap, seed
    from prior.demo.pool import Pool, pool_path
    from prior.demo.sandbox import guest_agent_id, prepare_sandbox
    from prior.demo.seed import DEMO_AGENT
    from prior.store.sqlite import Store

    if not args.db:
        print("demo needs an explicit --db path: it never opens the database PRIOR_DB names", file=sys.stderr)
        return 2
    clock = datetime.now(timezone.utc) if args.now is None else as_utc(parse_cutoff(args.now))
    store = Store(args.db)
    try:
        if args.demo_command == "seed":
            report = seed(
                store,
                agent=args.agent,
                now=clock,
                dataset=args.dataset,
                fixture=args.fixture,
                template=args.template,
            )
            if args.json:
                print(json.dumps(report.as_dict(), indent=2))
            else:
                print(f"agent\t{report.agent}")
                print(f"replay_cases\t{report.replay_cases}")
                print(f"recorded_cases\t{report.recorded_cases}")
                print(f"outcomes\t{report.outcomes}")
                print(f"pending_check_backs\t{report.pending_check_backs}")
                print(f"eval\t{report.eval_id}\t{report.eval_cases} cases")
                for rule in report.rules:
                    print(f"rule\t{rule}")
                print(f"template\t{report.template}")
            return 0
        if args.demo_command == "warm":
            base = args.agent or os.environ.get("PRIOR_DEMO_AGENT_ID", "").strip() or DEMO_AGENT
            if store.agent(base) is None:
                print(f"no agent {base} to clone: run `prior demo seed --db {args.db}` first", file=sys.stderr)
                return 1
            pool = Pool(pool_path(store))
            try:
                pool.prune(now=clock)
                built = 0
                started = time.monotonic()
                while pool.ready(base_agent_id=base) < args.pool:
                    agent_id = guest_agent_id()
                    if not pool.reserve(agent_id=agent_id, base_agent_id=base, now=clock):
                        continue
                    try:
                        prepare_sandbox(store, base_agent_id=base, now=clock, agent_id=agent_id)
                    except Exception:
                        pool.forget(agent_ids=(agent_id,))
                        raise
                    pool.mark_ready(agent_id=agent_id, now=clock)
                    built += 1
                seconds = round(time.monotonic() - started, 3)
                report = {
                    "agent": base,
                    "pool": args.pool,
                    "ready": pool.ready(base_agent_id=base),
                    "built": built,
                    "seconds": seconds,
                }
            finally:
                pool.close()
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                for key, value in report.items():
                    print(f"{key}\t{value}")
            return 0
        closed = reap(store, now=clock)
        pool = Pool(pool_path(store))
        try:
            pool.forget(agent_ids=tuple(agent for _key, agent in closed if agent))
        finally:
            pool.close()
        if args.json:
            print(json.dumps([{"key_id": key, "agent_id": agent} for key, agent in closed], indent=2))
        else:
            print(f"expired_guest_keys\t{len(closed)}")
            for key, agent in closed:
                print(f"revoked\t{key}\t{agent or '-'}")
        return 0
    finally:
        store.close()


def _keys(args: argparse.Namespace) -> int:
    from datetime import datetime, timezone

    from prior.services.bootstrap import open_store

    if not args.db:
        print("pass --db; keys live in the store", file=sys.stderr)
        return 2
    try:
        store = open_store(args.db)
    except StoreError as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        now = datetime.now(timezone.utc)
        if args.keys_command == "create":
            if not args.agent:
                print("pass --agent (or set PRIOR_AGENT_ID); a key is scoped to one agent", file=sys.stderr)
                return 2
            scopes = tuple(scope.strip() for scope in args.scopes.split(",") if scope.strip())
            created, secret = store.issue_key(
                name=args.name,
                env=args.env,
                scopes=scopes,
                agent_id=args.agent,
                synthetic=False,
                now=now,
                created_by=KeyCreator(cli=True),
            )
            named = None
            if args.agent_name or args.owner:
                owner_name, owner_email = _owner(args.owner)
                named = store.record_agent(
                    Agent(
                        id=args.agent,
                        name=args.agent_name or args.agent,
                        owner_name=owner_name,
                        owner_email=owner_email,
                        created_at=now,
                    )
                )
            if args.json:
                payload = created.model_dump(mode="json")
                payload["token"] = secret
                if named is not None:
                    payload["agent"] = named.model_dump(mode="json")
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print(f"key\t{created.id}")
                print(f"name\t{created.name}")
                print(f"env\t{created.env}")
                print(f"scopes\t{','.join(created.scopes)}")
                print(f"agent\t{created.agent_id}")
                if named is not None:
                    print(f"agent_name\t{named.name}")
                print(f"token\t{secret}")
                print("that token is shown once; the store keeps only its hash", file=sys.stderr)
            return 0
        if args.keys_command == "list":
            cutoff = as_utc(parse_cutoff(args.as_of)) if args.as_of else now
            items = tuple(
                item for item in store.list_keys(cutoff) if args.agent is None or item.agent_id == args.agent
            )
            if args.json:
                print(json.dumps([item.model_dump(mode="json") for item in items], indent=2, sort_keys=True))
                return 0
            if not items:
                print("no keys")
                return 0
            for item in items:
                state = "revoked" if item.revoked_at else "active"
                print("\t".join([item.id, item.name, item.env, ",".join(item.scopes), item.agent_id or "-", state]))
            return 0
        _emit(store.revoke_key(args.key_id, now), json_out=args.json, human=_key_line)
        return 0
    except (StoreError, ValidationError) as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        store.close()


def _owner(value: str | None) -> tuple[str | None, str | None]:
    if not value:
        return None, None
    name, _, rest = value.partition("<")
    if rest.endswith(">"):
        return name.strip() or None, rest[:-1].strip() or None
    return value.strip(), None


def _key_line(key: Any) -> None:
    print(f"key\t{key.id}")
    print(f"name\t{key.name}")
    print(f"revoked_at\t{key.revoked_at.isoformat().replace('+00:00', 'Z') if key.revoked_at else '-'}")


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from prior.api.app import create_app
    from prior.services.bootstrap import open_store
    from prior.services.execution_quality import prices_from_env

    if not args.db:
        print("pass --db; this command serves a local store", file=sys.stderr)
        return 2
    try:
        store = open_store(args.db)
    except StoreError as exc:
        print(exc, file=sys.stderr)
        return 2
    # A fill is measured against CoinGecko's minute candle as it is recorded. Without a key the
    # server still runs: the fill is stored and reported pending, and the backfill can measure it.
    # A key with no usable tier is reported here rather than per fill, and the server still runs.
    try:
        prices = prices_from_env()
    except StoreError as exc:
        print(f"execution quality off: {exc}", file=sys.stderr)
        prices = None
    try:
        uvicorn.run(create_app(store, prices=prices), host=args.host, port=args.port, log_level="info")
    finally:
        store.close()
    return 0


def _worker(args: argparse.Namespace) -> int:
    from datetime import datetime, timezone

    from prior.services.bootstrap import open_store
    from prior.services.worker import (
        Stages,
        coingecko_stage,
        demo_live_stage,
        distill_stage,
        price_tier,
        run_once,
        watch,
    )

    if not args.db:
        print("pass --db; the worker owns a local store", file=sys.stderr)
        return 2
    try:
        # The live arm reads its own price source, so the tier is checked here once for
        # both modes: coingecko_stage checks it itself when the pass settles with it.
        if args.live:
            price_tier()
        checkbacks = demo_live_stage(db_path=args.db) if args.live else coingecko_stage()
    except StoreError as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        store = open_store(args.db)
    except StoreError as exc:
        print(exc, file=sys.stderr)
        return 2
    stages = Stages(checkbacks=checkbacks, distill=distill_stage())
    try:
        if args.once:
            outcome = run_once(store, now=datetime.now(timezone.utc), stages=stages)
            print(json.dumps(outcome.as_dict(), indent=2, sort_keys=True) if args.json else outcome.report())
            return 0
        watch(
            store,
            stages=stages,
            interval=args.interval,
            distill_interval=args.distill_interval,
            on_tick=lambda outcome: print(
                json.dumps(outcome.as_dict(), sort_keys=True) if args.json else outcome.report()
            ),
        )
        return 0
    except StoreError as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        store.close()


def _checkbacks(args: argparse.Namespace) -> int:
    import os
    import time
    from datetime import datetime, timezone

    from prior.adapters.prices.coingecko import CoinGeckoOnchainPrice
    from prior.services.runner import run_due
    from prior.store.sqlite import Store

    api_key = os.environ.get("COINGECKO_API_KEY", "").strip()
    if not api_key:
        print(
            "COINGECKO_API_KEY is not set. CoinGecko onchain price is live-only; this command does not invent a price.",
            file=sys.stderr,
        )
        return 2
    if not args.db:
        print("pass --db", file=sys.stderr)
        return 2
    source = CoinGeckoOnchainPrice(api_key, tier=os.environ.get("COINGECKO_TIER", "demo"))
    interval = getattr(args, "interval", 60)
    while True:
        store = Store(args.db)
        try:
            started = datetime.now(timezone.utc)
            result = run_due(store, now=started, spot=source, clock=lambda: datetime.now(timezone.utc))
        finally:
            store.close()
        print(result.report())
        if args.checkbacks_command != "watch":
            return 0
        time.sleep(max(interval, 1))


def _client(args: argparse.Namespace) -> Prior:
    if args.db:
        return Prior.local(
            args.db,
            strict=args.strict,
            retry_interval_s=None,
            agent_id=args.agent,
        )
    if args.api_key:
        return Prior(api_key=args.api_key, base_url=args.base_url, strict=args.strict, retry_interval_s=None)
    raise PriorError("set PRIOR_API_KEY or pass --db; this command does not open a store by itself")


def _load_facts(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as handle:
        loaded = json.load(handle)
    if not isinstance(loaded, dict):
        raise PriorError("facts file must be a JSON object")
    return loaded


def _emit(model: Any, *, json_out: bool, human: Any) -> None:
    if json_out:
        print(json.dumps(model.model_dump(mode="json"), indent=2, sort_keys=True))
        return
    human(model)


def _cases_table(page: CasePage) -> None:
    if not page.cases:
        print("no cases")
        return
    for case in page.cases:
        decided = case.decided_at.isoformat().replace("+00:00", "Z") if case.decided_at else "-"
        print(
            "\t".join(
                [
                    case.id,
                    case.action or "-",
                    case.symbol or "-",
                    decided,
                    case.outcome_label or "-",
                ]
            )
        )
    if page.next_cursor:
        print(f"next_cursor\t{page.next_cursor}")


def _dump(view: CaseView) -> None:
    print(json.dumps(view.model_dump(mode="json"), indent=2, sort_keys=True))


def _recall_lines(result: RecallResult) -> None:
    hint = result.decision_hint if result.decision_hint is not None else "-"
    print(f"trace_id\t{result.trace_id}")
    print(f"decision_hint\t{hint}")
    print(f"degraded\t{str(result.degraded).lower()}")
    if result.reason:
        print(f"reason\t{result.reason}")
    for rule in result.rules:
        print(f"rule\t{rule.handle}\t{rule.text or ''}")
    for case in result.similar_cases:
        print(f"case\t{case.id}\t{case.label or '-'}")


def _audit_lines(audit: ReplayAudit) -> None:
    print(f"passed\t{str(bool(audit.passed)).lower()}")
    print(f"replay_match\t{str(audit.replay_match).lower()}")
    print(f"cutoff\t{audit.cutoff.isoformat().replace('+00:00', 'Z')}")
    known = audit.max_known_at.isoformat().replace("+00:00", "Z") if audit.max_known_at else "-"
    print(f"max_known_at\t{known}")
    print(f"objects_touched\t{audit.objects_touched if audit.objects_touched is not None else '-'}")
    print(f"violations\t{len(audit.violations)}")
    for item in audit.violations:
        print(f"violation\t{json.dumps(item, sort_keys=True)}")
    excluded = audit.excluded_as_future or {}
    print(
        "excluded_as_future\t"
        f"outcomes\t{excluded.get('outcomes', 0)}\t"
        f"rule_versions\t{excluded.get('rule_versions', 0)}\t"
        f"cases\t{excluded.get('cases', 0)}"
    )
    for item in getattr(audit, "visible", None) or []:
        print(f"visible\t{item.get('kind', '-')}\t{item.get('id', '-')}\t{item.get('handle') or '-'}")
    for item in getattr(audit, "excluded", None) or []:
        print(f"excluded\t{item.get('kind', '-')}\t{item.get('id', '-')}\t{item.get('handle') or '-'}")


def _mint(args: argparse.Namespace) -> int:
    state = read_mint(args.address, rpc_url=os.environ.get("SOLANA_RPC_URL") or None)
    _emit(state, json_out=args.json, human=_mint_lines)
    return 0 if state.readable else 1


def _mint_lines(state: MintState) -> None:
    print(f"readable\t{str(state.readable).lower()}")
    print(f"mint\t{state.mint}")
    print(f"program\t{state.program or '-'}")
    print(f"decimals\t{state.decimals if state.decimals is not None else '-'}")
    print(f"supply\t{state.supply if state.supply is not None else '-'}")
    print(f"mint_authority\t{_authority(state, state.mint_authority)}")
    print(f"freeze_authority\t{_authority(state, state.freeze_authority)}")
    print(f"slot\t{state.slot if state.slot is not None else '-'}")
    print(f"read_at\t{state.read_at}")
    print(f"source\t{state.source}")
    if state.reason:
        print(f"reason\t{state.reason_code}\t{state.reason}")


def _authority(state: MintState, authority: str | None) -> str:
    if authority:
        return authority
    return "revoked" if state.readable else "-"


def _leak_lines(report: LeakTestReport) -> None:
    print(f"passed\t{str(report.passed).lower()}")
    print(f"cutoffs_checked\t{report.cutoffs_checked}")
    print(f"violations\t{len(report.violations)}")
    for item in report.violations:
        as_of = item.as_of.isoformat().replace("+00:00", "Z")
        print(f"violation\t{as_of}\t{item.kind}\t{item.object_id}\t{item.detail}")


def _eval(args: argparse.Namespace) -> int:
    if args.eval_command == "run":
        return _eval_run(args)
    return _eval_show(args)


def _eval_run(args: argparse.Namespace) -> int:
    import tempfile

    from prior.sdk.time import parse_cutoff, utc_now
    from prior.services.evals import walk_forward
    from prior.store.sqlite import Store

    arms = _arms(args.arms)
    if not args.db or not args.agent:
        print("pass --db and --agent; an eval keeps its report in a store", file=sys.stderr)
        return 2
    as_of = parse_cutoff(args.as_of) if args.as_of else utc_now()
    path = Path(args.dataset)
    payload = json.loads(path.read_text(encoding="utf-8"))
    items = payload.get("cases") if isinstance(payload, dict) else payload
    if not isinstance(items, list) or not items:
        raise PriorError("dataset must hold a non-empty list of cases")
    with tempfile.TemporaryDirectory() as directory:
        seeded = Store(Path(directory) / "dataset.db")
        try:
            for item in items:
                case = Case.model_validate(item)
                outcome = case.outcome
                seeded.record_case(case.model_copy(update={"outcome": None}))
                if outcome is not None and getattr(outcome, "status", None) == "settled":
                    seeded.record_outcome(outcome)
            report = walk_forward(seeded, now=as_of, agent_id=args.agent, seed=args.seed)
        finally:
            seeded.close()
    report = report.model_copy(update={"dataset": path.stem})
    kept = Store(args.db)
    try:
        report = kept.save_eval(report)
    finally:
        kept.close()
    verdict = _gate(report) if args.gate else None
    if args.json:
        body: dict[str, Any] = {"report": report.model_dump(mode="json")}
        if verdict is not None:
            body["gate"] = verdict
        print(json.dumps(body, indent=2, sort_keys=True))
    else:
        _eval_lines(report, arms)
        if verdict is not None:
            print(f"gate\t{'pass' if verdict['passed'] else 'fail'}\t{verdict['reason']}")
    if verdict is not None and not verdict["passed"]:
        return 1
    return 0


def _eval_show(args: argparse.Namespace) -> int:
    from prior.sdk.time import parse_cutoff, utc_now
    from prior.store.sqlite import Store

    arms = _arms(args.arms)
    as_of = parse_cutoff(args.as_of) if args.as_of else utc_now()
    kept = Store(args.db) if args.db else None
    if kept is None:
        print("pass --db; this reads a stored eval report", file=sys.stderr)
        return 2
    try:
        report = kept.latest_eval(as_of, agent_id=args.agent)
    finally:
        kept.close()
    if report is None:
        print("no eval report", file=sys.stderr)
        return 1
    _emit(report, json_out=args.json, human=lambda item: _eval_lines(item, arms))
    return 0


def _arms(text: str | None) -> tuple[str, ...]:
    from prior.services.evals import ARMS

    if not text:
        return ARMS
    chosen = tuple(part.strip() for part in text.split(",") if part.strip())
    unknown = [name for name in chosen if name not in ARMS]
    if unknown:
        raise PriorError(f"unknown arm: {', '.join(unknown)}")
    if not chosen:
        return ARMS
    return chosen


def _gate(report: EvalSummary) -> dict[str, Any]:
    from prior.services.evals import BASELINE, TREATMENT

    delta = report.deltas.get(f"{TREATMENT} - {BASELINE}")
    if delta is None:
        return {"passed": False, "reason": "no paired delta"}
    mean = delta.get("mean_excess_pct")
    low = delta.get("ci_low")
    if mean is None or low is None:
        return {"passed": False, "reason": "delta has no confidence interval"}
    if mean <= 0.0 or low <= 0.0:
        return {"passed": False, "reason": f"{TREATMENT} does not beat {BASELINE} at 95 percent"}
    held = report.holdout.get(TREATMENT) or {}
    base = report.holdout.get(BASELINE) or {}
    held_total = held.get("total_excess_pct")
    base_total = base.get("total_excess_pct")
    if held_total is None or base_total is None:
        return {"passed": False, "reason": "holdout has no settled excess"}
    if float(held_total) <= float(base_total):
        return {"passed": False, "reason": "holdout does not beat the baseline"}
    return {"passed": True, "reason": "held out prior beats the baseline"}


def _eval_lines(report: EvalSummary, arms: tuple[str, ...]) -> None:
    from prior.sdk.time import format_utc

    print(f"dataset\t{report.dataset or '-'}")
    print(f"mode\t{report.mode or '-'}")
    print(f"known_at\t{format_utc(report.known_at)}")
    for arm in report.arms:
        if arm.name not in arms:
            continue
        metrics = arm.metrics
        print(
            "\t".join(
                [
                    "arm",
                    arm.name,
                    f"cases\t{_num(metrics.get('cases'))}",
                    f"skip_count\t{_num(metrics.get('skip_count'))}",
                    f"mean_excess_when_proceed\t{_num(metrics.get('mean_excess_when_proceed'))}",
                    f"total_excess_pct\t{_num(metrics.get('total_excess_pct'))}",
                    f"win_rate\t{_num(metrics.get('win_rate'))}",
                    f"losses_avoided_usd\t{_num(metrics.get('losses_avoided_usd'))}",
                    f"good_trades_missed_count\t{_num(metrics.get('good_trades_missed_count'))}",
                ]
            )
        )
    for arm in arms:
        held = report.holdout.get(arm)
        if held is None:
            continue
        print(
            f"holdout\t{arm}\ttotal_excess_pct\t{_num(held.get('total_excess_pct'))}"
            f"\tskip_count\t{_num(held.get('skip_count'))}\tcases\t{_num(held.get('cases'))}"
        )
    for name, delta in report.deltas.items():
        print(
            f"delta\t{name}\tmean_excess_pct\t{_num(delta.get('mean_excess_pct'))}"
            f"\tci_low\t{_num(delta.get('ci_low'))}\tci_high\t{_num(delta.get('ci_high'))}"
        )
    print(f"disagreements\t{len(report.disagreements)}")


def _num(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value)
