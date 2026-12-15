"""Walk-forward eval: five arms, a tail holdout, a paired bootstrap delta, a gate.

Ported from origin/capy/add-walk-forward-eval: tests/test_walk_forward.py, over
the store and services that exist here. The arm-on-case tests live in
tests/test_arms.py and the store fixtures in tests/prior_factory.py.
"""

from __future__ import annotations

import contextlib
import io
import json
import random
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from prior.cli.main import main
from prior.core.models import Attribution
from prior.services.consolidate import consolidate
from prior.services.evals import (
    ARMS,
    BASELINE,
    CONTROL_ARMS,
    TREATMENT,
    TREATMENT_ARMS,
    _deltas,
    walk_forward,
)
from prior.services.policy import PROCEED, SKIP
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, MINT, SYMBOL, case, outcome, utc

WHEN = utc(2026, 12, 1, 12, 0, 0)
AS_OF = WHEN + timedelta(days=10)
LATER = WHEN + timedelta(days=30)


def settled(case_id: str, when, *, loss: bool, top10: int | None = None, facts: dict | None = None):
    """One case with a settled outcome and an attributable excess over SOL."""

    plotted = {"price_usd": 1, "sol_price_usd": 100, "liquidity_usd": 20000} if facts is None else dict(facts)
    if top10 is not None:
        plotted["top10_holders_pct"] = top10
    item = case(case_id, when, facts=plotted)
    pnl = -10.0 if loss else 10.0
    record = outcome(case_id, when + timedelta(minutes=30), label="loss" if loss else "win")
    return item, record.model_copy(
        update={
            "pnl_usd": pnl,
            "attribution": Attribution(
                benchmark="SOL",
                benchmark_return_pct=pnl / 2.0,
                excess_return_pct=pnl / 2.0,
                decision_return_pct=pnl,
            ),
        }
    )


TOP10_LADDER = (40, 45, 50, 55, 60, 65, 70, 75, 80, 85, 90)
LIQUIDITY_LADDER = (16_000, 20_000, 30_000, 40_000, 50_000, 60_000, 70_000, 80_000, 90_000)
SOL_LADDER = (100, 200, 300, 400, 500, 600, 700, 800, 900)


