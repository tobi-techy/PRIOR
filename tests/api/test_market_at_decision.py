"""The market a case was decided in: what the snapshot held, what it did not, and from where.

A fact the snapshot never carried comes back `null` with `status: "missing"` — the console
prints a dash instead of a number it never read.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import timedelta

from console.client import CaseRead
from prior.api.routes.cases import get_case
from prior.api.routes.common import Context
from prior.api.routes.market import MARKET_FACTS, market_at_decision
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, utc

NOW = utc(2026, 12, 1, 12)
SEEN = NOW - timedelta(seconds=1)

FULL = {
    "price_usd": 0.00042,
    "liquidity_usd": 18_500.0,
    "volume_usd": 201_000.0,
    "volume_usd_meaning": "Trailing 24h sum of CoinGecko hourly bucket volume, not a single tick.",
    "pool_age_min": 240.0,
    "buys_24h": 812,
    "sells_24h": 640,
}


def _context(store: Store) -> Context:
    key, _ = store.issue_key(
        name="market",
        env="test",
        scopes=("read", "record", "admin"),
        agent_id=AGENT,
        synthetic=True,
        now=NOW,
    )
    return Context(store=store, key=key, body={}, query={}, started=time.perf_counter())


def _facts(report: dict) -> dict[str, dict]:
    return {row["key"]: row for row in report["facts"]}


class MarketAtDecisionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))
        self.addCleanup(self.store.close)

    def test_every_fact_is_labelled_ordered_and_present(self) -> None:
        report = market_at_decision(case("case_market", NOW, facts=dict(FULL)))

        self.assertEqual(report["seen_at"], "2026-12-01T11:59:59Z")
        self.assertEqual(
            [row["key"] for row in report["facts"]],
            [key for key, _, _ in MARKET_FACTS],
        )
        facts = _facts(report)
        self.assertEqual(facts["price_usd"]["value"], 0.00042)
        self.assertEqual(facts["price_usd"]["label"], "Price")
        self.assertEqual(facts["price_usd"]["unit"], "usd")
        self.assertEqual(facts["pool_age_min"]["unit"], "minutes")
        self.assertEqual(facts["buys_24h"]["value"], 812.0)
        self.assertEqual(facts["sells_24h"]["unit"], "count")
        for row in report["facts"]:
            self.assertEqual(row["status"], "present", row)

    def test_facts_carry_the_source_they_were_read_from(self) -> None:
        facts = _facts(market_at_decision(case("case_source", NOW, facts=dict(FULL))))

        self.assertEqual(facts["price_usd"]["source"], "coingecko_onchain")
        self.assertEqual(facts["liquidity_usd"]["source"], "coingecko_onchain")
        # The eval builder writes volume from CoinGecko's hourly OHLCV buckets and says so.
        self.assertEqual(facts["volume_usd"]["source"], "coingecko")

        named = dict(FULL, liquidity_usd_source="coingecko_onchain_pools")
        facts = _facts(market_at_decision(case("case_named", NOW, facts=named)))
        self.assertEqual(facts["liquidity_usd"]["source"], "coingecko_onchain_pools")
        self.assertEqual(facts["price_usd"]["source"], "coingecko_onchain")

    def test_read_time_comes_from_the_fact_then_the_snapshot(self) -> None:
        facts = _facts(
            market_at_decision(
                case(
                    "case_read_at",
                    NOW,
                    facts=dict(FULL, volume_usd_as_of="2026-12-01T11:45:00Z", price_usd_at="2026-12-01T11:59:30Z"),
                )
            )
        )

        self.assertEqual(facts["volume_usd"]["known_at"], "2026-12-01T11:45:00Z")
        self.assertEqual(facts["price_usd"]["known_at"], "2026-12-01T11:59:30Z")
        self.assertEqual(facts["liquidity_usd"]["known_at"], "2026-12-01T11:59:59Z")

    def test_a_fact_the_snapshot_never_carried_is_missing_not_zero(self) -> None:
        report = market_at_decision(case("case_bare", NOW, facts={"price_usd": 0.00042, "liquidity_usd_status": "ok"}))
        facts = _facts(report)

        self.assertEqual(facts["price_usd"]["value"], 0.00042)
        self.assertEqual(facts["price_usd"]["status"], "present")
        for key in ("liquidity_usd", "volume_usd", "pool_age_min", "buys_24h", "sells_24h"):
            self.assertIsNone(facts[key]["value"], key)
            self.assertEqual(facts[key]["status"], "missing", key)
            self.assertIsNone(facts[key]["known_at"], key)

    def test_a_non_numeric_read_is_missing_rather_than_coerced(self) -> None:
        report = market_at_decision(
            case("case_text", NOW, facts={"price_usd": "0.00042", "liquidity_usd": True, "volume_usd": None})
        )
        facts = _facts(report)

        for key in ("price_usd", "liquidity_usd", "volume_usd"):
            self.assertIsNone(facts[key]["value"], key)
            self.assertEqual(facts[key]["status"], "missing", key)

    def test_stored_regime_tags_are_reported_as_stored(self) -> None:
        report = market_at_decision(
            case("case_stored", NOW, facts=dict(FULL, regime_tags=["low_liquidity", "thin_volume"]))
        )

        self.assertEqual(report["regime_tags"], ["low_liquidity", "thin_volume"])
        self.assertFalse(report["regime_derived"])

    def test_regime_tags_are_derived_when_the_writer_stored_none(self) -> None:
        report = market_at_decision(case("case_derived", NOW, facts=dict(FULL)))

        self.assertEqual(report["regime_tags"], ["low_liquidity", "thin_volume"])
        self.assertTrue(report["regime_derived"])

    def test_a_bare_snapshot_derives_no_tags(self) -> None:
        report = market_at_decision(case("case_no_regime", NOW, facts={}))

        self.assertEqual(report["regime_tags"], [])
        self.assertTrue(report["regime_derived"])

    def test_case_detail_carries_the_market_block(self) -> None:
        self.store.record_case(case("case_detail", NOW, facts=dict(FULL)))

        response = get_case(_context(self.store), "case_detail")
        body = json.loads(response.body)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["market"]["seen_at"], "2026-12-01T11:59:59Z")
        self.assertEqual([row["key"] for row in body["market"]["facts"]], [key for key, _, _ in MARKET_FACTS])
        self.assertEqual(body["market"]["regime_tags"], ["low_liquidity", "thin_volume"])
        # A reader that models only the case fields still reads the body that carries the block.
        read_back = CaseRead.model_validate(body)
        self.assertEqual(read_back.id, "case_detail")
        self.assertEqual(read_back.snapshot.facts["price_usd"], 0.00042)


if __name__ == "__main__":
    unittest.main()
