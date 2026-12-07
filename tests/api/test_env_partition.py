"""Test and live keys of one agent do not see each other's cases. Fixtures only."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from prior.api.app import create_app
from prior.mcp.tools import call_tool
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, utc

NOW = utc(2026, 12, 7, 9, 30)


def _iso(when) -> str:
    return when.isoformat()


class CaseListPartitionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)
        self.keys = {}
        self.secrets = {}
        for env in ("test", "live"):
            self.keys[env], self.secrets[env] = self.store.issue_key(
                name=f"{env} key",
                env=env,
                scopes=("record", "read", "recall"),
                agent_id=AGENT,
                synthetic=env == "test",
                now=NOW,
            )
        self.client = TestClient(create_app(self.store))
        self.addCleanup(self.client.close)

    def _record(self, env: str, case_id: str) -> None:
        body = case(case_id, NOW, facts={"price_usd": 1}).model_dump(mode="json")
        body["env"] = env
        body["synthetic"] = env == "test"
        response = self.client.post(
            "/v1/cases",
            json=body,
            headers={"Authorization": f"Bearer {self.secrets[env]}"},
        )
        self.assertEqual(response.status_code, 201, response.json())

    def _list(self, env: str) -> list[str]:
        response = self.client.get(
            "/v1/cases",
            headers={"Authorization": f"Bearer {self.secrets[env]}"},
        )
        self.assertEqual(response.status_code, 200, response.json())
        return [item["id"] for item in response.json()["items"]]

    def test_each_key_lists_only_its_own_environment(self) -> None:
        self._record("test", "case_test")
        self._record("live", "case_live")
        self.assertEqual(self._list("test"), ["case_test"])
        self.assertEqual(self._list("live"), ["case_live"])

    def test_a_live_case_is_not_listed_or_counted_for_a_test_key(self) -> None:
        self._record("live", "case_live")
        self.assertEqual(self._list("test"), [])
        total = self.client.get(
            "/v1/cases",
            headers={"Authorization": f"Bearer {self.secrets['test']}"},
        ).json()["total"]
        self.assertEqual(total, 0)

    def test_the_mcp_list_follows_the_key_environment(self) -> None:
        self._record("test", "case_test")
        self._record("live", "case_live")
        listed = call_tool(
            self.store,
            "prior_list_cases",
            {"agent_id": AGENT, "as_of": _iso(NOW.replace(hour=12)), "limit": 20},
            key=self.keys["test"],
        )
        self.assertEqual([item["id"] for item in listed["items"]], ["case_test"])
        live = call_tool(
            self.store,
            "prior_list_cases",
            {"agent_id": AGENT, "as_of": _iso(NOW.replace(hour=12)), "limit": 20},
            key=self.keys["live"],
        )
        self.assertEqual([item["id"] for item in live["items"]], ["case_live"])

    def test_a_keyless_mcp_call_still_lists_the_agent(self) -> None:
        self._record("test", "case_test")
        self._record("live", "case_live")
        listed = call_tool(
            self.store,
            "prior_list_cases",
            {"agent_id": AGENT, "as_of": _iso(NOW.replace(hour=12)), "limit": 20},
        )
        self.assertEqual([item["id"] for item in listed["items"]], ["case_test", "case_live"])
