"""The tools and the real FastAPI app read the same store at the same as_of."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from prior.api.app import create_app
from prior.core.errors import PriorError
from prior.mcp.tools import prior_get_rule, prior_list_cases, prior_propose_rule, prior_recall
from prior.store import Store
from tests.prior_factory import AGENT, MINT, SYMBOL, case, utc

T0 = utc(2026, 11, 1, 12, 0, 0)


class ApiParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "prior.db"
        self.store = Store(self.path)
        self.client = TestClient(create_app(self.store))
        _, token = self.store.issue_key(
            name="parity",
            env="test",
            scopes=("record", "recall", "read", "admin"),
            agent_id=AGENT,
            synthetic=True,
            now=T0,
        )
        self.headers = {"authorization": f"Bearer {token}"}

    def tearDown(self) -> None:
        self.client.close()
        self.store.close()
        self.dir.cleanup()

    def test_recorded_case_is_listed_by_the_tool_and_the_app(self) -> None:
        body = _case_body("case_api")
        created = self.client.post("/v1/cases", json=body, headers=self.headers)
        self.assertEqual(created.status_code, 201)
        listed = prior_list_cases(self.store, agent_id=AGENT, as_of=T0)
        self.assertEqual([item.id for item in listed.items], ["case_api"])
        fetched = self.client.get("/v1/cases", params={"as_of": T0.isoformat()}, headers=self.headers)
        self.assertEqual(fetched.status_code, 200)
        self.assertEqual([item["id"] for item in fetched.json()["items"]], ["case_api"])
        before = self.client.get(
            "/v1/cases",
            params={"as_of": (T0 - timedelta(seconds=1)).isoformat()},
            headers=self.headers,
        )
        self.assertEqual(before.json()["items"], [])
        self.assertEqual(
            prior_list_cases(self.store, agent_id=AGENT, as_of=T0 - timedelta(seconds=1)).items,
            [],
        )

    def test_promoted_rule_is_recalled_by_both_surfaces(self) -> None:
        self.client.post("/v1/cases", json=_case_body("case_api"), headers=self.headers)
        proposed = prior_propose_rule(self.store, _proposal("R-api", ("case_api",)))
        self.assertEqual(proposed.status, "proposed")
        cutoff = datetime.now(timezone.utc) + timedelta(hours=1)
        snapshot = {"seen_at": cutoff.isoformat(), "facts": {"top10_holders_pct": 80}}
        before_promote = self.client.post(
            "/v1/recall",
            json={"snapshot": snapshot, "as_of": cutoff.isoformat()},
            headers=self.headers,
        )
        self.assertEqual(before_promote.status_code, 200)
        self.assertEqual([item for item in before_promote.json()["retrieved"] if item["type"] == "rule"], [])
        self.assertEqual(
            [item for item in prior_recall(self.store, agent_id=AGENT, snapshot=snapshot, as_of=cutoff).retrieved if item.type == "rule"],
            [],
        )

        promoted = self.client.post(f"/v1/memory/{proposed.id}/promote", headers=self.headers)
        self.assertEqual(promoted.status_code, 200)
        self.assertEqual(promoted.json()["status"], "current")

        with_app = self.client.post(
            "/v1/recall",
            json={"snapshot": snapshot, "as_of": cutoff.isoformat()},
            headers=self.headers,
        ).json()
        with_tool = prior_recall(self.store, agent_id=AGENT, snapshot=snapshot, as_of=cutoff)
        self.assertEqual([item["id"] for item in with_app["retrieved"] if item["type"] == "rule"], [promoted.json()["id"]])
        self.assertEqual([item.id for item in with_tool.retrieved if item.type == "rule"], [promoted.json()["id"]])
        self.assertEqual(with_tool.decision_hint, with_app["decision_hint"])
        looked = prior_get_rule(self.store, agent_id=AGENT, rule_id="R-api", as_of=cutoff)
        self.assertEqual(looked.current_id, promoted.json()["id"])

    def test_future_known_rule_is_hidden_from_the_tool_and_the_app(self) -> None:
        self.client.post("/v1/cases", json=_case_body("case_api"), headers=self.headers)
        prior_propose_rule(self.store, _proposal("R-later", ("case_api",), known_at=T0 + timedelta(days=5)))
        cutoff = T0 + timedelta(hours=2)
        snapshot = {"seen_at": cutoff.isoformat(), "facts": {"top10_holders_pct": 80}}
        with_app = self.client.post(
            "/v1/recall",
            json={"snapshot": snapshot, "as_of": cutoff.isoformat()},
            headers=self.headers,
        ).json()
        with_tool = prior_recall(self.store, agent_id=AGENT, snapshot=snapshot, as_of=cutoff)
        self.assertEqual([item for item in with_app["retrieved"] if item["type"] == "rule"], [])
        self.assertEqual([item for item in with_tool.retrieved if item.type == "rule"], [])
        self.assertEqual(with_tool.decision_hint, with_app["decision_hint"])
        with self.assertRaises(PriorError) as hidden:
            prior_get_rule(self.store, agent_id=AGENT, rule_id="R-later", as_of=cutoff)
        self.assertEqual(hidden.exception.type, "not_found")


def _case_body(case_id: str) -> dict:
    row = case(case_id, T0)
    return {
        "id": row.id,
        "agent_id": row.agent_id,
        "action": row.action,
        "instrument": {"mint": MINT, "symbol": SYMBOL, "venue": "fixture"},
        "decided_at": row.decided_at.isoformat(),
        "snapshot": {"seen_at": row.snapshot.seen_at.isoformat(), "facts": {"top10_holders_pct": 80}},
        "recorded_at": row.recorded_at.isoformat(),
        "known_at": row.known_at.isoformat(),
        "synthetic": True,
        "reasoning": "Synthetic fixture. Not a real token.",
    }


def _proposal(
    handle: str,
    evidence: tuple[str, ...],
    *,
    known_at=None,
    rule_id: str | None = None,
) -> dict:
    when = (known_at or T0 + timedelta(hours=1)).isoformat()
    body = {
        "agent_id": AGENT,
        "handle": handle,
        "condition": {"all": [{"fact": "top10_holders_pct", "op": ">", "value": 60}]},
        "effect": {"type": "skip"},
        "text": "Synthetic proposal. Not a market rule.",
        "evidence": list(evidence),
        "known_at": when,
        "valid_from": when,
        "synthetic": True,
        "version": 1,
    }
    if rule_id is not None:
        body["rule_id"] = rule_id
    return body


if __name__ == "__main__":
    unittest.main()
