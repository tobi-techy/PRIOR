"""Case store port. SQLite implements it. Postgres does not, yet."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from prior.core.models import (
    Account,
    Agent,
    ApiKey,
    Case,
    CaseWarning,
    CheckBack,
    CheckBackReading,
    EvalSummary,
    Execution,
    ExecutionQuality,
    Heartbeat,
    KeyCreator,
    Outcome,
    RuleChange,
    RuleVersion,
)


class CaseStore(Protocol):
    def decision_record(self, case_id: str) -> Case: ...

    def record_outcome(self, outcome: Outcome) -> Outcome: ...

    def record_rule(self, version: RuleVersion) -> RuleVersion: ...

    def record_rule_change(self, change: RuleChange) -> RuleChange: ...

    def record_execution(self, execution: Execution) -> Execution: ...

    def record_execution_quality(self, quality: ExecutionQuality) -> ExecutionQuality: ...

    def execution_quality(self, case_id: str, *, as_of: datetime | None = None) -> ExecutionQuality | None: ...

    def execution_qualities(
        self, case_ids: Sequence[str], *, as_of: datetime | None = None
    ) -> dict[str, ExecutionQuality]: ...

    def cases(self, as_of: datetime) -> tuple[Case, ...]: ...

    def rule_versions(self, as_of: datetime) -> tuple[RuleVersion, ...]: ...

    def due_checkbacks(self, now: datetime) -> tuple[CheckBack, ...]: ...

    def case_checkbacks(self, case_id: str) -> tuple[CheckBack, ...]: ...

    def agent_checkbacks(
        self,
        as_of: datetime,
        agent_id: str,
        *,
        status: str | None = None,
        horizon: str | None = None,
        case_id: str | None = None,
        overdue: bool = False,
        order: str = "due_at_asc",
    ) -> tuple[CheckBack, ...]: ...

    def cases_by_id(self, case_ids: Sequence[str], as_of: datetime) -> dict[str, Case]: ...

    def checkback_readings(self, checkback_id: str) -> tuple[CheckBackReading, ...]: ...

    def append_checkback_reading(self, reading: CheckBackReading) -> None: ...

    def append_warning(self, warning: CaseWarning) -> CaseWarning: ...

    def case_warnings(self, case_id: str) -> tuple[CaseWarning, ...]: ...

    def latest_outcome(self, case_id: str, as_of: datetime | None = None) -> Outcome | None: ...

    def get_case(self, case_id: str, as_of: datetime) -> Case | None: ...

    def record_recall_trace(
        self,
        trace_id: str,
        case_id: str,
        known_at: datetime,
        payload: dict[str, object],
    ) -> None: ...

    def recall_trace(self, case_id: str, as_of: datetime) -> dict[str, object] | None: ...

    def issue_key(
        self,
        *,
        name: str,
        env: str,
        scopes: tuple[str, ...],
        agent_id: str | None,
        synthetic: bool,
        now: datetime,
        secret: str | None = None,
        created_by: KeyCreator | None = None,
        kind: str | None = None,
        expires_at: datetime | None = None,
    ) -> tuple[ApiKey, str]: ...

    def key_for_token(self, token: str) -> ApiKey | None: ...

    def authenticate(self, token: str, *, now: datetime | None = None) -> ApiKey | None: ...

    def key(self, key_id: str) -> ApiKey | None: ...

    def revoke_key(self, key_id: str, at: datetime) -> ApiKey: ...

    def list_keys(self, as_of: datetime) -> tuple[ApiKey, ...]: ...

    def key_last_used(self, as_of: datetime) -> dict[str, datetime]: ...

    def key_count(self) -> int: ...

    def record_agent(self, agent: Agent) -> Agent: ...

    def agent(self, agent_id: str) -> Agent | None: ...

    def upsert_account(
        self,
        *,
        external_id: str,
        email: str | None,
        name: str | None,
        now: datetime,
    ) -> Account: ...

    def account(self, account_id: str) -> Account | None: ...

    def account_by_external_id(self, external_id: str) -> Account | None: ...

    def agents_for_account(self, account_id: str) -> tuple[Agent, ...]: ...

    def agent_case_stats(self, agent_id: str) -> tuple[int, datetime | None, datetime | None]: ...

    def usage_counts(
        self,
        agent_id: str,
        *,
        start: datetime,
        end: datetime,
        day_start: datetime,
        day_end: datetime,
    ) -> tuple[int, int, int]: ...

    def write_heartbeat(self, beat: Heartbeat, *, now: datetime) -> Heartbeat: ...

    def heartbeat(self) -> Heartbeat | None: ...

    def save_eval(self, report: EvalSummary) -> EvalSummary: ...

    def latest_eval(self, as_of: datetime) -> EvalSummary | None: ...

    def evals(self, as_of: datetime, agent_id: str | None = None) -> tuple[EvalSummary, ...]: ...

    def eval_report(self, eval_id: str) -> EvalSummary | None: ...
