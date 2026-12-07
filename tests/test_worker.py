"""The worker pass and the heartbeat it leaves behind. Fixtures only, no network."""

from __future__ import annotations

import importlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from prior.api.routes.common import Context
from prior.api.routes.health import get_health
from prior.core.errors import PriorError
from prior.core.models import Heartbeat
from prior.core.time import format_utc
from prior.services.runner import RunResult
from prior.services.worker import (
    DISTILL_INTERVAL,
    Stages,
    coingecko_stage,
    demo_live_stage,
    distill_stage,
    price_tier,
    shipped_cohort,
    run_once,
    watch,
)
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, outcome, utc
from tests.test_demo_distill import CUTOFF, _contested, _record

T0 = utc(2026, 12, 4, 9, 0, 0)


class Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start
        self.slept: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now = self.now + timedelta(seconds=seconds)


class Counter:
    def __init__(self, result: RunResult | None = None) -> None:
        self.calls: list[datetime] = []
        self.result = result or RunResult(ran=3, settled=1, deferred=1, failed=1, skipped=2)

    def __call__(self, store: Store, now: datetime) -> RunResult:
        self.calls.append(now)
        return self.result


class Distiller:
    def __init__(self) -> None:
        self.calls: list[tuple[datetime, str]] = []

    def __call__(self, store: Store, now: datetime, agent_id: str) -> object:
        self.calls.append((now, agent_id))
        return object()


class WorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(str(Path(self.tmp.name) / "worker.db"))
        self.addCleanup(self.store.close)

    def test_a_pass_writes_the_counts_it_measured(self) -> None:
        counter = Counter()
        outcome = run_once(self.store, now=T0, stages=Stages(checkbacks=counter))
        self.assertEqual(len(counter.calls), 1)
        self.assertEqual(outcome.checkbacks, counter.result)
        beat = self.store.heartbeat()
        self.assertIsNotNone(beat)
        self.assertEqual(beat.last_checkback_at, T0)
        self.assertEqual(beat.due, 5)
        self.assertEqual(beat.deferred, 1)
        self.assertEqual(beat.failed, 1)
        self.assertIsNone(beat.last_distill_at)

    def test_health_reads_null_before_any_pass_and_the_beat_after(self) -> None:
        key, _secret = self.store.issue_key(
            name="reader", env="test", scopes=("read",), agent_id=AGENT, synthetic=False, now=T0
        )
        context = Context(store=self.store, key=key, body={}, query={}, started=0.0)
        before = json.loads(get_health(context).body)
        for field in ("last_checkback_at", "last_distill_at", "due", "deferred", "failed"):
            self.assertIsNone(before[field], field)

        run_once(self.store, now=T0, stages=Stages(checkbacks=Counter()))
        after = json.loads(get_health(context).body)
        self.assertEqual(after["last_checkback_at"], format_utc(T0))
        self.assertIsNone(after["last_distill_at"])
        self.assertEqual(after["due"], 5)

    def test_a_pass_without_checkbacks_keeps_the_last_time_it_did_measure(self) -> None:
        run_once(self.store, now=T0, stages=Stages(checkbacks=Counter()))
        later = T0 + timedelta(minutes=5)
        run_once(self.store, now=later, stages=Stages(distill=Distiller()))
        beat = self.store.heartbeat()
        self.assertEqual(beat.last_checkback_at, T0)
        self.assertEqual(beat.last_distill_at, later)
        self.assertEqual(beat.due, 5)
        self.assertEqual(beat.deferred, 1)

    def test_the_heartbeat_lands_before_a_slow_distill_finishes(self) -> None:
        """A distill that outlasts the staleness window cannot hide check-backs that ran."""

        seen: list[Heartbeat] = []

        def distill(store: Store, now: datetime, agent_id: str) -> object:
            beat = store.heartbeat()
            self.assertIsNotNone(beat)
            seen.append(beat)
            return object()

        self.store.record_case(case("case_a", T0 - timedelta(hours=1)))
        run_once(self.store, now=T0, stages=Stages(checkbacks=Counter(), distill=distill))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].last_checkback_at, T0)
        self.assertEqual(seen[0].due, 5)
        self.assertIsNone(seen[0].last_distill_at)

    def test_distillation_runs_once_per_agent_in_the_store(self) -> None:
        self.store.record_case(case("case_a", T0 - timedelta(hours=1)))
        distiller = Distiller()
        outcome = run_once(self.store, now=T0, stages=Stages(distill=distiller))
        self.assertEqual(outcome.distilled, (AGENT,))
        self.assertEqual(distiller.calls, [(T0, AGENT)])

    def test_a_pass_distills_only_the_agents_with_evidence_settled_since_the_last_one(self) -> None:
        self.store.record_case(case("case_a", T0 - timedelta(hours=2)))
        self.store.record_outcome(outcome("case_a", T0 - timedelta(hours=1)))
        distiller = Distiller()
        first = run_once(self.store, now=T0, stages=Stages(distill=distiller))
        self.assertEqual(first.distilled, (AGENT,))

        quiet = T0 + timedelta(minutes=10)
        self.assertEqual(run_once(self.store, now=quiet, stages=Stages(distill=distiller)).distilled, ())

        self.store.record_case(case("case_b", quiet + timedelta(minutes=1)))
        self.store.record_outcome(outcome("case_b", quiet + timedelta(minutes=2)))
        later = quiet + timedelta(minutes=10)
        self.assertEqual(run_once(self.store, now=later, stages=Stages(distill=distiller)).distilled, (AGENT,))

    def test_a_pass_leaves_guest_sandboxes_undistilled(self) -> None:
        guest = case("case_guest", T0 - timedelta(hours=2)).model_copy(update={"agent_id": "guest_abc123"})
        self.store.record_case(guest)
        self.store.record_outcome(outcome("case_guest", T0 - timedelta(hours=1)))
        distiller = Distiller()
        outcome_run = run_once(self.store, now=T0, stages=Stages(distill=distiller))
        self.assertEqual(outcome_run.distilled, ())
        self.assertEqual(distiller.calls, [])

    def test_the_real_distill_stage_writes_what_the_gate_accepts_and_a_repeat_writes_nothing(self) -> None:
        """A contested book clears its holdout: the pass promotes one rule, the next pass adds none.

        The book has to carry a signal a priced search can earn. An all-loss book
        cannot: every condition its losers share fires every considered case, so
        the consolidator refuses it as the blanket skip it is and registers no
        candidate at all, whatever the book's size. The family is not a grid:
        it holds one candidate per numeric fact the losers share, deduped by
        the set it fires on. An all-loss book therefore pays for zero
        hypotheses beyond the blanket, so thirty-six prediction cases cannot
        clear a floor six hypotheses would.
        """

        _record(self.store, _contested())
        first = run_once(self.store, now=CUTOFF, stages=Stages(distill=distill_stage()))
        self.assertEqual(first.distilled, (AGENT,))
        self.assertEqual(first.heartbeat.last_distill_at, CUTOFF)
        written = self.store.rule_versions(CUTOFF)
        self.assertEqual([rule.agent_id for rule in written], [AGENT])

        later = CUTOFF + timedelta(hours=6)
        second = run_once(self.store, now=later, stages=Stages(distill=distill_stage()))
        # Nothing settled since the first pass, so the second has nothing to screen.
        self.assertEqual(second.distilled, ())
        self.assertEqual(self.store.rule_versions(later), written)
        self.assertEqual(second.heartbeat.last_distill_at, later)

    def test_the_real_distill_stage_refuses_where_the_checkout_scripts_cannot_be_imported(self) -> None:
        """A wheel install has no scripts/: the pass names the module instead of measuring nothing."""

        self.store.record_case(case("case_a", T0 - timedelta(hours=1)))
        before = self.store.rule_versions(T0)
        real_import = importlib.import_module

        def refuse_scripts(name: str, *rest: object) -> object:
            if name == "scripts.demo.distill":
                raise ImportError(f"No module named {name!r}")
            return real_import(name, *rest)

        with patch("prior.services.worker.importlib.import_module", refuse_scripts):
            with self.assertRaises(PriorError) as caught:
                run_once(self.store, now=T0, stages=Stages(distill=distill_stage()))
        self.assertIn("scripts.demo.distill", str(caught.exception))
        self.assertIsNone(self.store.heartbeat())
        self.assertEqual(self.store.rule_versions(T0), before)

    def test_the_loop_distills_on_its_own_slower_clock(self) -> None:
        clock = Clock(T0)
        counter = Counter()
        distiller = Distiller()
        self.store.record_case(case("case_a", T0 - timedelta(hours=1)))
        ticks = watch(
            self.store,
            stages=Stages(checkbacks=counter, distill=distiller),
            interval=60,
            distill_interval=DISTILL_INTERVAL,
            clock=clock,
            sleep=clock.sleep,
            limit=4,
        )
        self.assertEqual(len(ticks), 4)
        self.assertEqual(len(counter.calls), 4)
        self.assertEqual([at for at, _ in distiller.calls], [T0])
        self.assertEqual(clock.slept, [60, 60, 60])
        beat = self.store.heartbeat()
        self.assertEqual(beat.last_checkback_at, T0 + timedelta(minutes=3))
        self.assertEqual(beat.last_distill_at, T0)


