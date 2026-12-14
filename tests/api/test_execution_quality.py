"""GET /cases/{id} and GET /overview carry the fill's execution quality.

The price source is injected, so these tests never reach CoinGecko: with no source the server
reports `pending` and writes nothing, and every number asserted here came from a stub candle.
"""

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

from prior.adapters.prices.coingecko import MinuteCandle, PriceSourceError
from prior.api.app import create_app
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, MINT, case, utc

DECIDED = utc(2026, 12, 1, 12)
SIG = "5" * 88
OTHER_SIG = "7" * 87
THIRD_SIG = "9" * 87
SCOPES = ("read", "record")
MINUTE = int(DECIDED.timestamp()) // 60 * 60


class Candles:
    """A stub minute candle: one close for every fill, or none at all."""

    def __init__(self, close: float | None, *, status: int = 200) -> None:
        self.close = close
        self.status = status
        self.reads = 0

    def fetch_minute_candle(self, *, chain: str, mint: str, at: datetime) -> MinuteCandle | None:
        self.reads += 1
        if self.status != 200:
            raise PriceSourceError(self.status)
        if self.close is None:
            return None
        return MinuteCandle(
            start=MINUTE, close=self.close, endpoint=f"/onchain/networks/{chain}/tokens/{mint}/ohlcv/minute"
        )


def _serve(store: Store, prices: Any = None) -> str:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    config = uvicorn.Config(create_app(store, prices=prices), host="127.0.0.1", port=port, log_level="error")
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


def _call(base: str, path: str, *, token: str, method: str = "GET", body: dict[str, Any] | None = None):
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


def filled(fill_price: float, *, qty: float = 100.0, fees: float = 0.02, tx_sig: str = SIG) -> dict[str, Any]:
    return {
        "status": "filled",
        "fills": [{"qty": qty, "price": fill_price, "at": DECIDED.isoformat()}],
        "fill_price": fill_price,
        "quote_price": 0.0010,
        "fees_usd": fees,
        "tx_sig": tx_sig,
        "recorded_by": "jupiter",
    }


class ExecutionQualityApiTest(unittest.TestCase):
    prices: Candles | None = None

    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)
        _, self.secret = self.store.issue_key(
            name="quality", env="test", scopes=SCOPES, agent_id=AGENT, synthetic=True, now=DECIDED
        )
        self.store.record_case(case("case_quality", DECIDED))
        self.base = _serve(self.store, self.prices)

    def _post(self, body: dict[str, Any], *, case_id: str = "case_quality"):
        return _call(self.base, f"/cases/{case_id}/execution", token=self.secret, method="POST", body=body)

    def _case(self, case_id: str = "case_quality") -> dict[str, Any]:
        status, body = _call(self.base, f"/cases/{case_id}", token=self.secret)
        self.assertEqual(status, 200, body)
        return body


