"""Evals: newest-first history, a streamed run with progress, one run per agent, the series.

Every test goes over the real app, so the scopes, the 409 and the SSE framing are the ones
a console meets.
"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from prior.api.app import create_app
from prior.api.routes import evals as evals_routes
from prior.core.models import Attribution, EvalSummary
from prior.services.evals import ARMS, BASELINE, TREATMENT, walk_forward
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, outcome, utc

NOW = utc(2026, 12, 1, 12)
LATER = NOW + timedelta(hours=1)
SCOPES = ("record", "recall", "read", "admin")


def _report(report_id: str, known_at, *, delta: float = 0.5) -> EvalSummary:
    return EvalSummary(
        id=report_id,
        dataset=AGENT,
        mode="walk_forward",
        cases=4,
        deltas={
            f"{TREATMENT} - {BASELINE}": {
                "mean_excess_pct": delta,
                "ci_low": delta - 0.1,
                "ci_high": delta + 0.1,
            }
        },
        known_at=known_at,
        synthetic=True,
    )


def _events(text: str) -> list[tuple[str, dict]]:
    parsed: list[tuple[str, dict]] = []
    for block in text.split("\n\n"):
        lines = [line for line in block.strip().splitlines() if line]
        if not lines:
            continue
        name = next(line.split(": ", 1)[1] for line in lines if line.startswith("event: "))
        data = json.loads(next(line.split(": ", 1)[1] for line in lines if line.startswith("data: ")))
        parsed.append((name, data))
    return parsed


class EvalsApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))
        _, self.admin_secret = self.store.issue_key(
            name="evals admin",
            env="test",
            scopes=SCOPES,
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        _, self.read_secret = self.store.issue_key(
            name="evals reader",
            env="test",
            scopes=("read",),
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        self.client = TestClient(create_app(self.store))
        self._seed()

    def tearDown(self) -> None:
        self.client.close()
        self.store.close()

    @property
    def admin(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.admin_secret}"}

    @property
    def reader(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.read_secret}"}

    def _seed(self) -> None:
        facts = {"price_usd": 1, "sol_price_usd": 100, "liquidity_usd": 20000}
        for index, day in enumerate((0, 0, 1, 2)):
            when = NOW - timedelta(days=day, minutes=index)
            recorded = self.store.record_case(case(f"case_{index}", when, facts=dict(facts)))
            self.store.record_outcome(
                outcome(recorded.id, when + timedelta(minutes=30), label="win").model_copy(
                    update={
                        "pnl_usd": 10.0,
                        "attribution": Attribution(
                            benchmark="SOL",
                            benchmark_return_pct=5.0,
                            excess_return_pct=5.0,
                            decision_return_pct=10.0,
                        ),
                    }
                )
            )

    def test_run_without_decided_cases_is_409(self) -> None:
        _, secret = self.store.issue_key(
            name="empty admin",
            env="test",
            scopes=SCOPES,
            agent_id="ag_empty",
            synthetic=True,
            now=NOW,
        )
        response = self.client.post(
            "/v1/evals/run",
            headers={"Authorization": f"Bearer {secret}"},
            json={"mode": "walk_forward"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["type"], "conflict")
        self.assertIn("no decided cases", response.json()["error"]["message"])

    def test_eval_list_newest_first(self) -> None:
        for report_id, known_at in (
            ("eval_old", NOW - timedelta(days=2)),
            ("eval_mid", NOW - timedelta(days=1)),
            ("eval_new", LATER),
        ):
            self.store.save_eval(_report(report_id, known_at))

        response = self.client.get("/v1/evals", headers=self.reader)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual([item["id"] for item in body["items"]], ["eval_new", "eval_mid", "eval_old"])
        self.assertEqual(
            set(body["items"][0]),
            {
                "id",
                "dataset",
                "mode",
                "known_at",
                "cases",
                "prior_minus_no_memory_pct",
                "ci_low",
                "ci_high",
            },
        )
        self.assertEqual(body["items"][0]["prior_minus_no_memory_pct"], 0.5)
        self.assertEqual(body["items"][0]["cases"], 4)
        self.assertIsNone(body["next_cursor"])

        paged = self.client.get("/v1/evals?limit=1", headers=self.reader).json()
        self.assertEqual([item["id"] for item in paged["items"]], ["eval_new"])
        self.assertEqual(paged["next_cursor"], "eval_new")
        rest = self.client.get(f"/v1/evals?limit=1&cursor={paged['next_cursor']}", headers=self.reader).json()
        self.assertEqual([item["id"] for item in rest["items"]], ["eval_mid"])

        self.store.save_eval(EvalSummary(id="eval_legacy", known_at=NOW - timedelta(days=3), synthetic=True))
        payloads = {
            row["id"]: json.loads(row["payload"])
            for row in self.store._conn.execute("SELECT id, payload FROM eval_reports").fetchall()
        }
        self.assertNotIn("series", payloads["eval_old"])
        self.assertNotIn("series", payloads["eval_legacy"])
        self.assertNotIn("cases", payloads["eval_legacy"])

    def test_run_streams_progress_then_done(self) -> None:
        response = self.client.post(
            "/v1/evals/run",
            headers={**self.admin, "Accept": "text/event-stream"},
            json={"mode": "walk_forward"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        events = _events(response.text)
        self.assertEqual(events[0][0], "progress")
        self.assertEqual(events[-1][0], "done")
        names = [name for name, _ in events]
        self.assertEqual(set(names), {"progress", "done"})
        done = events[-1][1]
        self.assertTrue(done["id"].startswith("eval_"))
        self.assertTrue(done["known_at"].endswith("Z"))
        progress = [payload for name, payload in events if name == "progress"]
        self.assertEqual([payload["done"] for payload in progress], sorted(payload["done"] for payload in progress))
        self.assertEqual(progress[-1]["total"], 4 * 5)
        self.assertEqual(progress[-1]["done"], progress[-1]["total"])

        report = self.client.get(f"/v1/evals/{done['id']}", headers=self.reader)
        self.assertEqual(report.status_code, 200)
        body = report.json()
        self.assertEqual(body["id"], done["id"])
        self.assertEqual(body["cases"], 4)
        self.assertTrue(body["series"])
        self.assertEqual({row["arm"] for row in body["series"]}, set(ARMS))

    def test_second_run_conflicts_409(self) -> None:
        gate = threading.Event()
        real = evals_routes.walk_forward

        def slow(*args, **kwargs):
            gate.wait(10)
            return real(*args, **kwargs)

        with mock.patch.object(evals_routes, "walk_forward", slow):
            first = self.client.post("/v1/evals/run", headers=self.admin, json={"mode": "walk_forward"})
            self.assertEqual(first.status_code, 202)
            running = first.json()
            self.assertEqual(running["status"], "running")
            second = self.client.post("/v1/evals/run", headers=self.admin, json={"mode": "walk_forward"})
            self.assertEqual(second.status_code, 409)
            self.assertEqual(second.json()["error"]["type"], "conflict")

            in_flight = self.client.get(f"/v1/evals/{running['id']}", headers=self.reader)
            self.assertEqual(in_flight.status_code, 202)
            self.assertEqual(in_flight.json()["status"], "running")

            gate.set()
            deadline = time.time() + 10
            settled = in_flight
            while time.time() < deadline:
                settled = self.client.get(f"/v1/evals/{running['id']}", headers=self.reader)
                if settled.status_code == 200:
                    break
                time.sleep(0.02)
        self.assertEqual(settled.status_code, 200)
        self.assertEqual(settled.json()["id"], running["id"])
        self.assertEqual(self.client.get("/v1/evals/nope", headers=self.reader).status_code, 404)

    def test_series_last_value_equals_total_excess(self) -> None:
        report = walk_forward(self.store, now=NOW, agent_id=AGENT)
        self.assertEqual(report.cases, 4)
        series = list(report.series or ())
        self.assertTrue(series)
        days = sorted({row.day for row in series})
        self.assertEqual(len(days), 3)
        for arm in ARMS:
            rows = [row for row in series if row.arm == arm]
            self.assertEqual([row.day for row in rows], days)
        prior_rows = [row for row in series if row.arm == TREATMENT]
        arms = {arm.name: arm.metrics for arm in report.arms}
        self.assertEqual(prior_rows[-1].cumulative_excess_pct, arms[TREATMENT]["total_excess_pct"])

    def test_published_comparison_is_the_calling_agents_only(self) -> None:
        from evals.report import public_report, read

        frozen = read(Path(__file__).resolve().parents[2] / "evals" / "report.json")
        spot = next(agent for agent in frozen.agents if agent.agent_id == "ag_replay_spot")
        self.store.publish_eval("ag_replay_spot", public_report(frozen, "ag_replay_spot"), frozen.as_of)
        _, secret = self.store.issue_key(
            name="spot reader",
            env="test",
            scopes=("read",),
            agent_id="ag_replay_spot",
            synthetic=True,
            now=NOW,
        )
        body = self.client.get("/v1/evals/published", headers={"Authorization": f"Bearer {secret}"}).json()
        self.assertEqual([arm["name"] for arm in body["arms"]], ["no_memory", "raw_notes", "rules_no_checkback", "prior", "shuffled"])
        self.assertEqual([arm["name"] for arm in body["holdout"]], ["no_memory", "raw_notes", "rules_no_checkback", "prior", "shuffled"])
        prior = next(arm for arm in body["holdout"] if arm["name"] == "prior")
        self.assertEqual(prior["metrics"]["prior_minus_no_memory_pct"], spot.window("held-out weeks").delta)
        self.assertEqual(prior["metrics"]["ci_low"], spot.window("held-out weeks").ci_low)
        self.assertEqual(prior["metrics"]["ci_high"], spot.window("held-out weeks").ci_high)
        self.assertEqual(prior["metrics"]["rugs_avoided"], 0)
        self.assertEqual(prior["metrics"]["runners_missed"], 0)
        self.assertIn("does not separate", body["note"])
        self.assertFalse(body["separates_arms"])
        other = self.client.get("/v1/evals/published", headers=self.reader)
        self.assertEqual(other.status_code, 404)
        early = self.client.get(
            "/v1/evals/published?as_of=2020-01-01T00:00:00Z",
            headers={"Authorization": f"Bearer {secret}"},
        )
        self.assertEqual(early.status_code, 404)

    def test_run_needs_admin(self) -> None:
        denied = self.client.post("/v1/evals/run", headers=self.reader, json={"mode": "walk_forward"})
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["error"]["type"], "forbidden_scope")
        self.assertEqual(self.client.get("/v1/evals", headers=self.reader).status_code, 200)
        wrong = self.client.post("/v1/evals/run", headers=self.admin, json={"mode": "holdout"})
        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(wrong.json()["error"]["field"], "mode")


if __name__ == "__main__":
    unittest.main()
