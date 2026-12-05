"""Neighbour similarity weighs how close the values are, not only that the keys match."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from prior.core.models import Attribution, Outcome
from prior.services.policy import PROCEED, decide
from prior.services.similar import SIMILARITY_FLOOR, nearest, similarity
from tests.prior_factory import case, utc

NOW = utc(2026, 12, 1, 12)
FOCAL = {"liquidity_usd": 5_316_086.906069014, "sol_price_usd": 55.91}


def neighbour_case(
    case_id: str,
    when: datetime,
    *,
    liquidity: float,
    label: str = "loss",
    excess: float | None = -0.48,
    status: str = "settled",
) -> object:
    built = case(case_id, when, facts={"liquidity_usd": liquidity})
    known = when + timedelta(minutes=30)
    outcome = Outcome(
        case_id=case_id,
        version=1,
        settled_at=known,
        settled_by="manual",
        label=label,
        known_at=known,
        status=status,
        synthetic=True,
        inputs=(case_id,),
        attribution=Attribution(excess_return_pct=excess, decision_return_pct=excess),
    )
    return built.model_copy(update={"outcome": outcome})


class ValueAwareSimilarityTests(unittest.TestCase):
    def test_an_unrelated_loss_is_not_retrieved_and_does_not_gate(self) -> None:
        far = neighbour_case("case_far", NOW - timedelta(hours=3), liquidity=575_969.8558077936)
        near = neighbour_case(
            "case_near",
            NOW - timedelta(hours=2),
            liquidity=4_398_368.439304626,
            label="flat",
            excess=None,
            status="partially_settled",
        )
        found = nearest(FOCAL, (far, near), as_of=NOW, mint="focal-mint")
        self.assertEqual([item.case.id for item in found], ["case_near"])
        self.assertLess(similarity(FOCAL, far.snapshot.facts), SIMILARITY_FLOOR)
        self.assertEqual(decide(FOCAL, rules=(), neighbours=found, cutoff=NOW), (PROCEED, None))

    def test_a_near_identical_market_stays_a_neighbour(self) -> None:
        same = neighbour_case("case_same", NOW - timedelta(hours=3), liquidity=5_316_086.906069014)
        close = neighbour_case("case_close", NOW - timedelta(hours=2), liquidity=5_100_000.0)
        self.assertEqual(similarity(FOCAL, same.snapshot.facts), 1.0)
        found = nearest(FOCAL, (same, close), as_of=NOW, mint="focal-mint")
        self.assertEqual([item.case.id for item in found], ["case_same", "case_close"])
        self.assertGreaterEqual(found[1].similarity, 0.95)
        self.assertLess(found[1].similarity, found[0].similarity)

    def test_the_same_schema_at_a_wildly_different_magnitude_falls_below_the_floor(self) -> None:
        far = neighbour_case("case_far", NOW - timedelta(hours=2), liquidity=100_000.0)
        self.assertLess(similarity(FOCAL, far.snapshot.facts), SIMILARITY_FLOOR)
        self.assertEqual(nearest(FOCAL, (far,), as_of=NOW, mint="focal-mint"), ())

    def test_a_case_settled_after_as_of_is_never_a_neighbour(self) -> None:
        late = neighbour_case("case_late", NOW - timedelta(hours=2), liquidity=5_316_086.906069014)
        settled_later = late.model_copy(
            update={"outcome": late.outcome.model_copy(update={"known_at": NOW + timedelta(minutes=1)})}
        )
        self.assertEqual(nearest(FOCAL, (settled_later,), as_of=NOW, mint="focal-mint"), ())
        self.assertEqual(
            [item.case.id for item in nearest(FOCAL, (late,), as_of=NOW, mint="focal-mint")],
            ["case_late"],
        )


if __name__ == "__main__":
    unittest.main()
