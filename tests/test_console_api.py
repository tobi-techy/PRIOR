"""Console API: auth, as_of slices, filters, SSE and CORS over the Prior store."""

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
from prior.services.consolidate import MIN_EVIDENCE
from prior.core.models import CheckBackReading, EvalSummary, Heartbeat, RuleVersion
from prior.store.sqlite import Store
from prior.services.runner import run_due
from tests.prior_factory import AGENT, case, claimed, outcome, rule, subject, utc

NOW = utc(2026, 12, 1, 12)
SCOPES = ("record", "recall", "read", "admin")


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def _raw(base: str, path: str, *, token: str, body: dict[str, Any]) -> tuple[str, str, str]:
    req = request.Request(base + path, data=json.dumps(body).encode(), method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    with request.urlopen(req, timeout=15) as response:
        return response.headers.get("Content-Type", ""), response.read().decode(), response.headers.get("X-Prior-Trace-Id", "")


def _stream_steps(text: str) -> list[dict[str, Any]]:
    events = []
    for line in text.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[len("data: "):]))
    return events


class UnresolvedResolution:
    resolved = False
    outcome = None
    resolve_at = None
    source = "fixture-resolution"

    def fetch_resolution(self, *, market_id: str) -> "UnresolvedResolution":
        return self


class ConsoleApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)
        self.key, self.secret = self.store.issue_key(
            name="admin",
            env="test",
            scopes=SCOPES,
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        self.read_key, self.read_secret = self.store.issue_key(
            name="read",
            env="test",
            scopes=("read",),
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        self.recall_key, self.recall_secret = self.store.issue_key(
            name="recall",
            env="test",
            scopes=("recall",),
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        self.base = _serve(self.store)

    def _prediction(self, case_id: str, when: datetime) -> None:
        built = case(case_id, when, action="skip")
        self.store.record_case(
            built.model_copy(
                update={
                    "kind": "prediction",
                    "instrument": built.instrument.model_copy(update={"market_id": f"mkt_{case_id}"}),
                }
            )
        )

    def _read(self, case_id: str, when: datetime, *, error: str | None, attempts: int = 1) -> None:
        for checkback in self.store.case_checkbacks(case_id):
            self.store.append_checkback_reading(
                CheckBackReading(
                    id=f"cbr_{checkback.id}",
                    checkback_id=checkback.id,
                    case_id=checkback.case_id,
                    horizon=checkback.horizon,
                    due_at=checkback.due_at,
                    status="settled" if error is None else "failed",
                    known_at=when,
                    attempts=attempts,
                    error=error,
                    next_retry_at=None if error is None else when + timedelta(hours=1),
                    synthetic=True,
                )
            )

    def test_a_deferred_check_back_is_not_counted_as_a_failure(self) -> None:
        for index in range(16):
            self._prediction(f"case_pending_{index:02d}", NOW - timedelta(days=2))

        result = run_due(self.store, now=NOW, resolution=UnresolvedResolution())
        self.assertEqual(result.report(), "ran\t16\nsettled\t0\ndeferred\t16\nfailed\t0\nexpired\t0\nskipped\t0")

        status, body = _call(self.base, f"/overview?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(status, 200)
        self.assertEqual(body["memory_health"]["deferred_checkbacks"], 16)
        self.assertEqual(body["memory_health"]["late_checkbacks"], 0)
        self.assertEqual(
            [item for item in body["needs_input"] if "check-back" in item],
            ["0 check-backs failed, 16 deferred."],
        )

    def test_a_broken_read_and_a_closed_window_still_count_as_failed(self) -> None:
        self._prediction("case_deferred", NOW - timedelta(days=2))
        self._read("case_deferred", NOW - timedelta(hours=1), error="market is not resolved")
        self._prediction("case_broke", NOW - timedelta(days=2))
        self._read("case_broke", NOW - timedelta(hours=1), error="upstream 400: rate limited")
        self._prediction("case_closed", NOW - timedelta(days=2))
        self._read("case_closed", NOW - timedelta(hours=1), error="resolution window ended", attempts=3)

        status, body = _call(self.base, f"/overview?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(status, 200)
        self.assertEqual(body["memory_health"]["deferred_checkbacks"], 1)
        self.assertEqual(body["memory_health"]["late_checkbacks"], 2)
        self.assertEqual(
            [item for item in body["needs_input"] if "check-back" in item],
            ["2 check-backs failed, 1 deferred."],
        )

    def _seed(self) -> dict[str, Any]:
        self.store.record_subject(subject("sub_1", NOW - timedelta(days=10)))
        self.store.record_case(
            case(
                "case_a",
                NOW - timedelta(days=3),
                facts={"top10_holders_pct": 70},
                recalled=claimed("rule_1", NOW - timedelta(days=3)),
                action="skip",
            )
        )
        self.store.record_outcome(
            outcome("case_a", NOW - timedelta(days=2, hours=23), label="dump_avoided").model_copy(
                update={"pnl_usd": -50.0, "counterfactual_pnl_usd": -40.0}
            )
        )
        self.store.record_case(case("case_b", NOW - timedelta(days=1), subject_id="sub_1", action="buy"))
        self.store.record_case(
            case(
                "case_c",
                NOW - timedelta(hours=12),
                facts={"top10_holders_pct": 65},
                recalled=claimed("rule_1", NOW - timedelta(hours=12)),
                action="buy",
            )
        )
        self.store.record_outcome(
            outcome("case_c", NOW - timedelta(hours=6), label="runner_missed").model_copy(
                update={"pnl_usd": 30.0, "counterfactual_pnl_usd": 30.0}
            )
        )
        self.store.record_case(
            case("case_d", NOW - timedelta(hours=4), facts={"top10_holders_pct": 80}, action="skip")
        )
        self.store.record_case(
            case(
                "case_future",
                NOW + timedelta(days=2),
                facts={"top10_holders_pct": 75},
                recalled=claimed("rule_1", NOW + timedelta(days=2)),
                action="skip",
            )
        )
        self.store.save_eval(
            EvalSummary(
                id="eval_1",
                dataset=AGENT,
                mode="walk_forward",
                known_at=NOW - timedelta(hours=2),
                trace_id="tr_eval",
                synthetic=True,
            )
        )
        old = self.store.record_rule(rule("rule_1", NOW - timedelta(days=2), ("case_a",), handle="R-1"))
        proposed = old.model_copy(
            update={
                "id": "rv_prop",
                "version": 2,
                "status": "proposed",
                "known_at": NOW - timedelta(days=1),
                "valid_from": NOW - timedelta(days=1),
                "evidence": ("case_a",),
            }
        )
        proposed = RuleVersion.model_validate(proposed.model_dump())
        self.store.record_rule(proposed)
        subject_rule = self.store.record_rule(
            rule("rv_subject", NOW - timedelta(hours=12), ("case_b",), subject_id="sub_1", handle="R-S")
        )
        return {"old": old, "proposed": proposed, "subject": subject_rule}

    def test_health_reports_the_worker_cycle_and_what_it_left_behind(self) -> None:
        self.store.record_case(case("case_a", NOW - timedelta(days=3)))
        self.store.record_case(case("case_b", NOW - timedelta(days=3)))
        self.store.record_outcome(outcome("case_a", NOW - timedelta(days=2)))
        partial = outcome("case_b", NOW - timedelta(days=2)).model_copy(update={"status": "partially_settled"})
        self.store.record_outcome(partial)
        self.store.write_heartbeat(
            Heartbeat(last_checkback_at=datetime.now(timezone.utc), last_distill_at=NOW - timedelta(hours=1), due=4),
            now=NOW,
        )

        status, body = _call(self.base, "/health")

        self.assertEqual(status, 200)
        self.assertTrue(body["worker_alive"])
        self.assertIsNotNone(body["last_cycle_at"])
        self.assertEqual(body["cases_recorded"], 2)
        self.assertEqual(body["cases_settled"], 1)
        self.assertEqual(body["due"], 4)

    def test_a_worker_that_stopped_shows_as_not_alive(self) -> None:
        self.store.write_heartbeat(
            Heartbeat(last_checkback_at=datetime.now(timezone.utc) - timedelta(hours=1)),
            now=NOW,
        )

        status, body = _call(self.base, "/health")

        self.assertEqual(status, 200)
        self.assertFalse(body["worker_alive"])
        self.assertIsNotNone(body["last_cycle_at"])

    def test_the_newest_outcome_decides_whether_a_case_settled(self) -> None:
        self.store.record_case(case("case_a", NOW - timedelta(days=3)))
        self.store.record_outcome(outcome("case_a", NOW - timedelta(days=2), version=1))
        self.store.record_outcome(
            outcome("case_a", NOW - timedelta(days=1), version=2).model_copy(update={"status": "partially_settled"})
        )

        status, body = _call(self.base, "/health")

        self.assertEqual(status, 200)
        self.assertEqual(body["cases_recorded"], 1)
        self.assertEqual(body["cases_settled"], 0)

    def test_health_is_public_and_cors_preflight(self) -> None:
        status, body = _call(self.base, "/health")
        self.assertEqual(status, 200)
        self.assertEqual(
            set(body),
            {
                "status",
                "version",
                "as_of",
                "worker_alive",
                "last_cycle_at",
                "stale_after_seconds",
                "cases_recorded",
                "cases_settled",
                "last_checkback_at",
                "last_distill_at",
                "due",
                "deferred",
                "failed",
                "expired",
            },
        )
        self.assertIsNone(body["last_checkback_at"])
        self.assertIsNone(body["due"])
        self.assertIsNone(body["worker_alive"])
        self.assertIsNone(body["last_cycle_at"])
        self.assertEqual(body["cases_recorded"], 0)
        self.assertEqual(body["cases_settled"], 0)
        self.assertEqual(body["status"], "ok")

        status, body = _call(self.base, "/overview")
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["type"], "unauthorized")

        status, body = _call(self.base, "/overview", token=self.read_secret)
        self.assertEqual(status, 200)
        self.assertIn("metrics", body)

        option = request.Request(self.base + "/cases", method="OPTIONS")
        option.add_header("Origin", "http://localhost:3000")
        option.add_header("Access-Control-Request-Method", "POST")
        option.add_header("Access-Control-Request-Headers", "Authorization, Content-Type")
        with request.urlopen(option, timeout=15) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Access-Control-Allow-Origin"], "http://localhost:3000")
            self.assertIn("POST", response.headers["Access-Control-Allow-Methods"])

        get = request.Request(self.base + "/overview", headers={"Authorization": f"Bearer {self.read_secret}"})
        get.add_header("Origin", "http://localhost:3000")
        with request.urlopen(get, timeout=15) as response:
            self.assertEqual(response.headers["Access-Control-Allow-Origin"], "http://localhost:3000")

    def test_empty_store_returns_zeros_and_empty_lists(self) -> None:
        cut = _iso(NOW)
        status, overview = _call(self.base, f"/overview?as_of={cut}", token=self.read_secret)
        self.assertEqual(status, 200)
        for name in ("trades_taken", "trades_skipped", "win_rate", "losses_avoided_usd"):
            self.assertEqual(overview["metrics"][name], {"value": 0, "previous": 0, "delta": 0})
        self.assertEqual(overview["daily_saved"], [])
        self.assertEqual(overview["recent_decisions"], [])
        self.assertEqual(overview["changes"], [])
        self.assertEqual(overview["needs_input"], [])
        self.assertEqual(overview["memory_health"]["rules_active"], 0)
        self.assertEqual(overview["memory_health"]["rules_waiting"], 0)
        self.assertIsNone(overview["memory_health"]["last_rule_learned"])
        self.assertEqual(overview["memory_health"]["replay"], {"passed": 0, "total": 0})

        for path in (
            "/cases",
            "/rules",
            "/memory",
            "/subjects",
            "/adapters",
            "/checkbacks",
        ):
            status, body = _call(self.base, f"{path}?as_of={cut}", token=self.read_secret)
            self.assertEqual(status, 200, path)
            self.assertEqual(body["items"], [], path)
            self.assertIsNone(body["next_cursor"], path)

        status, keys = _call(self.base, f"/keys?as_of={cut}", token=self.read_secret)
        self.assertEqual(status, 200)
        self.assertEqual(
            [item["id"] for item in keys["items"]],
            [self.key.id, self.read_key.id, self.recall_key.id],
        )

        status, usage = _call(self.base, f"/usage?as_of={_iso(NOW - timedelta(days=1))}", token=self.read_secret)
        self.assertEqual(status, 200)
        self.assertEqual(usage["items"], [])

        status, body = _call(self.base, f"/evals/latest?as_of={cut}", token=self.read_secret)
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["type"], "not_found")

        status, body = _call(self.base, f"/memory/rule_missing?as_of={cut}", token=self.read_secret)
        self.assertEqual(status, 404)

    def test_overview_slices_and_needs_input(self) -> None:
        self._seed()
        status, body = _call(self.base, f"/overview?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(status, 200)
        self.assertEqual(body["metrics"]["trades_taken"], {"value": 2, "previous": 0, "delta": 2})
        self.assertEqual(body["metrics"]["trades_skipped"], {"value": 2, "previous": 0, "delta": 2})
        self.assertEqual(body["metrics"]["win_rate"]["value"], 0.0)
        self.assertEqual(body["metrics"]["losses_avoided_usd"]["value"], 40.0)
        self.assertEqual(body["daily_saved"], [{"day": (NOW - timedelta(days=2, hours=23)).date().isoformat(), "saved_usd": 40.0}])
        self.assertEqual(body["memory_health"]["rules_active"], 2)
        self.assertEqual(body["memory_health"]["rules_waiting"], 1)
        self.assertEqual(body["memory_health"]["last_rule_learned"], _iso(NOW - timedelta(hours=12)))
        self.assertTrue(any("await approval" in item for item in body["needs_input"]))
        self.assertEqual([item["id"] for item in body["recent_decisions"]][0], "case_d")
        self.assertNotIn("case_future", [item["id"] for item in body["recent_decisions"]])
        for item in body["recent_decisions"]:
            self.assertIn("trace_id", item)

        status, old = _call(self.base, f"/overview?as_of={_iso(NOW - timedelta(days=10))}", token=self.read_secret)
        self.assertEqual(old["metrics"]["trades_taken"], {"value": 0, "previous": 0, "delta": 0})
        self.assertEqual(old["recent_decisions"], [])
        self.assertEqual(old["memory_health"]["rules_active"], 0)

    def test_cases_filters_pagination_and_as_of(self) -> None:
        self._seed()
        status, body = _call(self.base, f"/cases?as_of={_iso(NOW)}&limit=2", token=self.read_secret)
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in body["items"]], ["case_d", "case_c"])
        self.assertEqual(body["total"], 4)
        self.assertNotEqual(body["next_cursor"], body["items"][-1]["id"])
        following = body["next_cursor"]
        status, more = _call(self.base, f"/cases?as_of={_iso(NOW)}&limit=2&cursor={following}", token=self.read_secret)
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in more["items"]], ["case_b", "case_a"])
        self.assertIsNone(more["next_cursor"])

        status, body = _call(self.base, f"/cases?as_of={_iso(NOW)}&cursor=c_missing", token=self.read_secret)
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["field"], "cursor")

        status, body = _call(self.base, f"/cases?as_of={_iso(NOW)}&kind=spot&action=skip", token=self.read_secret)
        self.assertEqual([item["id"] for item in body["items"]], ["case_d", "case_a"])
        status, body = _call(self.base, f"/cases?as_of={_iso(NOW)}&decision=buy", token=self.read_secret)
        self.assertEqual([item["id"] for item in body["items"]], ["case_c", "case_b"])
        status, body = _call(self.base, f"/cases?as_of={_iso(NOW)}&subject=sub_1", token=self.read_secret)
        self.assertEqual([item["id"] for item in body["items"]], ["case_b"])
        status, body = _call(self.base, f"/cases?as_of={_iso(NOW)}&symbol=FIXTURE&mint=fixture-mint", token=self.read_secret)
        self.assertEqual(len(body["items"]), 4)
        status, body = _call(self.base, f"/cases?as_of={_iso(NOW)}&outcome=dump_avoided", token=self.read_secret)
        self.assertEqual([item["id"] for item in body["items"]], ["case_a"])
        status, body = _call(self.base, f"/cases?as_of={_iso(NOW)}&label=runner_missed", token=self.read_secret)
        self.assertEqual([item["id"] for item in body["items"]], ["case_c"])
        status, body = _call(self.base, f"/cases?as_of={_iso(NOW)}&needs_review=true", token=self.read_secret)
        self.assertEqual({item["id"] for item in body["items"]}, {"case_b", "case_d"})
        status, body = _call(self.base, f"/cases?as_of={_iso(NOW)}&needs_review=maybe", token=self.read_secret)
        self.assertEqual(status, 400)
        status, body = _call(
            self.base,
            f"/cases?as_of={_iso(NOW)}&from={_iso(NOW - timedelta(hours=13))}&to={_iso(NOW - timedelta(hours=1))}",
            token=self.read_secret,
        )
        self.assertEqual([item["id"] for item in body["items"]], ["case_d", "case_c"])
        status, body = _call(
            self.base,
            f"/cases?as_of={_iso(NOW)}&since={_iso(NOW - timedelta(hours=13))}",
            token=self.read_secret,
        )
        self.assertEqual([item["id"] for item in body["items"]], ["case_d", "case_c"])

        status, body = _call(self.base, f"/cases?as_of={_iso(NOW - timedelta(days=2, hours=23, minutes=30))}", token=self.read_secret)
        self.assertIn("case_a", [item["id"] for item in body["items"]])
        self.assertEqual(next(item for item in body["items"] if item["id"] == "case_a")["outcome"]["status"], "pending")

        status, shown = _call(self.base, f"/cases/case_a?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(shown["id"], "case_a")
        self.assertEqual(shown["outcome"]["label"], "dump_avoided")
        status, missing = _call(self.base, f"/cases/case_future?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(status, 404)

    def test_rules_memory_and_admin_flow(self) -> None:
        seed = self._seed()
        status, rules = _call(self.base, f"/rules?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(status, 200)
        rule_1 = next(item for item in rules["items"] if item["rule_id"] == "rule_1")
        self.assertEqual(rule_1["status"], "proposed")
        self.assertEqual(rule_1["version"], 2)
        self.assertEqual(rule_1["stats"]["fired"], 2)
        self.assertEqual(rule_1["stats"]["saved_usd"], 40.0)
        self.assertEqual(rule_1["stats"]["missed_usd"], 30.0)
        self.assertEqual(rule_1["stats"]["dumps_avoided"], 1)
        self.assertEqual(rule_1["stats"]["runners_missed"], 1)
        self.assertEqual(rule_1["stats"]["hit_rate"], 0.5714)
        self.assertEqual(len(rule_1["versions"]), 2)
        self.assertIsNone(rule_1["versions"][0]["change"])

        status, only_subject = _call(self.base, f"/rules?as_of={_iso(NOW)}&scope=subject", token=self.read_secret)
        self.assertEqual([item["rule_id"] for item in only_subject["items"]], ["rv_subject"])
        status, only_agent = _call(self.base, f"/rules?as_of={_iso(NOW)}&scope=agent&status=proposed", token=self.read_secret)
        self.assertEqual([item["rule_id"] for item in only_agent["items"]], ["rule_1"])
        status, found = _call(self.base, f"/rules/R-1?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(found["rule_id"], "rule_1")

        status, before = _call(self.base, f"/rules/rule_1?as_of={_iso(NOW - timedelta(days=1, hours=12))}", token=self.read_secret)
        self.assertEqual(before["status"], "current")
        self.assertEqual(before["version"], 1)

        status, denied = _call(self.base, "/rules/rule_1/approve", token=self.read_secret, method="POST", body={})
        self.assertEqual(status, 403)
        self.assertEqual(denied["error"]["type"], "forbidden_scope")

        status, promoted = _call(self.base, "/rules/rule_1/approve", token=self.secret, method="POST", body={})
        self.assertEqual(status, 200, promoted)
        self.assertEqual(promoted["status"], "current")
        self.assertEqual(promoted["version"], 3)
        self.assertNotEqual(promoted["id"], seed["old"].id)

        status, after = _call(self.base, f"/rules/rule_1?as_of={promoted['known_at']}", token=self.read_secret)
        self.assertEqual(after["status"], "current")
        self.assertIsNone(after["versions"][-1]["change"])
        self.assertEqual(after["versions"][-2]["change"]["change"], "replaced")
        self.assertEqual(after["versions"][0]["change"]["change"], "replaced")

        status, paused = _call(self.base, "/rules/rule_1/pause", token=self.secret, method="POST", body={})
        self.assertEqual(status, 200, paused)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["version"], 4)

        status, revoked = _call(self.base, "/memory/rule_1/revoke", token=self.secret, method="POST", body={})
        self.assertEqual(status, 200, revoked)
        self.assertEqual(revoked["change"], "revoked")
        status, conflict = _call(self.base, "/rules/rule_1/approve", token=self.secret, method="POST", body={})
        self.assertEqual(status, 409)

        status, memory = _call(self.base, f"/memory?as_of={_iso(NOW)}&rule_id=rule_1", token=self.read_secret)
        self.assertEqual(status, 200)
        self.assertTrue(all(item["id"] in {"rule_1", "rv_prop"} for item in memory["items"]))
        status, shown = _call(self.base, f"/memory/R-1?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(shown["id"], "rule_1")
        status, missing = _call(self.base, f"/memory/nope?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(status, 404)

        status, promoted_memory = _call(self.base, f"/memory/{seed['proposed'].id}/promote", token=self.secret, method="POST", body={})
        self.assertEqual(status, 200, promoted_memory)
        self.assertEqual(promoted_memory["status"], "current")
        self.assertEqual(promoted_memory["version"], 3)

    def test_the_distill_runs_on_demand_for_an_admin_key(self) -> None:
        from tests.test_demo_distill import _contested, _record

        _record(self.store, _contested())
        status, denied = _call(self.base, "/distill/run", token=self.read_secret, method="POST", body={})
        self.assertEqual(status, 403)
        self.assertEqual(denied["error"]["type"], "forbidden_scope")

        status, ran = _call(self.base, "/distill/run", token=self.secret, method="POST", body={})
        self.assertEqual(status, 200, ran)
        self.assertEqual(
            sorted(ran),
            sorted(
                [
                    "agent_id",
                    "candidates_tried",
                    "considered",
                    "errors",
                    "family",
                    "known_at",
                    "proposed",
                    "violations",
                    "written",
                ]
            ),
        )
        self.assertEqual(ran["agent_id"], AGENT)
        self.assertEqual(ran["errors"], [])
        self.assertEqual(ran["violations"], [])
        self.assertGreaterEqual(ran["considered"], MIN_EVIDENCE)

        status, listed = _call(self.base, "/rules", token=self.read_secret)
        self.assertEqual(status, 200, listed)
        rules = listed["items"]
        self.assertEqual(len(rules), len(ran["written"]))
        self.assertTrue(all(rule["evidence"] for rule in rules))

    def test_subjects_adapters_usage_and_keys(self) -> None:
        self._seed()
        status, subjects = _call(self.base, f"/subjects?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(status, 200)
        listed = subjects["items"][0]
        self.assertEqual(listed["id"], "sub_1")
        self.assertEqual(listed["stats"]["cases"], 1)
        self.assertEqual(listed["stats"]["trades"], 1)
        self.assertEqual(listed["stats"]["rules"], 1)
        self.assertEqual(len(listed["rules"]), 1)
        self.assertEqual(listed["rules"][0]["id"], "rv_subject")
        status, by_external = _call(self.base, f"/subjects/fixture-user?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(by_external["id"], "sub_1")

        reading = self.store.case_checkbacks("case_a")[0]
        self.store.append_checkback_reading(
            __import__("prior.core.models", fromlist=["CheckBackReading"]).CheckBackReading(
                id="read_1",
                checkback_id=reading.id,
                case_id="case_a",
                horizon=reading.horizon,
                due_at=reading.due_at,
                status="settled",
                known_at=reading.due_at + timedelta(hours=1),
                attempts=1,
                source="coingecko",
                synthetic=True,
            )
        )
        status, adapters = _call(self.base, f"/adapters?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in adapters["items"]], ["coingecko"])
        self.assertEqual(adapters["items"][0]["readings"], 1)
        self.assertEqual(adapters["items"][0]["last_status"], "settled")

        status, _ = _call(self.base, f"/cases?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(status, 200)
        status, usage = _call(self.base, "/usage", token=self.secret)
        self.assertEqual(status, 200)
        row = next(item for item in usage["items"] if item["key_id"] == self.read_key.id)
        self.assertGreaterEqual(row["calls"], 1)
        self.assertEqual(row["errors"], 0)
        self.assertEqual(row["key_name"], "read")
        self.assertEqual(row["prefix"], self.read_key.prefix)

        status, created = _call(
            self.base,
            "/keys",
            token=self.secret,
            method="POST",
            body={"name": "console", "env": "test", "scopes": ["read"]},
        )
        self.assertEqual(status, 201)
        self.assertTrue(created["token"].startswith("pr_test_"))
        self.assertNotIn("token_hash", created)
        later = _iso(datetime.now(timezone.utc) + timedelta(minutes=1))
        status, listed_keys = _call(self.base, f"/keys?as_of={later}", token=self.secret)
        self.assertTrue(all("token" not in item and "token_hash" not in item for item in listed_keys["items"]))
        self.assertIn(created["id"], [item["id"] for item in listed_keys["items"]])
        status, revoked = _call(self.base, f"/keys/{created['id']}/revoke", token=self.secret, method="POST", body={})
        self.assertEqual(status, 200)
        self.assertIsNotNone(revoked["revoked_at"])
        status, conflict = _call(self.base, f"/keys/{created['id']}/revoke", token=self.secret, method="POST", body={})
        self.assertEqual(status, 409)
        status, denied = _call(self.base, "/keys", token=self.read_secret, method="POST", body={"name": "x"})
        self.assertEqual(status, 403)

        listed = [item for item in listed_keys["items"] if item["id"] == created["id"]][0]
        self.assertIsNone(listed["revoked_at"])
        status, revoked_now = _call(self.base, f"/keys?as_of={later}", token=self.secret)
        self.assertIsNotNone(next(item for item in revoked_now["items"] if item["id"] == created["id"])["revoked_at"])

    def test_evals_lineage_replay_and_idempotency(self) -> None:
        self._seed()
        status, summary = _call(self.base, f"/evals/latest?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(status, 200)
        self.assertEqual(summary["id"], "eval_1")

        status, lineage = _call(self.base, f"/cases/case_a/lineage?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(status, 200)
        self.assertIn("items", lineage)
        status, missing = _call(self.base, f"/cases/nope/lineage?as_of={_iso(NOW)}", token=self.read_secret)
        self.assertEqual(status, 404)

        status, audit = _call(self.base, f"/cases/case_a/replay?as_of={_iso(NOW)}", token=self.read_secret, method="POST", body={})
        self.assertEqual(status, 200)
        self.assertIn("violations", audit)
        self.assertEqual(audit["trace_id"], "tr_replay_case_a")

        body = {
            "agent_id": AGENT,
            "kind": "spot",
            "action": "skip",
            "instrument": {"mint": "fixture-mint", "symbol": "FIXTURE"},
            "snapshot": {"seen_at": _iso(NOW - timedelta(minutes=2)), "facts": {"top10_holders_pct": 70}},
            "decided_at": _iso(NOW - timedelta(minutes=1)),
            "recorded_at": _iso(NOW),
            "synthetic": True,
        }
        headers = {"Idempotency-Key": "idem-1"}
        status, first = _call(self.base, "/cases", token=self.secret, method="POST", body=body, headers=headers)
        self.assertEqual(status, 201)
        status, second = _call(self.base, "/cases", token=self.secret, method="POST", body=body, headers=headers)
        self.assertEqual(status, 201)
        self.assertEqual(first["id"], second["id"])
        changed = dict(body)
        changed["action"] = "buy"
        status, conflict = _call(self.base, "/cases", token=self.secret, method="POST", body=changed, headers=headers)
        self.assertEqual(status, 409)

        status, denied = _call(self.base, "/cases", token=self.read_secret, method="POST", body=body)
        self.assertEqual(status, 403)
        wrong = dict(body)
        wrong["agent_id"] = "ag_other"
        status, forbidden = _call(self.base, "/cases", token=self.secret, method="POST", body=wrong)
        self.assertEqual(status, 403)
        status, unknown = _call(self.base, "/nope", token=self.read_secret)
        self.assertEqual(status, 404)
        status, unauthorized = _call(self.base, "/nope")
        self.assertEqual(status, 401)

    def _case_body(self, case_id: str, **extra: Any) -> dict[str, Any]:
        body = {
            "id": case_id,
            "kind": "spot",
            "action": "skip",
            "instrument": {"mint": "fixture-mint", "symbol": "FIXTURE"},
            "snapshot": {"seen_at": _iso(NOW - timedelta(minutes=2)), "facts": {"price_usd": 1.0}},
            "decided_at": _iso(NOW - timedelta(minutes=1)),
            "recorded_at": _iso(NOW),
            "synthetic": True,
        }
        body.update(extra)
        return body

    def test_a_case_states_its_own_horizons(self) -> None:
        status, created = _call(
            self.base,
            "/cases",
            token=self.secret,
            method="POST",
            body=self._case_body("case_horizons", horizons=["3m", "24h"]),
        )
        self.assertEqual(status, 201)
        self.assertEqual(sorted(item["horizon"] for item in created["check_backs"]), ["24h", "3m"])

        status, default = _call(self.base, "/cases", token=self.secret, method="POST", body=self._case_body("case_default"))
        self.assertEqual(status, 201)
        self.assertEqual(
            sorted(item["horizon"] for item in default["check_backs"]), ["1h", "24h", "6h", "7d"]
        )

        status, bad = _call(
            self.base, "/cases", token=self.secret, method="POST", body=self._case_body("case_bad", horizons="3m")
        )
        self.assertEqual(status, 400)
        self.assertEqual(bad["error"]["field"], "horizons")

        status, wrong = _call(
            self.base, "/cases", token=self.secret, method="POST", body=self._case_body("case_wrong", horizons=[3])
        )
        self.assertEqual(status, 400)
        self.assertEqual(wrong["error"]["type"], "invalid_request")

        status, no_primary = _call(
            self.base, "/cases", token=self.secret, method="POST", body=self._case_body("case_no_primary", horizons=["3m"])
        )
        self.assertEqual(status, 400)
        self.assertIn("24h", no_primary["error"]["message"])

        status, too_fine = _call(
            self.base, "/cases", token=self.secret, method="POST", body=self._case_body("case_second", horizons=["1s", "24h"])
        )
        self.assertEqual(status, 422)
        self.assertEqual(too_fine["error"]["type"], "invalid_horizon")
        self.assertEqual(too_fine["error"]["field"], "horizons")

        eight = ["1m", "2m", "3m", "4m", "5m", "6m", "7m", "24h"]
        status, capped = _call(
            self.base, "/cases", token=self.secret, method="POST", body=self._case_body("case_nine", horizons=eight + ["7d"])
        )
        self.assertEqual(status, 422)
        self.assertEqual(capped["error"]["type"], "invalid_horizon")

    def test_a_joined_check_back_reads_a_case_whose_outcome_is_still_pending(self) -> None:
        stored = self.store.record_case(
            case("case_open", NOW - timedelta(hours=2), action="skip", facts={"price_usd": 1.0})
        )
        first = self.store.case_checkbacks("case_open")[0]
        self.store.append_checkback_reading(
            CheckBackReading(
                id=f"cbr_{first.id}",
                checkback_id=first.id,
                case_id=first.case_id,
                horizon=first.horizon,
                due_at=first.due_at,
                status="settled",
                known_at=first.due_at,
                attempts=1,
                synthetic=True,
            )
        )

        status, body = _call(self.base, f"/checkbacks?view=joined&as_of={_iso(NOW)}", token=self.read_secret)

        self.assertEqual(status, 200)
        rows = [item for item in body["items"] if item["case_id"] == stored.id]
        self.assertEqual([row["horizon"] for row in rows if row["deciding"]], ["24h"])
        self.assertEqual(next(row for row in rows if row["horizon"] == "1h")["status"], "settled")

    def test_sse_emits_seven_ordered_steps(self) -> None:
        self._seed()
        expected = ["auth", "resolve_as_of", "load_rules", "match_facts", "apply_rules", "build_trace", "return"]
        body = {
            "snapshot": {"seen_at": _iso(NOW - timedelta(minutes=2)), "facts": {"top10_holders_pct": 70}},
            "as_of": _iso(NOW),
            "subject_id": "sub_1",
        }
        content_type, text, trace = _raw(self.base, "/recall?stream=1", token=self.recall_secret, body=body)
        self.assertTrue(content_type.startswith("text/event-stream"))
        events = _stream_steps(text)
        self.assertEqual([event["step"] for event in events], expected)
        for event in events:
            self.assertEqual(set(event), {"step", "status", "ms", "detail"})
            self.assertEqual(event["status"], "ok")
            self.assertGreaterEqual(event["ms"], 0)
        self.assertTrue(trace.startswith("tr_"))

        content_type, text, trace = _raw(self.base, "/cases/case_a/replay?stream=1", token=self.read_secret, body={})
        self.assertTrue(content_type.startswith("text/event-stream"))
        events = _stream_steps(text)
        self.assertEqual([event["step"] for event in events], expected)
        for event in events:
            self.assertEqual(set(event), {"step", "status", "ms", "detail"})
        self.assertEqual(trace, "tr_replay_case_a")

        status, denied = _call(self.base, "/cases/case_a/replay?stream=1", token=self.recall_secret, method="POST", body={})
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
