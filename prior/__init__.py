"""One package. Recall advises. It does not decide.

`Prior.local(path)` returns the store facade: record a `Case`, append outcomes and
rule versions, recall against a cutoff, replay, and run the leak test. `Prior(store)`
returns the same facade for callers written before the split.
`Prior(api_key=...)` is the hosted client; `prior.sdk.Prior` is the client over a
local store port.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from prior.core.errors import PriorError
from prior.core.models import (
    Case,
    LookaheadAudit,
    Outcome,
    RecallResult,
    Recalled,
    RuleVersion,
    Snapshot,
    Subject,
)
from prior.core.time import VisibleAt, as_utc
from prior.recall import recall as recall_at
from prior.replay import replay as replay_case
from prior.services.audit import audit_case
from prior.sdk.client import Prior as _Client
from prior.sdk.errors import PriorValidationError
from prior.sdk.models import CasePage, CaseView, LeakTestReport, RecordedCase
from prior.sdk.spine import SpinePort, honesty_report
from prior.store import Store

__all__ = [
    "Case",
    "LookaheadAudit",
    "Outcome",
    "Prior",
    "PriorError",
    "PriorStore",
    "RuleVersion",
    "Snapshot",
    "Subject",
]


class _Borrowed:
    """Hands the store to the client port without letting the client close it."""

    def __init__(self, store: Store) -> None:
        self._store = store

    def record(self, case: Case) -> Case:
        return self._store.record_case(case)

    def recall(
        self,
        snapshot: Snapshot,
        cutoff: datetime,
        *,
        agent_id: str,
        subject_id: str | None = None,
        mint: str | None = None,
    ) -> RecallResult:
        return recall_at(
            self._store.visible_at(cutoff, agent_id=agent_id),
            snapshot,
            cutoff,
            agent_id=agent_id,
            subject_id=subject_id,
            mint=mint,
        )

    def cases(self, cutoff: datetime) -> tuple[Case, ...]:
        return self._store.cases(cutoff)

    def replay(self, case_id: str) -> LookaheadAudit:
        return replay_case(self._store, case_id)

    def record_execution(self, case_id: str, *, agent_id: str, body: dict[str, Any]) -> dict[str, Any]:
        from prior.api.routes.common import execution_out
        from prior.services.executions import append_execution

        record = self._store.decision_record(case_id)
        execution, _ = append_execution(
            self._store,
            case_id=case_id,
            agent_id=agent_id,
            body=body,
            synthetic=record.synthetic,
        )
        return execution_out(execution)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    def close(self) -> None:
        return None


class _Cases:
    """`cases(as_of)` is the visible slice; `cases.list` and `cases.show` read the spec API."""

    def __init__(self, owner: PriorStore) -> None:
        self._owner = owner

    def __call__(self, as_of: datetime | str) -> tuple[Case, ...]:
        return self._owner.visible_at(as_of).cases

    def list(self, **query: Any) -> CasePage:
        return self._owner._client().cases.list(**query)

    def show(self, case_id: str, *, as_of: datetime | str | None = None) -> CaseView:
        return self._owner._client().cases.show(case_id, as_of=as_of)

    def record_execution(self, case_id: str, **fields: Any) -> dict[str, Any]:
        return self._owner._client().cases.record_execution(case_id, **fields)


class PriorStore:
    """The store facade. Answers store calls directly and the spec calls through the client."""

    def __init__(
        self,
        store: Store,
        *,
        strict: bool = False,
        timeout_ms: int = 300,
        record_budget_ms: int = 50,
        spill_path: str | Path | None = None,
        retry_interval_s: float | None = 5.0,
        agent_id: str | None = None,
    ) -> None:
        self._store = store
        self._strict = strict
        self._timeout_ms = timeout_ms
        self._record_budget_ms = record_budget_ms
        self._spill = Path(spill_path) if spill_path is not None else Path(".prior") / "spill.jsonl"
        self._retry_interval_s = retry_interval_s
        self._agent_id = agent_id
        self._client_cache: _Client | None = None
        self._closed = False
        self._cases = _Cases(self)

    @classmethod
    def local(
        cls,
        path: str | Path,
        *,
        strict: bool = False,
        timeout_ms: int = 300,
        record_budget_ms: int = 50,
        spill_path: str | Path | None = None,
        retry_interval_s: float | None = 5.0,
        agent_id: str | None = None,
    ) -> PriorStore:
        return cls(
            Store(path),
            strict=strict,
            timeout_ms=timeout_ms,
            record_budget_ms=record_budget_ms,
            spill_path=spill_path if spill_path is not None else Path(str(path) + ".spill.jsonl"),
            retry_interval_s=retry_interval_s,
            agent_id=agent_id,
        )

    def _client(self) -> _Client:
        if self._client_cache is None:
            self._client_cache = _Client(
                port=SpinePort(_Borrowed(self._store)),
                strict=self._strict,
                timeout_ms=self._timeout_ms,
                record_budget_ms=self._record_budget_ms,
                spill_path=self._spill,
                retry_interval_s=self._retry_interval_s,
                agent_id=self._agent_id,
                require_agent=True,
            )
        return self._client_cache

    @property
    def cases(self) -> _Cases:
        return self._cases

    def record(self, case: Case | str, **fields: Any) -> Case | RecordedCase:
        if isinstance(case, Case):
            return self._record_case(case)
        if isinstance(case, str):
            return self._client().record(case, **fields)
        raise PriorValidationError("record takes a Case or an action")

    def _record_case(self, case: Case) -> Case:
        if case.recalled is None:
            visible = self._store.visible_at(case.decided_at, agent_id=case.agent_id)
            result = recall_at(
                visible,
                case.snapshot,
                visible.as_of,
                agent_id=case.agent_id,
                subject_id=case.subject_id,
                mint=case.instrument.mint,
            )
            case = case.model_copy(
                update={
                    "recalled": Recalled(
                        trace_id=result.trace_id,
                        cutoff=visible.as_of,
                        retrieved=result.retrieved,
                        max_known_at=result.max_known_at,
                        mint=case.instrument.mint,
                    )
                }
            )
        return self._store.record_case(case)

    def record_outcome(self, outcome: Outcome) -> Outcome:
        return self._store.record_outcome(outcome)

    def record_rule(self, version: RuleVersion) -> RuleVersion:
        return self._store.record_rule(version)

    def record_subject(self, subject: Subject) -> Subject:
        return self._store.record_subject(subject)

    def recall(
        self,
        snapshot: Snapshot | None = None,
        cutoff: datetime | str | None = None,
        *,
        agent_id: str | None = None,
        subject_id: str | None = None,
        mint: str | None = None,
        **fields: Any,
    ) -> RecallResult | Any:
        if isinstance(snapshot, Snapshot):
            if cutoff is None:
                raise PriorValidationError("as_of is required")
            agent = agent_id or self._agent_id
            if not agent:
                raise PriorValidationError("agent_id is required")
            visible = self._store.visible_at(cutoff, agent_id=agent)
            return recall_at(
                visible,
                snapshot,
                visible.as_of,
                agent_id=agent,
                subject_id=subject_id,
                mint=mint,
            )
        if snapshot is not None or cutoff is not None:
            raise PriorValidationError("recall takes a Snapshot and a cutoff, or the spec keyword arguments")
        if mint is not None:
            fields["mint"] = mint
        return self._client().recall(agent_id=agent_id or self._agent_id, **fields)

    def replay(self, case_id: str) -> LookaheadAudit:
        return audit_case(self._store, case_id)

    def record_execution(self, case_id: str, *, agent_id: str, body: dict[str, Any]) -> dict[str, Any]:
        from prior.api.routes.common import execution_out
        from prior.services.executions import append_execution

        record = self._store.decision_record(case_id)
        execution, _ = append_execution(
            self._store,
            case_id=case_id,
            agent_id=agent_id,
            body=body,
            synthetic=record.synthetic,
        )
        return execution_out(execution)

    def leak_test(self) -> LeakTestReport:
        return honesty_report(self._store)

    def visible_at(self, as_of: datetime | str) -> VisibleAt:
        return self._store.visible_at(as_utc(as_of))

    def outcomes(self, as_of: datetime | str) -> tuple[Outcome, ...]:
        return self.visible_at(as_of).outcomes

    def rule_versions(self, as_of: datetime | str) -> tuple[RuleVersion, ...]:
        return self.visible_at(as_of).rule_versions

    def subjects(self, as_of: datetime | str) -> tuple[Subject, ...]:
        return self.visible_at(as_of).subjects

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        client, self._client_cache = self._client_cache, None
        if client is not None:
            client.close()
        self._store.close()


class Prior(_Client):
    """The client. A store passed first returns a PriorStore, and `Prior.local` opens one."""

    def __new__(cls, *args: Any, **kwargs: Any) -> Any:
        if cls is Prior and args:
            first = args[0]
            if isinstance(first, PriorStore):
                return first
            if hasattr(first, "record_case"):
                return PriorStore(first)
        return super().__new__(cls)

    @classmethod
    def local(
        cls,
        path: str | Path,
        *,
        strict: bool = False,
        timeout_ms: int = 300,
        record_budget_ms: int = 50,
        spill_path: str | Path | None = None,
        retry_interval_s: float | None = 5.0,
        agent_id: str | None = None,
    ) -> PriorStore:
        return PriorStore.local(
            path,
            strict=strict,
            timeout_ms=timeout_ms,
            record_budget_ms=record_budget_ms,
            spill_path=spill_path,
            retry_interval_s=retry_interval_s,
            agent_id=agent_id,
        )
