"""One model, one store, one API. Synthetic fixtures only. No invented prices."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn

from console.client import ConsoleClient
from prior.adapters.prices.coingecko import SpotPrice
from prior.core.models import Case, CaseOutcome, OutcomePending
from prior.sdk import Prior, RecordError
from prior.services.benchmark import SOL_MINT, prediction_benchmark_return, spot_benchmark_return
from prior.services.consolidate import consolidate
from prior.services.evals import walk_forward
from prior.services.runner import run_due
from prior.store.sqlite import Store
from pydantic import TypeAdapter

WHEN = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
LATER = WHEN + timedelta(hours=24, seconds=30)


class _HeldRecord:
    """Delegates to the store, holding record_case until the test releases it."""

    def __init__(self, store: Store, release: threading.Event) -> None:
        self._store = store
        self._release = release
        self.entered = threading.Event()

    def record_case(self, case: Case, **kwargs: object) -> Case:
        self.entered.set()
        if not self._release.wait(10):
            raise AssertionError("record_case was never released")
        return self._store.record_case(case, **kwargs)

    def __getattr__(self, name: str):
        return getattr(self._store, name)


class FixedPrices:
    def fetch_spot_price(self, *, chain: str, mint: str) -> SpotPrice:
        if mint == SOL_MINT:
            return SpotPrice(price_usd=90.0, liquidity_usd=1_000_000, dead=False, source="fixture")
        return SpotPrice(price_usd=0.4, liquidity_usd=10_000, dead=False, source="fixture")


class OnePackageTests(unittest.TestCase):
    def test_outcome_union_uses_status(self) -> None:
        pending = TypeAdapter(CaseOutcome).validate_python({"case_id": "case_x", "status": "pending"})
        self.assertIsInstance(pending, OutcomePending)
        self.assertNotIn("label", pending.model_dump())
        dumped = pending.model_dump(mode="json")
        self.assertEqual(dumped["status"], "pending")

    def test_a_record_over_its_budget_is_deferred_and_still_lands(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "prior.db")
        self.addCleanup(store.close)
        _, secret = store.issue_key(
            name="deferred",
            env="test",
            scopes=("record", "read"),
            agent_id="ag_fixture",
            synthetic=True,
            now=WHEN,
        )
        release = threading.Event()
        held = _HeldRecord(store, release)
        base = _serve(held)
        client = Prior(
            api_key=secret,
            base_url=base,
            strict=True,
            retry_interval_s=None,
            record_budget_ms=50,
            timeout_ms=2000,
        )
        self.addCleanup(client.close)
        with self.assertRaises(RecordError) as caught:
            client.record(
                action="skip",
                agent_id="ag_fixture",
                synthetic=True,
                kind="spot",
                instrument={"chain": "solana", "mint": "fixture-mint", "symbol": "FIXTURE", "venue": "fixture"},
                facts={"price_usd": 1.0, "sol_price_usd": 100.0},
                seen_at=WHEN - timedelta(seconds=1),
                decided_at=WHEN,
                recorded_at=WHEN + timedelta(seconds=1),
                reasoning="Synthetic fixture. Not a real token.",
            )
        self.assertIn("still in flight", str(caught.exception))
        self.addCleanup(release.set)
        self.assertTrue(held.entered.wait(5), "the write never reached the store")
        self.assertEqual(store.cases(LATER), ())

        release.set()
        client.flush()
        landed = store.cases(LATER)
        self.assertEqual([item.action for item in landed], ["skip"])

    def test_benchmark_is_computed_not_supplied(self) -> None:
        self.assertAlmostEqual(spot_benchmark_return(100.0, 90.0), -10.0)
        self.assertAlmostEqual(prediction_benchmark_return(0.4, "yes"), (0.0 - 0.6) / 0.6 * 100.0)
        import inspect

        from prior.services.runner import run_due as runner

        self.assertNotIn("benchmark_return_pct", inspect.signature(runner).parameters)

    def test_skip_checkback_and_round_trip(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "prior.db"
        store = Store(path)
        self.addCleanup(store.close)
        key, secret = store.issue_key(
            name="round-trip",
            env="test",
            scopes=("record", "recall", "read", "admin"),
            agent_id="ag_fixture",
            synthetic=True,
            now=WHEN,
        )
        read_key, read_secret = store.issue_key(
            name="read-only",
            env="test",
            scopes=("read",),
            agent_id="ag_fixture",
            synthetic=True,
            now=WHEN,
        )
        base = _serve(store)
        client = Prior(api_key=secret, base_url=base, retry_interval_s=None, timeout_ms=2000)
        self.addCleanup(client.close)
        receipt = client.record(
            action="skip",
            agent_id="ag_fixture",
            synthetic=True,
            kind="spot",
            instrument={"chain": "solana", "mint": "fixture-mint", "symbol": "FIXTURE", "venue": "fixture"},
            facts={"price_usd": 1.0, "sol_price_usd": 100.0},
            seen_at=WHEN - timedelta(seconds=1),
            decided_at=WHEN,
            recorded_at=WHEN + timedelta(seconds=1),
            reasoning="Synthetic fixture. Not a real token.",
        )
        self.assertTrue(receipt.accepted or receipt.queued, receipt.error)
        client.flush()
        self.assertIsNotNone(store.decision_record(receipt.id))

        result = run_due(store, now=LATER, spot=FixedPrices())
        self.assertGreaterEqual(result.settled, 1)
        stored = store.decision_record(receipt.id)
        self.assertEqual(len(store.case_checkbacks(receipt.id)), 4)
        visible = store.cases(LATER)[0]
        outcome = visible.outcome
        self.assertEqual(outcome.status, "settled")
        self.assertEqual(outcome.label, "dump_avoided")
        self.assertEqual(outcome.attribution.benchmark, "SOL")
        self.assertAlmostEqual(outcome.attribution.benchmark_return_pct, -10.0)
        self.assertAlmostEqual(outcome.attribution.excess_return_pct, 10.0)
        self.assertGreater(outcome.known_at, store.case_checkbacks(receipt.id)[2].due_at)
        self.assertNotEqual(outcome.known_at, store.case_checkbacks(receipt.id)[2].due_at)

        considered = consolidate(store, now=LATER, agent_id="ag_fixture")
        self.assertEqual([case.id for case in considered.considered], [receipt.id])
        self.assertEqual(considered.considered[0].action, stored.action)
        self.assertEqual(considered.considered[0].instrument.mint, stored.instrument.mint)
        report = walk_forward(store, now=LATER, agent_id="ag_fixture")
        self.assertEqual(report.mode, "walk_forward")
        self.assertEqual(
            [arm.name for arm in report.arms],
            ["no_memory", "raw_notes", "rules_no_checkback", "prior", "shuffled"],
        )

        from urllib import request

        listed_checks = request.urlopen(
            request.Request(
                f"{base}/checkbacks?as_of=2026-11-23T12:00:00Z",
                headers={"Authorization": f"Bearer {secret}"},
            )
        )
        checks = __import__("json").loads(listed_checks.read())
        self.assertGreaterEqual(len(checks["items"]), 4)
        self.assertIn("next_cursor", checks)

        from prior.core.models import RuleEffect, RuleVersion

        rule = store.record_rule(
            RuleVersion(
                id="rv_round",
                rule_id="rule_round",
                handle="R-round",
                agent_id="ag_fixture",
                condition={"all": [{"fact": "top10_holders_pct", "op": ">=", "value": 60}]},
                effect=RuleEffect(type="skip"),
                text="Synthetic rule.",
                evidence=(receipt.id,),
                valid_from=WHEN,
                known_at=LATER,
                inputs=(receipt.id,),
                synthetic=True,
            )
        )
        promoted = request.urlopen(
            request.Request(
                f"{base}/memory/{rule.id}/promote",
                data=b"{}",
                method="POST",
                headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
            )
        )
        promoted_body = __import__("json").loads(promoted.read())
        self.assertNotEqual(promoted_body["id"], rule.id)
        self.assertEqual(promoted_body["status"], "current")

        shown = client.cases.show(receipt.id, as_of=LATER)
        self.assertEqual(shown.id, receipt.id)
        self.assertEqual(shown.action, "skip")
        self.assertEqual(shown.outcome_label, "dump_avoided")

        console = ConsoleClient(secret, base)
        listed = console.list_cases(as_of=LATER)
        self.assertEqual([item.id for item in listed.items], [receipt.id])
        got = console.get_case(receipt.id, as_of=LATER)
        self.assertEqual(got.id, stored.id)
        self.assertEqual(got.action, stored.action)
        self.assertEqual(got.instrument.mint, stored.instrument.mint)
        self.assertEqual(got.instrument.symbol, stored.instrument.symbol)
        self.assertEqual(got.decided_at, stored.decided_at)
        self.assertEqual(got.synthetic, stored.synthetic)
        self.assertEqual(got.outcome.label, "dump_avoided")
        self.assertEqual(got.outcome.attribution.benchmark, "SOL")
        self.assertAlmostEqual(got.outcome.attribution.benchmark_return_pct, -10.0)
        memory = console.list_memory(as_of=datetime.now(timezone.utc))
        self.assertTrue(any(item.id == promoted_body["id"] and item.status == "current" for item in memory.items))
        self.assertTrue(any(item.id == rule.id and item.status == "replaced" for item in memory.items))
        summary = console.eval_summary(as_of=LATER)
        self.assertEqual(summary.id, report.id)
        keys = console.list_keys(as_of=LATER)
        self.assertIn(key.id, [item.id for item in keys.items])
        self.assertTrue(all("token" not in item.model_dump() for item in keys.items))

        denied = Prior(api_key=read_secret, base_url=base, strict=True, retry_interval_s=None)
        self.addCleanup(denied.close)
        with self.assertRaises(Exception) as caught:
            denied.record(
                action="skip",
                synthetic=True,
                instrument={"mint": "fixture-mint", "symbol": "FIXTURE"},
                facts={},
                decided_at=WHEN,
                recorded_at=WHEN,
                seen_at=WHEN,
            )
        cause = caught.exception.__cause__ or caught.exception
        self.assertEqual(getattr(cause, "status", None), 403)

        store.revoke_key(read_key.id, LATER)
        revoked = Prior(api_key=read_secret, base_url=base, strict=True, retry_interval_s=None, timeout_ms=2000)
        self.addCleanup(revoked.close)
        with self.assertRaises(Exception) as caught:
            revoked.cases.list(as_of=LATER)
        self.assertEqual(getattr(caught.exception, "status", None), 401)


def _serve(store: Store) -> str:
    return _serve_port(store)


def _serve_port(store: Store) -> str:
    import socket

    from prior.api.app import create_app

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    config = uvicorn.Config(create_app(store), host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}"
