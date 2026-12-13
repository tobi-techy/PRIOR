"""Consolidation proposes rule versions from settled cases. It promotes nothing."""

from __future__ import annotations

import copy
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from prior.core.models import (
    Attribution,
    Case,
    Outcome,
    Recalled,
    RetrievedItem,
    RuleEffect,
    RuleVersion,
)
from prior.services.benchmark import prediction_benchmark_return
from prior.services.consolidate import (
    FDR_Q,
    MIN_EVIDENCE,
    benjamini_hochberg_q,
    consolidate,
    promotable,
)
from prior.services.gate_stats import split
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, utc

WHEN = utc(2026, 11, 1, 12, 0, 0)
LATER = utc(2026, 12, 5, 12, 0, 0)
DRAFT_TEXT = "injected"
FACT = "top10_holders_pct"


def _case(
    case_id: str,
    day: int,
    *,
    action: str = "buy",
    facts: dict | None = None,
    recalled: Recalled | None = None,
    agent: str = AGENT,
) -> Case:
    item = case(
        case_id,
        WHEN + timedelta(days=day),
        facts={FACT: 70, "price_usd": 1} if facts is None else facts,
        action=action,
        recalled=recalled,
    )
    return item if agent == AGENT else item.model_copy(update={"agent_id": agent})


def _outcome(
    case_id: str,
    day: int,
    *,
    label: str = "loss",
    excess: float | None = -12.0,
    decision: float | None = None,
    status: str = "settled",
    known_day: int | None = None,
    no_attribution: bool = False,
    benchmark: float = -1.0,
) -> Outcome:
    settled_at = WHEN + timedelta(days=day, hours=2)
    known_day = day if known_day is None else known_day
    decision_return = None if excess is None else (excess + benchmark if decision is None else decision)
    return Outcome(
        case_id=case_id,
        version=1,
        settled_at=settled_at,
        settled_by="manual",
        label=label,
        known_at=WHEN + timedelta(days=known_day, hours=2),
        attribution=None
        if no_attribution
        else Attribution(
            benchmark="SOL",
            benchmark_return_pct=benchmark,
            excess_return_pct=excess,
            decision_return_pct=decision_return,
            decision_quality=None if excess is None else excess / 100,
        ),
        synthetic=True,
        inputs=(case_id,),
        status=status,
    )


def _record(store: Store, pairs: list[tuple[Case, Outcome | None]]) -> None:
    for item, settled in pairs:
        store.record_case(item)
        if settled is not None:
            store.record_outcome(settled)


def _losses(count: int, *, start: int = 0, prefix: str = "case_loss") -> list[tuple[Case, Outcome | None]]:
    return [
        (_case(f"{prefix}_{index}", start + index), _outcome(f"{prefix}_{index}", start + index))
        for index in range(count)
    ]


LIQUIDITY = (20_000, 30_000, 40_000, 50_000, 60_000, 70_000, 80_000, 90_000)


def _spread_losses(count: int, *, start: int = 0) -> list[tuple[Case, Outcome | None]]:
    """`count` losses sharing the holders fact, each its own banded liquidity."""

    return [
        (
            _case(
                f"case_loss_{index}",
                start + index,
                facts={FACT: 70, "liquidity_usd": LIQUIDITY[index % len(LIQUIDITY)], "price_usd": 1},
            ),
            _outcome(f"case_loss_{index}", start + index),
        )
        for index in range(count)
    ]


def _wins_below(count: int, *, start: int) -> list[tuple[Case, Outcome | None]]:
    """`count` winners under the holders the losses share, so the skip has a contrast."""

    return [
        (
            _case(
                f"case_win_{index}",
                start + index,
                facts={FACT: 20, "liquidity_usd": LIQUIDITY[index % len(LIQUIDITY)], "price_usd": 1},
            ),
            _outcome(f"case_win_{index}", start + index, label="win", excess=5.0),
        )
        for index in range(count)
    ]