class MeasuredTest(ExecutionQualityApiTest):
    prices = Candles(0.0010)

    def test_a_recorded_fill_carries_its_slippage_on_the_case(self) -> None:
        status, body = self._post(filled(0.0011))
        self.assertEqual(status, 201, body)
        quality = self._case()["execution_quality"]
        self.assertEqual(quality["status"], "measured")
        self.assertEqual(quality["source"], "coingecko_onchain")
        self.assertEqual(quality["side"], "buy")
        self.assertEqual(quality["execution_version"], 1)
        self.assertAlmostEqual(quality["reference_price"], 0.0010)
        self.assertAlmostEqual(quality["fill_price"], 0.0011)
        self.assertAlmostEqual(quality["slippage_bps"], 1000.0)
        self.assertAlmostEqual(quality["slippage_usd"], 0.01)
        self.assertAlmostEqual(quality["notional_usd"], 0.11)
        self.assertAlmostEqual(quality["fees_usd"], 0.02)
        self.assertAlmostEqual(quality["total_cost_usd"], 0.03)
        self.assertEqual(quality["candle_time"], datetime.fromtimestamp(MINUTE, tz=timezone.utc).isoformat().replace("+00:00", "Z"))
        self.assertIn("/ohlcv/minute", quality["endpoint"])
        self.assertIsNotNone(quality["known_at"])
        self.assertIsNone(quality["reason"])

    def test_the_overview_adds_up_the_measured_fills_in_the_window(self) -> None:
        now = datetime.now(timezone.utc)
        self.store.record_case(case("case_a", now - timedelta(hours=2)))
        self.store.record_case(case("case_b", now - timedelta(hours=3)))
        self.store.record_case(case("case_c", now - timedelta(hours=4)))
        fills = (("case_a", 0.0011, SIG), ("case_b", 0.0009, OTHER_SIG), ("case_c", 0.00105, THIRD_SIG))
        for case_id, price, sig in fills:
            status, body = self._post(filled(price, tx_sig=sig), case_id=case_id)
            self.assertEqual(status, 201, body)
        status, body = _call(self.base, "/overview?window=7d", token=self.secret)
        self.assertEqual(status, 200, body)
        quality = body["execution_quality"]
        self.assertEqual(quality["fills"], 3)
        self.assertEqual(quality["measured"], 3)
        self.assertEqual(quality["pending"], 0)
        self.assertEqual(quality["not_measured"], 0)
        self.assertAlmostEqual(quality["median_slippage_bps"], 500.0)
        self.assertAlmostEqual(quality["total_slippage_usd"], 0.005)
        self.assertAlmostEqual(quality["total_fees_usd"], 0.06)
        self.assertAlmostEqual(quality["total_hidden_cost_usd"], 0.065)

    def test_a_case_with_no_fill_has_no_quality(self) -> None:
        self.assertIsNone(self._case()["execution_quality"])

    def test_the_list_row_leaves_quality_uncomputed(self) -> None:
        self.assertEqual(self._post(filled(0.0011))[0], 201)
        status, body = _call(self.base, "/cases", token=self.secret)
        self.assertEqual(status, 200, body)
        self.assertIsNone(body["items"][0]["execution_quality"])


class NoSourceTest(ExecutionQualityApiTest):
    prices = None

    def test_a_fill_with_no_source_is_pending_and_never_reads_one(self) -> None:
        status, body = self._post(filled(0.0011))
        self.assertEqual(status, 201, body)
        self.assertEqual(self._case()["execution_quality"], {"status": "pending"})
        self.assertIsNone(self.store.execution_quality("case_quality"))

    def test_the_overview_counts_an_unmeasured_fill_as_pending(self) -> None:
        now = datetime.now(timezone.utc)
        self.store.record_case(case("case_recent", now - timedelta(hours=1)))
        self.assertEqual(self._post(filled(0.0011), case_id="case_recent")[0], 201)
        status, body = _call(self.base, "/overview?window=7d", token=self.secret)
        self.assertEqual(status, 200, body)
        quality = body["execution_quality"]
        self.assertEqual(quality["fills"], 1)
        self.assertEqual(quality["pending"], 1)
        self.assertEqual(quality["measured"], 0)


class NoCandleTest(ExecutionQualityApiTest):
    prices = Candles(None)

    def test_a_minute_with_no_candle_reports_the_reason_and_no_numbers(self) -> None:
        self.assertEqual(self._post(filled(0.0011))[0], 201)
        quality = self._case()["execution_quality"]
        self.assertEqual(quality["status"], "not_measured")
        self.assertIn("no minute candle", quality["reason"])
        for absent in ("reference_price", "slippage_bps", "slippage_usd", "total_cost_usd"):
            self.assertIsNone(quality.get(absent), absent)

    def test_the_overview_counts_it_as_not_measured(self) -> None:
        now = datetime.now(timezone.utc)
        self.store.record_case(case("case_recent", now - timedelta(hours=1)))
        self.assertEqual(self._post(filled(0.0011), case_id="case_recent")[0], 201)
        status, body = _call(self.base, "/overview?window=7d", token=self.secret)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["execution_quality"]["not_measured"], 1)
        self.assertIsNone(body["execution_quality"]["total_hidden_cost_usd"])


class RefusedReadTest(ExecutionQualityApiTest):
    prices = Candles(0.0010, status=429)

    def test_a_refused_read_is_stored_not_measured_with_the_status(self) -> None:
        self.assertEqual(self._post(filled(0.0011))[0], 201)
        quality = self._case()["execution_quality"]
        self.assertEqual(quality["status"], "not_measured")
        self.assertIn("429", quality["reason"])
        self.assertIsNone(quality["slippage_bps"])


