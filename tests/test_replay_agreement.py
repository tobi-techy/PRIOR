"""CLI, SDK and the case read agree on one stored audit. Fixtures are synthetic."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from prior import Prior as StoreFacade
from prior.api.routes.cases import get_case
from prior.api.routes.common import Context
from prior.sdk import Prior
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, rule, utc

ROOT = Path(__file__).resolve().parents[1]
T0 = utc(2026, 11, 12, 15, 0, 0)


def _verdict(payload: dict) -> dict:
    return {
        "passed": payload["passed"],
        "cutoff": payload["cutoff"],
        "visible": sorted(item["id"] for item in payload.get("visible", [])),
        "excluded": sorted(item["id"] for item in payload.get("excluded", [])),
    }


class ReplayAgreementTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "prior.db"
        self.store_facade = StoreFacade.local(self.path, agent_id=AGENT)
        self.sdk = Prior.local(self.path, agent_id=AGENT, strict=True, retry_interval_s=None)
        self.addCleanup(self.sdk.close)
        self.addCleanup(self.store_facade.close)
        self.addCleanup(self.dir.cleanup)

    def test_a_future_rule_is_excluded_and_the_three_agree(self) -> None:
        self.store_facade.record(case("case_ev", T0 - timedelta(days=2)))
        self.store_facade.record_rule(rule("rv_now", T0 - timedelta(days=1), ("case_ev",), handle="R-now"))
        recorded = self.store_facade.record(case("case_dec", T0, facts={"top10_holders_pct": 80}))
        self.store_facade.record_rule(rule("rv_later", T0 + timedelta(days=3), ("case_ev",), handle="R-later"))

        sdk_audit = self.sdk.replay(recorded.id)
        sdk = _verdict(sdk_audit.model_dump(mode="json"))

        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        result = subprocess.run(
            [sys.executable, "-m", "prior", "replay", recorded.id, "--audit", "--json", "--db", str(self.path), "--agent", AGENT],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        cli = _verdict(json.loads(result.stdout))

        store = Store(self.path)
        self.addCleanup(store.close)
        key, _ = store.issue_key(
            name="agreement",
            env="test",
            scopes=("read",),
            agent_id=AGENT,
            synthetic=True,
            now=T0,
        )
        response = get_case(Context(store=store, key=key, body={}, query={}, started=0.0), recorded.id)
        body = json.loads(response.body)
        self.assertIsNotNone(body["replay"])
        console = _verdict(body["replay"])

        self.assertTrue(sdk["passed"])
        self.assertEqual(sdk["visible"], ["rv_now"])
        self.assertIn("rv_later", sdk["excluded"])
        self.assertNotIn("rv_later", sdk["visible"])
        self.assertEqual(cli, sdk)
        self.assertEqual(console, sdk)
        self.assertEqual(body["audit"]["state"], "passed")
        self.assertTrue(body["audit"]["passed"])