class StageTests(unittest.TestCase):
    def test_the_price_stage_will_not_start_without_a_key(self) -> None:
        with self.assertRaises(PriorError) as caught:
            coingecko_stage(environ={})
        self.assertEqual(caught.exception.field, "COINGECKO_API_KEY")

    def test_the_live_stage_quotes_the_cohort_the_checkout_ships(self) -> None:
        loop = importlib.import_module("scripts.demo.loop")
        shipped = Path(loop.__file__).resolve().parent / "cohort.json"
        self.assertTrue(shipped.is_file(), "the demo cohort ships with the checkout")

        with patch.dict(os.environ, {loop.COHORT_ENV: ""}):
            self.assertEqual(shipped_cohort(loop), shipped)
        with patch.dict(os.environ, {loop.COHORT_ENV: "/tmp/other.json"}):
            self.assertIsNone(shipped_cohort(loop))

    def test_the_live_stage_hands_the_tick_its_cohort(self) -> None:
        loop = importlib.import_module("scripts.demo.loop")
        seen: dict[str, Any] = {}

        def fake_run_tick(db_path, *, transport, mcp_url=None, cohort=None):
            seen.update(db_path=db_path, transport=transport, cohort=cohort)
            return SimpleNamespace(run="ran", errors=())

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "live.db"))
            self.addCleanup(store.close)
            with patch.dict(os.environ, {loop.COHORT_ENV: ""}), patch.object(loop, "run_tick", fake_run_tick):
                stage = demo_live_stage(db_path=Path(tmp) / "live.db")
                self.assertEqual(stage(store, T0), "ran")
            self.assertEqual(seen["db_path"], Path(tmp) / "live.db")

        self.assertEqual(seen["cohort"], Path(loop.__file__).resolve().parent / "cohort.json")
        self.assertEqual(seen["transport"], "in-process")

    def test_a_live_tick_that_could_not_price_says_so_in_the_log(self) -> None:
        loop = importlib.import_module("scripts.demo.loop")
        refusal = ["spot BB84: price_source: coingecko onchain price failed: 401"]

        def fake_run_tick(db_path, *, transport, mcp_url=None, cohort=None):
            return SimpleNamespace(run="ran", errors=refusal)

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "live.db"))
            self.addCleanup(store.close)
            stage = demo_live_stage(db_path=Path(tmp) / "live.db")
            with patch.object(loop, "run_tick", fake_run_tick), patch("sys.stderr", new_callable=io.StringIO) as err:
                self.assertEqual(stage(store, T0), "ran")
        self.assertIn("tick_errors", err.getvalue())
        self.assertIn(refusal[0], err.getvalue())

    def test_a_live_tick_that_priced_everything_stays_quiet(self) -> None:
        loop = importlib.import_module("scripts.demo.loop")

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "live.db"))
            self.addCleanup(store.close)
            stage = demo_live_stage(db_path=Path(tmp) / "live.db")
            with patch.object(loop, "run_tick", lambda *a, **k: SimpleNamespace(run="ran", errors=())), patch(
                "sys.stderr", new_callable=io.StringIO
            ) as err:
                self.assertEqual(stage(store, T0), "ran")
        self.assertEqual(err.getvalue(), "")

    def test_the_price_stage_will_not_guess_the_coingecko_tier(self) -> None:
        with self.assertRaises(PriorError) as caught:
            coingecko_stage(environ={"COINGECKO_API_KEY": "cg-fixture"})
        self.assertEqual(caught.exception.field, "COINGECKO_TIER")
        self.assertIn("pro", str(caught.exception))
        self.assertIn("demo", str(caught.exception))


