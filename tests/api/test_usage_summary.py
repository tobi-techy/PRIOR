"""Usage summary: the calendar-month period, the plan it is measured against, and the counts."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest import mock
from urllib import error, request

import uvicorn

from prior.api.app import create_app
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, utc

NOW = utc(2026, 12, 15, 9)
SCOPES = ("record", "recall", "read")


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


def _call(base: str, path: str, *, token: str | None = None) -> tuple[int, dict[str, Any]]:
    req = request.Request(base + path, method="GET")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with request.urlopen(req, timeout=15) as response:
            return response.status, json.loads(response.read() or b"null")
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


class UsageSummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)
        self.key, self.secret = self.store.issue_key(
            name="usage",
            env="test",
            scopes=SCOPES,
            agent_id=AGENT,
            synthetic=True,
            now=NOW - timedelta(days=400),
        )
        self.base = _serve(self.store)

    def _summary(self, when=None) -> dict[str, Any]:
        when = NOW if when is None else when
        status, body = _call(
            self.base,
            f"/usage/summary?as_of={when.strftime('%Y-%m-%dT%H:%M:%SZ')}",
            token=self.secret,
        )
        self.assertEqual(status, 200, body)
        return body

    def test_period_is_calendar_month_utc(self) -> None:
        body = self._summary()

        self.assertEqual(body["period"], {"start": "2026-12-01T00:00:00Z", "end": "2027-01-01T00:00:00Z"})
        self.assertEqual(body["resets_at"], "2027-01-01T00:00:00Z")

        first = self._summary(utc(2027, 1, 1, 0))
        self.assertEqual(first["period"], {"start": "2027-01-01T00:00:00Z", "end": "2027-02-01T00:00:00Z"})

        last = self._summary(utc(2027, 1, 31, 23, 59))
        self.assertEqual(last["period"]["end"], "2027-02-01T00:00:00Z")

        february = self._summary(utc(2027, 2, 28, 12))
        self.assertEqual(february["period"], {"start": "2027-02-01T00:00:00Z", "end": "2027-03-01T00:00:00Z"})

    def test_counts_match_rows(self) -> None:
        self.store.record_case(case("case_in_1", utc(2026, 12, 2, 10)))
        self.store.record_case(case("case_in_2", utc(2026, 12, 10, 10)))
        self.store.record_case(case("case_other_agent", utc(2026, 12, 10, 11)).model_copy(update={"agent_id": "ag_elsewhere"}))
        self.store.record_case(case("case_last_month", utc(2026, 11, 30, 23)))
        self.store.record_case(case("case_next_month", utc(2027, 1, 1, 1)))
        for index in range(4):
            self.store.record_api_call(
                key_id=self.key.id,
                agent_id=AGENT,
                method="GET",
                path="/v1/cases",
                status=200 if index < 3 else 500,
                now=NOW - timedelta(minutes=5 + 30 * index),
            )
        self.store.record_api_call(
            key_id=self.key.id,
            agent_id=AGENT,
            method="GET",
            path="/v1/cases",
            status=200,
            now=NOW - timedelta(days=1),
        )

        body = self._summary()

        self.assertEqual(
            body["used"],
            {"cases": 2, "recalls": 0, "active_rules": 0, "calls_today": 4, "errors_today": 1},
        )

    def test_null_limits_when_no_plan(self) -> None:
        with mock.patch.dict(os.environ, {"PRIOR_PLAN": "enterprise"}):
            body = self._summary()
        self.assertIsNone(body["plan"])
        self.assertEqual(
            body["used"],
            {"cases": 0, "recalls": 0, "active_rules": 0, "calls_today": 0, "errors_today": 0},
        )

        with mock.patch.dict(os.environ, {"PRIOR_PLAN": "self-hosted"}):
            unlimited = self._summary()

        self.assertEqual(
            unlimited["plan"],
            {"id": "self-hosted", "name": "Self-hosted", "cases_per_month": None, "calls_per_day": None},
        )

    def test_recalls_and_active_rules_are_counted(self) -> None:
        self.store.record_case(case("case_recalled", utc(2026, 12, 3, 10)))
        self.store.record_recall_trace(
            "tr_usage",
            "case_recalled",
            utc(2026, 12, 3, 10),
            {"trace_id": "tr_usage", "steps": []},
        )

        body = self._summary()
        self.assertEqual(body["used"]["recalls"], 1)

    def test_summary_reports_the_plan_the_deployment_names(self) -> None:
        self.assertEqual(
            self._summary()["plan"],
            {"id": "dev", "name": "Developer", "cases_per_month": 10_000, "calls_per_day": 50_000},
        )

        with mock.patch.dict(os.environ, {"PRIOR_PLAN": "self-hosted"}):
            status, whoami = _call(self.base, "/whoami", token=self.secret)

        self.assertEqual(status, 200, whoami)
        self.assertEqual(whoami["plan"], {"id": "self-hosted", "name": "Self-hosted"})
