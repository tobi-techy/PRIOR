"""A quote far from the snapshot's CoinGecko price earns one warning; a close one earns nothing."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from prior import Prior
from prior.services.executions import append_execution
from prior.services.quote_gate import quote_drift, quote_warning
from tests.prior_factory import AGENT, case, utc

WHEN = utc(2026, 12, 1, 12, 0, 0)
CASE = "case_quote"


class DriftTests(unittest.TestCase):
    def test_drift_is_the_gap_in_percent(self) -> None:
        self.assertAlmostEqual(quote_drift(1.05, 1.0) or 0.0, 5.0)
        self.assertAlmostEqual(quote_drift(0.90, 1.0) or 0.0, -10.0)
        self.assertAlmostEqual(quote_drift(2.0, 2.0) or 0.0, 0.0)

    def test_drift_without_a_usable_pair_is_unknown(self) -> None:
        self.assertIsNone(quote_drift(None, 1.0))
        self.assertIsNone(quote_drift(1.0, None))
        self.assertIsNone(quote_drift(1.0, 0.0))
        self.assertIsNone(quote_drift(1.0, -2.0))
        self.assertIsNone(quote_drift(-1.0, 1.0))
        self.assertIsNone(quote_drift(math.nan, 1.0))
        self.assertIsNone(quote_drift(1.0, math.inf))

    def test_a_missing_reference_fact_earns_no_warning(self) -> None:
        self.assertIsNone(
            quote_warning(
                case_id=CASE,
                price_usd=9.0,
                filled=False,
                facts={},
                known_at=WHEN,
                synthetic=True,
            )
        )


class AppendGateTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.prior = Prior.local(Path(directory.name) / "prior.db")
        self.addCleanup(self.prior.close)
        self.store = self.prior._store
        self.store.record_case(
            case(CASE, WHEN, facts={"price_usd": 1.0, "price_usd_source": "coingecko_onchain"})
        )

    def _append(self, **body: object) -> tuple[object, bool]:
        return append_execution(
            self.store,
            case_id=CASE,
            agent_id=AGENT,
            body={"status": "filled", "recorded_by": "fixture", **body},
            synthetic=True,
        )

    def test_a_quote_inside_the_limit_writes_no_warning(self) -> None:
        execution, appended = self._append(quote_price=1.03, fill_price=1.04)
        self.assertTrue(appended)
        self.assertEqual(self.store.case_warnings(CASE), ())
        self.assertEqual(self.store.executions(CASE)[-1].version, execution.version)

    def test_a_quote_outside_the_limit_writes_one_warning_naming_both_prices(self) -> None:
        self._append(quote_price=1.5)
        warnings = self.store.case_warnings(CASE)
        self.assertEqual(len(warnings), 1)
        warning = warnings[0]
        self.assertEqual(warning.stage, "record")
        self.assertTrue(warning.synthetic)
        self.assertIn("quoted", warning.text)
        self.assertIn("1.5", warning.text)
        self.assertIn("1", warning.text)
        self.assertIn("+50.0%", warning.text)
        self.assertIn("CoinGecko", warning.text)

    def test_the_same_drift_twice_is_still_one_warning(self) -> None:
        self._append(quote_price=1.5)
        self._append(quote_price=1.5)
        self.assertEqual(len(self.store.case_warnings(CASE)), 1)
        self.assertEqual(len(self.store.executions(CASE)), 2)

    def test_a_fill_outside_the_limit_is_what_the_warning_names(self) -> None:
        self._append(quote_price=1.0, fill_price=2.0)
        warnings = self.store.case_warnings(CASE)
        self.assertEqual(len(warnings), 1)
        self.assertIn("filled at", warnings[0].text)
        self.assertIn("+100.0%", warnings[0].text)

    def test_a_memecoin_price_is_written_as_a_plain_decimal(self) -> None:
        warning = quote_warning(
            case_id=CASE,
            price_usd=0.0000391,
            filled=True,
            facts={"price_usd": 0.0000412},
            known_at=WHEN,
            synthetic=True,
        )
        assert warning is not None
        self.assertIn("$0.0000391", warning.text)
        self.assertIn("$0.0000412", warning.text)
        self.assertNotIn("e-05", warning.text)
