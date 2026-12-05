"""Guest sandbox keys: what a guest may read, what they may decide, and when the key dies.

A guest never borrows the demo agent. Provisioning clones it, so every guest write lands on an
agent of their own and the canonical demo agent never sees it.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from prior.api.app import create_app
from prior.core.models import Agent, EvalSummary
from prior.demo.pool import pool_for, wait_until_built
from prior.demo.sandbox import reap
from prior.demo.seed import DEMO_AGENT
from prior.store.sqlite import Store
from tests.prior_factory import case, rule, utc

SCOPES = ("record", "recall", "read", "admin")
CLOCK_START = 1000.0
FACTS = {"volume_usd": 100000.0, "return_7d_pct": -25.0, "price_usd": 1.0}


class GuestSandboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "guest.db")
        self.clock = [CLOCK_START]
        self.client = TestClient(create_app(self.store, clock=lambda: self.clock[0]))
        self.addCleanup(self._finish_builds)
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
        _, self.owner_secret = self.store.issue_key(
            name="demo owner",
            env="test",
            scopes=SCOPES,
            agent_id=DEMO_AGENT,
            synthetic=True,
            now=self.now,
        )

    def tearDown(self) -> None:
        self.client.close()
        self.store.close()
        self.dir.cleanup()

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
        self.store.record_rule(
            rule("rule_dip", when, ("case_2",), handle="R-return_7d_pct-le--20", effect="size_multiplier").model_copy(
                update={"agent_id": DEMO_AGENT, "status": "proposed"}
            )
        )
        self.store.save_eval(
            EvalSummary(
                id="eval_demo",
                dataset=DEMO_AGENT,
                mode="walk_forward",
                cases=3,
                disagreements=("case_2",),
                known_at=when,
                trace_id="tr_demo",
                synthetic=True,
            )
        )

    @property
    def provision(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.provision_secret}"}

    @property
    def owner(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.owner_secret}"}

    def _sandbox(self) -> dict[str, Any]:
        response = self.client.post("/v1/provision/guest-sandbox", headers=self.provision, json={})
        if response.status_code == 202:
            agent_id = response.json()["agent_id"]
            wait_until_built(self.store, agent_id=agent_id)
            response = self.client.get(f"/v1/provision/guest-sandbox/{agent_id}", headers=self.provision)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def _finish_builds(self) -> None:
        pool = pool_for(self.store)
        for agent_id in pool.building():
            wait_until_built(self.store, agent_id=agent_id)

    def _guest(self, sandbox: dict[str, Any]) -> dict[str, str]:
        return {"Authorization": f"Bearer {sandbox['token']}"}

    def test_guest_key_is_read_recall_only(self) -> None:
        sandbox = self._sandbox()
        headers = self._guest(sandbox)
        key = self.store.key(sandbox["key_id"])
        self.assertIsNotNone(key)
        assert key is not None
        self.assertEqual(key.key_kind, "guest")
        self.assertEqual(key.scopes, ("read", "recall", "record"))
        self.assertNotIn("admin", key.scopes)
        self.assertNotIn("provision", key.scopes)

        read = self.client.get("/v1/cases", headers=headers)
        self.assertEqual(read.status_code, 200, read.text)
        self.assertEqual(len(read.json()["items"]), 3)
        whoami = self.client.get("/v1/whoami", headers=headers)
        self.assertEqual(whoami.status_code, 200, whoami.text)
        self.assertEqual(whoami.json()["agent"]["id"], sandbox["agent_id"])
        self.assertEqual(whoami.json()["key"]["scopes"], ["read", "recall", "record"])

        recalled = self.client.post(
            "/v1/recall",
            headers=headers,
            json={"snapshot": {"seen_at": utc(2026, 12, 5, 11).isoformat(), "facts": FACTS}},
        )
        self.assertEqual(recalled.status_code, 200, recalled.text)
        self.assertTrue(recalled.json()["trace_id"])

    def test_guest_key_cannot_record_or_admin(self) -> None:
        sandbox = self._sandbox()
        headers = self._guest(sandbox)
        denied = [
            self.client.post("/v1/keys", headers=headers, json={"name": "escalation"}),
            self.client.post("/v1/provision/guest-sandbox", headers=headers, json={}),
            self.client.post("/v1/evals/run", headers=headers, json={}),
        ]
        for response in denied:
            self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual(response.json()["error"]["type"], "forbidden_scope")

        recorded = self.client.post(
            "/v1/cases",
            headers=headers,
            json={
                "action": "buy",
                "decided_at": (self.now - timedelta(minutes=5)).isoformat(),
                "recorded_at": (self.now - timedelta(minutes=4)).isoformat(),
                "instrument": {"mint": "guest-mint", "symbol": "GUEST"},
                "snapshot": {"seen_at": (self.now - timedelta(minutes=6)).isoformat(), "facts": FACTS},
                "synthetic": False,
                "id": "case_guest_written",
            },
        )
        self.assertEqual(recorded.status_code, 201, recorded.text)
        self.assertEqual(recorded.json()["agent_id"], sandbox["agent_id"])
        demo_ids = {case.id for case in self.store.cases(self.now) if case.agent_id == DEMO_AGENT}
        self.assertNotIn("case_guest_written", demo_ids)
        refusal = self.client.post(
            "/v1/cases",
            headers=headers,
            json={
                "action": "buy",
                "agent_id": DEMO_AGENT,
                "decided_at": (self.now - timedelta(minutes=5)).isoformat(),
                "recorded_at": (self.now - timedelta(minutes=4)).isoformat(),
                "instrument": {"mint": "guest-mint", "symbol": "GUEST"},
                "snapshot": {"seen_at": (self.now - timedelta(minutes=6)).isoformat(), "facts": FACTS},
                "synthetic": False,
            },
        )
        self.assertEqual(refusal.status_code, 403, refusal.text)

    def test_guest_key_expires_after_ttl(self) -> None:
        sandbox = self._sandbox()
        key = self.store.key(sandbox["key_id"])
        assert key is not None
        self.assertEqual(key.expires_at, key.created_at + timedelta(seconds=3600))
        self.assertIsNotNone(self.store.authenticate(sandbox["token"]))
        self.assertIsNone(self.store.authenticate(sandbox["token"], now=key.expires_at + timedelta(seconds=1)))

        expired, expired_secret = self.store.issue_key(
            name="guest sandbox",
            env="test",
            scopes=("read", "recall", "record"),
            agent_id=sandbox["agent_id"],
            synthetic=False,
            now=self.now - timedelta(hours=2),
            kind="guest",
            expires_at=self.now - timedelta(hours=1),
        )
        self.assertIsNotNone(expired.id)
        stale = self.client.get("/v1/cases", headers={"Authorization": f"Bearer {expired_secret}"})
        self.assertEqual(stale.status_code, 401, stale.text)

    def test_guest_keys_hidden_from_key_list(self) -> None:
        sandbox = self._sandbox()
        _, console_secret = self.store.issue_key(
            name="sandbox console",
            env="test",
            scopes=SCOPES,
            agent_id=sandbox["agent_id"],
            synthetic=True,
            now=self.now,
        )
        listed = self.client.get("/v1/keys", headers={"Authorization": f"Bearer {console_secret}"})
        self.assertEqual(listed.status_code, 200, listed.text)
        ids = [item["id"] for item in listed.json()["items"]]
        self.assertNotIn(sandbox["key_id"], ids)
        self.assertEqual(len(ids), 1)
        self.assertEqual(self.client.get("/v1/cases", headers=self._guest(sandbox)).status_code, 200)
        usage = self.client.get("/v1/usage", headers={"Authorization": f"Bearer {console_secret}"})
        self.assertEqual(usage.status_code, 200, usage.text)
        rows = {row["key_id"]: row for row in usage.json()["items"]}
        self.assertEqual(rows[sandbox["key_id"]]["key_name"], "guest")
        self.assertIsNone(rows[sandbox["key_id"]]["prefix"])
        self.assertEqual(rows[sandbox["key_id"]]["calls"], 1)

    def test_guest_only_sees_demo_agent(self) -> None:
        sandbox = self._sandbox()
        headers = self._guest(sandbox)
        listed = self.client.get("/v1/cases", headers=headers)
        self.assertEqual(listed.status_code, 200, listed.text)
        ids = {item["id"] for item in listed.json()["items"]}
        self.assertEqual(ids, {f"{case_id}--{sandbox['agent_id']}" for case_id in ("case_0", "case_1", "case_2")})
        for item in listed.json()["items"]:
            self.assertEqual(item["agent_id"], sandbox["agent_id"])

        hidden = self.client.get("/v1/cases/case_2", headers=headers)
        self.assertEqual(hidden.status_code, 404, hidden.text)

        rules = self.client.get("/v1/rules", headers=headers)
        self.assertEqual(rules.status_code, 200, rules.text)
        handles = {item["handle"] for item in rules.json()["items"]}
        self.assertEqual(handles, {"R-volume_usd-lt-250000", "R-return_7d_pct-le--20"})
        for item in rules.json()["items"]:
            self.assertTrue(item["id"].endswith(sandbox["agent_id"]), item["id"])

        latest = self.client.get("/v1/evals/latest", headers=headers)
        self.assertEqual(latest.status_code, 200, latest.text)
        self.assertEqual(latest.json()["dataset"], sandbox["agent_id"])

    def test_guest_sandbox_is_isolated(self) -> None:
        first = self._sandbox()
        second = self._sandbox()
        self.assertNotEqual(first["agent_id"], second["agent_id"])

        missing = self.client.post("/v1/rules/rule_dip/approve", headers=self._guest(first))
        self.assertEqual(missing.status_code, 404, missing.text)
        approved = self.client.post("/v1/rules/R-return_7d_pct-le--20/approve", headers=self._guest(first))
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["status"], "current")
        self.assertEqual(approved.json()["agent_id"], first["agent_id"])

        def statuses(sandbox: dict[str, Any]) -> dict[str, str]:
            listed = self.client.get("/v1/rules", headers=self._guest(sandbox))
            self.assertEqual(listed.status_code, 200, listed.text)
            return {item["handle"]: item["status"] for item in listed.json()["items"]}

        self.assertEqual(statuses(first)["R-return_7d_pct-le--20"], "current")
        self.assertEqual(statuses(second)["R-return_7d_pct-le--20"], "proposed")
        demo = self.client.get("/v1/rules", headers=self.owner)
        self.assertEqual(demo.status_code, 200, demo.text)
        demo_statuses = {item["handle"]: item["status"] for item in demo.json()["items"]}
        self.assertEqual(demo_statuses["R-return_7d_pct-le--20"], "proposed")

        promoted = self.client.post(f"/v1/rules/{approved.json()['id']}/approve", headers=self._guest(second))
        self.assertEqual(promoted.status_code, 404, promoted.text)

        live = {first["agent_id"]: 0, second["agent_id"]: 0, DEMO_AGENT: 0}
        for held in self.store.cases(self.now):
            if held.agent_id in live:
                live[held.agent_id] += 1
        self.assertEqual(live[first["agent_id"]], 3)
        self.assertEqual(live[second["agent_id"]], 3)
        self.assertEqual(live[DEMO_AGENT], 3)

    def test_guest_sandbox_expires(self) -> None:
        sandbox = self._sandbox()
        key = self.store.key(sandbox["key_id"])
        assert key is not None
        self.assertEqual(reap(self.store, now=self.now), ())
        closed = reap(self.store, now=key.expires_at + timedelta(seconds=1))
        self.assertEqual(closed, ((key.id, sandbox["agent_id"]),))
        revoked = [held for held in self.store.list_keys(key.expires_at + timedelta(seconds=1)) if held.id == key.id]
        self.assertEqual(len(revoked), 1)
        self.assertIsNotNone(revoked[0].revoked_at)
        self.assertEqual(revoked[0].key_kind, "guest")
        stale = self.client.get("/v1/cases", headers=self._guest(sandbox))
        self.assertEqual(stale.status_code, 401, stale.text)

    def test_guest_rate_limit_429(self) -> None:
        sandbox = self._sandbox()
        headers = self._guest(sandbox)
        for _ in range(60):
            allowed = self.client.get("/v1/cases", headers=headers)
            self.assertEqual(allowed.status_code, 200, allowed.text)
        limited = self.client.get("/v1/cases", headers=headers)
        self.assertEqual(limited.status_code, 429, limited.text)
        self.assertEqual(limited.json()["error"]["type"], "rate_limited")

        recaller = self._sandbox()
        recalled = self._guest(recaller)
        body = {"snapshot": {"seen_at": utc(2026, 12, 5, 11).isoformat(), "facts": FACTS}}
        for _ in range(20):
            allowed = self.client.post("/v1/recall", headers=recalled, json=body)
            self.assertEqual(allowed.status_code, 200, allowed.text)
        capped = self.client.post("/v1/recall", headers=recalled, json=body)
        self.assertEqual(capped.status_code, 429, capped.text)
        self.assertEqual(capped.json()["error"]["type"], "rate_limited")

        self.clock[0] += 61.0
        recovered = self.client.get("/v1/cases", headers=headers)
        self.assertEqual(recovered.status_code, 200, recovered.text)


if __name__ == "__main__":
    unittest.main()
