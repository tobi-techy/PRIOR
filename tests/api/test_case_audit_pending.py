"""A recorded case's replay audit is reported, not run, on the write path.

Recording a case used to replay the whole store before answering. The answer now says where the
case's audit stands — pending until the worker reads it — and `/cases/{id}` reports it the same way.
"""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib import error, request

import uvicorn

from prior.api.app import create_app
from prior.services.audit import audit_missing
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, outcome, rule, utc

NOW = utc(2026, 12, 1, 12)
FACTS = {"top10_holders_pct": 82.0, "volume_usd": 1_000_000.0, "mint": "fixture-mint"}


def _iso(when) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _serve(store: Store) -> str:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    config = uvicorn.Config(create_app(store), host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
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
    token: str | None = None,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(base + path, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with request.urlopen(req, timeout=15) as response:
            return response.status, json.loads(response.read() or b"null")
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


class AuditPendingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)
        self.key, self.secret = self.store.issue_key(
            name="audit pending",
            env="test",
            scopes=("record", "read", "admin"),
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        self.store.record_case(case("case_early", NOW - timedelta(days=3), facts=FACTS))
        self.store.record_outcome(outcome("case_early", NOW - timedelta(days=2)))
        self.store.record_rule(rule("rule_skip", NOW - timedelta(days=2), evidence=("case_early",), value=95))
        self.base = _serve(self.store)

    def _record(self, case_id: str) -> dict[str, Any]:
        payload = case(case_id, NOW, facts=FACTS).model_dump(mode="json")
        status, body = _call(
            self.base,
            "/cases",
            token=self.secret,
            method="POST",
            body=payload,
            headers={"Idempotency-Key": f"audit-{case_id}"},
        )
        self.assertEqual(status, 201, body)
        return body

    def test_a_new_case_reports_its_audit_as_pending(self) -> None:
        recorded = self._record("case_new")

        self.assertEqual(recorded["audit"], {"state": "pending", "passed": None, "violations": None})
        self.assertIn(recorded["id"], self.store.unaudited_case_ids(10))

        status, fetched = _call(self.base, f"/cases/{recorded['id']}", token=self.secret)
        self.assertEqual(status, 200, fetched)
        self.assertEqual(fetched["audit"]["state"], "pending")

    def test_the_worker_audits_it_and_the_read_reports_the_result(self) -> None:
        recorded = self._record("case_new")
        self.assertEqual(audit_missing(self.store, now=NOW), 1)

        status, fetched = _call(self.base, f"/cases/{recorded['id']}", token=self.secret)
        self.assertEqual(status, 200, fetched)
        self.assertEqual(fetched["audit"]["state"], "passed")
        self.assertIs(fetched["audit"]["passed"], True)
        self.assertEqual(fetched["audit"]["violations"], 0)
        self.assertNotIn(recorded["id"], self.store.unaudited_case_ids(10))

    def test_the_replay_route_still_audits_on_demand(self) -> None:
        recorded = self._record("case_new")

        status, audited = _call(
            self.base,
            f"/cases/{recorded['id']}/replay",
            token=self.secret,
            method="POST",
            body={},
            headers={"Idempotency-Key": "replay-on-demand"},
        )

        self.assertEqual(status, 200, audited)
        self.assertTrue(audited["passed"])
        self.assertNotIn(recorded["id"], self.store.unaudited_case_ids(10))

    def test_a_failed_audit_is_reported_as_failed(self) -> None:
        self.store.record_replay_audit(
            case_id="case_early",
            passed=False,
            replay_match=False,
            violations=2,
            known_at=NOW,
        )

        status, fetched = _call(self.base, "/cases/case_early", token=self.secret)
        self.assertEqual(status, 200, fetched)
        self.assertEqual(fetched["audit"], {"state": "failed", "passed": False, "violations": 2})

    def test_a_case_with_no_audit_row_answers_pending(self) -> None:
        status, fetched = _call(
            self.base,
            "/cases/case_early?as_of=" + _iso(NOW - timedelta(days=2)),
            token=self.secret,
        )

        self.assertEqual(status, 200, fetched)
        self.assertEqual(fetched["audit"]["state"], "pending")


if __name__ == "__main__":
    unittest.main()
