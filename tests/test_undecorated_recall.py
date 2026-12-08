"""The decision path reads an undecorated cutoff.

A decorated cutoff copies each case's check-backs, latest execution and warnings onto the case,
which is what a case panel shows and no decision reads. These fixtures hold all three, so an
equal recall over both cutoffs is the proof that the decision path pays for none of it.
"""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from prior.core.models import CaseWarning, Execution, Snapshot, warning_id
from prior.core.time import VisibleAt
from prior.recall import recall, retrieve
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, MINT, case, outcome, rule, utc

NOW = utc(2026, 12, 1, 12)
CUTOFFS = (NOW - timedelta(days=4), NOW - timedelta(days=2), NOW)
FACTS = {
    "top10_holders_pct": 82.0,
    "volume_usd": 1_000_000.0,
    "mint": MINT,
    "sol_price_usd": 100.0,
}


@dataclass(frozen=True)
class Answer:
    """What a decision can see: the advice, the neighbours it was weighed on, and its rules."""

    hint: str
    multiplier: float | None
    rules: tuple[tuple[str, bool], ...]
    similar: tuple[str, ...]
    neighbours: tuple[str, ...]
    max_known_at: str | None


def _answer(visible: VisibleAt, cutoff) -> Answer:
    retrieval = retrieve(
        visible,
        snapshot=_snapshot(cutoff),
        as_of=cutoff,
        agent_id=AGENT,
        trace_id="tr_fixture",
    )
    result = retrieval.result
    return Answer(
        hint=result.decision_hint,
        multiplier=result.size_multiplier,
        rules=tuple((str(item["id"]), bool(item["matched"])) for item in result.rules),
        similar=tuple(str(item["id"]) for item in result.similar_cases),
        neighbours=tuple(neighbour.case.id for neighbour in retrieval.neighbours),
        max_known_at=result.max_known_at.isoformat() if result.max_known_at else None,
    )


def _seed(store: Store) -> None:
    """Twelve cases with settled outcomes, two still pending, decorated three ways each."""
    for index in range(12):
        when = NOW - timedelta(days=5) + timedelta(hours=6 * index)
        stored = store.record_case(case(f"case_{index:03d}", when, facts=FACTS))
        store.record_execution(
            Execution(
                case_id=stored.id,
                version=1,
                status="filled",
                filled_pct=1.0,
                fill_price=1.0,
                tx_sig=f"sig_{index:03d}",
                known_at=when + timedelta(minutes=1),
                synthetic=True,
            )
        )
        store.append_warning(
            CaseWarning(
                id=warning_id(stored.id, "record", "synthetic fixture warning"),
                case_id=stored.id,
                stage="record",
                text="synthetic fixture warning",
                known_at=when + timedelta(minutes=1),
                synthetic=True,
            )
        )
        if index < 10:
            label = "loss" if index % 3 == 0 else "win"
            store.record_outcome(outcome(stored.id, when + timedelta(hours=2), label=label))
        else:
            # Settled after NOW, so it is pending at NOW and settled at a later cutoff.
            store.record_outcome(outcome(stored.id, NOW + timedelta(days=1)))


def _snapshot(cutoff) -> Snapshot:
    """What the agent saw a second before the decision it is being asked about."""
    return Snapshot(seen_at=cutoff - timedelta(seconds=1), facts=FACTS)


class UndecoratedRecallTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)
        _seed(self.store)

    def test_decoration_is_there_to_be_ignored(self) -> None:
        decorated = self.store.visible_at(NOW)
        plain = self.store.visible_at(NOW, decorated=False)

        self.assertEqual(len(decorated.cases), len(plain.cases))
        with_detail = sum(1 for item in decorated.cases if item.check_backs and item.execution and item.warnings)
        self.assertEqual(with_detail, len(decorated.cases), "no case carries the decoration the test reads")
        without_detail = sum(1 for item in plain.cases if item.check_backs or item.execution or item.warnings)
        self.assertEqual(without_detail, 0, "the undecorated cutoff kept a decoration")

    def test_recall_reads_the_same_answer_at_every_cutoff(self) -> None:
        for cutoff in CUTOFFS:
            with self.subTest(cutoff=cutoff.isoformat()):
                decorated = _answer(self.store.visible_at(cutoff), cutoff)
                plain = _answer(self.store.visible_at(cutoff, decorated=False), cutoff)
                self.assertEqual(plain, decorated)

    def test_the_recall_result_matches_undecorated(self) -> None:
        cutoff = CUTOFFS[-1]
        decorated = recall(
            self.store.visible_at(cutoff),
            _snapshot(cutoff),
            cutoff,
            agent_id=AGENT,
            trace_id="tr_fixture",
        )
        plain = recall(
            self.store.visible_at(cutoff, decorated=False),
            _snapshot(cutoff),
            cutoff,
            agent_id=AGENT,
            trace_id="tr_fixture",
        )
        self.assertEqual(plain.model_dump(mode="json"), decorated.model_dump(mode="json"))

    def test_a_pending_outcome_is_seen_the_same_way_undecorated(self) -> None:
        cutoff = NOW
        decorated = self.store.visible_at(cutoff)
        plain = self.store.visible_at(cutoff, decorated=False)
        self.assertEqual(plain.pending_outcome_case_ids, decorated.pending_outcome_case_ids)
        self.assertEqual(len(plain.pending_outcome_case_ids), 2)


if __name__ == "__main__":
    unittest.main()