def shaped_book(losses: int = 39, wins: int = 9):
    """A book the gate can hold out of: one situation per case, one UTC date.

    Every fifth case is a win that sits at top10=20 while the losses ladder
    from 40, so a rule over the holders fact fires on the losses alone.
    Liquidity and SOL price step per case, so each loss is its own banded
    situation rather than one repeated setup, and the id-hash split finds
    enough of them in its holdout to run the gate. The single decision date
    leaves the bootstrap one block per arm, so its interval collapses onto the
    observed difference. Each case is its own token: a one-token book would let
    the shipped same-token precedent skip every case after the first loss.
    """

    pairs = []
    for index in range(losses + wins):
        loss = index % 5 != 4
        facts = {
            "price_usd": 1,
            "sol_price_usd": SOL_LADDER[index % len(SOL_LADDER)],
            "liquidity_usd": LIQUIDITY_LADDER[(index // len(SOL_LADDER)) % len(LIQUIDITY_LADDER)],
            "top10_holders_pct": TOP10_LADDER[index % len(TOP10_LADDER)] if loss else 20,
        }
        item, record = settled(f"case_{index:02d}", WHEN + timedelta(minutes=7 * index), loss=loss, facts=facts)
        token = item.instrument.model_copy(update={"mint": f"mint_{index:02d}"})
        pairs.append((item.model_copy(update={"instrument": token}), record))
    return pairs


class WalkForwardFixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "prior.db"

    def _store(self, pairs) -> Store:
        store = Store(self.path)
        self.addCleanup(store.close)
        for item, record in pairs:
            store.record_case(item)
            store.record_outcome(record)
        return store

    def _mixed(self, count: int = 12):
        pairs = []
        for index in range(count):
            loss = index >= 2
            pairs.append(
                settled(
                    f"case_{index:02d}",
                    WHEN + timedelta(hours=index),
                    loss=loss,
                    top10=90 if loss else 30,
                )
            )
        return pairs

    def test_the_five_arms_in_order_and_the_holdout_are_reported(self) -> None:
        store = self._store(self._mixed())
        report = walk_forward(store, now=AS_OF, agent_id=AGENT, seed=0)
        self.assertEqual(report.mode, "walk_forward")
        self.assertEqual(report.dataset, AGENT)
        self.assertEqual(tuple(arm.name for arm in report.arms), ARMS)
        for arm in report.arms:
            self.assertEqual(arm.metrics["cases"], 12)
            self.assertIn("mean_excess_when_proceed", arm.metrics)
            self.assertIn("skip_count", arm.metrics)
        self.assertEqual(tuple(report.holdout), ARMS)
        self.assertEqual(set(report.deltas), {f"{TREATMENT} - {BASELINE}"})
        self.assertEqual(CONTROL_ARMS, ("raw_notes", "rules_no_checkback"))
        self.assertEqual(TREATMENT_ARMS, ("prior", "shuffled"))

    def test_the_holdout_is_the_last_fifth_by_decision_time(self) -> None:
        """Forty-eight cases hold out the ten latest decisions.

        The tail is eight losses and two wins at five excess points each, so the
        baseline totals minus thirty. The learned rule skips those eight losses
        and proceeds on the two wins, so the treatment totals ten with eight
        skips.
        """

        store = self._store(shaped_book())
        report = walk_forward(store, now=AS_OF, agent_id=AGENT, seed=0)
        self.assertEqual(report.holdout[BASELINE]["cases"], 10)
        self.assertAlmostEqual(report.holdout[BASELINE]["total_excess_pct"], -30.0)
        self.assertEqual(report.holdout[BASELINE]["skip_count"], 0)
        self.assertAlmostEqual(report.holdout[TREATMENT]["total_excess_pct"], 10.0)
        self.assertEqual(report.holdout[TREATMENT]["skip_count"], 8)

    def test_a_single_case_has_no_holdout(self) -> None:
        store = self._store([settled("case_only", WHEN, loss=True, top10=90)])
        report = walk_forward(store, now=AS_OF, agent_id=AGENT, seed=0)
        self.assertEqual(report.holdout, {})

    def test_three_cases_hold_out_one(self) -> None:
        pairs = [settled(f"case_{index}", WHEN + timedelta(hours=index), loss=True, top10=90) for index in range(3)]
        store = self._store(pairs)
        report = walk_forward(store, now=AS_OF, agent_id=AGENT, seed=0)
        self.assertEqual(report.holdout[BASELINE]["cases"], 1)
        self.assertEqual(report.holdout[BASELINE]["total_excess_pct"], -5.0)

    def test_ten_cases_hold_out_two(self) -> None:
        pairs = [settled(f"case_{index}", WHEN + timedelta(hours=index), loss=True, top10=90) for index in range(10)]
        store = self._store(pairs)
        report = walk_forward(store, now=AS_OF, agent_id=AGENT, seed=0)
        self.assertEqual(report.holdout[BASELINE]["cases"], 2)

    def test_the_delta_is_paired_and_repeats_for_one_seed(self) -> None:
        first = walk_forward(self._store(self._mixed()), now=AS_OF, agent_id=AGENT, seed=0)
        self.path = Path(self.path.parent) / "second.db"
        second = walk_forward(self._store(self._mixed()), now=AS_OF, agent_id=AGENT, seed=0)
        self.assertEqual(json.dumps(first.deltas, sort_keys=True), json.dumps(second.deltas, sort_keys=True))
        self.assertEqual(first.holdout, second.holdout)
        self.assertEqual(first.disagreements, second.disagreements)
        delta = first.deltas[f"{TREATMENT} - {BASELINE}"]
        self.assertEqual(set(delta), {"mean_excess_pct", "ci_low", "ci_high", "dropped_pair_count"})
        self.assertLessEqual(delta["ci_low"], delta["mean_excess_pct"])
        self.assertLessEqual(delta["mean_excess_pct"], delta["ci_high"])

    def test_a_case_decided_after_the_cutoff_is_not_in_the_eval(self) -> None:
        item, record = settled("case_now", WHEN, loss=True, top10=90)
        later, later_record = settled("case_later", AS_OF + timedelta(days=1), loss=True, top10=90)
        store = self._store([(item, record), (later, later_record)])
        report = walk_forward(store, now=AS_OF, agent_id=AGENT, seed=0)
        self.assertEqual(report.arms[0].metrics["cases"], 1)
        self.assertEqual(report.disagreements, ())


class EvalGateTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "prior.db"

    def _store(self) -> Store:
        store = Store(self.path)
        self.addCleanup(store.close)
        return store

    def _dataset(self, pairs) -> Path:
        payload = {
            "cases": [
                item.model_copy(update={"outcome": record}).model_dump(mode="json") for item, record in pairs
            ]
        }
        path = self.root / "dataset.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _run(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["eval", "run", *argv])
        return code, out.getvalue(), err.getvalue()

    def _show(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["eval", "show", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_eval_run_prints_every_arm_holdout_and_delta_and_the_gate(self) -> None:
        """The demo book passes the gate: the learned rule wins on held-out cases.

        Forty-eight cases on one date leave the paired interval degenerate at
        the observed difference, which is positive and above zero, and the
        treatment's held-out total clears the baseline's.
        """

        dataset = self._dataset(shaped_book())
        code, out, err = self._run(
            str(dataset),
            "--db",
            str(self.path),
            "--agent",
            AGENT,
            "--seed",
            "0",
            "--as-of",
            AS_OF.isoformat(),
            "--gate",
        )
        self.assertEqual(code, 0, err)
        for arm in ARMS:
            self.assertIn(f"arm\t{arm}\t", out)
        for arm in ARMS:
            self.assertIn(f"holdout\t{arm}\t", out)
        self.assertIn(f"delta\t{TREATMENT} - {BASELINE}\tmean_excess_pct\t", out)
        self.assertIn("\tci_low\t", out)
        self.assertIn("disagreements\t", out)
        self.assertIn("gate\tpass\theld out prior beats the baseline", out)

    def test_eval_run_exits_non_zero_when_the_gate_fails(self) -> None:
        pairs = [
            (case(f"case_{index}", WHEN + timedelta(hours=index), facts={"price_usd": 1, "sol_price_usd": 100}), None)
            for index in range(6)
        ]
        dataset = self._dataset(pairs)
        code, out, err = self._run(
            str(dataset),
            "--db",
            str(self.path),
            "--agent",
            AGENT,
            "--seed",
            "0",
            "--as-of",
            AS_OF.isoformat(),
            "--gate",
        )
        self.assertEqual(code, 1, err)
        self.assertIn("gate\tfail\tno paired delta", out)

    def test_eval_run_json_carries_the_report_and_the_gate(self) -> None:
        pairs = [settled(f"case_{index}", WHEN + timedelta(hours=index), loss=True, top10=90) for index in range(3)]
        dataset = self._dataset(pairs)
        code, out, _ = self._run(
            str(dataset),
            "--db",
            str(self.path),
            "--agent",
            AGENT,
            "--as-of",
            AS_OF.isoformat(),
            "--json",
            "--gate",
        )
        self.assertEqual(code, 1)
        body = json.loads(out)
        self.assertEqual([arm["name"] for arm in body["report"]["arms"]], list(ARMS))
        self.assertEqual(body["gate"]["passed"], False)
        self.assertTrue(body["gate"]["reason"])

    def test_eval_run_reads_a_bare_list_and_refuses_an_unknown_arm(self) -> None:
        pairs = [settled("case_one", WHEN, loss=True, top10=90)]
        dataset = self.root / "bare.json"
        dataset.write_text(
            json.dumps([item.model_copy(update={"outcome": record}).model_dump(mode="json") for item, record in pairs]),
            encoding="utf-8",
        )
        code, out, err = self._run(
            str(dataset),
            "--db",
            str(self.path),
            "--agent",
            AGENT,
            "--arms",
            "prior",
            "--as-of",
            AS_OF.isoformat(),
        )
        self.assertEqual(code, 0, err)
        self.assertIn("arm\tprior\t", out)
        self.assertNotIn("arm\tno_memory\t", out)
        bad, _, bad_err = self._run(
            str(dataset),
            "--db",
            str(self.path),
            "--agent",
            AGENT,
            "--arms",
            "oracle",
        )
        self.assertEqual(bad, 1)
        self.assertIn("oracle", bad_err)

    def test_eval_show_reads_the_latest_stored_report(self) -> None:
        pairs = [settled(f"case_{index}", WHEN + timedelta(hours=index), loss=True, top10=90) for index in range(3)]
        dataset = self._dataset(pairs)
        self._run(str(dataset), "--db", str(self.path), "--agent", AGENT, "--as-of", AS_OF.isoformat())
        code, out, err = self._show("--db", str(self.path), "--as-of", AS_OF.isoformat())
        self.assertEqual(code, 0, err)
        for arm in ARMS:
            self.assertIn(f"arm\t{arm}\t", out)
        self.assertIn(f"holdout\t{BASELINE}\t", out)
        self.assertIn("disagreements\t", out)

    def test_eval_show_without_a_report_exits_non_zero(self) -> None:
        code, out, err = self._show("--db", str(self.path), "--as-of", AS_OF.isoformat())
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("no eval report", err)

    def test_eval_run_needs_a_store_and_an_agent(self) -> None:
        dataset = self._dataset([settled("case_one", WHEN, loss=True, top10=90)])
        no_store, _, no_store_err = self._run(str(dataset), "--as-of", AS_OF.isoformat())
        self.assertEqual(no_store, 1)
        self.assertIn("pass --db", no_store_err)
        no_agent, _, no_agent_err = self._run(str(dataset), "--db", str(self.path), "--as-of", AS_OF.isoformat())
        self.assertEqual(no_agent, 2)
        self.assertIn("pass --db and --agent", no_agent_err)


def taken(case_id: str, when, *, excess: float):
    """A case the recorder took, priced from its own realized outcome."""

    item = case(case_id, when, facts={"price_usd": 1})
    record = outcome(case_id, when + timedelta(minutes=30), label="win" if excess >= 0 else "loss")
    return item, record.model_copy(
        update={
            "pnl_usd": excess,
            "attribution": Attribution(
                benchmark="SOL",
                benchmark_return_pct=1.0,
                excess_return_pct=excess,
                decision_return_pct=excess,
            ),
        }
    )


def counterfactual(case_id: str, when, *, benchmark_return_pct: float, facts: dict | None = None):
    """A case the recorder skipped, carrying only what the implied side would have returned."""

    item = case(case_id, when, action="skip", facts=facts or {"price_usd": 1})
    record = outcome(case_id, when + timedelta(minutes=30), label="runner_missed")
    return item, record.model_copy(
        update={
            "pnl_usd": 0.0,
            "attribution": Attribution(
                benchmark="SOL",
                benchmark_return_pct=benchmark_return_pct,
                excess_return_pct=-benchmark_return_pct,
                decision_return_pct=None,
            ),
        }
    )


def unpriced(case_id: str, when):
    """A case with no attribution: the store cannot price it either way."""

    item = case(case_id, when, facts={"price_usd": 1})
    record = outcome(case_id, when + timedelta(minutes=30), label="win").model_copy(
        update={"pnl_usd": None, "pnl_pct": None, "price_path": {}, "attribution": None}
    )
    return item, record


def decided(pairs):
    """The tick book's cases with their outcomes attached, as the store hands them back."""

    return tuple(item.model_copy(update={"outcome": record}) for item, record in pairs)


def tick_pairs():
    """The 11:02Z shape: eight proceeded at excess 0, four skips carrying +100, +100, -58.7302, -61.2903."""

    pairs = [taken(f"under_{index}", WHEN + timedelta(hours=index), excess=0.0) for index in range(8)]
    pairs += [
        counterfactual(f"skip_{index}", WHEN + timedelta(hours=8 + index), benchmark_return_pct=benchmark)
        for index, benchmark in enumerate((-100.0, -100.0, 58.7302, 61.2903))
    ]
    return pairs


class TakenPositionTests(unittest.TestCase):
    """An excess enters the proceeded mean only when the decision being evaluated took the position."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "prior.db"

    def _store(self, pairs, name: str = "") -> Store:
        store = Store(Path(self.path.parent) / f"{name or 'one'}.db")
        self.addCleanup(store.close)
        for item, record in pairs:
            store.record_case(item)
            store.record_outcome(record)
        return store

    def _tick_book(self, pairs) -> dict:
        """The 11:02Z shape: eight proceeded at excess 0, four skips carrying +100, +100, -58.7302, -61.2903."""

        return walk_forward(self._store(pairs), now=AS_OF, agent_id=AGENT, seed=0).arms[0].metrics

    def test_the_tick_book_does_not_price_a_skip_as_a_trade(self) -> None:
        pairs = [taken(f"under_{index}", WHEN + timedelta(hours=index), excess=0.0) for index in range(8)]
        pairs += [
            counterfactual(f"skip_{index}", WHEN + timedelta(hours=8 + index), benchmark_return_pct=benchmark)
            for index, benchmark in enumerate((-100.0, -100.0, 58.7302, 61.2903))
        ]
        metrics = self._tick_book(pairs)
        self.assertEqual(metrics["cases"], 12)
        self.assertEqual(metrics["unpriced_proceed_count"], 4)
        self.assertEqual(metrics["mean_excess_when_proceed"], 0.0)
        self.assertEqual(metrics["total_excess_pct"], 0.0)
        self.assertEqual(metrics["win_rate"], 0.0)

    def test_the_paired_delta_does_not_price_a_skip_as_a_trade(self) -> None:
        cases = decided(tick_pairs())
        decisions = {
            BASELINE: {case.id: (PROCEED, 1.0) for case in cases},
            TREATMENT: {
                case.id: (SKIP, 0.0) if case.action == "skip" else (PROCEED, 1.0) for case in cases
            },
        }
        delta = _deltas(cases, decisions, seed=0)[f"{TREATMENT} - {BASELINE}"]
        self.assertEqual(delta["mean_excess_pct"], 0.0)
        self.assertEqual(delta["ci_low"], 0.0)
        self.assertEqual(delta["ci_high"], 0.0)
        self.assertEqual(delta["dropped_pair_count"], 4)

    def test_the_delta_in_the_eval_carries_the_pair_count_it_dropped(self) -> None:
        delta = walk_forward(self._store(tick_pairs()), now=AS_OF, agent_id=AGENT, seed=0).deltas[
            f"{TREATMENT} - {BASELINE}"
        ]
        self.assertEqual(delta["dropped_pair_count"], 4)
        self.assertEqual(delta["mean_excess_pct"], 0.0)

    def test_a_pair_drops_when_either_arm_cannot_price_it_and_the_count_says_how_many(self) -> None:
        win, win_outcome = settled("take_win", WHEN, loss=False)
        loss, loss_outcome = settled("take_loss", WHEN + timedelta(hours=1), loss=True)
        recorded_skip, skip_outcome = counterfactual(
            "recorded_skip", WHEN + timedelta(hours=2), benchmark_return_pct=-100.0
        )
        unpriced_take, unpriced_outcome = unpriced("unpriced_take", WHEN + timedelta(hours=3))
        win = win.model_copy(update={"outcome": win_outcome})
        loss = loss.model_copy(update={"outcome": loss_outcome})
        recorded_skip = recorded_skip.model_copy(update={"outcome": skip_outcome})
        unpriced_take = unpriced_take.model_copy(update={"outcome": unpriced_outcome})
        decisions = {
            BASELINE: {
                win.id: (PROCEED, 1.0),
                loss.id: (PROCEED, 1.0),
                recorded_skip.id: (PROCEED, 1.0),
                unpriced_take.id: (PROCEED, 1.0),
            },
            TREATMENT: {
                win.id: (PROCEED, 1.0),
                loss.id: (SKIP, 0.0),
                recorded_skip.id: (PROCEED, 1.0),
                unpriced_take.id: (SKIP, 0.0),
            },
        }
        cases = (win, loss, recorded_skip, unpriced_take)
        delta = _deltas(cases, decisions, seed=0)[f"{TREATMENT} - {BASELINE}"]
        self.assertEqual(delta["dropped_pair_count"], 2)
        self.assertAlmostEqual(delta["mean_excess_pct"], 2.5)
        self.assertLessEqual(delta["ci_low"], delta["mean_excess_pct"])
        self.assertLessEqual(delta["mean_excess_pct"], delta["ci_high"])

    def test_a_skip_changes_no_proceeded_figure(self) -> None:
        under = [taken(f"under_{index}", WHEN + timedelta(hours=index), excess=float(index)) for index in range(8)]
        with_skips = under + [
            counterfactual(f"skip_{index}", WHEN + timedelta(hours=8 + index), benchmark_return_pct=benchmark)
            for index, benchmark in enumerate((-100.0, -100.0, 58.7302, 61.2903))
        ]
        alone = walk_forward(self._store(under, "alone"), now=AS_OF, agent_id=AGENT, seed=0).arms[0].metrics
        joined = walk_forward(self._store(with_skips, "joined"), now=AS_OF, agent_id=AGENT, seed=0).arms[0].metrics
        for name in ("mean_excess_when_proceed", "total_excess_pct", "win_rate"):
            self.assertEqual(joined[name], alone[name])
        self.assertEqual(joined["unpriced_proceed_count"] - alone["unpriced_proceed_count"], 4)

    def test_an_unpriced_proceed_leaves_the_mean_null_and_is_counted(self) -> None:
        metrics = walk_forward(
            self._store([unpriced("case_unpriced", WHEN)]), now=AS_OF, agent_id=AGENT, seed=0
        ).arms[0].metrics
        self.assertEqual(metrics["cases"], 1)
        self.assertEqual(metrics["unpriced_proceed_count"], 1)
        self.assertIsNone(metrics["mean_excess_when_proceed"])
        self.assertIsNone(metrics["total_excess_pct"])

    def test_losses_avoided_and_good_trades_missed_still_read_the_skips(self) -> None:
        thin = {"price_usd": 1, "liquidity_usd": 1000}
        pairs = [taken(f"under_{index}", WHEN + timedelta(hours=index), excess=0.0) for index in range(8)]
        pairs += [
            counterfactual(
                f"skip_{index}", WHEN + timedelta(hours=8 + index), benchmark_return_pct=benchmark, facts=thin
            )
            for index, benchmark in enumerate((-100.0, -100.0, 58.7302, 61.2903))
        ]
        metrics = self._tick_book(pairs)
        self.assertEqual(metrics["skip_count"], 4)
        self.assertEqual(metrics["unpriced_proceed_count"], 0)
        self.assertAlmostEqual(metrics["losses_avoided_pct"], (58.7302 + 61.2903) / 2.0)
        self.assertEqual(metrics["good_trades_missed_count"], 2)


class NoiseInductionTests(unittest.TestCase):
    def test_a_pure_noise_book_barely_proposes_any_rule(self) -> None:
        total = 0
        for seed in range(10):
            directory = tempfile.TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            store = Store(Path(directory.name) / "noise.db")
            try:
                rng = random.Random(seed)
                for index in range(40):
                    facts = {
                        "top10_holders_pct": rng.choice([0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100]),
                        "liquidity_usd": rng.choice([1000, 5000, 10000, 50000]),
                        "price_usd": 1,
                        "sol_price_usd": 100,
                    }
                    item = case(f"noise_{seed}_{index}", WHEN + timedelta(hours=index), facts=facts)
                    store.record_case(item)
                    loss = rng.random() < 0.5
                    record = outcome(
                        item.id,
                        WHEN + timedelta(hours=index, minutes=30),
                        label="loss" if loss else "win",
                    ).model_copy(
                        update={
                            "pnl_usd": -10.0 if loss else 10.0,
                            "attribution": Attribution(
                                benchmark="SOL",
                                benchmark_return_pct=0.0,
                                excess_return_pct=-5.0 if loss else 5.0,
                                decision_return_pct=-10.0 if loss else 10.0,
                            ),
                        }
                    )
                    store.record_outcome(record)
                result = consolidate(
                    store,
                    now=LATER,
                    agent_id=AGENT,
                    draft=lambda condition, cases: "Synthetic noise fixture.",
                )
                total += len(result.proposed)
                for version in result.proposed:
                    self.assertEqual(version.status, "proposed")
                    self.assertEqual(version.effect.type, "skip")
                    self.assertEqual(version.agent_id, AGENT)
                for version in store.rule_versions(LATER):
                    self.assertEqual(version.status, "proposed")
            finally:
                store.close()
        self.assertLessEqual(total, 1)


if __name__ == "__main__":
    unittest.main()
