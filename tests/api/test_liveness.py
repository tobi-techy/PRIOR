"""Liveness under a slow handler: `/livez` answers on the event loop, not behind the store.

The load balancer's check was `/health`, a full read of the store, on the same thread a case
write or a decision takes. A slow read now holds the handler thread and `/livez` still answers
inside the check's budget.
"""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from urllib import request

import uvicorn

from prior.api.app import create_app
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, utc

NOW = utc(2026, 12, 1, 12)
SLOW_SECONDS = 5.0
LIVEZ_BUDGET_SECONDS = 0.2


class _SlowStore:
    """The store, with one read that takes as long as a starved disk would."""

    def __init__(self, store: Store, seconds: float) -> None:
        self._store = store
        self._seconds = seconds
        self.entered = threading.Event()

    def cases(self, *args: Any, **kwargs: Any):
        self.entered.set()
        time.sleep(self._seconds)
        return self._store.cases(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)


def _serve(app) -> str:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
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


def _get(url: str, *, token: str | None = None) -> tuple[int, Any, float]:
    req = request.Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    started = time.perf_counter()
    try:
        with request.urlopen(req, timeout=30) as response:
            return response.status, json.loads(response.read() or b"null"), time.perf_counter() - started
    except Exception as exc:  # noqa: BLE001 - a failure status is the answer
        return int(getattr(exc, "code", 599) or 599), None, time.perf_counter() - started


class LivezUnderSlowHandlerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)
        self.store.record_case(case("case_one", NOW))
        self.key, self.secret = self.store.issue_key(
            name="liveness",
            env="test",
            scopes=("read",),
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )

    def test_livez_answers_while_a_slow_read_holds_the_thread(self) -> None:
        slow = _SlowStore(self.store, SLOW_SECONDS)
        base = _serve(create_app(slow))
        answers: list[tuple[int, Any, float]] = []

        def read_cases() -> None:
            answers.append(_get(f"{base}/cases?as_of=2026-12-01T12:00:00Z", token=self.secret))

        worker = threading.Thread(target=read_cases, daemon=True)
        worker.start()
        self.addCleanup(worker.join, SLOW_SECONDS + 5)
        self.assertTrue(slow.entered.wait(SLOW_SECONDS), "the slow read never started")

        status, body, elapsed = _get(f"{base}/livez")
        self.assertEqual(status, 200, body)
        self.assertLess(elapsed, LIVEZ_BUDGET_SECONDS, f"livez took {elapsed * 1000:.0f} ms behind a slow read")

        worker.join(timeout=SLOW_SECONDS + 5)
        self.assertEqual(answers[0][0], 200, "the slow read did not finish")

    def test_livez_needs_no_key_and_reads_no_store(self) -> None:
        base = _serve(create_app(self.store))
        status, body, elapsed = _get(f"{base}/livez")
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"status": "ok"})
        self.assertLess(elapsed, LIVEZ_BUDGET_SECONDS)

    def test_handlers_run_one_at_a_time(self) -> None:
        slow = _SlowStore(self.store, 0.3)
        base = _serve(create_app(slow))
        started = time.perf_counter()

        workers = [
            threading.Thread(
                target=_get,
                args=(f"{base}/cases?as_of=2026-12-01T12:00:00Z",),
                kwargs={"token": self.secret},
                daemon=True,
            )
            for _ in range(3)
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=30)
        elapsed = time.perf_counter() - started

        self.assertGreaterEqual(elapsed, 0.9, f"three slow reads overlapped: {elapsed:.2f}s")


if __name__ == "__main__":
    unittest.main()
