"""Subject rows: the wallet address, excess vs SOL, and the last trade. Fixtures are synthetic."""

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
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from prior.api.app import create_app
from prior.core.models import Attribution, Subject
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, SYMBOL, case, outcome, utc

NOW = utc(2026, 12, 1, 12)
SCOPES = ("record", "recall", "read")
ADDRESS = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"


class OldSubject(BaseModel):
    """The subject shape before `address`, strict the way every stored payload is read."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    external_id: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    known_at: AwareDatetime
    created_at: AwareDatetime
    synthetic: bool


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


def _call(base: str, path: str, *, token: str | None = None) -> tuple[int, dict[str, Any]]:
    req = request.Request(base + path, method="GET")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with request.urlopen(req, timeout=15) as response:
            return response.status, json.loads(response.read() or b"null")
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


class SubjectsStatsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "prior.db"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.key, self.secret = self.store.issue_key(
            name="subjects",
            env="test",
            scopes=SCOPES,
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        self.base = _serve(self.store)

    def _subject(self, subject_id: str, *, address: str | None = None, when=None) -> None:
        when = NOW - timedelta(days=10) if when is None else when
        self.store.record_subject(
            Subject(
                id=subject_id,
                external_id="fixture-wallet",
                address=address,
                agent_id=AGENT,
                known_at=when,
                created_at=when,
                synthetic=True,
            )
        )

    def _case(self, case_id: str, when, *, action: str = "buy", subject_id: str = "sub_sol") -> None:
        self.store.record_case(case(case_id, when, action=action, subject_id=subject_id))

    def _settle(self, case_id: str, when, *, excess: float | None) -> None:
        settled = outcome(case_id, when, label="win")
        if excess is None:
            self.store.record_outcome(settled)
            return
        attribution = Attribution(benchmark="sol", benchmark_return_pct=1.0, excess_return_pct=excess)
        self.store.record_outcome(settled.model_copy(update={"attribution": attribution}))

    def _row(self, subject_id: str) -> dict[str, Any]:
        status, body = _call(self.base, f"/subjects/{subject_id}?as_of={_iso(NOW)}", token=self.secret)
        self.assertEqual(status, 200, body)
        return body

    def test_subject_excess_is_mean_of_settled(self) -> None:
        self._subject("sub_sol")
        self._case("case_a", NOW - timedelta(days=4))
        self._settle("case_a", NOW - timedelta(days=3), excess=6.0)
        self._case("case_b", NOW - timedelta(days=3))
        self._settle("case_b", NOW - timedelta(days=2), excess=-2.0)
        self._case("case_unsettled", NOW - timedelta(days=1))

        self.assertEqual(self._row("sub_sol")["stats"]["excess_vs_sol_pct"], 2.0)

        self._subject("sub_unpriced")
        self._case("case_quiet", NOW - timedelta(days=3), subject_id="sub_unpriced")
        self._settle("case_quiet", NOW - timedelta(days=2), excess=None)

        self.assertIsNone(self._row("sub_unpriced")["stats"]["excess_vs_sol_pct"])

    def test_last_trade_ignores_skips(self) -> None:
        self._subject("sub_sol")
        self._case("case_early", NOW - timedelta(days=3))
        self._case("case_late", NOW - timedelta(days=2))
        self._case("case_skip", NOW - timedelta(hours=1), action="skip")

        stats = self._row("sub_sol")["stats"]

        self.assertEqual(stats["last_trade_at"], _iso(NOW - timedelta(days=2)))
        self.assertEqual(
            stats["last_trade"],
            {"case_id": "case_late", "symbol": SYMBOL, "action": "buy"},
        )

        self._subject("sub_skips")
        self._case("case_only_skip", NOW - timedelta(days=1), action="skip", subject_id="sub_skips")

        quiet = self._row("sub_skips")["stats"]

        self.assertIsNone(quiet["last_trade_at"])
        self.assertIsNone(quiet["last_trade"])

    def test_address_round_trip(self) -> None:
        self._subject("sub_sol", address=ADDRESS)
        self._subject("sub_plain")

        self.assertEqual(self._row("sub_sol")["address"], ADDRESS)
        self.assertIsNone(self._row("sub_plain")["address"])

        status, body = _call(self.base, f"/subjects?as_of={_iso(NOW)}", token=self.secret)
        self.assertEqual(status, 200, body)
        self.assertEqual({row["id"]: row["address"] for row in body["items"]}, {"sub_sol": ADDRESS, "sub_plain": None})

        self.store.close()
        reopened = Store(self.path)
        self.addCleanup(reopened.close)
        kept = [subject for subject in reopened.subjects(NOW) if subject.id == "sub_sol"]

        self.assertEqual([subject.address for subject in kept], [ADDRESS])

    def test_subject_without_address_stores_no_address_key(self) -> None:
        self._subject("sub_plain")

        payload = self._payload("sub_plain")

        self.assertNotIn("address", payload)
        self.assertEqual(payload["id"], "sub_plain")

    def test_stored_subject_still_validates_against_the_strict_old_model(self) -> None:
        self._subject("sub_plain")

        OldSubject.model_validate_json(json.dumps(self._payload("sub_plain")))

    def _payload(self, subject_id: str) -> dict[str, Any]:
        with sqlite3.connect(self.path) as conn:
            row = conn.execute("SELECT payload FROM subjects WHERE id = ?", (subject_id,)).fetchone()
        self.assertIsNotNone(row)
        return json.loads(row[0])