class PriceTierTests(unittest.TestCase):
    """The tier is the key's, not the image's: one ping per host at start, and a loud mismatch."""

    def test_the_tier_the_key_answers_on_is_the_tier_the_worker_runs(self) -> None:
        asked: list[str] = []

        def ping(api_key: str, tier: str) -> int:
            asked.append(tier)
            return 401 if tier == "demo" else 200

        with patch("sys.stdout", new_callable=io.StringIO) as out:
            tier = price_tier(environ={"COINGECKO_API_KEY": "cg-key", "COINGECKO_TIER": "pro"}, ping=ping)

        self.assertEqual(tier, "pro")
        self.assertEqual(asked, ["pro"])
        line = json.loads(out.getvalue())
        self.assertEqual(line, {"price_tier": "pro", "tier_probe": "ok"})

    def test_a_tier_the_key_is_refused_by_fails_the_worker_start(self) -> None:
        def ping(api_key: str, tier: str) -> int:
            return 200 if tier == "demo" else 401

        with self.assertRaises(PriorError) as caught:
            price_tier(environ={"COINGECKO_API_KEY": "cg-key", "COINGECKO_TIER": "pro"}, ping=ping)

        self.assertEqual(caught.exception.field, "COINGECKO_TIER")
        message = str(caught.exception)
        self.assertIn("demo", message)
        self.assertIn("COINGECKO_TIER=demo", message)

    def test_a_host_that_never_answered_does_not_stop_the_worker(self) -> None:
        def ping(api_key: str, tier: str) -> int:
            raise OSError("connection refused")

        with patch("sys.stdout", new_callable=io.StringIO) as out:
            tier = price_tier(environ={"COINGECKO_API_KEY": "cg-key", "COINGECKO_TIER": "demo"}, ping=ping)

        self.assertEqual(tier, "demo")
        self.assertEqual(json.loads(out.getvalue()), {"price_tier": "demo", "tier_probe": "unanswered"})

    def test_both_hosts_refusing_is_not_a_tier_mismatch(self) -> None:
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            tier = price_tier(
                environ={"COINGECKO_API_KEY": "cg-key", "COINGECKO_TIER": "pro"},
                ping=lambda api_key, host: 401,
            )

        self.assertEqual(tier, "pro")
        self.assertEqual(json.loads(out.getvalue())["tier_probe"], "unanswered")

    def test_the_price_stage_probes_the_tier_before_it_settles_anything(self) -> None:
        stage = coingecko_stage(
            environ={"COINGECKO_API_KEY": "cg-key", "COINGECKO_TIER": "demo"},
            ping=lambda api_key, tier: 200,
        )

        self.assertTrue(callable(stage))


class TierPingTests(unittest.TestCase):
    """One /ping per host asks exactly what the pass will ask: this key, this base."""

    def test_a_ping_carries_the_tier_host_and_header(self) -> None:
        from prior.adapters.prices.coingecko import HttpRequest, HttpResponse, DEMO_BASE, PRO_BASE, ping

        seen: list[HttpRequest] = []

        def transport(outgoing: HttpRequest) -> HttpResponse:
            seen.append(outgoing)
            return HttpResponse(status=200, body='{"gecko_says": "(V3) To the Moon!"}')

        self.assertEqual(ping("cg-key", "pro", transport=transport), 200)
        self.assertEqual(ping("cg-key", "demo", transport=transport), 200)
        self.assertEqual(
            seen,
            [
                HttpRequest(url=f"{PRO_BASE}/ping", headers={"accept": "application/json", "x-cg-pro-api-key": "cg-key"}),
                HttpRequest(url=f"{DEMO_BASE}/ping", headers={"accept": "application/json", "x-cg-demo-api-key": "cg-key"}),
            ],
        )

    def test_a_ping_needs_a_key(self) -> None:
        from prior.adapters.prices.coingecko import ping

        with self.assertRaises(ValueError):
            ping("  ", "pro")


if __name__ == "__main__":
    unittest.main()
