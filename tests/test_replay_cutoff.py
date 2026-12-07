"""Replay against the recall a decision was recorded with. Fixtures are synthetic."""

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
from prior.core.models import Recalled, RetrievedItem
from prior import Prior
from prior.sdk import Prior as SdkPrior
from prior.sdk.errors import PriorError, PriorValidationError
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, MINT, SYMBOL, case, rule, utc

T0 = utc(2026, 12, 1, 12, 0, 0)
TOKEN = {"mint": MINT, "symbol": SYMBOL, "venue": "fixture"}
CONCENTRATED = {"price_usd": 0.0412, "sol_price_usd": 238.1, "top10_holders_pct": 80.0}


class SdkCutoffTests(unittest.TestCase):
    """The public client: recall, then record with that recall, then replay, no timestamps given."""

    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "prior.db"
        self.prior = SdkPrior.local(self.path, agent_id=AGENT, strict=True)

    def tearDown(self) -> None:
        self.prior.close()
        self.dir.cleanup()

    def test_no_timestamps_replay_against_the_recall_cutoff(self) -> None:
        mem = self.prior.recall(instrument=TOKEN, facts=CONCENTRATED)
        recorded = self.prior.record("buy", instrument=TOKEN, facts=CONCENTRATED, recall=mem, synthetic=True)

        self.assertTrue(recorded.accepted, recorded.error)
        self.assertEqual(recorded.decided_at, recorded.recalled["cutoff"])
        self.assertEqual(recorded.snapshot["seen_at"], recorded.recalled["cutoff"])

        audit = self.prior.replay(recorded.id)

        self.assertTrue(audit.passed, audit.violations)
        self.assertEqual(audit.violations, [])
        self.assertTrue(audit.replay_match)
        self.assertEqual([obj["id"] for obj in audit.objects], [recorded.id])
        self.assertLessEqual(audit.max_known_at, audit.cutoff)

    def test_a_similar_case_is_stored_and_replayed(self) -> None:
        earlier = self.prior.record(
            "buy", instrument=TOKEN, facts=CONCENTRATED, seen_at=T0 - timedelta(days=1), synthetic=True
        )
        self.assertTrue(earlier.accepted, earlier.error)

        mem = self.prior.recall(instrument=TOKEN, facts=CONCENTRATED)
        recorded = self.prior.record("skip", instrument=TOKEN, facts=CONCENTRATED, recall=mem, synthetic=True)

        self.assertTrue(recorded.accepted, recorded.error)
        cases = [item["id"] for item in recorded.recalled["retrieved"] if item["type"] == "case"]
        self.assertEqual(cases, [earlier.id])

        audit = self.prior.replay(recorded.id)

        self.assertTrue(audit.passed, audit.violations)
        self.assertIn(earlier.id, [obj["id"] for obj in audit.objects])
        self.assertEqual([obj["type"] for obj in audit.objects if obj["id"] == earlier.id], ["case"])
        self.assertEqual(audit.objects_touched, len(audit.objects))

    def test_a_decided_at_off_the_cutoff_is_rejected(self) -> None:
        mem = self.prior.recall(instrument=TOKEN, facts=CONCENTRATED)
        with self.assertRaises(PriorError) as caught:
            self.prior.record(
                "buy",
                instrument=TOKEN,
                facts=CONCENTRATED,
                recall=mem,
                decided_at=mem.cutoff + timedelta(hours=1),
                synthetic=True,
            )
        self.assertIn("decided_at must equal the recall cutoff", str(caught.exception))

        lenient = SdkPrior.local(self.path, agent_id=AGENT, strict=False)
        refused = lenient.record(
            "buy",
            instrument=TOKEN,
            facts=CONCENTRATED,
            recall=mem,
            decided_at=mem.cutoff + timedelta(hours=1),
            synthetic=True,
        )
        lenient.close()
        self.assertFalse(refused.accepted)
        self.assertFalse(refused.spilled)
        self.assertIn("decided_at must equal the recall cutoff", refused.error)

    def test_a_recorded_at_after_the_decision_keeps_timestamps_honest(self) -> None:
        mem = self.prior.recall(instrument=TOKEN, facts=CONCENTRATED)
        recorded = self.prior.record(
            "buy",
            instrument=TOKEN,
            facts=CONCENTRATED,
            recall=mem,
            recorded_at=mem.cutoff + timedelta(seconds=30),
            synthetic=True,
        )
        self.assertEqual(recorded.snapshot["seen_at"], recorded.recalled["cutoff"])
        self.assertTrue(self.prior.replay(recorded.id).passed)


