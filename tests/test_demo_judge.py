"""The judge demo: a seeded store, one synthetic fill, and the measurement off a stubbed source.

No test here reaches CoinGecko: the bar source is a stub, so every price in this file is a
fixture, not a live read.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from prior.adapters.prices.coingecko import MinuteBar
from prior.store.sqlite import Store
from scripts.demo import judge

MINUTE = 1_765_000_020 // 60 * 60
NOW = datetime.fromtimestamp(MINUTE, tz=timezone.utc) + timedelta(minutes=10)
BARS = (
    MinuteBar(start=MINUTE - 60, open=2.0, close=2.0),
    MinuteBar(start=MINUTE, open=2.02, close=2.01),
)


class Bars:
    """Stands in for the CoinGecko client: whatever bars the test hands it."""

    def __init__(self, bars: tuple[MinuteBar, ...]) -> None:
        self.bars = bars
        self.asked: tuple[str, str, int] | None = None

    def fetch_minute_bars(self, *, chain: str, mint: str, limit: int = 5, before=None):
        self.asked = (chain, mint, limit)
        return self.bars

    def fetch_minute_candle(self, *, chain: str, mint: str, at: datetime):
        from prior.adapters.prices.coingecko import MinuteCandle

        epoch = int(at.timestamp())
        for bar in self.bars:
            if bar.start <= epoch < bar.start + 60:
                return MinuteCandle(start=bar.start, close=bar.close, endpoint="/ohlcv/minute")
        return None


class JudgeDemoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "demo.db"

    def run_demo(self, *argv: str, source: Bars | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        patcher = (
            patch.object(judge, "prices_from_env", return_value=source)
            if source is not None
            else patch.object(judge, "prices_from_env", return_value=None)
        )
        with patcher, redirect_stdout(out), redirect_stderr(err):
            code = judge.main(["--db", str(self.path), *argv])
        return code, out.getvalue(), err.getvalue()

    def test_without_a_key_it_names_the_variable_and_seeds_nothing(self) -> None:
        code, _, err = self.run_demo()
        self.assertEqual(code, 2)
        self.assertIn("COINGECKO_API_KEY", err)
        self.assertFalse(self.path.exists())

    def test_one_bar_is_not_enough_to_price_a_late_fill(self) -> None:
        code, _, err = self.run_demo("--token", "JUP", source=Bars(BARS[-1:]))
        self.assertEqual(code, 2)
        self.assertIn("nothing measured", err)

    def test_it_records_one_synthetic_fill_and_measures_it(self) -> None:
        source = Bars(BARS)
        code, out, _ = self.run_demo("--token", "JUP", "--now", NOW.isoformat(), "--json", source=source)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(source.asked, ("solana", judge.TOKENS["JUP"][0], judge.BARS))
        self.assertTrue(payload["measured"])
        self.assertEqual(payload["late_by_minutes"], 1)
        quality = payload["quality"]
        self.assertEqual(quality["status"], "measured")
        self.assertEqual(quality["reference_price"], 2.01)
        self.assertEqual(quality["fill_price"], 2.02)
        self.assertAlmostEqual(quality["slippage_bps"], (2.02 - 2.01) / 2.01 * 10_000, places=6)
        self.assertEqual(quality["fees_usd"], judge.FEES_USD)
        self.assertAlmostEqual(
            quality["total_cost_usd"], quality["slippage_usd"] + judge.FEES_USD, places=6
        )

    def test_the_stored_case_is_synthetic_and_keeps_its_execution(self) -> None:
        code, _, _ = self.run_demo("--token", "JUP", "--now", NOW.isoformat(), source=Bars(BARS))
        self.assertEqual(code, 0)
        store = Store(self.path)
        self.addCleanup(store.close)
        filled = [
            case
            for case in store.cases(NOW + timedelta(days=1))
            if store.latest_execution(case.id) is not None
        ]
        self.assertEqual(len(filled), 1)
        case = filled[0]
        self.assertTrue(case.synthetic)
        self.assertEqual(case.action, "buy")
        self.assertEqual(case.instrument.symbol, "JUP")
        execution = store.latest_execution(case.id)
        self.assertTrue(execution.synthetic)
        self.assertEqual(execution.status, "filled")
        self.assertEqual(execution.fills[0].price, 2.02)
        stored = store.execution_quality(case.id)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.status, "measured")

    def test_the_human_output_names_both_candles_and_the_attribution(self) -> None:
        code, out, _ = self.run_demo("--token", "JUP", "--now", NOW.isoformat(), source=Bars(BARS))
        self.assertEqual(code, 0)
        self.assertIn("Data by Coingecko API", out)
        self.assertIn("bps worse than the market", out)
        self.assertIn("prior serve --db", out)


if __name__ == "__main__":
    unittest.main()