def _priced_book(with_holders: bool = True) -> list[tuple[Case, Outcome | None]]:
    """Losses sharing two facts, with winners that give each fact its own fired set.

    The liquidity cases are the ones the correction must hold in check: eight
    losses and four winners low on the ladder fire twelve cases, nine of them
    undoings, which is a p that clears the q on its own and does not clear it
    beside the holders fact the same losses share.
    """

    def facts(index: int, holders: int, liquidity: int) -> dict:
        shared = {FACT: holders} if with_holders else {}
        return {**shared, "liquidity_usd": liquidity}

    losses = [
        (
            _case(f"case_loss_{index}", index, facts=facts(index, 70, LIQUIDITY[index])),
            _outcome(f"case_loss_{index}", index),
        )
        for index in range(8)
    ]
    held = [
        (
            _case(f"case_held_win_{index}", 20 + index, facts=facts(index, 70, 10_000)),
            _outcome(
                f"case_held_win_{index}",
                20 + index,
                label="win",
                excess=5.0,
                benchmark=-1.0 if index < 2 else 1.0,
            ),
        )
        for index in range(7)
    ]
    cheap = [
        (
            _case(f"case_cheap_win_{index}", 30 + index, facts=facts(index, 20, LIQUIDITY[index])),
            _outcome(
                f"case_cheap_win_{index}",
                30 + index,
                label="win",
                excess=5.0,
                benchmark=-1.0 if index < 1 else 1.0,
            ),
        )
        for index in range(4)
    ]
    return losses + held + cheap


def _skip_rule(store: Store, rule_id: str, handle: str, value: float, *, effect: str = "skip") -> RuleVersion:
    seed = _case("case_seed", 0)
    store.record_case(seed)
    version = RuleVersion(
        id=rule_id,
        rule_id=rule_id,
        handle=handle,
        agent_id=AGENT,
        condition={"all": [{"fact": FACT, "op": ">=", "value": value}]},
        effect=RuleEffect(type="skip" if effect == "skip" else "prefer"),
        text="Synthetic skip rule.",
        evidence=("case_seed",),
        valid_from=WHEN,
        known_at=WHEN,
        status="current",
        synthetic=True,
    )
    store.record_rule(version)
    return version


def _recalled(rule_id: str, when: datetime) -> Recalled:
    return Recalled(
        trace_id="tr_fixture",
        cutoff=when,
        retrieved=(RetrievedItem(type="rule", id=rule_id, known_at=WHEN, matched=True),),
        max_known_at=WHEN,
    )


class _StoreMixin:
    def _store(self) -> Store:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "prior.db")
        self.addCleanup(store.close)
        return store


