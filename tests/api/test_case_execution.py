"""Case execution: an append-only version per fill, and one row per signature.

A repeat of the same signature returns the stored row with 200 instead of writing a
second version, so a retried swap cannot double-count. The explorer link is derived
from the signature in the read paths, never stored.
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
from urllib import error, request
from urllib.parse import quote

import uvicorn

from prior.api.app import create_app
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, utc

NOW = utc(2026, 12, 1, 12)
SIG = "5" * 88
OTHER_SIG = "7" * 87
SCOPES = ("read", "record")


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
    token: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(base + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with request.urlopen(req, timeout=15) as response:
            return response.status, json.loads(response.read() or b"null")
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


class CaseExecutionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)
        self.key, self.secret = self.store.issue_key(
            name="executions",
            env="test",
            scopes=SCOPES,
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
        )
        _, self.other_secret = self.store.issue_key(
            name="someone else",
            env="test",
            scopes=SCOPES,
            agent_id="ag_other",
            synthetic=True,
            now=NOW,
        )
        self.store.record_case(case("case_filled", NOW))
        self.base = _serve(self.store)

    def _post(self, body: dict[str, Any], *, case_id: str = "case_filled", token: str | None = None):
        return _call(
            self.base,
            f"/cases/{case_id}/execution",
            token=token or self.secret,
            method="POST",
            body=body,
        )

    def _filled(self, **overrides: Any) -> dict[str, Any]:
        body = {
            "status": "filled",
            "filled_pct": 100.0,
            "quote_price": 0.0010,
            "fill_price": 0.0011,
            "slippage_pct": 10.0,
            "fees_usd": 0.02,
            "tx_sig": SIG,
            "recorded_by": "jupiter",
        }
        body.update(overrides)
        return body

    def test_records_a_version_and_returns_the_explorer_link(self) -> None:
        status, body = self._post(self._filled())
        self.assertEqual(status, 201, body)
        self.assertEqual(body["case_id"], "case_filled")
        self.assertEqual(body["version"], 1)
        self.assertEqual(body["tx_sig"], SIG)
        self.assertEqual(body["explorer_url"], f"https://solscan.io/tx/{SIG}")
        self.assertIsNotNone(body["known_at"])
        self.assertEqual(self.store.latest_execution("case_filled").version, 1)

    def test_a_case_owned_by_another_agent_is_404(self) -> None:
        status, body = self._post(self._filled(), token=self.other_secret)
        self.assertEqual(status, 404, body)
        self.assertIsNone(self.store.latest_execution("case_filled"))

    def test_a_signature_that_is_not_base58_of_the_right_length_is_422(self) -> None:
        for bad in ("abc", "0" * 88, "O" * 88, "5" * 86, "5" * 89):
            status, body = self._post(self._filled(tx_sig=bad))
            self.assertEqual(status, 422, f"{bad!r}: {body}")
            self.assertEqual(body["error"]["field"], "tx_sig")
        self.assertIsNone(self.store.latest_execution("case_filled"))

    def test_the_same_signature_twice_returns_the_stored_row(self) -> None:
        first_status, first = self._post(self._filled())
        self.assertEqual(first_status, 201)
        repeat_status, repeat = self._post(self._filled(fill_price=999.0))
        self.assertEqual(repeat_status, 200, repeat)
        self.assertEqual(repeat, first)
        self.assertEqual(len(self.store.executions("case_filled")), 1)

    def test_a_real_change_appends_the_next_version(self) -> None:
        self.assertEqual(self._post(self._filled())[0], 201)
        status, second = self._post(self._filled(tx_sig=OTHER_SIG, status="partial", filled_pct=40.0))
        self.assertEqual(status, 201, second)
        self.assertEqual(second["version"], 2)
        self.assertEqual(len(self.store.executions("case_filled")), 2)

    def test_the_case_read_and_list_rows_carry_the_signature(self) -> None:
        self._post(self._filled())
        status, shown = _call(self.base, "/cases/case_filled", token=self.secret)
        self.assertEqual(status, 200, shown)
        self.assertEqual(shown["execution"]["tx_sig"], SIG)
        self.assertEqual(shown["execution"]["explorer_url"], f"https://solscan.io/tx/{SIG}")

        status, listed = _call(self.base, "/cases", token=self.secret)
        self.assertEqual(status, 200, listed)
        row = listed["items"][0]
        self.assertEqual(row["execution"]["tx_sig"], SIG)
        self.assertEqual(row["execution"]["explorer_url"], f"https://solscan.io/tx/{SIG}")

    def _list_row(self, query: str = "") -> dict[str, Any]:
        status, listed = _call(self.base, f"/cases?fields=summary{query}", token=self.secret)
        self.assertEqual(status, 200, listed)
        self.assertEqual(len(listed["items"]), 1, listed)
        return listed["items"][0]

    def test_the_summary_row_carries_fees_so_a_page_can_be_netted(self) -> None:
        self._post(self._filled())
        execution = self._list_row()["execution"]
        self.assertEqual(
            set(execution),
            {"status", "tx_sig", "explorer_url", "filled_pct", "fees_usd", "slippage_pct"},
        )
        self.assertEqual(execution["status"], "filled")
        self.assertEqual(execution["filled_pct"], 100.0)

    def test_a_paper_case_shows_not_sent_without_a_link(self) -> None:
        body = self._filled(status="not_sent")
        body.pop("tx_sig")
        self.assertEqual(self._post(body)[0], 201)
        execution = self._list_row()["execution"]
        self.assertEqual(execution["status"], "not_sent")
        self.assertIsNone(execution["tx_sig"])
        self.assertIsNone(execution["explorer_url"])

    def test_the_row_shows_the_newest_execution_version(self) -> None:
        self.assertEqual(self._post(self._filled())[0], 201)
        self.assertEqual(self._post(self._filled(tx_sig=OTHER_SIG, status="partial", filled_pct=40.0))[0], 201)
        execution = self._list_row()["execution"]
        self.assertEqual(execution["status"], "partial")
        self.assertEqual(execution["tx_sig"], OTHER_SIG)
        self.assertEqual(execution["explorer_url"], f"https://solscan.io/tx/{OTHER_SIG}")
        self.assertEqual(execution["filled_pct"], 40.0)

    def test_an_execution_after_the_cutoff_is_hidden(self) -> None:
        self._post(self._filled())
        row = self._list_row(f"&as_of={quote(NOW.isoformat())}")
        self.assertIsNone(row["execution"])

    def test_the_summary_row_with_an_execution_stays_under_a_kilobyte(self) -> None:
        self._post(self._filled())
        row = self._list_row()
        self.assertLess(len(json.dumps(row, separators=(",", ":"))), 820)

    def test_an_execution_without_a_signature_still_records(self) -> None:
        body = self._filled(status="not_sent")
        body.pop("tx_sig")
        status, stored = self._post(body)
        self.assertEqual(status, 201, stored)
        self.assertIsNone(stored["tx_sig"])
        self.assertIsNone(stored["explorer_url"])
