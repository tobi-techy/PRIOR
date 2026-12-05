"""Reject: retire a proposal, refuse a live version, and keep read keys out."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from starlette.testclient import TestClient

from prior.api.app import create_app
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, rule, utc

NOW = utc(2026, 12, 5, 12)


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RejectRuleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))
        self.store.record_case(case("case_1", NOW - timedelta(days=20)))
        self.store.record_rule(
            rule("rv_live", NOW - timedelta(days=20), ("case_1",), handle="R-2").model_copy(
                update={"rule_id": "rule_two", "status": "current"}
            )
        )
        self.store.record_rule(
            rule("rv_proposal", NOW - timedelta(days=1), ("case_1",), handle="R-2").model_copy(
                update={"rule_id": "rule_two", "version": 2, "status": "proposed"}
            )
        )
        self.store.record_rule(
            rule("rv_settled", NOW - timedelta(days=20), ("case_1",), handle="R-3").model_copy(
                update={"rule_id": "rule_three", "status": "current"}
            )
        )
        _, self.admin_secret = self.store.issue_key(
            name="admin",
            env="test",
            scopes=("read", "record", "admin"),
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        _, self.read_secret = self.store.issue_key(
            name="read only",
            env="test",
            scopes=("read",),
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        self.client = TestClient(create_app(self.store))

    def tearDown(self) -> None:
        self.store.close()

    def _post(self, rule_id: str, secret: str, body: dict | None = None) -> tuple[int, dict]:
        response = self.client.post(
            f"/rules/{rule_id}/reject",
            json=body or {},
            headers={"Authorization": f"Bearer {secret}"},
        )
        return response.status_code, response.json()

    def test_reject_proposed_creates_change_row(self) -> None:
        status, body = self._post("rule_two", self.admin_secret, {"reason": "evidence is noisy"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "revoked")
        self.assertEqual(body["version"], 3)
        changes = [
            change
            for change in self.store.rule_changes(datetime.now(timezone.utc))
            if change.rule_version_id == "rv_proposal"
        ]
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0].change, "rejected")
        self.assertEqual(changes[0].reason, "evidence is noisy")
        listed = self.client.get(
            f"/rules?as_of={_iso(datetime.now(timezone.utc) + timedelta(minutes=1))}",
            headers={"Authorization": f"Bearer {self.read_secret}"},
        ).json()
        shown = next(item for item in listed["items"] if item["rule_id"] == "rule_two")
        self.assertEqual(shown["status"], "revoked")
        proposed_row = next(item for item in shown["versions"] if item["id"] == "rv_proposal")
        self.assertEqual(proposed_row["change"]["change"], "rejected")

    def test_reject_current_is_409(self) -> None:
        status, body = self._post("rule_three", self.admin_secret)
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["type"], "conflict")

    def test_reject_needs_admin_scope_403_for_read_key(self) -> None:
        status, body = self._post("rule_two", self.read_secret)
        self.assertEqual(status, 403, body)
        self.assertEqual(body["error"]["type"], "forbidden_scope")
        self.assertEqual(
            [change for change in self.store.rule_changes(datetime.now(timezone.utc)) if change.change == "rejected"],
            [],
        )


if __name__ == "__main__":
    unittest.main()