class StoredHandleTests(unittest.TestCase):
    """Handles are resolved at replay time. The stored case is never rewritten."""

    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.prior = Prior.local(Path(self.dir.name) / "prior.db", agent_id=AGENT, strict=True)
        self.evidence = self.prior.record(
            "buy", instrument=TOKEN, facts={}, seen_at=T0 - timedelta(days=2), synthetic=True
        )
        self.prior.record_rule(rule("rv_handled", T0 - timedelta(days=1), (self.evidence.id,)))

    def tearDown(self) -> None:
        self.prior.close()
        self.dir.cleanup()

    def test_a_stored_handle_replays_against_the_version_it_names(self) -> None:
        known = T0 - timedelta(days=1)
        handle = "R-1"
        stored = Recalled(
            trace_id="tr_legacy",
            cutoff=T0,
            retrieved=(RetrievedItem(type="rule", id=handle, known_at=known, matched=True),),
            max_known_at=known,
        )
        recorded = self.prior.record(case("case_legacy", T0, facts=CONCENTRATED, recalled=stored))

        audit = self.prior.replay(recorded.id)

        self.assertTrue(audit.passed, audit.violations)
        self.assertIn("legacy handle R-1 resolved to rv_handled", audit.notes)
        self.assertIn("rv_handled", [item.id for item in audit.objects])
        kept = self.prior._store.decision_record(recorded.id).recalled.retrieved
        self.assertEqual([item.id for item in kept], [handle])

    def test_an_unknown_handle_fails_the_replay(self) -> None:
        stored = Recalled(
            trace_id="tr_unknown",
            cutoff=T0,
            retrieved=(
                RetrievedItem(type="rule", id="R-404", known_at=T0 - timedelta(days=1), matched=True),
            ),
        )
        recorded = self.prior.record(case("case_unknown", T0, facts=CONCENTRATED, recalled=stored))

        audit = self.prior.replay(recorded.id)

        self.assertFalse(audit.passed)
        self.assertIn("stored retrieval rule R-404 is not in storage", audit.violations)


class FutureKnowledgeTests(unittest.TestCase):
    """What arrived after the cutoff is excluded from the rebuild and counted, not failed."""

    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.prior = Prior.local(Path(self.dir.name) / "prior.db", agent_id=AGENT, strict=True)
        self.evidence = self.prior.record(
            "buy", instrument=TOKEN, facts={}, seen_at=T0 - timedelta(days=2), synthetic=True
        )
        self.recorded = self.prior.record(
            "buy",
            instrument=TOKEN,
            facts=CONCENTRATED,
            seen_at=T0 - timedelta(days=1),
            decided_at=T0 - timedelta(days=1),
            synthetic=True,
        )

    def tearDown(self) -> None:
        self.prior.close()
        self.dir.cleanup()

    def test_a_rule_known_after_the_cutoff_is_excluded_and_counted(self) -> None:
        self.prior.record_rule(
            rule("rv_late", T0 + timedelta(days=3), (self.evidence.id,), handle="R-9")
        )

        audit = self.prior.replay(self.recorded.id)

        self.assertTrue(audit.passed, audit.violations)
        self.assertEqual(audit.excluded_as_future.get("rule_versions"), 1)
        self.assertNotIn("rv_late", [item.id for item in audit.objects])

    def test_an_outcome_known_after_the_cutoff_is_excluded_and_counted(self) -> None:
        from tests.prior_factory import outcome

        self.prior.record_outcome(outcome(self.recorded.id, T0 + timedelta(hours=1)))

        audit = self.prior.replay(self.recorded.id)

        self.assertTrue(audit.passed, audit.violations)
        self.assertEqual(audit.excluded_as_future.get("outcomes"), 1)


class RestCutoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "prior.db")
        _key, self.secret = self.store.issue_key(
            name="replay-cutoff",
            env="test",
            scopes=("record", "recall", "read"),
            agent_id=AGENT,
            synthetic=True,
            now=T0,
        )
        self.base = _serve(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self.dir.cleanup()

    def test_a_recalled_block_supplies_the_decision_time(self) -> None:
        body = _body()
        del body["decided_at"]

        status, created = self._post(body)

        self.assertEqual(status, 201, created)
        self.assertEqual(created["recalled"]["cutoff"], _iso(T0))
        self.assertEqual(created["decided_at"], _iso(T0))

    def test_a_decided_at_off_the_recall_cutoff_is_a_400(self) -> None:
        body = _body()
        body["decided_at"] = _iso(T0 + timedelta(hours=1))

        status, refused = self._post(body)

        self.assertEqual(status, 400, refused)
        self.assertEqual(refused["error"]["type"], "invalid_request")
        self.assertEqual(refused["error"]["field"], "decided_at")

    def test_a_missing_decided_at_without_a_recall_is_a_400(self) -> None:
        body = _body()
        del body["decided_at"]
        del body["recalled"]

        status, refused = self._post(body)

        self.assertEqual(status, 400, refused)
        self.assertEqual(refused["error"]["field"], "decided_at")

    def _post(self, payload: dict[str, Any]) -> tuple[int, dict]:
        req = request.Request(
            self.base + "/v1/cases",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Authorization": f"Bearer {self.secret}", "Content-Type": "application/json"},
        )
        try:
            with request.urlopen(req, timeout=10) as response:
                return response.status, json.loads(response.read())
        except error.HTTPError as exc:
            return exc.code, json.loads(exc.read())


def _iso(when) -> str:
    return when.isoformat().replace("+00:00", "Z")


def _body() -> dict[str, Any]:
    stored = case("case_rest_cutoff", T0, facts=CONCENTRATED)
    payload = stored.model_dump(mode="json")
    payload["recalled"] = {
        "trace_id": "tr_rest",
        "cutoff": _iso(T0),
        "retrieved": [],
        "max_known_at": None,
    }
    return payload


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
