"""The decision layer. A playbook prefers a take; it never revokes a skip rule."""

from __future__ import annotations

import unittest
from datetime import timedelta

from prior.core.models import Attribution, Outcome, RuleEffect, RuleVersion
from prior.services.policy import PROCEED, SKIP, decide
from prior.services.similar import Neighbour
from tests.prior_factory import case, rule, utc

WHEN = utc(2026, 12, 1, 9, 0, 0)
FACTS = {"top10_holders_pct": 20, "liquidity_usd": 40_000.0, "price_usd": 1.0}


def _settled_neighbour(token: str, *, label: str, excess_pct: float | None) -> Neighbour:
    """A lookalike that settled before the cutoff, priced unless the attribution is absent."""

    settled_at = WHEN - timedelta(hours=2)
    case_id = f"case_neighbour_{token}"
    item = case(case_id, WHEN - timedelta(hours=3), facts={**FACTS, "top10_holders_pct": 30})
    attribution = (
        None
        if excess_pct is None
        else Attribution(
            benchmark="SOL",
            benchmark_return_pct=1.0,
            excess_return_pct=excess_pct,
            decision_return_pct=excess_pct - 1.0,
            decision_quality=excess_pct / 100.0,
        )
    )
    settled = Outcome(
        case_id=case_id,
        version=1,
        settled_at=settled_at,
        settled_by="manual",
        label=label,
        known_at=settled_at,
        attribution=attribution,
        synthetic=True,
        inputs=(case_id,),
    )
    return Neighbour(case=item.model_copy(update={"outcome": settled}), similarity=0.9)


def _losing_neighbour(token: str = "a") -> Neighbour:
    return _settled_neighbour(token, label="loss", excess_pct=-6.0)


def _winning_neighbour(token: str) -> Neighbour:
    return _settled_neighbour(token, label="win", excess_pct=4.0)


def _losses(*tokens: str) -> tuple[Neighbour, ...]:
    return tuple(_losing_neighbour(token) for token in tokens)


def _playbook(value: float = 45.0) -> RuleVersion:
    return rule(
        "rv_playbook",
        WHEN - timedelta(minutes=10),
        ("case_evidence",),
        effect="prefer",
        op="<=",
        value=value,
        handle="P-1",
    ).model_copy(update={"kind": "playbook", "effect": RuleEffect(type="prefer")})


class DecideTests(unittest.TestCase):
    def test_a_losing_lookalike_skips_on_its_own(self) -> None:
        self.assertEqual(decide(FACTS, rules=(), neighbours=_losses("a", "b"), cutoff=WHEN), (SKIP, None))

    def test_a_sole_losing_lookalike_is_not_evidence(self) -> None:
        self.assertEqual(decide(FACTS, rules=(), neighbours=(_losing_neighbour(),), cutoff=WHEN), (PROCEED, None))

    def test_one_loss_beside_two_winners_proceeds(self) -> None:
        neighbours = (_losing_neighbour("a"), _winning_neighbour("b"), _winning_neighbour("c"))
        self.assertEqual(decide(FACTS, rules=(), neighbours=neighbours, cutoff=WHEN), (PROCEED, None))

    def test_three_losses_of_three_refuse(self) -> None:
        self.assertEqual(decide(FACTS, rules=(), neighbours=_losses("a", "b", "c"), cutoff=WHEN), (SKIP, None))

    def test_an_unpriced_settled_lookalike_does_not_count_toward_the_share(self) -> None:
        neighbours = (_losing_neighbour("a"), _settled_neighbour("b", label="win", excess_pct=None))
        self.assertEqual(decide(FACTS, rules=(), neighbours=neighbours, cutoff=WHEN), (PROCEED, None))

    def test_a_playbook_that_fires_suppresses_the_lookalike_skip(self) -> None:
        self.assertEqual(
            decide(FACTS, rules=(_playbook(),), neighbours=_losses("a", "b", "c"), cutoff=WHEN), (PROCEED, None)
        )

    def test_a_playbook_that_does_not_fire_leaves_the_lookalike_skip_standing(self) -> None:
        self.assertEqual(
            decide(
                {**FACTS, "top10_holders_pct": 80},
                rules=(_playbook(),),
                neighbours=_losses("a", "b", "c"),
                cutoff=WHEN,
            ),
            (SKIP, None),
        )

    def test_a_skip_rule_still_beats_a_playbook_that_fires_beside_it(self) -> None:
        skip = rule("rv_skip", WHEN - timedelta(minutes=10), ("case_evidence",), value=60, handle="R-1")
        facts = {**FACTS, "top10_holders_pct": 80}
        self.assertEqual(decide(facts, rules=(_playbook(100.0), skip), neighbours=(), cutoff=WHEN), (SKIP, None))
        self.assertEqual(decide(facts, rules=(skip, _playbook(100.0)), neighbours=(), cutoff=WHEN), (SKIP, None))


if __name__ == "__main__":
    unittest.main()
