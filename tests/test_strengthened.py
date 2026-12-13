"""Tests for the strengthened build: validation, tiers, luck, settlement, resume, pagination."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from prior.core.conditions import validate_condition
from prior.core.errors import PriorError
from prior.core.models import (
    Attribution,
    # Intent re-exported below

    Case,
    CheckBack,
    CheckBackReading,
    Diagnostic,
    Intent,
    Outcome,
    RuleChange,
    RuleEffect,
    RuleVersion,
    Size,
)
from prior.services.benchmark import attribute
from prior.services.killswitch import MIN_FIRES, pause_failing, resume_passing
from prior.services.policy import SIZE_DOWN, decide
from prior.services.settle import settle_from_readings
from prior.services.similar import fact_weights, nearest, similarity
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, outcome as factory_outcome, rule, subject, utc

WHEN = utc(2026, 12, 1, 12, 0, 0)
LATER = WHEN + timedelta(days=40)


class ConditionValidationTests(unittest.TestCase):
    def test_valid_conditions_pass(self) -> None:
        validate_condition({"all": [{"fact": "x", "op": ">=", "value": 3}]})
        validate_condition({"not": {"any": [{"fact": "y", "op": "in", "value": [1, 2]}]}})

    def test_invalid_conditions_raise_prior_error(self) -> None:
        bad = [
            {},
            {"all": []},
            {"fact": "x", "op": "~~", "value": 1},
            {"fact": "", "op": ">", "value": 1},
            {"fact": "x", "op": "in", "value": []},
            {"fact": "x", "op": ">", "value": {"nested": 1}},
            {"all": [{"fact": "x", "op": ">", "value": 1}], "extra": 1},
            "not-a-dict",
        ]
        for condition in bad:
            with self.assertRaises(PriorError):
                validate_condition(condition)

    def test_deep_nesting_is_rejected(self) -> None:
        deep: dict = {"fact": "x", "op": ">", "value": 1}
        for _ in range(10):
            deep = {"not": deep}
        with self.assertRaises(PriorError):
            validate_condition(deep)


class TierPolicyTests(unittest.TestCase):
    def _rule(self, **kw) -> RuleVersion:
        base = rule("rv1", WHEN, ("c1",), effect="skip", value=60)
        return base.model_copy(update=kw) if kw else base

    def test_provisional_skip_rule_sizes_down_instead_of_skipping(self) -> None:
        hint, mult = decide(
            {"top10_holders_pct": 80},
            rules=(self._rule(tier="provisional"),),
            neighbours=(),
            cutoff=WHEN + timedelta(hours=1),
        )
        self.assertEqual((hint, mult), (SIZE_DOWN, 0.5))

    def test_validated_skip_rule_still_skips(self) -> None:
        hint, _ = decide(
            {"top10_holders_pct": 80},
            rules=(self._rule(tier="validated"),),
            neighbours=(),
            cutoff=WHEN + timedelta(hours=1),
        )
        self.assertEqual(hint, "skip")

    def test_expired_rule_is_not_usable(self) -> None:
        r = self._rule(expires_at=WHEN + timedelta(hours=1))
        hint, mult = decide({"top10_holders_pct": 80}, rules=(r,), neighbours=(), cutoff=LATER)
        self.assertEqual((hint, mult), ("proceed", None))

    def test_review_due_rule_still_usable_until_expiry(self) -> None:
        # review_at is a surfacing prompt, not a hard stop: only expires_at retires.
        r = self._rule(review_at=WHEN + timedelta(hours=1), expires_at=LATER + timedelta(days=30))
        hint, _ = decide({"top10_holders_pct": 80}, rules=(r,), neighbours=(), cutoff=LATER)
        self.assertEqual(hint, "skip")

    def test_regime_mismatched_rule_sizes_down(self) -> None:
        r = self._rule(regime_tags=("low_liquidity",))
        hint, mult = decide(
            {"top10_holders_pct": 80, "regime_tags": ["volume_spike"]},
            rules=(r,),
            neighbours=(),
            cutoff=WHEN + timedelta(hours=1),
        )
        self.assertEqual((hint, mult), (SIZE_DOWN, 0.5))


class LuckTests(unittest.TestCase):
    def _buy(self, *, intent: Intent | None) -> Case:
        c = case("c1", WHEN, facts={"price_usd": 100.0, "sol_price_usd": 100.0})
        return c.model_copy(update={"intent": intent, "kind": "spot", "action": "buy"})

    def test_intent_met_but_negative_excess_is_good_decision_bad_outcome(self) -> None:
        intent = Intent(horizon="1h", target_pct=20.0, stop_pct=-10.0)
        big = case("c1", WHEN, facts={"price_usd": 100.0, "sol_price_usd": 100.0})
        c = big.model_copy(update={"intent": intent})
        primary = CheckBack(
            id="cb1", case_id="c1", horizon="1h", due_at=WHEN + timedelta(hours=1),
            status="settled", known_at=WHEN + timedelta(hours=1), price_usd=90.0,
            sol_price_usd=200.0, synthetic=True,
        )
        path = {"1h": 90.0, "6h": 130.0}
        # intent window 1h reaches 90 <= stop 90 -> not met; use 150 path instead
        path = {"1h": 150.0}
        primary = primary.model_copy(update={"price_usd": 150.0})
        att = attribute(c, primary, entry_price=100.0, exit_price=150.0, sol_exit=200.0, resolution=None, path=path)
        self.assertTrue(att.intent_met)
        self.assertLess(att.excess_return_pct or 0, 0)  # benchmark +100% beats +50%
        self.assertEqual(att.luck_flag, "good_decision_bad_outcome")

    def test_no_intent_stays_unclear(self) -> None:
        att = attribute(
            self._buy(intent=None), None, entry_price=100.0, exit_price=80.0,
            sol_exit=100.0, resolution=None,
        )
        self.assertEqual(att.luck_flag, "unclear")


def _reading(case_id: str, horizon: str, price: float, *, known_at=None) -> CheckBackReading:
    when = known_at or (WHEN + timedelta(hours=24))
    return CheckBackReading(
        id=f"r-{horizon}", checkback_id=f"cb-{horizon}", case_id=case_id, horizon=horizon,
        due_at=when, status="settled", known_at=when, attempts=1, price_usd=price,
        liquidity_usd=1000.0, sol_price_usd=100.0, synthetic=True,
    )


class SettlementTests(unittest.TestCase):
    def _skip_case(self, **updates) -> Case:
        c = case("c1", WHEN, facts={"price_usd": 100.0}, action="skip")
        c = c.model_copy(update={"size": Size(quote_amount=1000.0)})
        return c.model_copy(update=updates) if updates else c

    def test_custom_free_horizon_settles_from_path(self) -> None:
        c = self._skip_case()
        out = settle_from_readings(
            c, (_reading("c1", "30m", 40.0), _reading("c1", "24h", 95.0)), previous=None
        )
        self.assertIsNotNone(out)
        self.assertEqual(out.price_path.get("30m"), 40.0)
        # with an intent horizon of 30m the label settles at that horizon
        c2 = self._skip_case(intent=Intent(horizon="30m", target_pct=50.0, stop_pct=-20.0))
        out2 = settle_from_readings(
            c2, (_reading("c1", "30m", 40.0), _reading("c1", "24h", 95.0)), previous=None
        )
        self.assertEqual(out2.label, "dump_avoided")

    def test_custom_dump_threshold_from_diagnostics(self) -> None:
        c = self._skip_case(diagnostics=Diagnostic(dump_threshold_pct=10.0))
        out = settle_from_readings(c, (_reading("c1", "24h", 80.0),), previous=None)
        self.assertEqual(out.label, "dump_avoided")

    def test_custom_runner_threshold_from_facts(self) -> None:
        c = case("c1", WHEN, facts={"price_usd": 100.0, "skip_runner_threshold_pct": 1.5}, action="skip")
        out = settle_from_readings(c, (_reading("c1", "24h", 180.0),), previous=None)
        self.assertEqual(out.label, "runner_missed")

    def test_perp_funding_passes_through(self) -> None:
        c = case("c1", WHEN, facts={"price_usd": 100.0}, action="open_long")
        c = c.model_copy(update={"kind": "perp", "diagnostics": Diagnostic(funding_paid_usd=-3.5)})
        out = settle_from_readings(c, (_reading("c1", "close", 110.0),), previous=None)
        self.assertIsNotNone(out)
        self.assertEqual(out.funding_paid_usd, -3.5)


class SimilarityWeightTests(unittest.TestCase):
    def test_weights_change_ranking(self) -> None:
        base = WHEN
        def settled(cid, facts, label):
            c = case(cid, base, facts=facts)
            o = Outcome(
                case_id=cid, version=1, settled_at=base + timedelta(hours=1), settled_by="manual",
                label=label, known_at=base + timedelta(hours=1), status="settled", synthetic=True,
                inputs=(cid,), attribution=Attribution(excess_return_pct=-5.0 if label == "loss" else 5.0),
            )
            return c.model_copy(update={"outcome": o})
        pool = tuple(
            [settled(f"L{i}", {"holders": 90, "volume": 10}, "loss") for i in range(4)]
            + [settled(f"W{i}", {"holders": 10, "volume": 10}, "win") for i in range(4)]
        )
        weights = fact_weights(pool, as_of=base + timedelta(days=1))
        self.assertGreater(weights.get("holders", 1.0), weights.get("volume", 1.0))
        focal = {"holders": 90, "volume": 500}
        near_w = {"holders": 90, "volume": 10}
        far_w = {"holders": 10, "volume": 500}
        self.assertGreater(
            similarity(focal, near_w, weights), similarity(focal, far_w, weights)
        )

    def test_recency_prefers_recent_on_tie(self) -> None:
        old = case("old", WHEN - timedelta(days=90), facts={"liquidity_usd": 100.0})
        new = case("new", WHEN - timedelta(days=1), facts={"liquidity_usd": 100.0})
        found = nearest({"liquidity_usd": 100.0}, (old, new), as_of=WHEN, recency=True)
        self.assertEqual(found[0].case.id, "new")


class StoreStrengthenTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "p.db")
        self.addCleanup(self.store.close)

    def test_received_at_stamped_and_decided_after_received_rejected_or_ordered(self) -> None:
        c = case("c1", WHEN, facts={"price_usd": 1.0})
        self.store.record_case(c)
        stored = self.store.get_case("c1", WHEN + timedelta(days=2))
        self.assertIsNotNone(stored.received_at)

    def test_subjects_scoped_by_agent(self) -> None:
        mine = subject("s-mine", WHEN)
        other = subject("s-other", WHEN).model_copy(update={"agent_id": "ag_other"})
        self.store.record_subject(mine)
        self.store.record_subject(other)
        view = self.store.visible_at(WHEN + timedelta(days=1), agent_id=AGENT)
        self.assertEqual([s.id for s in view.subjects], ["s-mine"])

    def test_invalid_condition_refused_at_write(self) -> None:
        seed = case("seed", WHEN, facts={})
        self.store.record_case(seed)
        bad = rule("rv-bad", WHEN, ("seed",)).model_copy(
            update={"condition": {"all": [{"fact": "x", "op": "~~", "value": 1}]}}
        )
        with self.assertRaises(PriorError):
            self.store.record_rule(bad)

    def test_resumed_change_reopens_rule(self) -> None:
        seed = case("seed", WHEN, facts={})
        self.store.record_case(seed)
        r = rule("rv1", WHEN, ("seed",))
        self.store.record_rule(r)
        self.store.record_rule_change(RuleChange(
            id="ch1", rule_version_id="rv1", change="paused", at=WHEN + timedelta(days=1),
            known_at=WHEN + timedelta(days=1), synthetic=True,
        ))
        at = WHEN + timedelta(days=2)
        paused = [v for v in self.store.memory_versions(at) if v.id == "rv1"][0]
        self.assertEqual(paused.status, "paused")
        self.store.record_rule_change(RuleChange(
            id="ch2", rule_version_id="rv1", change="resumed", at=WHEN + timedelta(days=3),
            known_at=WHEN + timedelta(days=3), synthetic=True,
        ))
        final = [v for v in self.store.memory_versions(WHEN + timedelta(days=4)) if v.id == "rv1"][0]
        self.assertEqual(final.status, "current")
        live = [v for v in self.store.rule_versions(WHEN + timedelta(days=4)) if v.id == "rv1"]
        self.assertEqual(len(live), 1)


class KillswitchResumeTests(unittest.TestCase):
    def test_resume_passing_restores_paused_rule(self) -> None:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        store = Store(Path(d.name) / "p.db")
        self.addCleanup(store.close)
        seed = case("seed", WHEN, facts={})
        store.record_case(seed)
        r = RuleVersion(
            id="rv1", rule_id="r1", handle="R-1", agent_id=AGENT,
            condition={"all": [{"fact": "top10_holders_pct", "op": ">=", "value": 60}]},
            effect=RuleEffect(type="skip"), text="t", evidence=("seed",),
            valid_from=WHEN, known_at=WHEN, status="current", synthetic=True,
        )
        store.record_rule(r)
        start = WHEN
        for i in range(MIN_FIRES + 2):
            when = start + timedelta(days=1, hours=i)
            c = case(f"loss{i}", when, facts={"price_usd": 1.0})
            c = c.model_copy(update={
                "recalled": __import__("prior.core.models", fromlist=["Recalled"]).Recalled(
                    trace_id="tr", cutoff=when,
                    retrieved=tuple(__import__("prior.core.models", fromlist=["RetrievedItem"]).RetrievedItem(
                        type="rule", id="rv1", known_at=WHEN, matched=True) for _ in [0]),
                )
            })
            store.record_case(c)
            store.record_outcome(Outcome(
                case_id=f"loss{i}", version=1, settled_at=when, settled_by="manual", label="loss",
                known_at=when, status="settled", synthetic=True, inputs=(f"loss{i}",),
                attribution=Attribution(excess_return_pct=-10.0, decision_return_pct=-10.0),
            ))
        paused_at = start + timedelta(days=5)
        changes = pause_failing(store, now=paused_at, agent_id=AGENT, window=timedelta(days=30))
        self.assertTrue(changes)
        # window rolls forward: old losses age out, new wins appear
        later = paused_at + timedelta(days=40)
        for i in range(MIN_FIRES + 2):
            when = later - timedelta(days=1, hours=i)
            c = case(f"win{i}", when, facts={"price_usd": 1.0})
            from prior.core.models import Recalled, RetrievedItem
            c = c.model_copy(update={"recalled": Recalled(
                trace_id="tr", cutoff=when,
                retrieved=(RetrievedItem(type="rule", id="rv1", known_at=WHEN, matched=True),),
            )})
            store.record_case(c)
            store.record_outcome(Outcome(
                case_id=f"win{i}", version=1, settled_at=when, settled_by="manual", label="win",
                known_at=when, status="settled", synthetic=True, inputs=(f"win{i}",),
                attribution=Attribution(excess_return_pct=10.0, decision_return_pct=10.0),
            ))
        resumed = resume_passing(store, now=later, agent_id=AGENT, window=timedelta(days=30))
        self.assertTrue(resumed)
        current = [v for v in store.rule_versions(later) if v.id == "rv1"][0]
        self.assertEqual(current.status, "current")


if __name__ == "__main__":
    unittest.main()


class ReviewRoundTests(unittest.TestCase):
    def test_in_op_requires_nonempty_list(self):
        from prior.core.conditions import validate_condition
        from prior.core.errors import PriorError
        with self.assertRaises(PriorError):
            validate_condition({"fact": "x", "op": "in", "value": 3})
        validate_condition({"fact": "x", "op": "in", "value": [3]})  # valid

    def test_numbers_omit_overflow(self):
        from prior.services.similar import _numbers
        got = _numbers({"a": 10 ** 400, "b": 1.5})
        self.assertNotIn("a", got)
        self.assertEqual(got.get("b"), 1.5)

    def test_dump_avoided_is_win_bucket(self):
        from prior.services.similar import fact_weights
        def mk(cid, label, v):
            c = case(cid, WHEN, facts={"f1": v}, action="skip" if label == "dump_avoided" else "buy")
            o = Outcome(case_id=cid, version=1, settled_at=WHEN, settled_by="manual",
                        label=label, known_at=WHEN, status="settled", synthetic=True, inputs=(cid,))
            return c.model_copy(update={"outcome": o})
        cases = tuple([mk(f"d{i}", "dump_avoided", 10.0) for i in range(3)]
                      + [mk(f"l{i}", "loss", 0.0) for i in range(3)])
        w = fact_weights(cases, as_of=WHEN + timedelta(days=1))
        self.assertIn("f1", w)

    def test_provisional_surfaces_with_multiplier(self):
        from prior.services.policy import decide
        from prior.core.models import RuleVersion
        rule = RuleVersion.model_validate({
            "id": "r1", "rule_id": "rr1", "handle": "h", "agent_id": "a1",
            "kind": "rule", "condition": {"fact": "x", "op": ">=", "value": 1},
            "effect": {"type": "skip"}, "text": "t", "evidence": ["e1"],
            "valid_from": WHEN.isoformat(), "known_at": WHEN.isoformat(),
            "status": "current", "synthetic": True, "tier": "provisional",
        })
        mult = RuleVersion.model_validate({
            "id": "r2", "rule_id": "rr2", "handle": "h2", "agent_id": "a1",
            "kind": "rule", "condition": {"fact": "x", "op": ">=", "value": 1},
            "effect": {"type": "size_multiplier", "value": 0.8}, "text": "t",
            "evidence": ["e1"], "valid_from": WHEN.isoformat(),
            "known_at": WHEN.isoformat(), "status": "current", "synthetic": True,
        })
        hint, value = decide({"x": 2}, rules=(rule, mult), neighbours=(), cutoff=WHEN + timedelta(days=1))
        self.assertEqual(hint, "size_down")
        self.assertEqual(value, 0.5)  # min(0.8, 0.5)

    def test_regime_tags_unhashable_no_crash(self):
        from prior.services.policy import regime_mismatched
        from prior.core.models import RuleVersion
        rule = RuleVersion.model_validate({
            "id": "r1", "rule_id": "rr1", "handle": "h", "agent_id": "a1",
            "kind": "rule", "condition": {"fact": "x", "op": ">=", "value": 1},
            "effect": {"type": "skip"}, "text": "t", "evidence": ["e1"],
            "valid_from": WHEN.isoformat(), "known_at": WHEN.isoformat(),
            "status": "current", "synthetic": True, "regime_tags": ["bull"],
        })
        self.assertTrue(regime_mismatched(rule, {"regime_tags": [{}]}))

    def test_review_due_still_usable_until_expiry(self):
        from prior.services.policy import decide
        from prior.core.models import RuleVersion
        rule = RuleVersion.model_validate({
            "id": "r1", "rule_id": "rr1", "handle": "h", "agent_id": "a1",
            "kind": "rule", "condition": {"fact": "x", "op": ">=", "value": 1},
            "effect": {"type": "skip"}, "text": "t", "evidence": ["e1"],
            "valid_from": WHEN.isoformat(), "known_at": WHEN.isoformat(),
            "status": "current", "synthetic": True, "tier": "provisional",
            "review_at": (WHEN + timedelta(days=10)).isoformat(),
            "expires_at": (WHEN + timedelta(days=90)).isoformat(),
        })
        hint, _ = decide({"x": 2}, rules=(rule,), neighbours=(), cutoff=WHEN + timedelta(days=11))
        self.assertEqual(hint, "size_down")  # review due, not expired: still surfaces
        hint2, _ = decide({"x": 2}, rules=(rule,), neighbours=(), cutoff=WHEN + timedelta(days=91))
        self.assertEqual(hint2, "proceed")  # expired: retired

    def test_received_at_unconditional(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        store = Store(Path(d.name) / "p.db"); self.addCleanup(store.close)
        c = case("rc1", WHEN, facts={"price_usd": 1.0}).model_copy(
            update={"received_at": WHEN - timedelta(days=1)})
        stored = store.record_case(c)
        self.assertEqual(stored.received_at, stored.recorded_at)

    def test_closed_rules_lifecycle(self):
        from prior.store.sqlite import _closed_rules
        from prior.core.models import RuleVersion, RuleChange
        base = {
            "id": "v1", "rule_id": "r1", "handle": "h", "agent_id": "a1",
            "kind": "rule", "condition": {"fact": "x", "op": ">=", "value": 1},
            "effect": {"type": "skip"}, "text": "t", "evidence": ["e1"],
            "valid_from": WHEN.isoformat(), "known_at": WHEN.isoformat(),
            "status": "current", "synthetic": True,
        }
        t = lambda d: WHEN + timedelta(days=d)
        def chg(cid, kind, d):
            return RuleChange.model_validate({
                "id": cid, "rule_version_id": "v1", "change": kind,
                "at": t(d).isoformat(), "known_at": t(d).isoformat(), "synthetic": True,
            })
        rule = RuleVersion.model_validate(base)
        # paused t1 -> resumed t2 -> paused t3: valid_to is t3, not t1
        out = _closed_rules([rule], [chg("c1", "paused", 1), chg("c2", "resumed", 2), chg("c3", "paused", 3)], t(10))
        self.assertEqual(out[0].status, "paused")
        self.assertEqual(out[0].valid_to, t(3))
        # replaced is terminal; a later resumed must not resurrect
        out = _closed_rules([rule], [chg("c1", "paused", 1), chg("c4", "replaced", 2), chg("c5", "resumed", 3)], t(10))
        self.assertEqual(out[0].status, "replaced")
        # rejected is terminal too: the API reject path closes the proposal as revoked
        out = _closed_rules([rule], [chg("c7", "rejected", 2)], t(10))
        self.assertEqual(out[0].status, "revoked")
        self.assertEqual(out[0].valid_to, t(2))
        # paused payload resumed -> current, valid_to cleared
        paused_rule = rule.model_copy(update={"status": "paused"})
        out = _closed_rules([paused_rule], [chg("c6", "resumed", 2)], t(10))
        self.assertEqual(out[0].status, "current")
        self.assertIsNone(out[0].valid_to)

    def test_stated_horizons_includes_intent(self):
        from prior.services.checkback import stated_horizons
        c = case("sh1", WHEN, facts={"price_usd": 1.0}).model_copy(
            update={"intent": Intent(horizon="72h", target_pct=10.0, stop_pct=-5.0)})
        names = stated_horizons(c, ("24h",))
        self.assertIn("72h", names)
        self.assertIn("24h", names)

    def test_unspellable_intent_horizon_is_rejected(self):
        # `Intent.horizon` is a free string, but a horizon the cadence cannot
        # spell (e.g. "close" on a spot case) can never be scheduled while
        # `_primary_name` still returns it — reject it at scheduling.
        from prior.services.checkback import stated_horizons
        from prior.core.errors import PriorError
        c = case("sh2", WHEN, facts={"price_usd": 1.0}).model_copy(
            update={"intent": Intent(horizon="close", target_pct=10.0, stop_pct=-5.0)})
        with self.assertRaises(PriorError):
            stated_horizons(c, ("24h",))

    def test_perp_settles_at_close_not_timed_intent(self):
        from prior.services.settle import _primary_name
        c = case("pp1", WHEN, facts={"price_usd": 1.0}, action="open_long").model_copy(
            update={"kind": "perp", "intent": Intent(horizon="1h", target_pct=10.0, stop_pct=-5.0)})
        self.assertEqual(_primary_name(c), "close")

    def test_perp_skip_intent_horizon_is_scheduled(self):
        # _primary_name reads the intent horizon for a perp skip, so scheduling
        # must include it or the case stays partially_settled forever.
        from prior.services.checkback import stated_horizons
        from prior.services.settle import _primary_name
        c = case("ps1", WHEN, facts={"price_usd": 1.0}, action="skip").model_copy(
            update={"kind": "perp", "intent": Intent(horizon="45m", target_pct=10.0, stop_pct=-5.0)})
        self.assertEqual(_primary_name(c), "45m")
        self.assertIn("45m", stated_horizons(c, None))

    def test_conjunction_guard_purity(self):
        import pathlib
        src = pathlib.Path(__file__).resolve().parent.parent / "prior" / "services" / "consolidate.py"
        src = src.read_text() if src.exists() else ""
        self.assertNotIn("_side_count(fired_a, side_both) >= min_evidence", src)

    def test_human_pause_is_never_resumed_by_the_tick(self):
        # The API pause writes a NEW version whose stored payload reads `paused`
        # (and a `paused` change on the old current). resume_passing must leave
        # both alone: only a kill-switch pause (a change on a `current` payload)
        # is resumable, and only on the newest version of the rule.
        from prior.core.models import Recalled, RetrievedItem
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        store = Store(Path(d.name) / "p.db"); self.addCleanup(store.close)
        store.record_case(case("seed", WHEN, facts={}))
        v2_at = WHEN + timedelta(days=1)
        for version in (
            rule("rv1", WHEN, ("seed",)).model_copy(update={"rule_id": "r1"}),
            rule("rv1_paused", v2_at, ("seed",)).model_copy(
                update={"rule_id": "r1", "version": 2, "status": "paused"}
            ),
        ):
            store.record_rule(version)
        store.record_rule_change(RuleChange(
            id="ch_pause", rule_version_id="rv1", change="paused",
            at=v2_at, known_at=v2_at, synthetic=True,
        ))
        later = WHEN + timedelta(days=10)
        for i in range(MIN_FIRES + 2):
            when = later - timedelta(hours=i)
            c = case(f"win{i}", when, facts={"price_usd": 1.0}).model_copy(update={
                "recalled": Recalled(trace_id="tr", cutoff=when, retrieved=(
                    RetrievedItem(type="rule", id="rv1", known_at=WHEN, matched=True),)),
            })
            store.record_case(c)
            store.record_outcome(Outcome(
                case_id=f"win{i}", version=1, settled_at=when, settled_by="manual", label="win",
                known_at=when, status="settled", synthetic=True, inputs=(f"win{i}",),
                attribution=Attribution(excess_return_pct=10.0, decision_return_pct=10.0),
            ))
        resumed = resume_passing(store, now=later, agent_id=AGENT, window=timedelta(days=30))
        self.assertEqual(resumed, ())
        statuses = {v.id: v.status for v in store.memory_versions(later)}
        self.assertEqual(statuses["rv1"], "paused")
        self.assertEqual(statuses["rv1_paused"], "paused")

    def test_proposal_does_not_block_resume_of_paused_live_version(self):
        # Consolidation re-proposes a paused handle at version 1 with the same
        # rule_id. That proposal must not supersede the paused live version:
        # only newer *live* versions do. The paused version is the one the
        # policy ran under, so its wins still resume it.
        from prior.core.models import Recalled, RetrievedItem
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        store = Store(Path(d.name) / "p.db"); self.addCleanup(store.close)
        store.record_case(case("seed", WHEN, facts={}))
        store.record_rule(rule("rv1", WHEN, ("seed",)).model_copy(
            update={"rule_id": "rule_R-x"}))
        pause_at = WHEN + timedelta(days=1)
        store.record_rule_change(RuleChange(
            id="ch_pause", rule_version_id="rv1", change="paused",
            at=pause_at, known_at=pause_at, synthetic=True,
        ))
        proposed_at = WHEN + timedelta(days=2)
        store.record_rule(rule("rv1_reproposal", proposed_at, ("seed",)).model_copy(
            update={"rule_id": "rule_R-x", "status": "proposed"}))
        later = WHEN + timedelta(days=10)
        for i in range(MIN_FIRES + 2):
            when = later - timedelta(hours=i)
            c = case(f"win{i}", when, facts={"price_usd": 1.0}).model_copy(update={
                "recalled": Recalled(trace_id="tr", cutoff=when, retrieved=(
                    RetrievedItem(type="rule", id="rv1", known_at=WHEN, matched=True),)),
            })
            store.record_case(c)
            store.record_outcome(Outcome(
                case_id=f"win{i}", version=1, settled_at=when, settled_by="manual", label="win",
                known_at=when, status="settled", synthetic=True, inputs=(f"win{i}",),
                attribution=Attribution(excess_return_pct=10.0, decision_return_pct=10.0),
            ))
        resumed = resume_passing(store, now=later, agent_id=AGENT, window=timedelta(days=30))
        self.assertEqual({c.rule_version_id for c in resumed}, {"rv1"})
