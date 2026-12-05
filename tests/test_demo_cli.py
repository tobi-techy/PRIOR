"""`prior demo seed`, `prior demo warm` and `prior demo reap` end to end, against a replay set."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from evals.set import ReplayItem, ReplaySet, Source
from prior.cli.main import main
from prior.core.errors import PriorError
from prior.core.models import Agent, CheckBackReading, Recalled
from prior.demo.pool import Pool
from prior.demo.sandbox import open_sandbox
from prior.services.checkback import checkback_id
from prior.store.sqlite import Store
from tests.prior_factory import case as make_case
from tests.prior_factory import utc

DECIDED = utc(2026, 11, 1)
SEEDED_AT = utc(2026, 12, 5)
FACTS = {"volume_usd": 100000.0, "return_7d_pct": -25.0, "price_usd": 1.0}
CASES = 2


def run(*args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(args))
    return code, out.getvalue(), err.getvalue()


def varied_facts(index: int) -> dict[str, float]:
    """Facts that move from case to case, so the lite template has thresholds to draw."""
    return {
        "volume_usd": 5000.0 * (index + 1),
        "market_cap_usd": 200000.0 * (index + 1),
        "return_1h_pct": 0.5 * index - 3.0,
        "return_24h_pct": index - 7.0,
        "return_7d_pct": 2.0 * index - 25.0,
        "sol_return_24h_pct": 0.25 * index - 2.0,
        "price_usd": 1.0,
    }


def replay_set(
    path: Path,
    count: int = CASES,
    facts: dict[str, float] | Callable[[int], dict[str, float]] | None = None,
) -> Path:
    items = []
    for index in range(count):
        when = DECIDED + timedelta(days=index)
        case_id = f"case_replay_{index}"
        decided = make_case(
            case_id,
            when,
            facts=dict(facts(index) if callable(facts) else facts or FACTS),
            recalled=Recalled(trace_id=f"tr_{case_id}", cutoff=when),
        )
        due = when + timedelta(hours=24)
        reading = CheckBackReading(
            id=checkback_id(case_id, "24h"),
            checkback_id=checkback_id(case_id, "24h"),
            case_id=case_id,
            horizon="24h",
            due_at=due,
            status="settled",
            known_at=due + timedelta(hours=1),
            attempts=1,
            price_usd=0.8,
        )
        sources = (
            Source(
                kind="coingecko",
                url="https://api.coingecko.com/api/v3/coins/fixture",
                fetched_at=when,
                observed_at=when - timedelta(hours=2),
                used_for="decision",
            ),
            Source(
                kind="coingecko",
                url="https://api.coingecko.com/api/v3/coins/fixture",
                fetched_at=due + timedelta(hours=1),
                observed_at=due + timedelta(minutes=30),
                used_for="outcome",
            ),
        )
        items.append(ReplayItem(case=decided, execution=None, readings=(reading,), sources=sources))
    return ReplaySet(
        name=f"Prior replay set, {count} cases, 1 Sep 2026 to 1 Nov 2026",
        items=tuple(items),
        built_at=DECIDED + timedelta(days=count + 5),
        attribution="Data by Coingecko API",
    ).write(path)


def recorded_fixture(path: Path) -> Path:
    held = make_case("case_recorded_0", DECIDED + timedelta(days=3), facts=dict(FACTS))
    payload = {"cases": [json.loads(held.model_dump_json())]}
    path.write_text(json.dumps(payload, indent=1) + "\n")
    return path


class DemoCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db = str(root / "demo.db")
        self.dataset = replay_set(root / "dataset.json")
        self.fixture = recorded_fixture(root / "fixture.json")

    def seed(self, *extra: str) -> tuple[int, str, str]:
        return run(
            "demo",
            "seed",
            "--db",
            self.db,
            "--dataset",
            str(self.dataset),
            "--fixture",
            str(self.fixture),
            "--now",
            "2026-12-05T00:00:00Z",
            *extra,
        )

    def test_demo_seed_writes_the_demo_agent(self) -> None:
        code, out, err = self.seed("--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["agent"], "ag_demo")
        self.assertEqual(report["replay_cases"], CASES)
        self.assertEqual(report["recorded_cases"], 1)
        self.assertEqual(report["outcomes"], CASES)
        self.assertEqual(report["pending_check_backs"], CASES * 3 + 4)
        self.assertEqual(report["eval_cases"], CASES + 1)
        self.assertEqual(len(report["rules"]), 2)

        store = Store(self.db)
        self.addCleanup(store.close)
        agent = store.agent("ag_demo")
        self.assertIsNotNone(agent)
        cases = [held for held in store.cases(SEEDED_AT) if held.agent_id == "ag_demo"]
        self.assertEqual(len(cases), CASES + 1)
        rules = {rule.handle: rule for rule in store.memory_versions(SEEDED_AT) if rule.agent_id == "ag_demo"}
        self.assertEqual(set(rules), {"R-volume_usd-lt-250000", "R-return_7d_pct-le--20"})
        self.assertEqual(rules["R-volume_usd-lt-250000"].status, "current")
        self.assertEqual(rules["R-return_7d_pct-le--20"].status, "proposed")
        for rule in rules.values():
            self.assertTrue(rule.synthetic)
            self.assertTrue(rule.evidence)
            self.assertTrue(set(rule.evidence) <= {held.id for held in cases})
        latest = store.latest_eval(SEEDED_AT, "ag_demo")
        self.assertIsNotNone(latest)
        assert latest is not None
        self.assertEqual(latest.id, report["eval_id"])

    def test_demo_seed_prints_tab_rows(self) -> None:
        code, out, err = self.seed()
        self.assertEqual(code, 0, err)
        rows = [line.split("\t") for line in out.strip().splitlines()]
        self.assertEqual(rows[0], ["agent", "ag_demo"])
        self.assertEqual(rows[1], ["replay_cases", str(CASES)])
        self.assertEqual(rows[3], ["outcomes", str(CASES)])
        handles = [row[1].split(" ")[0] for row in rows if row[0] == "rule"]
        self.assertEqual(handles, ["R-volume_usd-lt-250000", "R-return_7d_pct-le--20"])

    def test_demo_seed_refuses_a_second_run(self) -> None:
        code, _, err = self.seed()
        self.assertEqual(code, 0, err)
        with self.assertRaises(PriorError) as caught:
            self.seed()
        self.assertEqual(caught.exception.type, "conflict")
        store = Store(self.db)
        self.addCleanup(store.close)
        self.assertEqual(len([held for held in store.cases(SEEDED_AT) if held.agent_id == "ag_demo"]), CASES + 1)

    def test_demo_seed_wants_an_explicit_db(self) -> None:
        named = Path(self.tmp.name) / "env.db"
        os.environ["PRIOR_DB"] = str(named)
        self.addCleanup(os.environ.pop, "PRIOR_DB", None)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            main(["demo", "seed"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("--db", err.getvalue())
        self.assertFalse(named.exists())

    def test_demo_warm_keeps_a_ready_pool(self) -> None:
        code, _, err = self.seed()
        self.assertEqual(code, 0, err)
        code, out, err = run("demo", "warm", "--db", self.db, "--pool", "2", "--json")
        self.assertEqual(code, 0, err)
        first = json.loads(out)
        self.assertEqual(first["agent"], "ag_demo")
        self.assertEqual(first["ready"], 2)
        self.assertEqual(first["built"], 2)

        code, out, err = run("demo", "warm", "--db", self.db, "--pool", "2", "--json")
        self.assertEqual(code, 0, err)
        second = json.loads(out)
        self.assertEqual(second["ready"], 2)
        self.assertEqual(second["built"], 0)

        pool = Pool(f"{self.db}.pool.db")
        self.addCleanup(pool.close)
        self.assertEqual(pool.counts(), {"ready": 2})

    def test_demo_warm_wants_a_seeded_agent(self) -> None:
        code, _, err = run("demo", "warm", "--db", self.db, "--pool", "1")
        self.assertEqual(code, 1)
        self.assertIn("prior demo seed", err)

    def test_demo_seed_lite_writes_a_smaller_book(self) -> None:
        data = replay_set(Path(self.tmp.name) / "lite-dataset.json", count=60, facts=varied_facts)
        code, out, err = run(
            "demo",
            "seed",
            "--db",
            self.db,
            "--dataset",
            str(data),
            "--fixture",
            str(self.fixture),
            "--template",
            "lite",
            "--now",
            "2026-12-05T00:00:00Z",
            "--json",
        )
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(report["template"], "lite")
        self.assertEqual(report["replay_cases"], 48)
        self.assertEqual(len(report["rules"]), 12)

        store = Store(self.db)
        self.addCleanup(store.close)
        rules = [rule for rule in store.memory_versions(SEEDED_AT) if rule.agent_id == "ag_demo"]
        self.assertEqual(len(rules), 12)
        statuses = [rule.status for rule in rules]
        self.assertEqual(statuses.count("current"), 10)
        self.assertEqual(statuses.count("proposed"), 2)
        for rule in rules:
            self.assertTrue(rule.evidence)
            self.assertTrue(rule.text.startswith(("Skip a token whose", "Halve the size when")), rule.text)

    def test_demo_reap_revokes_expired_guest_keys(self) -> None:
        store = Store(self.db)
        store.record_agent(Agent(id="ag_demo", name="Prior demo", created_at=utc(2026, 11, 30)))
        sandbox = open_sandbox(store, base_agent_id="ag_demo", now=utc(2026, 12, 5, 0, 0))
        live = open_sandbox(store, base_agent_id="ag_demo", now=utc(2026, 12, 5, 0, 30))
        store.close()

        code, out, err = run("demo", "reap", "--db", self.db, "--now", "2026-12-05T01:10:00Z", "--json")
        self.assertEqual(code, 0, err)
        closed = json.loads(out)
        self.assertEqual([row["key_id"] for row in closed], [sandbox.key_id])
        self.assertEqual(closed[0]["agent_id"], sandbox.agent_id)

        code, out, err = run("demo", "reap", "--db", self.db, "--now", "2026-12-05T01:10:00Z")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "expired_guest_keys\t0")

        store = Store(self.db)
        self.addCleanup(store.close)
        self.assertIsNone(store.authenticate(sandbox.token, now=utc(2026, 12, 5, 1, 10)))
        self.assertIsNotNone(store.authenticate(live.token, now=utc(2026, 12, 5, 1, 10)))


if __name__ == "__main__":
    unittest.main()
