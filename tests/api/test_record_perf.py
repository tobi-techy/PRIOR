"""Recording stays inside the demo's budget on a full corpus.

A decision reads the store at its cutoff; without an undecorated cutoff that read paid for every
case's check-backs, executions and warnings. Seven and a half thousand settled cases in both
environments is the size the demo runs at, and `/livez` is timed during the writes because the
load balancer's check must not queue behind them.
"""

from __future__ import annotations

import json
import multiprocessing
import os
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
from prior.core.models import Execution
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, outcome, utc

NOW = utc(2026, 12, 1, 12)
CORPUS = 7_500
RECORDS = 20
P95_BUDGET_SECONDS = 2.0
# `/livez` runs on the event loop while the writer holds the GIL, so a check can be starved for
# about one write's worth of work. Queued behind the writes instead, it would climb by a write per
# poll, so the typical check is the one that tells the two apart.
LIVEZ_TYPICAL_SECONDS = 0.05
LIVEZ_BUDGET_SECONDS = 0.5
FACTS = {
    "top10_holders_pct": 68.0,
    "volume_usd": 750_000.0,
    "mint": "fixture-mint",
    "sol_price_usd": 100.0,
}


def _iso(when) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))
    return ordered[index]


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


def _poll_livez(base: str, stop_path: str, out_path: str) -> None:
    """Poll `/livez` from another process, the way the load balancer does.

    A poller thread in this interpreter would time its own wait for the GIL that the writer
    holds, which is a property of the test, not of the check.
    """

    Path(out_path + ".ready").write_text("1")
    latencies: list[float] = []
    while not Path(stop_path).exists():
        status, _, elapsed = _call(base, "/livez")
        if status == 200:
            latencies.append(elapsed)
        time.sleep(0.01)
    Path(out_path).write_text(json.dumps(latencies))


def _stats(values: list[float]) -> str:
    if not values:
        return "no checks"
    ordered = sorted(values)
    return (
        f"{len(ordered)} checks, p50 {ordered[len(ordered) // 2] * 1000:.0f} ms, "
        f"p95 {_p95(ordered) * 1000:.0f} ms, max {ordered[-1] * 1000:.0f} ms"
    )


def _call(
    base: str,
    path: str,
    *,
    token: str | None = None,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any], float]:
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(base + path, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    started = time.perf_counter()
    try:
        with request.urlopen(req, timeout=60) as response:
            return response.status, json.loads(response.read() or b"null"), time.perf_counter() - started
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null"), time.perf_counter() - started


class RecordOnAFullCorpusTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "perf.db")
        self.addCleanup(self.store.close)
        self.key, self.secret = self.store.issue_key(
            name="perf",
            env="test",
            scopes=("record", "read"),
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        self._seed()
        self.base = _serve(self.store)

    def _seed(self) -> None:
        with self.store.batch():
            for index in range(CORPUS):
                when = NOW - timedelta(minutes=index + 1)
                env = "live" if index % 2 else "test"
                stored = self.store.record_case(case(f"case_{index:05d}", when, facts=FACTS).model_copy(update={"env": env}))
                self.store.record_outcome(outcome(stored.id, when + timedelta(hours=1)))
                self.store.record_execution(
                    Execution(
                        case_id=stored.id,
                        version=1,
                        status="filled",
                        filled_pct=1.0,
                        fill_price=1.0,
                        tx_sig=f"sig{index:05d}",
                        known_at=when + timedelta(minutes=1),
                        synthetic=True,
                    )
                )

    def test_a_record_on_a_full_corpus_keeps_the_demo_budget(self) -> None:
        recorded: list[float] = []
        traces: list[dict[str, Any]] = []

        stop_path = os.path.join(self.dir.name, "stop-livez")
        out_path = os.path.join(self.dir.name, "livez.json")
        poller = multiprocessing.get_context("spawn").Process(
            target=_poll_livez, args=(self.base, stop_path, out_path), daemon=True
        )
        poller.start()
        self.addCleanup(poller.terminate)
        deadline = time.monotonic() + 30
        while not Path(out_path + ".ready").exists():
            self.assertLess(time.monotonic(), deadline, "the livez poller did not start")
            time.sleep(0.02)

        for index in range(RECORDS):
            payload = case(f"case_new_{index:03d}", NOW, facts=FACTS).model_dump(mode="json")
            status, body, elapsed = _call(
                self.base,
                "/cases",
                token=self.secret,
                method="POST",
                body=payload,
                headers={"Idempotency-Key": f"perf-{index:03d}"},
            )
            self.assertEqual(status, 201, body)
            recorded.append(elapsed)
            status, trace, _ = _call(self.base, f"/cases/{body['id']}/trace?as_of={_iso(NOW)}", token=self.secret)
            self.assertEqual(status, 200, trace)
            traces.append(trace)

        Path(stop_path).write_text("1")
        poller.join(timeout=30)
        self.assertFalse(poller.is_alive(), "the livez poller did not stop")
        livez = [float(value) for value in json.loads(Path(out_path).read_text())]

        self.assertGreater(len(livez), 0, "livez was never polled during the writes")
        self.assertLess(
            sorted(livez)[len(livez) // 2],
            LIVEZ_TYPICAL_SECONDS,
            f"livez took {_stats(livez)}",
        )
        self.assertLess(
            _p95(livez),
            LIVEZ_BUDGET_SECONDS,
            f"livez took {_stats(livez)}",
        )
        self.assertLess(
            _p95(recorded),
            P95_BUDGET_SECONDS,
            f"record took {_stats(recorded)}",
        )
        for trace in traces:
            self.assertEqual([step["step"] for step in trace["steps"]], ["visible_at", "rules", "similar", "decide"])

    def test_the_corpus_covers_both_environments(self) -> None:
        envs = {item.env for item in self.store.cases(NOW)}
        self.assertEqual(envs, {"test", "live"})
        self.assertEqual(len(self.store.cases(NOW)), CORPUS)


if __name__ == "__main__":
    unittest.main()
