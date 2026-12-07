"""Refuse secret-shaped fields on every write path. Sentinel strings only, never a real key."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from prior.api.app import create_app
from prior.core.errors import PriorError
from prior.core.models import Snapshot
from prior.mcp.tools import prior_record_case
from prior.sdk.client import Prior as Client
from prior.sdk.errors import RecordError
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, utc

SENTINEL = "DUMMY_NOT_A_REAL_KEY"
NOW = utc(2026, 12, 7, 9, 30)


def _body(case_id: str = "case_secret") -> dict:
    return case(case_id, NOW).model_dump(mode="json")


def _mcp_body(case_id: str) -> dict:
    row = case(case_id, NOW)
    return {
        "id": row.id,
        "agent_id": AGENT,
        "action": row.action,
        "instrument": {"mint": "fixture-mint", "symbol": "FIXTURE", "venue": "fixture"},
        "decided_at": row.decided_at.isoformat(),
        "snapshot": {"seen_at": row.snapshot.seen_at.isoformat(), "facts": {}},
        "recorded_at": row.recorded_at.isoformat(),
        "known_at": row.known_at.isoformat(),
        "synthetic": True,
    }


class RestSecretTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "prior.db"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        _, self.secret = self.store.issue_key(
            name="writer",
            env="test",
            scopes=("record", "read", "admin"),
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        self.client = TestClient(create_app(self.store))
        self.addCleanup(self.client.close)

    def _post(self, body: dict) -> tuple[int, dict]:
        response = self.client.post(
            "/v1/cases",
            json=body,
            headers={"Authorization": f"Bearer {self.secret}"},
        )
        return response.status_code, response.json()

    def _assert_refused(self, body: dict, field: str) -> dict:
        status, payload = self._post(body)
        error = payload["error"]
        self.assertEqual(status, 422, payload)
        self.assertEqual(error["type"], "invalid_request", error)
        self.assertEqual(error["code"], "secret_field", error)
        self.assertEqual(error["field"], field, error)
        self.assertIn(field, error["message"])
        self.assertNotIn(SENTINEL, error["message"])
        self.assertFalse(self.store.cases(NOW))
        return error

    def test_a_private_key_in_facts_is_refused(self) -> None:
        body = _body()
        body["snapshot"]["facts"] = {"private_key": SENTINEL}
        self._assert_refused(body, "snapshot.facts.private_key")

    def test_a_nested_seed_phrase_is_refused_by_path(self) -> None:
        body = _body()
        body["snapshot"]["facts"] = {"wallet": {"seed_phrase": SENTINEL}}
        error = self._assert_refused(body, "snapshot.facts.wallet.seed_phrase")
        self.assertNotIn("wallet", error["message"].split(".")[-1])

    def test_a_secret_in_the_instrument_is_refused(self) -> None:
        body = _body()
        body["instrument"]["secret"] = SENTINEL
        self._assert_refused(body, "instrument.secret")

    def test_a_keypair_shaped_list_is_refused(self) -> None:
        body = _body()
        body["snapshot"]["facts"] = {"nonce": list(range(64))}
        status, payload = self._post(body)
        self.assertEqual(status, 422, payload)
        self.assertEqual(payload["error"]["code"], "secret_field")
        self.assertEqual(payload["error"]["field"], "snapshot.facts.nonce")
        self.assertIn("keypair-shaped list", payload["error"]["message"])
        self.assertFalse(self.store.cases(NOW))

    def test_the_value_never_reaches_the_store_files(self) -> None:
        body = _body()
        body["snapshot"]["facts"] = {"mnemonic": SENTINEL}
        self._post(body)
        self.client.get("/v1/cases", headers={"Authorization": f"Bearer {self.secret}"})
        self.store._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for path in self.path.parent.glob("prior.db*"):
            self.assertNotIn(SENTINEL.encode(), path.read_bytes(), path.name)

    def test_the_same_body_without_the_secret_is_accepted(self) -> None:
        body = _body()
        body["snapshot"]["facts"] = {"holder_count": 42}
        status, payload = self._post(body)
        self.assertEqual(status, 201, payload)
        self.assertEqual(self.store.cases(NOW)[0].snapshot.facts["holder_count"], 42)


class StoreBackstopTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)

    def _secret_case(self):
        stored = case("case_backstop", NOW)
        facts = {"deep": {"keypair": [1, 2, 3]}}
        return stored.model_copy(update={"snapshot": Snapshot(seen_at=stored.snapshot.seen_at, facts=facts)})

    def test_the_store_refuses_a_secret_that_bypassed_the_api(self) -> None:
        with self.assertRaises(PriorError) as caught:
            self.store.record_case(self._secret_case())
        self.assertEqual(caught.exception.type, "invalid_request")
        self.assertEqual(caught.exception.code, "secret_field")
        self.assertEqual(caught.exception.field, "snapshot.facts.deep.keypair")
        self.assertFalse(self.store.cases(NOW))


class McpSecretTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)

    def test_record_case_refuses_a_secret_field(self) -> None:
        body = _mcp_body("case_mcp_secret")
        body["snapshot"]["facts"] = {"seed": SENTINEL}
        with self.assertRaises(PriorError) as caught:
            prior_record_case(self.store, body)
        self.assertEqual(caught.exception.type, "invalid_request")
        self.assertEqual(caught.exception.code, "secret_field")
        self.assertEqual(caught.exception.field, "snapshot.facts.seed")
        self.assertNotIn(SENTINEL, str(caught.exception))
        self.assertFalse(self.store.cases(NOW))


class ClientSecretTest(unittest.TestCase):
    def test_the_client_refuses_before_it_sends(self) -> None:
        client = Client(api_key="fixture-key", agent_id=AGENT)
        self.addCleanup(client.close)
        refused = client.record("buy", facts={"private_key": SENTINEL})
        self.assertFalse(refused.accepted)
        self.assertFalse(refused.queued)
        self.assertFalse(refused.spilled)
        self.assertEqual(refused.error, "refusing to record secret field facts.private_key")

    def test_the_client_refuses_a_keypair_shaped_list(self) -> None:
        client = Client(api_key="fixture-key", agent_id=AGENT)
        self.addCleanup(client.close)
        refused = client.record("buy", facts={"nonce": list(range(64))})
        self.assertEqual(refused.error, "refusing to record keypair-shaped list at facts.nonce")

    def test_a_strict_client_raises_the_same_text(self) -> None:
        client = Client(api_key="fixture-key", agent_id=AGENT, strict=True)
        self.addCleanup(client.close)
        with self.assertRaises(RecordError) as caught:
            client.record("buy", facts={"mnemonic": SENTINEL})
        self.assertEqual(str(caught.exception), "refusing to record secret field facts.mnemonic")
        self.assertNotIn(SENTINEL, str(caught.exception))
