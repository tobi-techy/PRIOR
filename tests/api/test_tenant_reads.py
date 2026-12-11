"""Cross-tenant reads: numbers, symbols, labels, and handles, not just id strings.

Two agents share one store and one case id. Agent A's recall, overview, rules, joined
check-backs, and replay stream must not carry agent B's case, money, rule version, or handle.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from datetime import timedelta

from prior.api.routes.adapters import list_adapters
from prior.api.routes.cases import get_lineage, replay_case
from prior.api.routes.checkbacks import list_checkbacks
from prior.api.routes.common import Context
from prior.api.routes.overview import get_overview
from prior.api.routes.recall import recall_endpoint
from prior.api.routes.rules import get_rule, list_rules
from prior.core.models import (
    Agent,
    Attribution,
    CheckBackReading,
    Instrument,
    Outcome,
    Recalled,
    RetrievedItem,
    RuleChange,
    Size,
    Snapshot,
)
from prior.store.sqlite import Store
from tests.prior_factory import case, rule, utc

NOW = utc(2026, 12, 5, 12)
ALPHA = "ag_alpha"
BETA = "ag_beta"
ALPHA_CASE = "case_alpha"
BETA_CASE = "case_beta"
BETA_SYMBOL = "BETACOIN"
BETA_LABEL = "dump_avoided"
BETA_HANDLE = "beta-skip"
BETA_VERSION = "rv_beta"
BETA_SAVED = 250.0
FACTS = {"top10_holders_pct": 80.0, "price_usd": 1.0, "sol_price_usd": 100.0}


def _context(store: Store, agent_id: str, *, body: dict | None = None, query: dict | None = None) -> Context:
    key, _ = store.issue_key(
        name=agent_id,
        env="test",
        scopes=("read", "recall", "record", "admin"),
        agent_id=agent_id,
        synthetic=True,
        now=NOW,
    )
    return Context(
        store=store,
        key=key,
        body=body or {},
        query=query or {},
        started=time.perf_counter(),
    )


async def _drain(iterator) -> list[str]:
    return [chunk async for chunk in iterator]


def _body(response) -> dict:
    raw = getattr(response, "body", None)
    if isinstance(raw, (bytes, bytearray)):
        return json.loads(raw or b"null")
    iterator = getattr(response, "body_iterator", None)
    if iterator is None:
        return json.loads(raw or b"null")
    chunks = [chunk.decode() if isinstance(chunk, bytes) else chunk for chunk in asyncio.run(_drain(iterator))]
    return {
        "events": [
            json.loads(line.removeprefix("data: "))
            for line in "".join(chunks).splitlines()
            if line.startswith("data: ")
        ]
    }


class TenantReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))
        self.addCleanup(self.store.close)
        for agent_id in (ALPHA, BETA):
            self.store.record_agent(Agent(id=agent_id, name=agent_id, created_at=NOW))
        self._seed(
            ALPHA,
            case_id=ALPHA_CASE,
            symbol="ALPHACOIN",
            label="dump_avoided",
            handle="alpha-skip",
            version_id="rv_alpha",
            saved=40.0,
            pnl_pct=-1.0,
        )
        self._seed(
            BETA,
            case_id=BETA_CASE,
            symbol=BETA_SYMBOL,
            label=BETA_LABEL,
            handle=BETA_HANDLE,
            version_id=BETA_VERSION,
            saved=BETA_SAVED,
            disputed=True,
            cite="rv_alpha",
            pnl_pct=-12.5,
        )
        self.store.record_rule_change(
            RuleChange(
                id="rch_beta",
                rule_version_id=BETA_VERSION,
                change="revoked",
                at=NOW - timedelta(hours=1),
                known_at=NOW - timedelta(hours=1),
                synthetic=True,
            )
        )

    def _seed(
        self,
        agent_id: str,
        *,
        case_id: str,
        symbol: str,
        label: str,
        handle: str,
        version_id: str,
        saved: float,
        disputed: bool = False,
        cite: str | None = None,
        pnl_pct: float = -1.0,
    ) -> None:
        when = NOW - timedelta(hours=2)
        cited = cite or version_id
        recorded = case(
            case_id,
            when,
            facts=FACTS,
            action="skip",
            recalled=Recalled(
                trace_id=f"tr_{agent_id}",
                cutoff=when,
                retrieved=(
                    RetrievedItem(type="rule", id=cited, known_at=when, matched=True),
                    RetrievedItem(type="case", id=case_id, known_at=when, matched=None, score=0.9),
                ),
                max_known_at=when,
            ),
        ).model_copy(
            update={
                "agent_id": agent_id,
                "instrument": Instrument(mint=f"mint-{agent_id}", symbol=symbol, venue="fixture"),
                "size": Size(quote_amount=saved),
            }
        )
        self.store.record_case(recorded)
        self.store.record_outcome(
            Outcome(
                case_id=case_id,
                version=1,
                settled_at=when,
                settled_by="manual",
                label=label,
                pnl_usd=-saved,
                pnl_pct=pnl_pct,
                counterfactual_pnl_usd=-saved,
                known_at=when,
                synthetic=True,
                disputed=disputed,
                attribution=Attribution(benchmark="buy_and_hold", benchmark_return_pct=-4.0),
            )
        )
        self.store.record_rule(rule(version_id, when, (case_id,), handle=handle).model_copy(update={"agent_id": agent_id}))

    def test_recall_neighbours_are_the_callers(self) -> None:
        ctx = _context(
            self.store,
            ALPHA,
            body={"snapshot": Snapshot(seen_at=NOW, facts=FACTS).model_dump(mode="json"), "as_of": NOW.isoformat()},
        )
        body = _body(recall_endpoint(ctx))
        text = json.dumps(body)
        self.assertNotIn(BETA_SYMBOL, text)
        self.assertNotIn(BETA_CASE, text)
        self.assertNotIn(BETA_VERSION, text)
        self.assertNotIn("-12.5", text)
        self.assertEqual([item["id"] for item in body["similar_cases"]], [ALPHA_CASE])
        self.assertEqual(body["similar_cases"][0]["symbol"], "ALPHACOIN")
        self.assertEqual(body["similar_cases"][0]["pnl_pct"], -1.0)

    def test_overview_numbers_ignore_the_other_agent(self) -> None:
        body = _body(get_overview(_context(self.store, ALPHA, query={"as_of": NOW.isoformat(), "window": "7d"})))
        text = json.dumps(body)
        self.assertNotIn(BETA_VERSION, text)
        self.assertNotIn(BETA_HANDLE, text)
        self.assertNotIn(BETA_SYMBOL, text)
        self.assertEqual(body["metrics"]["losses_avoided_usd"]["value"], 40.0)
        self.assertNotEqual(body["metrics"]["losses_avoided_usd"]["value"], 290.0)
        self.assertEqual(body["metrics"]["win_rate"]["value"], 0.0)
        self.assertEqual(body["metrics"]["trades_skipped"]["value"], 1)
        self.assertEqual(sum(day["saved_usd"] for day in body["daily_saved"]), 40.0)
        self.assertFalse(any("disputed" in line for line in body["needs_input"]))
        self.assertFalse(any(BETA_VERSION in line for line in body["changes"]))
        self.assertFalse(any("was revoked" in line for line in body["changes"]))

    def test_rule_stats_do_not_credit_the_other_agent(self) -> None:
        listed = _body(list_rules(_context(self.store, ALPHA, query={"as_of": NOW.isoformat()})))
        text = json.dumps(listed)
        self.assertNotIn(BETA_VERSION, text)
        self.assertNotIn(BETA_HANDLE, text)
        row = next(item for item in listed["items"] if item["rule_id"] == "rv_alpha")
        self.assertEqual(row["stats"]["fired"], 1)
        self.assertEqual(row["stats"]["saved_usd"], 40.0)
        self.assertEqual(row["stats"]["dumps_avoided"], 1)
        shown = _body(get_rule(_context(self.store, ALPHA, query={"as_of": NOW.isoformat()}), "rv_alpha"))
        self.assertEqual(shown["stats"]["saved_usd"], 40.0)
        self.assertEqual(shown["stats"]["fired"], 1)

    def test_joined_checkbacks_do_not_name_the_other_handle(self) -> None:
        body = _body(
            list_checkbacks(_context(self.store, ALPHA, query={"view": "joined", "as_of": NOW.isoformat()}))
        )
        text = json.dumps(body)
        self.assertNotIn(BETA_HANDLE, text)
        self.assertNotIn(BETA_VERSION, text)
        self.assertNotIn(BETA_SYMBOL, text)
        self.assertTrue(body["items"])
        self.assertTrue(all(item["decided_by"]["kind"] == "rule" for item in body["items"]))
        self.assertTrue(
            all(item["decided_by"]["version_id"] == "rv_alpha" for item in body["items"])
        )

        beta = _body(
            list_checkbacks(_context(self.store, BETA, query={"view": "joined", "as_of": NOW.isoformat()}))
        )
        self.assertTrue(beta["items"])
        self.assertTrue(all(item["decided_by"] == {"kind": "agent"} for item in beta["items"]))
        beta_text = json.dumps(beta)
        self.assertNotIn("rv_alpha", beta_text)
        self.assertNotIn("alpha-skip", beta_text)

    def test_replay_stream_counts_only_the_callers_rules(self) -> None:
        response = replay_case(
            _context(self.store, ALPHA, query={"stream": "true", "as_of": NOW.isoformat()}),
            ALPHA_CASE,
        )
        body = _body(response)
        details = {event["step"]: event["detail"] for event in body["events"]}
        self.assertEqual(details["load_rules"], "1 rule versions")
        self.assertEqual(details["match_facts"], "1 current rules")
        text = json.dumps(body)
        self.assertNotIn(BETA_VERSION, text)
        self.assertNotIn(BETA_HANDLE, text)
        self.assertNotIn("2 rule versions", text)
        self.assertNotIn("2 current rules", text)

    def test_adapters_do_not_include_the_other_agents_case(self) -> None:
        self._reading(ALPHA_CASE, "alpha-feed")
        self._reading(BETA_CASE, "beta-feed")
        body = _body(
            list_adapters(
                _context(self.store, ALPHA, query={"as_of": (NOW + timedelta(days=2)).isoformat()})
            )
        )
        text = json.dumps(body)
        self.assertIn("alpha-feed", text)
        self.assertNotIn("beta-feed", text)
        self.assertNotIn(BETA_CASE, text)
        self.assertNotIn(BETA_SYMBOL, text)

    def test_replay_and_lineage_ignore_the_other_agents_future_and_handle(self) -> None:
        later = NOW + timedelta(days=2)
        shared = "R-top10_holders_pct-gt-60"
        future = case(BETA_CASE + "_later", later, facts=FACTS, action="skip").model_copy(
            update={
                "agent_id": BETA,
                "instrument": Instrument(mint="mint-beta-later", symbol=BETA_SYMBOL, venue="fixture"),
            }
        )
        self.store.record_case(future)
        self.store.record_outcome(
            Outcome(
                case_id=future.id,
                version=1,
                settled_at=later,
                settled_by="manual",
                label=BETA_LABEL,
                pnl_usd=-BETA_SAVED,
                known_at=later,
                synthetic=True,
            )
        )
        self.store.record_rule(
            rule("rv_beta_later", later, (future.id,), handle=shared).model_copy(update={"agent_id": BETA})
        )
        self.store.record_rule(
            rule("rv_alpha_shared", NOW - timedelta(hours=2), (ALPHA_CASE,), handle=shared).model_copy(
                update={"agent_id": ALPHA}
            )
        )
        cited = self.store.decision_record(ALPHA_CASE)
        self.store.record_case(
            cited.model_copy(
                update={
                    "id": "case_alpha_legacy",
                    "recalled": Recalled(
                        trace_id="tr_alpha_legacy",
                        cutoff=cited.decided_at,
                        retrieved=(RetrievedItem(type="rule", id=shared, known_at=cited.decided_at, matched=True),),
                        max_known_at=cited.decided_at,
                    ),
                }
            )
        )

        body = _body(replay_case(_context(self.store, ALPHA, query={"as_of": NOW.isoformat()}), ALPHA_CASE))
        self.assertEqual(body["excluded_as_future"], {"outcomes": 0, "rule_versions": 0, "cases": 0})
        text = json.dumps(body)
        self.assertNotIn("rv_beta_later", text)
        self.assertNotIn(BETA_CASE + "_later", text)
        self.assertNotIn(BETA_SYMBOL, text)

        lineage = _body(
            get_lineage(_context(self.store, ALPHA, query={"as_of": NOW.isoformat()}), "case_alpha_legacy")
        )
        ids = [item["id"] for item in lineage["items"]]
        self.assertIn("rv_alpha_shared", ids)
        self.assertNotIn("rv_beta_later", ids)
        self.assertNotIn(BETA_VERSION, ids)

    def _reading(self, case_id: str, source: str) -> None:
        found = next(item for item in self.store.case_checkbacks(case_id) if item.horizon == "24h")
        self.store.append_checkback_reading(
            CheckBackReading(
                id=f"rd_{case_id}_24h",
                checkback_id=found.id,
                case_id=case_id,
                horizon="24h",
                due_at=found.due_at,
                status="settled",
                known_at=max(NOW, found.due_at),
                attempts=1,
                price_usd=1.0,
                source=source,
                synthetic=True,
            )
        )


if __name__ == "__main__":
    unittest.main()
