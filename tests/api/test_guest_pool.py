"""The ready pool: a guest claims a sandbox that is already built instead of waiting on a clone.

The console's first paint cannot sit behind an 80-second clone, so `prior demo warm` builds
sandboxes ahead of time and `POST /v1/provision/guest-sandbox` only claims one. An empty pool
still answers at once, and the console polls the sandbox it was given.
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient

from prior.api.app import create_app
from prior.core.errors import PriorError
from prior.core.models import Agent, EvalSummary
from prior.demo.pool import BUILDING, CLAIMED, READY, Pool, _inherit_owner, pool_path, wait_until_built
from prior.demo.sandbox import guest_agent_id, prepare_sandbox
from prior.demo.seed import DEMO_AGENT
from prior.store.sqlite import Store
from tests.prior_factory import case, rule, utc

FACTS = {"volume_usd": 100000.0, "return_7d_pct": -25.0, "price_usd": 1.0}


class GuestPoolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "pool.db")
        self.addCleanup(self.store.close)
        self.client = TestClient(create_app(self.store))
        self.addCleanup(self.client.close)
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self._seed_demo()
        _, self.provision_secret = self.store.issue_key(
            name="console",
            env="test",
            scopes=("provision",),
            agent_id=None,
            synthetic=True,
            now=self.now,
            kind="service",
        )
        self.pool = Pool(pool_path(self.store))
        self.addCleanup(self.pool.close)
        self.addCleanup(self._finish_builds)

    def _finish_builds(self) -> None:
        for agent_id in self.pool.building():
            wait_until_built(self.store, agent_id=agent_id, timeout=10.0)

    def _seed_demo(self) -> None:
        when = self.now - timedelta(hours=2)
        self.store.record_agent(Agent(id=DEMO_AGENT, name="Prior demo", created_at=when))
        for index in range(3):
            self.store.record_case(
                case(f"case_{index}", when, facts=dict(FACTS)).model_copy(update={"agent_id": DEMO_AGENT})
            )
        self.store.record_rule(
            rule("rule_thin", when, ("case_0", "case_1"), handle="R-volume_usd-lt-250000").model_copy(
                update={"agent_id": DEMO_AGENT, "status": "current"}
            )
        )
        self.store.save_eval(
            EvalSummary(
                id="eval_demo",
                dataset=DEMO_AGENT,
                mode="walk_forward",
                cases=3,
                disagreements=(),
                known_at=when,
                trace_id="tr_demo",
                synthetic=True,
            )
        )

    @property
    def provision(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.provision_secret}"}

    def warm(self, count: int) -> tuple[str, ...]:
        built: list[str] = []
        for _ in range(count):
            agent_id = guest_agent_id()
            self.pool.reserve(agent_id=agent_id, base_agent_id=DEMO_AGENT, now=self.now)
            prepare_sandbox(self.store, base_agent_id=DEMO_AGENT, now=self.now, agent_id=agent_id)
            self.pool.mark_ready(agent_id=agent_id, now=self.now)
            built.append(agent_id)
        return tuple(built)

    def sandbox(self) -> tuple[int, dict[str, Any]]:
        response = self.client.post("/v1/provision/guest-sandbox", headers=self.provision, json={})
        return response.status_code, response.json()

    def poll(self, agent_id: str) -> tuple[int, dict[str, Any]]:
        response = self.client.get(f"/v1/provision/guest-sandbox/{agent_id}", headers=self.provision)
        return response.status_code, response.json()

    def request(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        response = self.client.post("/v1/provision/guest-sandbox", headers=self.provision, json=payload)
        return response.status_code, response.json()

    def test_guest_sandbox_claims_a_warm_one_without_cloning(self) -> None:
        warm = self.warm(1)
        started = time.perf_counter()
        status, body = self.sandbox()
        elapsed = time.perf_counter() - started
        self.assertEqual(status, 201, body)
        self.assertEqual(body["agent_id"], warm[0])
        self.assertLess(elapsed, 0.5, f"a claim took {elapsed:.3f}s")

        cases = [held for held in self.store.cases(self.now) if held.agent_id == warm[0]]
        self.assertEqual(len(cases), 3)
        guest = {"Authorization": f"Bearer {body['token']}"}
        listed = self.client.get("/v1/cases", headers=guest)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(len(listed.json()["items"]), 3)
        self.assertEqual(self.pool.slot(warm[0]).state, CLAIMED)

    def test_guest_sandbox_never_hands_one_sandbox_to_two_guests(self) -> None:
        self.warm(1)
        first_status, first = self.sandbox()
        second_status, second = self.sandbox()
        self.assertEqual(first_status, 201, first)
        self.assertEqual(second_status, 202, second)
        self.assertNotEqual(first["agent_id"], second["agent_id"])
        built = wait_until_built(self.store, agent_id=second["agent_id"])
        self.assertIsNotNone(built)
        polled, third = self.poll(second["agent_id"])
        self.assertEqual(polled, 201, third)
        self.assertEqual(third["agent_id"], second["agent_id"])
        self.assertNotEqual(third["key_id"], first["key_id"])
        self.assertEqual(self.pool.slot(first["agent_id"]).state, CLAIMED)
        self.assertEqual(self.pool.slot(second["agent_id"]).state, CLAIMED)

    def test_guest_sandbox_polls_until_its_key_is_ready(self) -> None:
        status, reserved = self.sandbox()
        self.assertEqual(status, 202, reserved)
        self.assertEqual(reserved["status"], BUILDING)
        self.assertIn("poll_after_ms", reserved)
        self.assertNotIn("token", reserved)

        ready = wait_until_built(self.store, agent_id=reserved["agent_id"])
        self.assertIsNotNone(ready)
        self.assertEqual(ready.state, READY)
        polled, body = self.poll(reserved["agent_id"])
        self.assertEqual(polled, 201, body)
        self.assertEqual(body["agent_id"], reserved["agent_id"])
        guest = {"Authorization": f"Bearer {body['token']}"}
        self.assertEqual(self.client.get("/v1/cases", headers=guest).status_code, 200)
        again, refusal = self.poll(reserved["agent_id"])
        self.assertEqual(again, 409, refusal)
        self.assertEqual(refusal["error"]["type"], "conflict")

    def test_guest_sandbox_pool_is_per_demo_agent(self) -> None:
        self.store.record_agent(Agent(id="ag_other", name="Other", created_at=self.now))
        warm = self.warm(1)
        status, body = self.request({"agent_id": "ag_other"})
        self.assertEqual(status, 202, body)
        self.assertNotEqual(body["agent_id"], warm[0])
        built = wait_until_built(self.store, agent_id=body["agent_id"])
        self.assertIsNotNone(built)
        self.assertEqual(built.base_agent_id, "ag_other")
        self.assertEqual(self.pool.ready(base_agent_id=DEMO_AGENT), 1)

    def test_guest_sandbox_status_is_scoped_and_needs_the_sandbox(self) -> None:
        self.assertEqual(self.poll("guest_missing")[0], 404)
        unauthenticated = self.client.get("/v1/provision/guest-sandbox/guest_missing")
        self.assertEqual(unauthenticated.status_code, 401, unauthenticated.text)

    def test_guest_sandbox_warm_rejects_a_missing_demo_agent(self) -> None:
        status, body = self.request({"agent_id": "ag_absent"})
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"]["type"], "not_found")

    def test_guest_sandbox_drops_a_build_that_died(self) -> None:
        stalled = guest_agent_id()
        self.pool.reserve(agent_id=stalled, base_agent_id=DEMO_AGENT, now=self.now - timedelta(minutes=10))
        self.assertEqual(self.poll(stalled)[0], 202)
        self.assertEqual(self.pool.prune(now=self.now), 1)
        self.assertIsNone(self.pool.slot(stalled))
        status, body = self.sandbox()
        self.assertEqual(status, 202, body)

    def test_a_clone_writes_one_transaction(self) -> None:
        before = self.store._writes
        prepared = prepare_sandbox(self.store, base_agent_id=DEMO_AGENT, now=self.now)
        self.assertEqual(prepared.cases, 3)
        self.assertEqual(self.store._writes - before, 1)


class PoolFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name)
        self.store = Store(self.path / "prior.db")
        self.addCleanup(self.store.close)
        self.now = utc(2026, 12, 1, 12)

    def test_an_unwritable_pool_names_the_file_and_its_owner(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root writes a read-only file, so the failure cannot be staged")
        held = self.path / "prior.db.pool.db"
        pool = Pool(held, beside=self.store.path)
        pool.close()
        os.chmod(held, 0o444)
        reopened = Pool(held, beside=self.store.path)
        self.addCleanup(reopened.close)
        with self.assertRaises(PriorError) as caught:
            reopened.reserve(agent_id="guest_1", base_agent_id="ag_1", now=self.now)
        message = str(caught.exception)
        self.assertEqual(caught.exception.type, "unavailable")
        self.assertIn(str(held), message)
        self.assertIn("readonly", message)
        self.assertIn(f"uid {os.geteuid()}", message)

    def test_a_pool_file_takes_the_store_owner(self) -> None:
        held = self.path / "prior.db.pool.db"
        held.write_text("")
        store_stat = os.stat(self.store.path)
        found = os.stat(held)
        else_owned = os.stat_result((found.st_mode, found.st_ino, found.st_dev, 1, 0, 0, found.st_size, 0, 0, 0))
        with (
            mock.patch("prior.demo.pool.os.stat", side_effect=[store_stat, else_owned]),
            mock.patch("prior.demo.pool.os.chown") as chown,
            mock.patch("prior.demo.pool.os.chmod") as chmod,
        ):
            _inherit_owner(str(held), self.store.path)
        chown.assert_called_once_with(str(held), store_stat.st_uid, store_stat.st_gid)
        chmod.assert_called_once_with(str(held), store_stat.st_mode & 0o7777)

    def test_a_pool_file_follows_the_store_owner_for_real(self) -> None:
        if os.geteuid() != 0:
            self.skipTest("only a process with CAP_CHOWN can hand a file another owner")
        os.chown(self.store.path, 4321, 4321)
        held = self.path / "prior.db.pool.db"
        pool = Pool(held, beside=self.store.path)
        self.addCleanup(pool.close)
        found = os.stat(held)
        self.assertEqual((found.st_uid, found.st_gid), (4321, 4321))

    def test_a_pool_built_beside_its_store_needs_no_owner_change(self) -> None:
        held = self.path / "prior.db.pool.db"
        pool = Pool(held, beside=self.store.path)
        self.addCleanup(pool.close)
        self.assertEqual(os.stat(held).st_uid, os.stat(self.store.path).st_uid)
        self.assertTrue(pool.reserve(agent_id="guest_1", base_agent_id="ag_1", now=self.now))


if __name__ == "__main__":
    unittest.main()
