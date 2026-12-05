"""Case panel: similar past cases and the stored recall trace. Fixtures are synthetic."""

from __future__ import annotations

import json
import socket
import sqlite3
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
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, outcome, utc

NOW = utc(2026, 12, 1, 12)
FACTS = {"top10_holders_pct": 82.0, "volume_usd": 1_000_000.0}
SCOPES = ("record", "recall", "read")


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


class SimilarAndTraceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "prior.db"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.key, self.secret = self.store.issue_key(
            name="cases",
            env="test",
            scopes=SCOPES,
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        self.base = _serve(self.store)

    def _seed(self, case_id: str, when, *, facts: dict | None = None, agent_id: str = AGENT) -> None:
        built = case(case_id, when, facts=FACTS if facts is None else facts)
        self.store.record_case(built.model_copy(update={"agent_id": agent_id}))

    def _settled(self, case_id: str, when) -> None:
        self.store.record_outcome(outcome(case_id, when))

    def test_similar_uses_decision_time_cutoff(self) -> None:
        self._seed("case_focal", NOW)
        self._seed("case_known_early", NOW - timedelta(days=3))
        self._settled("case_known_early", NOW - timedelta(days=2))
        self._seed("case_known_late", NOW - timedelta(days=3))
        self._settled("case_known_late", NOW + timedelta(days=1))

        status, body = _call(self.base, f"/cases/case_focal/similar?as_of={_iso(NOW)}", token=self.secret)

        self.assertEqual(status, 200, body)
        self.assertEqual([item["case_id"] for item in body["items"]], ["case_known_early"])
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["items"][0]["label"], "loss")

    def test_similar_excludes_self(self) -> None:
        self._seed("case_focal", NOW)
        self._seed("case_other", NOW - timedelta(days=3))

        status, body = _call(self.base, f"/cases/case_focal/similar?as_of={_iso(NOW)}", token=self.secret)

        self.assertEqual(status, 200, body)
        self.assertEqual([item["case_id"] for item in body["items"]], ["case_other"])
        self.assertNotIn("case_focal", [item["case_id"] for item in body["items"]])

    def test_similar_k_cap_400(self) -> None:
        self._seed("case_focal", NOW)
        for index in range(3):
            self._seed(f"case_neighbour_{index}", NOW - timedelta(days=2))

        status, body = _call(self.base, f"/cases/case_focal/similar?k=21", token=self.secret)

        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"]["type"], "invalid_request")
        self.assertEqual(body["error"]["field"], "k")

        status, capped = _call(self.base, f"/cases/case_focal/similar?k=20", token=self.secret)
        self.assertEqual(status, 200, capped)
        self.assertEqual(len(capped["items"]), 3)

        status, default = _call(self.base, f"/cases/case_focal/similar?k=1", token=self.secret)
        self.assertEqual(status, 200, default)
        self.assertEqual(len(default["items"]), 1)
        self.assertEqual(default["total"], 3)

    def test_similar_only_shows_the_calling_agents_cases(self) -> None:
        self._seed("case_focal", NOW)
        self._seed("case_mine", NOW - timedelta(days=2))
        self._seed("case_theirs", NOW - timedelta(days=2), agent_id="ag_elsewhere")

        status, body = _call(self.base, f"/cases/case_focal/similar", token=self.secret)

        self.assertEqual(status, 200, body)
        self.assertEqual([item["case_id"] for item in body["items"]], ["case_mine"])

    def test_trace_round_trip_from_record_to_get(self) -> None:
        payload = case("case_traced", NOW, facts=FACTS).model_dump(mode="json")

        created, recorded = _call(
            self.base,
            "/cases",
            token=self.secret,
            method="POST",
            body=payload,
            headers={"Idempotency-Key": "trace-round-trip"},
        )

        self.assertEqual(created, 201, recorded)
        trace_id = recorded["recalled"]["trace_id"]
        self.assertTrue(trace_id.startswith("tr_"), recorded["recalled"])

        status, trace = _call(self.base, f"/cases/{recorded['id']}/trace", token=self.secret)

        self.assertEqual(status, 200, trace)
        self.assertEqual(trace["trace_id"], trace_id)
        self.assertEqual(
            [step["step"] for step in trace["steps"]],
            ["visible_at", "rules", "similar", "decide"],
        )
        for step in trace["steps"]:
            self.assertGreaterEqual(step["ms"], 0.0)
            self.assertIsInstance(step["detail"], str)
            self.assertTrue(step["at"].endswith("Z"))
        similar_step = trace["steps"][2]
        self.assertIn("neighbour", similar_step["detail"])

    def test_trace_names_neighbours_settled_after_the_decision(self) -> None:
        self._seed("case_early", NOW - timedelta(days=3))
        self._seed("case_late", NOW - timedelta(days=3))
        self._settled("case_late", NOW + timedelta(days=1))
        payload = case("case_traced", NOW, facts=FACTS).model_dump(mode="json")

        created, recorded = _call(
            self.base,
            "/cases",
            token=self.secret,
            method="POST",
            body=payload,
            headers={"Idempotency-Key": "trace-settled-later"},
        )
        self.assertEqual(created, 201, recorded)

        status, trace = _call(self.base, f"/cases/{recorded['id']}/trace", token=self.secret)
        self.assertEqual(status, 200, trace)

        detail = trace["steps"][2]["detail"]
        self.assertEqual(detail, "1 neighbour, 1 settled after the decision")

        status, panel = _call(self.base, "/cases/case_traced/similar?k=20", token=self.secret)
        self.assertEqual(status, 200, panel)
        self.assertEqual([item["case_id"] for item in panel["items"]], ["case_early"])
        self.assertEqual(panel["total"], 1)

    def test_trace_404_for_case_without_trace(self) -> None:
        self._seed("case_untraced", NOW)

        status, body = _call(self.base, "/cases/case_untraced/trace", token=self.secret)

        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"]["type"], "not_found")
        self.assertIn("no trace", body["error"]["message"])

    def test_stored_trace_cannot_be_rewritten(self) -> None:
        self._seed("case_traced", NOW)
        self.store.record_recall_trace("tr_fixed", "case_traced", NOW, {"trace_id": "tr_fixed", "steps": []})
        self.store.record_recall_trace("tr_fixed", "case_traced", NOW, {"trace_id": "tr_fixed", "steps": []})

        self.assertEqual(self.store.recall_trace("case_traced", NOW + timedelta(days=1))["trace_id"], "tr_fixed")

        with sqlite3.connect(self.path) as conn:
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("UPDATE recall_traces SET payload = '{}' WHERE trace_id = 'tr_fixed'")
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("DELETE FROM recall_traces WHERE trace_id = 'tr_fixed'")


if __name__ == "__main__":
    unittest.main()
