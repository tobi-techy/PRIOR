"""Provisioning: the service key, accounts, agents, and short-lived session keys.

The service key may only provision. It can mint a session key for an agent, and that key
is the only one that reaches the agent's data.
"""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib import error, request

import uvicorn

from prior.api.app import create_app
from prior.core.models import Agent, EvalSummary
from prior.services.bootstrap import SERVICE_ENV, bootstrap_service_key
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, rule, utc

NOW = utc(2026, 12, 5, 12)
BASE = "ag_base"
SCOPES = ("record", "recall", "read", "admin")


def _serve(store: Store) -> str:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    config = uvicorn.Config(create_app(store), host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}"


def _call(
    base: str,
    path: str,
    *,
    token: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(base + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with request.urlopen(req, timeout=15) as response:
            return response.status, json.loads(response.read() or b"null")
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


class ProvisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)
        _key, self.service = self.store.issue_key(
            name="service",
            env="live",
            scopes=("provision",),
            agent_id=None,
            synthetic=False,
            now=NOW,
            kind="service",
        )
        _admin, self.admin = self.store.issue_key(
            name="admin",
            env="test",
            scopes=SCOPES,
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        self.base = _serve(self.store)

    def _account(self, external_id: str = "usr_1", *, name: str = "Tobi") -> str:
        status, body = _call(
            self.base,
            "/v1/provision/accounts",
            token=self.service,
            method="POST",
            body={"external_id": external_id, "email": "a@b.com", "name": name},
        )
        self.assertEqual(status, 200, body)
        return body["id"]

    def _agent(self, account_id: str, name: str = "My agent") -> dict[str, Any]:
        status, body = _call(
            self.base,
            f"/v1/provision/accounts/{account_id}/agents",
            token=self.service,
            method="POST",
            body={"name": name},
        )
        self.assertEqual(status, 201, body)
        return body

    def _session(self, account_id: str, agent_id: str, ttl: int = 900) -> tuple[int, dict[str, Any]]:
        return _call(
            self.base,
            "/v1/provision/session-keys",
            token=self.service,
            method="POST",
            body={"account_id": account_id, "agent_id": agent_id, "ttl_seconds": ttl},
        )

    def test_provision_key_cannot_read_cases(self) -> None:
        status, body = _call(self.base, "/v1/cases", token=self.service)
        self.assertEqual(status, 403, body)
        self.assertEqual(body["error"]["type"], "forbidden_scope")

        status, body = _call(self.base, "/v1/whoami", token=self.service)
        self.assertEqual(status, 403, body)

    def test_admin_key_cannot_call_provision(self) -> None:
        status, body = _call(
            self.base,
            "/v1/provision/accounts",
            token=self.admin,
            method="POST",
            body={"external_id": "usr_1"},
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body["error"]["type"], "forbidden_scope")

    def test_account_upsert_is_idempotent_on_external_id(self) -> None:
        first_status, first = _call(
            self.base,
            "/v1/provision/accounts",
            token=self.service,
            method="POST",
            body={"external_id": "usr_1", "email": "a@b.com", "name": "Tobi"},
        )
        second_status, second = _call(
            self.base,
            "/v1/provision/accounts",
            token=self.service,
            method="POST",
            body={"external_id": "usr_1", "email": "a@b.com", "name": "Tobi Omotade"},
        )
        self.assertEqual((first_status, second_status), (200, 200))
        self.assertTrue(first["id"].startswith("acct_"))
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["created_at"], first["created_at"])
        self.assertEqual(second["name"], "Tobi Omotade")
        accounts = self.store._conn.execute("SELECT COUNT(*) AS n FROM accounts").fetchone()["n"]
        self.assertEqual(accounts, 1)

    def test_agent_limit_is_409_after_five(self) -> None:
        account_id = self._account()
        for index in range(5):
            self._agent(account_id, f"Agent {index}")
        status, body = _call(
            self.base,
            f"/v1/provision/accounts/{account_id}/agents",
            token=self.service,
            method="POST",
            body={"name": "Sixth"},
        )
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["type"], "conflict")

        _status, listed = _call(
            self.base, f"/v1/provision/accounts/{account_id}/agents", token=self.service
        )
        self.assertEqual(len(listed["items"]), 5)

    def test_listed_agents_carry_case_counts(self) -> None:
        account_id = self._account()
        agent = self._agent(account_id)
        recorded = case("case_a", NOW)
        self.store.record_case(recorded.model_copy(update={"agent_id": agent["id"]}))
        self.store.record_case(recorded.model_copy(update={"id": "case_b", "agent_id": AGENT}))

        status, body = _call(self.base, f"/v1/provision/accounts/{account_id}/agents", token=self.service)
        self.assertEqual(status, 200, body)
        self.assertEqual(
            body["items"],
            [{"id": agent["id"], "name": "My agent", "created_at": agent["created_at"], "cases": 1}],
        )

    def _base(self) -> None:
        """A base agent with one decided case, a rule citing it, and the eval report that left."""
        self.store.record_agent(Agent(id=BASE, name="Base", created_at=NOW))
        self.store.record_case(case("case_base", NOW).model_copy(update={"agent_id": BASE}))
        self.store.record_rule(rule("rule_base", NOW, ("case_base",)).model_copy(update={"agent_id": BASE}))
        self.store.save_eval(EvalSummary(id="eval_base", known_at=NOW, dataset=BASE, cases=1, synthetic=True))

    def _replay(self, account_id: str, agent_id: str, base_agent_id: str = BASE) -> tuple[int, dict[str, Any]]:
        return _call(
            self.base,
            f"/v1/provision/accounts/{account_id}/agents/{agent_id}/replay",
            token=self.service,
            method="POST",
            body={"base_agent_id": base_agent_id},
        )

    def test_replay_fills_an_empty_agent_from_a_base_agent(self) -> None:
        self._base()
        account_id = self._account()
        agent = self._agent(account_id)
        status, body = self._replay(account_id, agent["id"])
        self.assertEqual(status, 200, body)
        self.assertEqual(body["id"], agent["id"])
        self.assertEqual(body["base_agent_id"], BASE)
        self.assertGreater(body["cases"], 0)
        self.assertGreater(body["rules"], 0)
        self.assertGreater(body["evals"], 0)

        _status, listed = _call(self.base, f"/v1/provision/accounts/{account_id}/agents", token=self.service)
        self.assertEqual(listed["items"][0]["cases"], body["cases"])
        own = [case for case in self.store.cases(NOW + timedelta(days=1)) if case.agent_id == agent["id"]]
        self.assertEqual(len(own), body["cases"])
        self.assertTrue(all(case.id.endswith(f"--{agent['id']}") for case in own))

    def test_replay_is_resumable_and_reports_only_what_it_added(self) -> None:
        self._base()
        account_id = self._account()
        agent = self._agent(account_id)
        first_status, first = self._replay(account_id, agent["id"])
        self.assertEqual(first_status, 200, first)
        self.assertGreater(first["cases"], 0)

        second_status, second = self._replay(account_id, agent["id"])
        self.assertEqual(second_status, 200, second)
        self.assertEqual(second["cases"], 0, "a second copy must not duplicate the cases it already made")
        self.assertEqual(second["evals"], 0, "the agent already holds the report")

        _status, listed = _call(self.base, f"/v1/provision/accounts/{account_id}/agents", token=self.service)
        self.assertEqual(listed["items"][0]["cases"], first["cases"])

    def test_replay_takes_only_the_newest_cases_it_is_asked_for(self) -> None:
        self.store.record_agent(Agent(id=BASE, name="Base", created_at=NOW))
        # Dated against the wall clock: a replay only copies what was known when it ran.
        stamp = datetime.now(timezone.utc) - timedelta(days=1)
        for day in range(4):
            self.store.record_case(
                case(f"case_d{day}", stamp + timedelta(hours=day)).model_copy(update={"agent_id": BASE})
            )
        account_id = self._account()
        agent = self._agent(account_id)
        status, body = _call(
            self.base,
            f"/v1/provision/accounts/{account_id}/agents/{agent['id']}/replay",
            token=self.service,
            method="POST",
            body={"base_agent_id": BASE, "limit": 2},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["cases"], 2)
        later = datetime.now(timezone.utc) + timedelta(days=1)
        base = sorted(
            (case for case in self.store.cases(later) if case.agent_id == BASE),
            key=lambda case: (case.decided_at, case.id),
        )
        self.assertEqual(len(base), 4)
        own = sorted(case.id for case in self.store.cases(later) if case.agent_id == agent["id"])
        self.assertEqual(own, sorted(f"{case.id}--{agent['id']}" for case in base[-2:]))

    def test_replay_refuses_a_limit_it_cannot_honour(self) -> None:
        self._base()
        account_id = self._account()
        agent = self._agent(account_id)
        for limit in (0, -1, 5000, "lots"):
            status, body = _call(
                self.base,
                f"/v1/provision/accounts/{account_id}/agents/{agent['id']}/replay",
                token=self.service,
                method="POST",
                body={"base_agent_id": BASE, "limit": limit},
            )
            self.assertEqual(status, 400, (limit, body))
            self.assertEqual(body["error"]["type"], "invalid_request")

    def test_replay_into_an_agent_that_holds_cases_is_409(self) -> None:
        self._base()
        account_id = self._account()
        agent = self._agent(account_id)
        self.store.record_case(case("case_own", NOW).model_copy(update={"agent_id": agent["id"]}))
        status, body = self._replay(account_id, agent["id"])
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["type"], "conflict")

        status, body = self._replay(account_id, agent["id"])
        self.assertEqual(status, 409, body)

    def test_replay_refuses_another_accounts_agent(self) -> None:
        self._base()
        first = self._account("usr_1")
        other = self._agent(self._account("usr_2"), "Theirs")
        status, body = self._replay(first, other["id"])
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"]["type"], "not_found")

    def test_session_key_for_other_accounts_agent_is_404(self) -> None:
        first = self._account("usr_1")
        second = self._account("usr_2")
        other_agent = self._agent(second)

        status, body = self._session(first, other_agent["id"])
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"]["type"], "not_found")

        status, body = self._session(first, "ag_missing")
        self.assertEqual(status, 404, body)

    def test_session_key_expires(self) -> None:
        account_id = self._account()
        agent = self._agent(account_id)
        status, body = self._session(account_id, agent["id"], 900)
        self.assertEqual(status, 201, body)
        self.assertTrue(body["token"].startswith("pr_ses_"))
        self.assertTrue(body["expires_at"].endswith("Z"))

        key = self.store.key(body["key_id"])
        self.assertIsNotNone(key)
        self.assertEqual(key.key_kind, "session")
        self.assertEqual(sorted(key.scopes), ["admin", "read", "recall", "record"])
        self.assertIsNotNone(self.store.authenticate(body["token"]))
        self.assertIsNone(self.store.authenticate(body["token"], now=key.expires_at + timedelta(seconds=1)))

        stale, stale_token = self.store.issue_key(
            name="console session",
            env="live",
            scopes=SCOPES,
            agent_id=AGENT,
            synthetic=False,
            now=NOW,
            kind="session",
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        status, body = _call(self.base, "/v1/whoami", token=stale_token)
        self.assertEqual(status, 401, body)
        self.assertEqual(body["error"]["type"], "unauthorized")
        self.assertIsNone(self.store.authenticate(stale_token))

    def test_session_keys_hidden_from_key_list(self) -> None:
        account_id = self._account()
        agent = self._agent(account_id)
        _user, user_token = self.store.issue_key(
            name="user key",
            env="test",
            scopes=("read", "admin"),
            agent_id=agent["id"],
            synthetic=True,
            now=NOW,
        )
        status, minted = self._session(account_id, agent["id"])
        self.assertEqual(status, 201, minted)

        status, body = _call(self.base, "/v1/keys", token=user_token)
        self.assertEqual(status, 200, body)
        ids = {row["id"] for row in body["items"]}
        self.assertIn(_user.id, ids)
        self.assertNotIn(minted["key_id"], ids)
        self.assertNotIn("console session", {row["name"] for row in body["items"]})

    def test_bootstrap_service_key_created_once(self) -> None:
        token = "pr_svc_" + "a" * 48
        first = bootstrap_service_key(self.store, environ={SERVICE_ENV: token}, now=NOW)
        second = bootstrap_service_key(self.store, environ={SERVICE_ENV: token}, now=NOW)
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(first.kind, "service")
        self.assertEqual(first.scopes, ("provision",))
        self.assertIsNone(first.agent_id)
        services = [
            key
            for key in self.store.list_keys(NOW + timedelta(days=1))
            if key.prefix == token[:16]
        ]
        self.assertEqual(len(services), 1)
        self.assertIsNotNone(self.store.authenticate(token))
