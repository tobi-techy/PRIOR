"""A field that holds nothing is absent from the stored payload.

The store is advertised as rollback-able: a binary from before a field existed must read what this
one wrote. An optional field dumped as `null` fails that, so every payload is checked for missing
keys and validated against its model with extra keys forbidden.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from pydantic import ConfigDict

from prior.core.models import (
    Agent,
    ApiKey,
    Case,
    CaseWarning,
    CheckBack,
    CheckBackReading,
    EvalSummary,
    Execution,
    Heartbeat,
    Outcome,
    RuleChange,
    RuleVersion,
    Subject,
)
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, outcome, rule, subject, utc

NOW = utc(2026, 12, 1, 12)
LATER = NOW + timedelta(days=30)

PAYLOADS: dict[str, type] = {
    "agents": Agent,
    "subjects": Subject,
    "cases": Case,
    "outcomes": Outcome,
    "rule_versions": RuleVersion,
    "rule_changes": RuleChange,
    "checkbacks": CheckBack,
    "checkback_readings": CheckBackReading,
    "executions": Execution,
    "case_warnings": CaseWarning,
    "api_keys": ApiKey,
    "eval_reports": EvalSummary,
    "worker_heartbeat": Heartbeat,
}

STRICT = {
    table: type(f"Strict{model.__name__}", (model,), {"model_config": ConfigDict(extra="forbid")})
    for table, model in PAYLOADS.items()
}


class PayloadTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(Path(self._tmp.name) / "store.db")
        self.addCleanup(self.store.close)
        self._populate()

    def _populate(self) -> None:
        self.store.record_agent(Agent(id=AGENT, name="Fixture", created_at=NOW))
        self.store.record_subject(subject("sub_a", NOW))
        self.store.record_case(case("case_a", NOW), horizons=("24h",))
        self.store.record_outcome(outcome("case_a", LATER))
        self.store.record_rule(rule("rule_a", LATER, ("case_a",)))
        self.store.record_rule_change(
            RuleChange(
                id="rc_a",
                rule_version_id="rule_a",
                change="revoked",
                at=LATER, 
                known_at=LATER,
                synthetic=True,
            )
        )
        self.store.append_checkback_reading(
            CheckBackReading(
                id="cbr_a",
                checkback_id=self._rows("checkbacks")[0]["id"],
                case_id="case_a",
                horizon="24h",
                due_at=LATER,
                status="settled",
                known_at=LATER,
                attempts=1,
                synthetic=True,
            )
        )
        self.store.record_execution(
            Execution(case_id="case_a", version=1, status="filled", known_at=NOW, synthetic=True)
        )
        self.store.append_warning(
            CaseWarning(
                id="cw_a",
                case_id="case_a",
                stage="record",
                text="Synthetic fixture warning.",
                known_at=NOW,
                synthetic=True,
            )
        )
        self.store.issue_key(
            name="fixture",
            env="test",
            scopes=("read",),
            agent_id=AGENT,
            synthetic=True,
            now=NOW,
            secret="pr_test_fixture",
        )
        self.store.write_heartbeat(Heartbeat(), now=NOW)
        self.store.save_eval(
            EvalSummary(
                id="eval_a",
                dataset="fixture",
                mode="walk_forward",
                trace_id="tr_a",
                holdout={},
                deltas={},
                known_at=NOW,
                synthetic=True,
            )
        )

    def _rows(self, table: str) -> list:
        key = "case_id || '#' || version" if table in {"executions", "outcomes"} else "id"
        return self.store._conn.execute(f"SELECT {key} AS id, payload FROM {table}").fetchall()

    def _payload(self, table: str) -> dict:
        return json.loads(self._rows(table)[0]["payload"])

    def test_no_stored_payload_carries_a_null_field(self) -> None:
        for table, strict in STRICT.items():
            rows = self._rows(table)
            self.assertTrue(rows, f"{table} holds no row to check")
            for row in rows:
                payload = json.loads(row["payload"])
                nulls = [key for key, value in payload.items() if value is None]
                self.assertEqual(nulls, [], f"{table} {row['id']} stored a null field")
                strict.model_validate(payload)

    def test_a_field_that_holds_nothing_is_absent(self) -> None:
        stored_case = self._payload("cases")
        self.assertEqual(stored_case["id"], "case_a")
        for key in ("recalled", "subject_id", "outcome", "execution"):
            self.assertNotIn(key, stored_case)

        checkback = self._payload("checkbacks")
        self.assertEqual(checkback["case_id"], "case_a")
        for key in ("price_usd", "liquidity_usd", "resolution", "error", "event_at"):
            self.assertNotIn(key, checkback)

        self.assertEqual(self._payload("worker_heartbeat"), {})
        self.assertNotIn("owner_name", self._payload("agents"))
        self.assertNotIn("valid_to", self._payload("rule_versions"))

    def test_a_field_that_holds_data_stays(self) -> None:
        payload = self._payload("outcomes")
        self.assertEqual(payload["label"], "loss")
        self.assertEqual(payload["version"], 1)
        self.assertTrue(payload["synthetic"])


if __name__ == "__main__":
    unittest.main()
