"""Condition matching and rule induction from settled cases.

Ported from origin/capy/propose-rule-versions-from: tests/test_consolidate.py,
over the smaller consolidate() that exists here (no ConsolidateConfig, no
text_agrees). The behaviors: conditions fail closed, `in` is membership,
future-known facts are missing, and only non-skip under-performers over the
evidence floor can induce a rule, which is written `proposed` and never
promoted.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from prior.core.conditions import matches
from prior.core.models import Attribution
from prior.services.consolidate import MIN_EVIDENCE, consolidate, promotable
from prior.services.gate_stats import split
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, outcome, utc

WHEN = utc(2026, 12, 1, 12, 0, 0)
LATER = WHEN + timedelta(days=30)


def draft(condition, cases) -> str:
    return f"Synthetic rule for {condition}. Evidence: {len(cases)} settled cases. Not promoted."


class ConditionShapeTests(unittest.TestCase):
    def test_a_missing_fact_does_not_match_and_does_not_raise(self) -> None:
        condition = {"all": [{"fact": "top10_holders_pct", "op": ">", "value": 60}]}
        self.assertFalse(matches(condition, {}, WHEN))
        self.assertFalse(matches(condition, {"top10_holders_pct": None}, WHEN))
        self.assertFalse(matches(condition, {"liquidity_usd": 10}, WHEN))
        self.assertFalse(matches(condition, {"top10_holders_pct": "high"}, WHEN))
        self.assertFalse(matches(None, {"top10_holders_pct": 80}, WHEN))

    def test_all_fails_closed_when_one_branch_is_missing(self) -> None:
        condition = {
            "all": [
                {"fact": "top10_holders_pct", "op": ">", "value": 60},
                {"fact": "liquidity_usd", "op": ">", "value": 1000},
            ]
        }
        self.assertTrue(matches(condition, {"top10_holders_pct": 80, "liquidity_usd": 2000}, WHEN))
        self.assertFalse(matches(condition, {"top10_holders_pct": 80}, WHEN))
        self.assertFalse(matches({"all": []}, {"top10_holders_pct": 80}, WHEN))
        self.assertFalse(matches({"all": "yes"}, {"top10_holders_pct": 80}, WHEN))

    def test_any_matches_when_one_branch_is_present(self) -> None:
        condition = {
            "any": [
                {"fact": "top10_holders_pct", "op": ">", "value": 60},
                {"fact": "liquidity_usd", "op": "<", "value": 500},
            ]
        }
        self.assertTrue(matches(condition, {"liquidity_usd": 100}, WHEN))
        self.assertTrue(matches(condition, {"top10_holders_pct": 70}, WHEN))
        self.assertFalse(matches(condition, {"top10_holders_pct": 10}, WHEN))
        self.assertFalse(matches({"any": []}, {"top10_holders_pct": 80}, WHEN))

    def test_not_inverts_and_propagates_missing(self) -> None:
        condition = {"not": {"fact": "top10_holders_pct", "op": ">", "value": 60}}
        self.assertTrue(matches(condition, {"top10_holders_pct": 10}, WHEN))
        self.assertFalse(matches(condition, {"top10_holders_pct": 80}, WHEN))
        self.assertFalse(matches(condition, {}, WHEN))

    def test_in_is_membership_not_substring(self) -> None:
        condition = {"fact": "venue", "op": "in", "value": ["jup", "raydium"]}
        self.assertTrue(matches(condition, {"venue": "jup"}, WHEN))
        self.assertFalse(matches(condition, {"venue": "jupiter"}, WHEN))
        self.assertFalse(matches({"fact": "venue", "op": "in", "value": "jup"}, {"venue": "jup"}, WHEN))

    def test_the_comparison_ops(self) -> None:
        for op, held, right, expected in (
            (">", 80, 60, True),
            (">", 60, 60, False),
            (">=", 60, 60, True),
            ("<", 10, 20, True),
            ("<=", 20, 20, True),
            ("==", 60, 60, True),
            ("==", 60, 60.0, True),
            ("==", 60, 61, False),
            ("!=", 60, 61, True),
        ):
            self.assertEqual(matches({"fact": "x", "op": op, "value": right}, {"x": held}, WHEN), expected, op)
        self.assertFalse(matches({"fact": "x", "op": ">", "value": 1}, {"x": True}, WHEN))

    def test_an_unknown_or_malformed_condition_does_not_match(self) -> None:
        self.assertFalse(matches({"fact": "x", "op": "~=", "value": 1}, {"x": 2}, WHEN))
        self.assertFalse(matches({}, {"x": 2}, WHEN))
        self.assertFalse(matches({"fact": "x", "op": ">", "value": "high"}, {"x": 2}, WHEN))
        self.assertFalse(matches({"fact": 3, "op": ">", "value": 1}, {"x": 2}, WHEN))

    def test_a_future_known_fact_is_missing_at_the_cutoff(self) -> None:
        condition = {"fact": "top10_holders_pct", "op": ">", "value": 60}
        wrapped = {"top10_holders_pct": {"value": 80, "known_at": WHEN + timedelta(days=1)}}
        self.assertFalse(matches(condition, wrapped, WHEN))
        self.assertTrue(matches(condition, wrapped, WHEN + timedelta(days=2)))
        self.assertFalse(matches({"fact": "x", "op": ">", "value": 1}, {"x": {"value": 5, "known_at": "not-a-time"}}, WHEN))


class InductionTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "prior.db"

    def _pair(
        self,
        case_id: str,
        index: int,
        *,
        action: str,
        label: str,
        pnl_usd: float,
        excess: float,
        benchmark: float | None = None,
        decision_return_pct: float | None = None,
        facts=None,
    ):
        when = WHEN + timedelta(hours=index)
        return case(
            case_id,
            when,
            action=action,
            facts=facts or {"top10_holders_pct": 90, "liquidity_usd": 20000, "price_usd": 1},
        ), outcome(case_id, when + timedelta(minutes=30), label=label).model_copy(
            update={
                "pnl_usd": pnl_usd,
                "attribution": Attribution(
                    benchmark="SOL",
                    benchmark_return_pct=pnl_usd - excess if benchmark is None else benchmark,
                    excess_return_pct=excess,
                    decision_return_pct=decision_return_pct if decision_return_pct is not None else pnl_usd,
                ),
            }
        )

    def _loss(self, case_id: str, index: int, *, action: str = "buy", facts=None):
        return self._pair(case_id, index, action=action, label="loss", pnl_usd=-10.0, excess=-5.0, facts=facts)

    def _skip(self, case_id: str, index: int, *, benchmark_return_pct: float = 1.0, facts=None):
        return self._pair(
            case_id,
            index,
            action="skip",
            label="runner_missed",
            pnl_usd=0.0,
            excess=-benchmark_return_pct,
            benchmark=benchmark_return_pct,
            facts=facts,
        )

    def _win(self, case_id: str, index: int, *, facts=None):
        return self._pair(case_id, index, action="buy", label="win", pnl_usd=10.0, excess=5.0, facts=facts)

    _LIQUIDITY = (20000, 30000, 40000, 50000, 60000, 70000, 80000, 90000)
    _SOL = (100, 200, 300, 400, 500, 600, 700, 800, 900)

    def _spread(self, index: int) -> dict:
        return {
            "top10_holders_pct": 60 + 5 * (index % 7),
            "liquidity_usd": self._LIQUIDITY[index % len(self._LIQUIDITY)],
            "sol_price_usd": self._SOL[(index // len(self._LIQUIDITY)) % len(self._SOL)],
            "price_usd": 1,
        }

    def _below(self, index: int) -> dict:
        return {"top10_holders_pct": 20, "liquidity_usd": 10000, "sol_price_usd": self._SOL[index], "price_usd": 1}

    def _record(self, store: Store, pairs) -> None:
        for item, settled in pairs:
            store.record_case(item)
            store.record_outcome(settled)

    def test_a_short_history_proposes_nothing(self) -> None:
        store = Store(self.path)
        self.addCleanup(store.close)
        self._record(store, [self._loss(f"case_{index}", index) for index in range(MIN_EVIDENCE - 1)])
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=draft)
        self.assertEqual(result.proposed, ())
        self.assertEqual(result.candidates_tried, 0)
        self.assertEqual(len(result.considered), MIN_EVIDENCE - 1)

    def test_a_numeric_cluster_proposes_on_its_numeric_fact(self) -> None:
        """Forty independent situations over a holdout the gate can lean on.

        Each loss carries its own banded liquidity and SOL price, so the fired
        cluster is forty situations rather than one repeated setup, and each
        win sits below the liquidity floor the losses share, so the fired set
        is the losses alone. The id-hash holdout carries thirteen of those
        situations, above the ten a holdout needs, and the proposal is the
        threshold the evidence shares. Every fact the losses share is priced as
        a candidate of its own, so the family is the facts on offer, not one
        condition the derivation picked before the correction saw anything. The
        floor the whole book of losses shares fires all forty and is refused as
        a blanket; the narrower cut the same fact supports is the proposal.
        """

        pairs = [self._loss(f"loss_{index}", index, facts=self._spread(index)) for index in range(40)]
        pairs += [self._win(f"win_{index}", 40 + index, facts=self._below(index)) for index in range(8)]
        store = Store(self.path)
        self.addCleanup(store.close)
        self._record(store, pairs)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=draft)
        self.assertEqual(result.family, 4)
        self.assertEqual(result.candidates_tried, result.family)
        self.assertEqual(len(result.proposed), 1)
        version = result.proposed[0]
        self.assertEqual(version.status, "proposed")
        self.assertEqual(version.effect.type, "skip")
        self.assertEqual(version.agent_id, AGENT)
        self.assertEqual(version.handle, "R-liquidity_usd-ge-25000")
        self.assertEqual(version.condition, {"all": [{"fact": "liquidity_usd", "op": ">=", "value": 25000.0}]})
        self.assertIn("liquidity_usd", version.text)
        blanket = {screen.handle: screen for screen in result.screened}["R-liquidity_usd-ge-20000"]
        self.assertEqual(blanket.rejected[0], f"blanket:{blanket.stats.fired}/{len(result.considered)}")
        train, _ = split(result.considered)
        self.assertEqual(
            set(version.evidence),
            {
                item.id
                for item in train
                if item.outcome.attribution.decision_return_pct < 0 and item.snapshot.facts["liquidity_usd"] >= 25000
            },
        )
        self.assertEqual([item.status for item in store.rule_versions(LATER)], ["proposed"])

    def test_a_condition_that_selects_losing_favourites_proposes_its_skip(self) -> None:
        """A favourite bet's own excess is zero by construction; its skip's is not.

        Each entry took the side the benchmark held and lost it, so every
        recorded excess is exactly zero and no condition on this book can claim
        an edge from the excess the entries wrote down. Scored as the skip it
        proposes, the same entries would have held nothing against a benchmark
        that fell a hundred points, and the run proposes. Twenty flat cases sit
        below the floor the favourites share, so the floor fires forty of the
        sixty-eight considered cases and is not a blanket, and the one band
        above it holds fewer than the minimum evidence, so no narrower cut of
        the same fact is derivable.
        """

        pairs = [
            self._pair(
                f"favourite_{index}",
                index,
                action="buy",
                label="resolved_no",
                pnl_usd=-100.0,
                excess=0.0,
                benchmark=-100.0,
                decision_return_pct=-100.0,
                facts={
                    "top10_holders_pct": 60 + 5 * (index % 7),
                    "liquidity_usd": self._LIQUIDITY[0] if index < 33 else self._LIQUIDITY[-1],
                    "sol_price_usd": self._SOL[index % len(self._SOL)],
                    "price_usd": 1,
                },
            )
            for index in range(40)
        ]
        pairs += [self._win(f"win_{index}", 40 + index, facts=self._below(index)) for index in range(8)]
        pairs += [
            self._pair(
                f"flat_{index}",
                48 + index,
                action="buy",
                label="flat",
                pnl_usd=0.0,
                excess=0.0,
                decision_return_pct=0.0,
                facts=self._below(index % len(self._SOL)),
            )
            for index in range(20)
        ]
        store = Store(self.path)
        self.addCleanup(store.close)
        self._record(store, pairs)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=draft)
        self.assertEqual(len(result.proposed), 1)
        screen = result.screened[0]
        self.assertEqual(screen.rejected, ())
        self.assertEqual(screen.statistic, "skipped")
        self.assertEqual(screen.realized.mean_edge, 0.0)
        self.assertAlmostEqual(screen.counterfactual.mean_edge, 100.0)
        self.assertEqual(result.proposed[0].effect.type, "skip")

    def test_a_skip_case_never_counts_as_r_evidence(self) -> None:
        skipped = [self._loss(f"skip_{index}", index, action="skip") for index in range(MIN_EVIDENCE - 1)]
        store = Store(self.path)
        self.addCleanup(store.close)
        self._record(store, [*skipped, self._loss("under", MIN_EVIDENCE)])
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=draft)
        self.assertEqual(result.proposed, ())
        self.assertEqual(result.candidates_tried, 0)
        self.assertEqual(len(result.considered), MIN_EVIDENCE)

    def test_a_skipped_case_does_not_pad_the_matched_denominator(self) -> None:
        """Forty-eight considered cases, an empty holdout, and eight real losses.

        The forty skips carry no outcome to hold out on and answer the same
        facts, so the split leaves zero situations to test and the gate refuses
        even though forty non-skip cases look like plenty. The fired count stays
        at the eight losses that actually matched. The skips sit below the
        liquidity the losses share, so the conditions the losses allow cover
        every observation in the book: the blanket share is measured against the
        observations, not the book, so both candidates are refused for covering
        it and for the empty holdout.
        """

        pairs = [
            self._loss(f"under_{index}", index, facts={"top10_holders_pct": 90, "liquidity_usd": 20000, "price_usd": 1})
            for index in range(MIN_EVIDENCE)
        ]
        pairs += [
            self._skip(
                f"skip_{index}",
                MIN_EVIDENCE + index,
                benchmark_return_pct=-1.0,
                facts={"top10_holders_pct": 20, "liquidity_usd": 10000, "price_usd": 1},
            )
            for index in range(5 * MIN_EVIDENCE)
        ]
        store = Store(self.path)
        self.addCleanup(store.close)
        self._record(store, pairs)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=draft)
        self.assertEqual(len(result.considered), 6 * MIN_EVIDENCE)
        self.assertEqual(result.family, 2)
        self.assertEqual(result.candidates_tried, 2)
        self.assertEqual(result.screened[0].handle, "R-liquidity_usd-ge-20000")
        self.assertEqual(result.proposed, ())
        self.assertEqual(result.screened[0].rejected, ("blanket:8/8", "no_holdout"))
        self.assertEqual(result.screened[1].rejected, ("blanket:8/8", "no_holdout"))
        self.assertEqual(result.screened[0].stats.fired, MIN_EVIDENCE)

    def test_skipped_runner_misses_do_not_carry_the_gate(self) -> None:
        """Runner-miss skips never carry a candidate over the gate.

        The sixteen losses share one situation, so their candidate's effective
        sample is one situation and fails `MIN_EFFECTIVE`. Since the tiered
        gate, that soft-only failure surfaces as a written provisional rule
        (advises `size_down`, never a hard skip) rather than vanishing — but
        it is the sixteen losses, never the forty runner-miss skips, that get
        it there: the fired count is the losses alone, because a skip is not
        an observation of the rule. No candidate is validated.
        """
        pairs = [
            self._loss(f"under_{index}", index, facts={"top10_holders_pct": 90, "liquidity_usd": 20000, "price_usd": 1})
            for index in range(2 * MIN_EVIDENCE)
        ]
        pairs += [
            self._win(f"win_{index}", 2 * MIN_EVIDENCE + index, facts=self._below(index % len(self._SOL)))
            for index in range(3 * MIN_EVIDENCE)
        ]
        pairs += [
            self._skip(f"skip_{index}", 5 * MIN_EVIDENCE + index, facts=self._below(index % len(self._SOL)))
            for index in range(5 * MIN_EVIDENCE)
        ]
        store = Store(self.path)
        self.addCleanup(store.close)
        self._record(store, pairs)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=draft)
        self.assertEqual(len(result.considered), 10 * MIN_EVIDENCE)
        self.assertEqual(result.candidates_tried, 2)
        self.assertEqual(
            result.screened[0].stats.fired,
            len([case for case in result.considered if case.id.startswith("under_")]),
        )
        # Nothing validated: the only proposal is the provisional liquidity
        # rule the sixteen losses carry on their own, soft-failing n_effective.
        self.assertEqual([version.tier for version in result.proposed], ["provisional"])
        self.assertEqual(result.proposed[0].handle, "R-liquidity_usd-ge-20000")
        self.assertEqual(result.proposed[0].condition, {"all": [{"fact": "liquidity_usd", "op": ">=", "value": 20000.0}]})
        self.assertEqual(result.screened[0].soft_rejected, ("n_effective",))
        self.assertEqual([version.tier for version in store.rule_versions(LATER)], ["provisional"])

    def test_an_outcome_known_after_the_cutoff_is_not_evidence(self) -> None:
        pairs = [self._loss(f"case_{index}", index) for index in range(MIN_EVIDENCE)]
        item, settled = pairs[-1]
        pairs[-1] = (item, settled.model_copy(update={"known_at": LATER + timedelta(days=1)}))
        store = Store(self.path)
        self.addCleanup(store.close)
        self._record(store, pairs)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=draft)
        self.assertEqual(result.proposed, ())
        self.assertEqual(len(result.considered), MIN_EVIDENCE - 1)

    def test_a_cluster_that_matches_every_ordinary_price_is_not_promotable(self) -> None:
        self.assertFalse(promotable({"all": [{"fact": "no_price_usd", "op": ">=", "value": 0}]}, WHEN))
        self.assertFalse(promotable({"all": [{"fact": "price_usd", "op": ">", "value": 0}]}, WHEN))
        self.assertFalse(promotable({"all": []}, WHEN))
        self.assertFalse(promotable({}, WHEN))
        self.assertTrue(promotable({"all": [{"fact": "top10_holders_pct", "op": ">", "value": 60}]}, WHEN))

    def test_no_price_usd_ge_zero_is_never_proposed(self) -> None:
        pairs = [
            self._loss(f"case_{index}", index, facts={"no_price_usd": 0})
            for index in range(MIN_EVIDENCE)
        ]
        store = Store(self.path)
        self.addCleanup(store.close)
        self._record(store, pairs)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=draft)
        self.assertEqual(result.proposed, ())
        self.assertEqual(result.candidates_tried, 0)
        self.assertEqual(store.rule_versions(LATER), ())

    def test_a_price_condition_the_cluster_does_not_share_is_never_proposed(self) -> None:
        pairs = [
            self._loss(f"case_{index}", index, facts={"no_price_usd": 0, "price_usd": 1})
            for index in range(MIN_EVIDENCE)
        ]
        store = Store(self.path)
        self.addCleanup(store.close)
        self._record(store, pairs)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=draft)
        cited = [leaf["fact"] for item in result.proposed for leaf in item.condition["all"]]
        self.assertNotIn("no_price_usd", cited)
        for item in result.proposed:
            self.assertTrue(promotable(item.condition, LATER))
            self.assertEqual(item.status, "proposed")

    def test_consolidation_does_not_mutate_the_cases_it_reads(self) -> None:
        store = Store(self.path)
        self.addCleanup(store.close)
        self._record(store, [self._loss(f"case_{index}", index) for index in range(MIN_EVIDENCE)])
        before = [(item.id, item.action, dict(item.snapshot.facts)) for item in store.cases(LATER)]
        consolidate(store, now=LATER, agent_id=AGENT, draft=draft)
        after = [(item.id, item.action, dict(item.snapshot.facts)) for item in store.cases(LATER)]
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
