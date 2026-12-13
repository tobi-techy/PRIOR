"""Regime tags: derived from CoinGecko-derived facts, stored on the snapshot, usable in conditions."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from prior.core.conditions import matches
from prior.core.models import Case
from prior.core.regime import regime_tags, with_regime
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, utc

now = utc(2026, 12, 5, 12)


class RegimeTagTests(unittest.TestCase):
    def test_no_inputs_is_no_guess(self) -> None:
        self.assertEqual(regime_tags({}), ())
        self.assertEqual(with_regime({"price_usd": 1.0}), {"price_usd": 1.0})

    def test_tags_read_the_facts_that_are_present(self) -> None:
        tags = regime_tags(
            {
                "liquidity_usd": 12_000.0,
                "volume_usd": 40_000.0,
                "market_cap_usd": 60_000.0,
                "history_points_7d": 20.0,
                "return_7d_pct": -30.0,
                "return_24h_pct": 80.0,
                "sol_return_24h_pct": -3.0,
            }
        )
        self.assertEqual(
            tags,
            (
                "drawdown_7d",
                "low_liquidity",
                "new_listing",
                "sol_downtrend",
                "surge_24h",
                "thin_volume",
                "volume_spike",
            ),
        )

    def test_a_tag_a_rule_can_read(self) -> None:
        facts = with_regime({"liquidity_usd": 10_000.0})
        self.assertTrue(facts["regime_low_liquidity"])
        self.assertEqual(facts["regime_tags"], ["low_liquidity"])
        self.assertTrue(
            matches(
                {"fact": "regime_low_liquidity", "op": "==", "value": True},
                facts,
                now,
            )
        )

    def test_an_existing_tag_list_is_not_rewritten(self) -> None:
        facts = {"liquidity_usd": 10_000.0, "regime_tags": ["hand_set"]}
        self.assertEqual(with_regime(facts)["regime_tags"], ["hand_set"])


class StoreWritesRegimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)

    def test_the_snapshot_carries_the_tags_after_the_write(self) -> None:
        base = case("case_regime", now)
        snapshot = base.snapshot.model_copy(
            update={"facts": {"liquidity_usd": 9_000.0, "volume_usd": 1_000.0}}
        )
        written = self.store.record_case(
            base.model_copy(update={"snapshot": snapshot})
        )
        facts = written.snapshot.facts
        self.assertEqual(facts["regime_tags"], ["low_liquidity", "thin_volume"])
        self.assertTrue(facts["regime_low_liquidity"])
        self.assertTrue(facts["regime_thin_volume"])

        read = self.store.get_case("case_regime", now + timedelta(minutes=1))
        assert read is not None
        self.assertEqual(read.snapshot.facts["regime_tags"], ["low_liquidity", "thin_volume"])
        self.assertEqual(read.agent_id, AGENT)


if __name__ == "__main__":
    unittest.main()