class PricedSearchTests(_StoreMixin, unittest.TestCase):
    def test_a_candidate_that_passes_alone_is_refused_once_the_search_is_priced(self) -> None:
        """The same condition fails the correction only because the search is priced.

        Alone, the liquidity candidate's p is its q and it clears the floor; with
        the holders fact the losses also share priced beside it, the same p comes
        back as a q above the floor, so the run cannot promote it.
        """

        store = self._store()
        _record(store, _priced_book())
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        # The conjunction (liquidity >= 20000 and holders >= 70) is priced in the
        # family too: its fired set is the eight losses alone, strictly purer
        # than either parent and evidence-qualified on the claimed side, so it
        # pays for the correction like any other hypothesis.
        self.assertEqual((result.family, result.candidates_tried), (3, 3))
        # The conjunction shares the parent's handle (its first leaf), so select
        # the parent screen by its single-leaf condition, not by handle.
        priced = next(
            screen
            for screen in result.screened
            if screen.condition == {"all": [{"fact": "liquidity_usd", "op": ">=", "value": 20000.0}]}
        )
        self.assertEqual(len(priced.evidence), MIN_EVIDENCE)
        self.assertLessEqual(priced.p_value or 1.0, FDR_Q)
        self.assertGreater(priced.q_value or 0.0, FDR_Q)
        self.assertIn("fdr", priced.rejected)
        self.assertEqual(result.proposed, ())

        alone = self._store()
        _record(alone, _priced_book(with_holders=False))
        control = consolidate(alone, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        self.assertEqual((control.family, control.candidates_tried), (1, 1))
        (passing,) = control.screened
        self.assertEqual(passing.handle, priced.handle)
        self.assertAlmostEqual(passing.p_value or 0.0, priced.p_value or 0.0)
        self.assertAlmostEqual(passing.q_value or 0.0, priced.p_value or 0.0)
        self.assertNotIn("fdr", passing.rejected)


class ProposalTests(_StoreMixin, unittest.TestCase):
    def test_eight_shared_losses_are_one_situation_and_the_run_stamps_its_reading(self) -> None:
        """A book one setup repeated offers no hypothesis, so nothing is priced.

        Eight losses on identical facts share only facts every case in the book
        answers, so every condition they allow would skip the whole book: the one
        condition the derivation can form is registered and priced, the blanket
        guard refuses it, and the run still stamps the reading it took with its
        own clock.
        """

        store = self._store()
        _record(store, _losses(MIN_EVIDENCE))
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        self.assertEqual(result.known_at, LATER)
        self.assertEqual(result.proposed, ())
        self.assertEqual(result.family, 1)
        self.assertEqual(result.candidates_tried, 1)
        self.assertEqual(len(result.screened), 1)
        self.assertEqual(result.screened[0].rejected[0], f"blanket:{MIN_EVIDENCE}/{MIN_EVIDENCE}")
        self.assertEqual(store.rule_versions(LATER), ())

    def test_only_settled_cases_known_by_the_run_are_considered(self) -> None:
        store = self._store()
        _record(store, _losses(MIN_EVIDENCE - 1))
        late = _case("case_late", MIN_EVIDENCE - 1)
        _record(store, [(late, _outcome("case_late", MIN_EVIDENCE - 1, known_day=60))])
        pending = _case("case_pending", MIN_EVIDENCE)
        _record(store, [(pending, _outcome("case_pending", MIN_EVIDENCE, status="open"))])
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        considered = tuple(item.id for item in result.considered)
        self.assertEqual(len(considered), MIN_EVIDENCE - 1)
        self.assertNotIn("case_late", considered)
        self.assertNotIn("case_pending", considered)
        self.assertEqual(result.proposed, ())

    def test_another_agents_cases_do_not_count(self) -> None:
        store = self._store()
        _record(store, _losses(MIN_EVIDENCE - 1))
        _record(
            store,
            [
                (_case("case_other", MIN_EVIDENCE - 1, agent="ag_other"), _outcome("case_other", MIN_EVIDENCE - 1)),
            ],
        )
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        self.assertEqual(result.proposed, ())

    def test_cases_that_share_no_numeric_fact_propose_nothing(self) -> None:
        store = self._store()
        _record(
            store,
            [
                (_case(f"case_thin_{index}", index, facts={"market_status": "open"}), _outcome(f"case_thin_{index}", index))
                for index in range(MIN_EVIDENCE)
            ],
        )
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        self.assertEqual(len(result.considered), MIN_EVIDENCE)
        self.assertEqual(result.proposed, ())
        self.assertEqual(result.candidates_tried, 0)

    def test_a_case_with_positive_excess_never_seeds_a_skip(self) -> None:
        store = self._store()
        _record(
            store,
            [
                (_case(f"case_win_{index}", index), _outcome(f"case_win_{index}", index, label="win", excess=9.0))
                for index in range(MIN_EVIDENCE)
            ],
        )
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        self.assertEqual(len(result.considered), MIN_EVIDENCE)
        self.assertEqual(result.proposed, ())

    def test_skipped_runner_misses_never_carry_the_rule_over_the_gate(self) -> None:
        losses = _losses(MIN_EVIDENCE)
        winners = [
            (
                _case(f"case_small_win_{index}", 100 + index, facts={FACT: 20, "price_usd": 1}),
                _outcome(f"case_small_win_{index}", 100 + index, label="win", excess=5.0),
            )
            for index in range(30)
        ]
        benchmark = prediction_benchmark_return(0.7, "yes")
        skipped = [
            (
                _case(
                    f"case_runner_missed_{index}",
                    200 + index,
                    action="skip",
                    facts={"implied_probability": 0.7, FACT: 70, "price_usd": 1},
                ),
                _outcome(
                    f"case_runner_missed_{index}",
                    200 + index,
                    label="resolved_yes",
                    excess=-benchmark,
                    decision=benchmark,
                ),
            )
            for index in range(40)
        ]

        run_at = LATER + timedelta(days=400)
        plain = self._store()
        _record(plain, losses + winners)
        without_skips = consolidate(plain, now=run_at, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)

        skipped_book = self._store()
        _record(skipped_book, losses + winners + skipped)
        with_skips = consolidate(skipped_book, now=run_at, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)

        self.assertEqual(len(with_skips.considered), len(losses) + len(winners) + len(skipped))
        self.assertEqual(without_skips.candidates_tried, 3)
        self.assertEqual(
            [screen.handle for screen in without_skips.screened],
            ["R-price_usd-ge-1", "R-top10_holders_pct-ge-70", "P-top10_holders_pct-le-45"],
        )
        self.assertEqual(without_skips.proposed, ())
        self.assertEqual(with_skips.proposed, ())
        self.assertEqual(
            [
                (screen.rejected, screen.stats, screen.holdout, screen.p_value)
                for screen in with_skips.screened
                if screen.handle == "R-top10_holders_pct-ge-70"
            ],
            [
                (screen.rejected, screen.stats, screen.holdout, screen.p_value)
                for screen in without_skips.screened
                if screen.handle == "R-top10_holders_pct-ge-70"
            ],
        )
        rule_screen = {screen.handle: screen for screen in with_skips.screened}["R-top10_holders_pct-ge-70"]
        self.assertEqual(rule_screen.rejected, ("no_holdout",))
        self.assertEqual(len(rule_screen.evidence), MIN_EVIDENCE)
        blanket = {screen.handle: screen for screen in without_skips.screened}["R-price_usd-ge-1"]
        self.assertEqual(blanket.rejected[0], f"blanket:{len(without_skips.considered)}/{len(without_skips.considered)}")

    def test_nothing_is_promoted_and_the_current_rule_stays_current(self) -> None:
        store = self._store()
        current = _skip_rule(store, "rv_current", "R-current", 40)
        _record(store, _spread_losses(MIN_EVIDENCE) + _wins_below(MIN_EVIDENCE, start=MIN_EVIDENCE))
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        self.assertEqual(result.proposed, ())
        self.assertEqual(result.screened[0].rejected, (f"blanket:{MIN_EVIDENCE * 2}/{MIN_EVIDENCE * 2}", "no_holdout"))
        stored = {version.id: version for version in store.rule_versions(LATER)}
        self.assertEqual(set(stored), {current.id})
        self.assertEqual(stored[current.id].status, "current")

    def test_the_injected_draft_sees_only_the_considered_cases(self) -> None:
        store = self._store()
        _record(store, _spread_losses(MIN_EVIDENCE) + _wins_below(MIN_EVIDENCE, start=MIN_EVIDENCE))
        seen: list[tuple[dict, tuple[str, ...]]] = []

        def draft(condition: dict, cases: tuple[Case, ...]) -> str:
            seen.append((condition, tuple(item.id for item in cases)))
            return DRAFT_TEXT

        result = consolidate(store, now=LATER, agent_id=AGENT, draft=draft)
        self.assertEqual(len(seen), len(result.screened))
        for (condition, ids), screen in zip(seen, result.screened):
            self.assertEqual(condition, screen.condition)
            self.assertEqual(ids, tuple(item.id for item in screen.evidence))
            self.assertTrue(set(ids) <= {item.id for item in result.considered})
        self.assertEqual(result.proposed, ())

    def test_the_supplied_cases_are_not_mutated(self) -> None:
        store = self._store()
        _record(store, _losses(MIN_EVIDENCE))
        before = copy.deepcopy(store.cases(LATER))
        consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        self.assertEqual(store.cases(LATER), before)


class TakeSideTests(_StoreMixin, unittest.TestCase):
    """The winners half of the book is a hypothesis too, and a playbook is how it writes."""

    _LADDER = tuple((1 + index % 9) * 10 ** (3 + index // 9) for index in range(24))

    def _book(self, store: Store) -> None:
        """Twenty-four losers above the holders level and twenty-four winners below it.

        Each case answers its own rung of the liquidity ladder, so the winners are
        their own situations and the holders fact is the one that separates them.
        """

        for index, liquidity in enumerate(self._LADDER):
            _record(
                store,
                [
                    (
                        _case(f"case_loss_{index}", index, facts={FACT: 70, "liquidity_usd": liquidity, "price_usd": 1}),
                        _outcome(f"case_loss_{index}", index),
                    ),
                    (
                        _case(f"case_win_{index}", index, facts={FACT: 20, "liquidity_usd": liquidity, "price_usd": 1}),
                        _outcome(f"case_win_{index}", index, label="win", excess=5.0),
                    ),
                ],
            )

    def test_the_winners_of_a_book_write_a_playbook_that_prefers_the_take(self) -> None:
        store = self._store()
        self._book(store)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        self.assertEqual(
            [(item.handle, item.kind, item.effect.type) for item in result.proposed],
            [
                ("R-top10_holders_pct-ge-70", "rule", "skip"),
                ("P-top10_holders_pct-le-45", "playbook", "prefer"),
            ],
        )
        playbook = result.proposed[1]
        self.assertEqual(playbook.rule_id, "playbook_P-top10_holders_pct-le-45")
        self.assertEqual(playbook.status, "proposed")
        self.assertEqual(playbook.condition, {"all": [{"fact": FACT, "op": "<=", "value": 45.0}]})
        self.assertTrue(all(case_id.startswith("case_win_") for case_id in playbook.evidence))
        self.assertEqual(len(playbook.evidence), 18)

    def test_the_playbook_is_screened_on_the_take_and_not_on_the_skip(self) -> None:
        store = self._store()
        self._book(store)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        screen = next(item for item in result.screened if item.handle == "P-top10_holders_pct-le-45")
        self.assertEqual(screen.statistic, "taken")
        self.assertEqual(screen.rejected, ())
        self.assertAlmostEqual(screen.stats.mean_edge, 5.0)
        self.assertEqual(screen.stats.fired, 24)
        self.assertEqual(result.family, 4)
        self.assertEqual(result.candidates_tried, 4)


class TooCautiousTests(_StoreMixin, unittest.TestCase):
    def _quiet_skips(self, store: Store, count: int, *, start: int = 14) -> None:
        """Skips the rule never refused, so the loosening is judged on a book it fired a share of."""

        for index in range(count):
            case_id = f"case_quiet_{index}"
            _record(
                store,
                [
                    (
                        _case(case_id, start + index, action="skip", facts={FACT: 20, "price_usd": 1}),
                        _outcome(case_id, start + index, label="flat", excess=0.0, decision=0.0),
                    )
                ],
            )

    def _recalled_skip(
        self,
        store: Store,
        rule_id: str,
        count: int,
        *,
        label: str,
        start: int = 10,
        excess: float | None,
        name: str | None = None,
    ) -> None:
        stem = name or label
        for index in range(count):
            case_id = f"case_{stem}_{index}"
            when = WHEN + timedelta(days=start + index)
            _record(
                store,
                [
                    (
                        _case(case_id, start + index, action="skip", recalled=_recalled(rule_id, when)),
                        _outcome(
                            case_id,
                            start + index,
                            label=label,
                            excess=excess,
                        ),
                    )
                ],
            )

    def test_a_rule_that_missed_more_runners_than_it_saved_is_loosened(self) -> None:
        store = self._store()
        rule = _skip_rule(store, "rv_tight", "R-tight", 40)
        self._quiet_skips(store, 20)
        self._recalled_skip(store, rule.id, 5, label="runner_missed", excess=-5.0)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        loosened = [item for item in result.proposed if item.handle == "R-tight-loose"]
        self.assertEqual(len(loosened), 1)
        self.assertEqual(loosened[0].status, "proposed")
        self.assertEqual(loosened[0].valid_from, LATER)
        self.assertEqual(loosened[0].known_at, LATER)
        self.assertGreater(loosened[0].condition["all"][0]["value"], 40)
        self.assertEqual(loosened[0].evidence, tuple(f"case_runner_missed_{index}" for index in range(5)))
        self.assertEqual(result.candidates_tried, 1)

    def test_a_refusal_the_holdout_holds_never_moves_the_loosening(self) -> None:
        """The widening is read off the tuning window, so a held-out refusal widens nothing.

        Each case answers its own rung of the ladder, so a quarter of the skips land
        in the holdout and the split has a side to hold them on.
        """

        store = self._store()
        rule = _skip_rule(store, "rv_tight", "R-tight", 40)
        for index in range(80):
            refused = index < 40
            case_id = f"case_runner_missed_{index}" if refused else f"case_quiet_{index}"
            day = index % 30
            _record(
                store,
                [
                    (
                        _case(
                            case_id,
                            day,
                            action="skip",
                            facts={
                                FACT: 70 if refused else 20,
                                "liquidity_usd": (1 + index % 9) * 10 ** (3 + index // 9),
                                "price_usd": 1,
                            },
                            recalled=_recalled(rule.id, WHEN + timedelta(days=day)) if refused else None,
                        ),
                        _outcome(
                            case_id,
                            day,
                            label="runner_missed" if refused else "flat",
                            excess=-5.0 if refused else 0.0,
                        ),
                    )
                ],
            )
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        (loosened,) = [item for item in result.proposed if item.handle == "R-tight-loose"]
        train, holdout = split(result.considered)
        tuning = {item.id for item in train}
        self.assertLessEqual(set(loosened.evidence), tuning)
        held = tuple(item.id for item in holdout if item.id.startswith("case_runner_missed_"))
        self.assertNotEqual(held, ())
        for case_id in held:
            self.assertNotIn(case_id, loosened.evidence)
        self.assertEqual(loosened.condition["all"][0]["value"], 50.0)
        screen = next(item for item in result.screened if item.handle == "R-tight-loose")
        self.assertEqual(screen.stats.fired, len([item for item in train if item.recalled is not None]))

    def test_a_skip_the_token_rose_through_does_not_count_as_a_save(self) -> None:
        store = self._store()
        rule = _skip_rule(store, "rv_tight", "R-tight", 40)
        self._quiet_skips(store, 20)
        self._recalled_skip(store, rule.id, 5, label="runner_missed", excess=-5.0)
        self._recalled_skip(store, rule.id, 5, label="flat", start=20, excess=-0.9)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        loosened = [item for item in result.proposed if item.handle == "R-tight-loose"]
        self.assertEqual(len(loosened), 1)
        self.assertEqual(len(loosened[0].evidence), 10)
        self.assertIn("case_flat_0", loosened[0].evidence)

    def test_a_dump_avoided_case_with_no_excess_is_neither_saved_nor_missed(self) -> None:
        store = self._store()
        rule = _skip_rule(store, "rv_tight", "R-tight", 40)
        self._quiet_skips(store, 20)
        self._recalled_skip(store, rule.id, 5, label="runner_missed", excess=-5.0)
        self._recalled_skip(store, rule.id, 5, label="dump_avoided", start=20, excess=None)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        loosened = [item for item in result.proposed if item.handle == "R-tight-loose"]
        self.assertEqual(len(loosened), 1)
        self.assertEqual(loosened[0].evidence, tuple(f"case_runner_missed_{index}" for index in range(5)))
        self.assertNotIn("case_dump_avoided_0", loosened[0].evidence)

    def test_a_skip_with_no_excess_is_counted_neither_way(self) -> None:
        store = self._store()
        rule = _skip_rule(store, "rv_tight", "R-tight", 40)
        self._quiet_skips(store, 20)
        self._recalled_skip(store, rule.id, 5, label="runner_missed", excess=None, name="unsettled")
        self._recalled_skip(store, rule.id, 3, label="flat", start=20, excess=-1.0)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        loosened = [item for item in result.proposed if item.handle == "R-tight-loose"]
        self.assertEqual(len(loosened), 1)
        self.assertEqual(loosened[0].evidence, tuple(f"case_flat_{index}" for index in range(3)))
        self.assertNotIn("case_unsettled_0", loosened[0].evidence)

    def test_a_saved_skip_must_not_outweigh_the_missed_runners(self) -> None:
        store = self._store()
        rule = _skip_rule(store, "rv_tight", "R-tight", 40)
        self._recalled_skip(store, rule.id, 2, label="runner_missed", excess=-5.0)
        self._recalled_skip(store, rule.id, 3, label="dump_avoided", start=20, excess=1.0)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        self.assertEqual(result.proposed, ())
        self.assertEqual(result.candidates_tried, 0)

    def test_a_playbook_is_not_loosened(self) -> None:
        store = self._store()
        rule = _skip_rule(store, "rv_play", "R-play", 40, effect="prefer")
        self._recalled_skip(store, rule.id, 5, label="runner_missed", excess=-5.0)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        self.assertEqual(result.proposed, ())

    def test_a_loosened_condition_that_covers_every_ordinary_value_is_dropped(self) -> None:
        store = self._store()
        rule = _skip_rule(store, "rv_loose", "R-loose", -5)
        self._recalled_skip(store, rule.id, 5, label="runner_missed", excess=-5.0)
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        self.assertEqual(result.proposed, ())
        self.assertFalse(promotable({"all": [{"fact": FACT, "op": ">=", "value": -6.25}]}, LATER))


class BlanketRefusalTests(_StoreMixin, unittest.TestCase):
    def test_an_all_loss_book_registers_nothing_because_its_only_condition_is_blanket(self) -> None:
        """Every considered case loses, so every derived condition fires all of them.

        A blanket skip is the rule this module documents it will never propose, so
        the search prices the one condition the book allows only to have the
        guard refuse it: no proposal, and the family it was priced in records the
        refusal. A later change that lets the whole-book condition through fails
        here rather than writing the one rule it must not write.
        """

        store = self._store()
        _record(store, _losses(MIN_EVIDENCE * 2))
        result = consolidate(store, now=LATER, agent_id=AGENT, draft=lambda condition, cases: DRAFT_TEXT)
        self.assertEqual((len(result.proposed), result.candidates_tried, result.family), (0, 1, 1))
        self.assertEqual(len(result.screened), 1)
        self.assertEqual(result.screened[0].rejected[0], f"blanket:{MIN_EVIDENCE * 2}/{MIN_EVIDENCE * 2}")


class PromotableTests(unittest.TestCase):
    def test_a_price_fact_is_never_promotable(self) -> None:
        self.assertFalse(promotable({"all": [{"fact": "price_usd", "op": ">", "value": 0}]}, LATER))
        self.assertFalse(promotable({"all": [{"fact": "sol_price_usd", "op": ">", "value": 0}]}, LATER))

    def test_a_condition_that_covers_every_ordinary_value_is_not_promotable(self) -> None:
        self.assertFalse(promotable({"all": [{"fact": FACT, "op": ">=", "value": 0}]}, LATER))
        self.assertFalse(promotable({"all": [{"fact": FACT, "op": "<", "value": 1000}]}, LATER))
        self.assertFalse(promotable({}, LATER))

    def test_a_narrow_condition_is_promotable(self) -> None:
        self.assertTrue(promotable({"all": [{"fact": FACT, "op": ">=", "value": 70}]}, LATER))
        self.assertTrue(promotable({"all": [{"fact": FACT, "op": ">", "value": 60}]}, LATER))


class FalseDiscoveryTests(unittest.TestCase):
    def test_the_run_gates_on_the_configured_q(self) -> None:
        self.assertEqual(FDR_Q, 0.1)
        self.assertEqual(MIN_EVIDENCE, 8)

    def test_q_values_step_up_from_the_largest_p_value(self) -> None:
        adjusted = benjamini_hochberg_q([0.01, 0.04, 0.03, 0.20])
        for actual, expected in zip(adjusted, [0.04, 0.04 * 4 / 3, 0.04 * 4 / 3, 0.2]):
            self.assertAlmostEqual(actual, expected)
        self.assertEqual(benjamini_hochberg_q([]), [])
        self.assertEqual(benjamini_hochberg_q([0.05]), [0.05])


if __name__ == "__main__":
    unittest.main()
