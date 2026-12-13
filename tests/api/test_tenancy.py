"""Tenancy: two agents on one store, and neither one's ids reach the other's responses.

Every read route is walked with agent alpha's key; the check is that no beta id appears in
any body. The eval route is the interesting one: a report is attributed by `dataset`, so
showing one by id alone used to hand back another agent's report.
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
from prior.api.routes import adapters, cases, checkbacks, evals, keys, memory, overview, rules, subjects, usage, whoami
from prior.core.models import Agent, EvalSummary
from prior.store.sqlite import Store
from tests.prior_factory import case, rule, subject, utc

NOW = utc(2026, 12, 5, 12)
ALPHA = "ag_alpha"
BETA = "ag_beta"
SCOPES = ("record", "recall", "read", "admin")


def _ahead() -> datetime:
    """A session key expires against the real clock, not the fixture's idea of now."""
    return datetime.now(timezone.utc) + timedelta(minutes=15)
MODULES = (adapters, cases, checkbacks, evals, keys, memory, overview, rules, subjects, usage, whoami)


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
) -> tuple[int, Any]:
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


def _seed(store: Store, agent_id: str, suffix: str) -> dict[str, str]:
    """One case, rule, subject and eval report per agent, under ids that carry the suffix."""
    ids = {
        "case_id": f"case_{suffix}",
        "rule_id": f"rule_{suffix}",
        "subject_id": f"sub_{suffix}",
        "eval_id": f"eval_{suffix}",
    }
    store.record_case(case(ids["case_id"], NOW, subject_id=ids["subject_id"]).model_copy(update={"agent_id": agent_id}))
    store.record_recall_trace(f"tr_{suffix}", ids["case_id"], NOW, {"trace_id": f"tr_{suffix}", "cutoff": NOW.isoformat()})
    store.record_rule(rule(ids["rule_id"], NOW, (ids["case_id"],)).model_copy(update={"agent_id": agent_id}))
    store.record_subject(subject(ids["subject_id"], NOW).model_copy(update={"agent_id": agent_id}))
    store.save_eval(
        EvalSummary(
            id=ids["eval_id"],
            dataset=agent_id,
            mode="walk_forward",
            cases=1,
            known_at=NOW,
            synthetic=True,
        )
    )
    store.publish_eval(agent_id, {"id": f"published_{suffix}", "dataset": agent_id, "arms": []}, NOW)
    return ids


class TenancyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)
        for agent_id in (ALPHA, BETA):
            self.store.record_agent(Agent(id=agent_id, name=agent_id, created_at=NOW))
        self.alpha = _seed(self.store, ALPHA, "alpha")
        self.beta = _seed(self.store, BETA, "beta")
        self.alpha_key, self.alpha_token = self.store.issue_key(
            name="alpha",
            env="test",
            scopes=SCOPES,
            agent_id=ALPHA,
            synthetic=False,
            now=NOW,
        )
        self.base = _serve(self.store)

    def test_create_key_cannot_escalate_scopes(self) -> None:
        status, body = _call(self.base, "/v1/keys", token=self.alpha_token, method="POST", body={"scopes": ["provision"]})
        self.assertEqual(status, 403, body)
        self.assertEqual(body["error"]["type"], "forbidden_scope")

        narrow, narrow_token = self.store.issue_key(
            name="narrow",
            env="test",
            scopes=("read", "admin"),
            agent_id=ALPHA,
            synthetic=False,
            now=NOW,
        )
        self.assertIn("admin", narrow.scopes)
        status, body = _call(self.base, "/v1/keys", token=narrow_token, method="POST", body={"scopes": ["recall"]})
        self.assertEqual(status, 403, body)
        self.assertEqual(body["error"]["type"], "forbidden_scope")

        _read_key, read_token = self.store.issue_key(
            name="reader",
            env="test",
            scopes=("read",),
            agent_id=ALPHA,
            synthetic=False,
            now=NOW,
        )
        status, body = _call(self.base, "/v1/keys", token=read_token, method="POST", body={"scopes": ["admin"]})
        self.assertEqual(status, 403, body)
        self.assertEqual(body["error"]["type"], "forbidden_scope")

    def test_created_key_defaults_to_read_recall_record(self) -> None:
        status, body = _call(self.base, "/v1/keys", token=self.alpha_token, method="POST", body={"name": "console"})
        self.assertEqual(status, 201, body)
        self.assertEqual(sorted(body["scopes"]), ["read", "recall", "record"])
        self.assertEqual(body["kind"], "user")

    def test_agent_isolation_every_read_route(self) -> None:
        replacements = dict(self.alpha)
        walked = 0
        bodies: dict[str, str] = {}
        for module in MODULES:
            for path, method, scope, _handler in module.ROUTES:
                if method != "GET" or scope != "read":
                    continue
                url = path
                for name, value in replacements.items():
                    url = url.replace("{" + name + "}", value)
                self.assertNotIn("{", url)
                status, body = _call(self.base, "/v1" + url, token=self.alpha_token)
                self.assertEqual(status, 200, f"{method} {url} -> {status} {body}")
                text = json.dumps(body)
                bodies[url] = text
                for name, value in self.beta.items():
                    self.assertNotIn(value, text, f"{method} {url} leaked beta {name}")
                self.assertNotIn(BETA, text, f"{method} {url} leaked the beta agent id")
                walked += 1
        self.assertGreaterEqual(walked, 12)
        self.assertTrue(any(self.alpha["case_id"] in text for text in bodies.values()))
        self.assertIn(self.alpha["case_id"], bodies["/checkbacks"])
        self.assertIn(self.alpha["rule_id"], bodies[f"/rules/{self.alpha['rule_id']}"])
        self.assertIn(self.alpha["eval_id"], bodies[f"/evals/{self.alpha['eval_id']}"])

    def test_show_eval_by_id_does_not_cross_agents(self) -> None:
        status, body = _call(self.base, f"/v1/evals/{self.beta['eval_id']}", token=self.alpha_token)
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"]["type"], "not_found")
        status, body = _call(self.base, f"/v1/evals/{self.alpha['eval_id']}", token=self.alpha_token)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["id"], self.alpha["eval_id"])

    def test_revoked_session_key_is_401(self) -> None:
        session, token = self.store.issue_key(
            name="session",
            env="live",
            scopes=SCOPES,
            agent_id=ALPHA,
            synthetic=False,
            now=NOW,
            kind="session",
            expires_at=_ahead(),
        )
        status, _body = _call(self.base, "/v1/whoami", token=token)
        self.assertEqual(status, 200)
        status, body = _call(self.base, f"/v1/keys/{session.id}/revoke", token=self.alpha_token, method="POST", body={})
        self.assertEqual(status, 200, body)
        status, body = _call(self.base, "/v1/whoami", token=token)
        self.assertEqual(status, 401, body)
        self.assertEqual(body["error"]["type"], "unauthorized")

    def test_whoami_reports_the_account(self) -> None:
        account = self.store.upsert_account(external_id="console-1", email="ops@example.com", name="Ops", now=NOW)
        self.store.record_agent(Agent(id=ALPHA, name=ALPHA, created_at=NOW, account_id=account.id))
        status, body = _call(self.base, "/v1/whoami", token=self.alpha_token)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["account"], {"id": account.id, "email": "ops@example.com", "name": "Ops"})

    def test_key_creation_is_rate_limited(self) -> None:
        clock = datetime.now(timezone.utc)
        for _ in range(19):
            self.store.record_api_call(
                key_id=self.alpha_key.id,
                agent_id=ALPHA,
                method="POST",
                path="/v1/keys",
                status=201,
                now=clock - timedelta(minutes=5),
            )
        for _ in range(5):
            self.store.record_api_call(
                key_id=self.alpha_key.id,
                agent_id=ALPHA,
                method="POST",
                path="/v1/keys",
                status=201,
                now=clock - timedelta(hours=2),
            )
        status, body = _call(self.base, "/v1/keys", token=self.alpha_token, method="POST", body={"name": "nineteenth"})
        self.assertEqual(status, 201, body)
        status, body = _call(self.base, "/v1/keys", token=self.alpha_token, method="POST", body={"name": "twenty-first"})
        self.assertEqual(status, 429, body)
        self.assertEqual(body["error"]["type"], "rate_limited")

    def test_key_list_reports_kind_and_expiry(self) -> None:
        self.store.issue_key(
            name="session",
            env="live",
            scopes=SCOPES,
            agent_id=ALPHA,
            synthetic=False,
            now=datetime.now(timezone.utc),
            kind="session",
            expires_at=_ahead(),
        )
        status, body = _call(self.base, "/v1/keys", token=self.alpha_token)
        self.assertEqual(status, 200, body)
        self.assertEqual([item["kind"] for item in body["items"]], ["user"])
        self.assertEqual(body["items"][0]["id"], self.alpha_key.id)
        self.assertIsNone(body["items"][0]["expires_at"])


if __name__ == "__main__":
    unittest.main()
