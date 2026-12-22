"""Prior client. Local mode calls the store port. It does not implement a store."""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from prior.sdk.errors import PriorError, PriorValidationError, RecordError, retryable
from prior.sdk.http import HttpPort
from prior.core.retrieval import retrieval_items
from prior.core.secrets import find_secret, secret_message
from prior.sdk.models import (
    CasePage,
    CaseSummary,
    CaseView,
    Instrument,
    LeakTestReport,
    RecallResult,
    RecordedCase,
    ReplayAudit,
    RuleHit,
    SimilarCase,
    Size,
    Snapshot,
    empty_recall,
    new_id,
)
from prior.sdk.ports import MemoryPort, as_dict
from prior.sdk.spine import open_local
from prior.sdk.queue import WriteQueue, append_spill, mark_abandoned
from prior.sdk.time import format_utc, parse_cutoff, parse_since, utc_now

_ACTIONS = frozenset(
    {"buy", "sell", "skip", "bet_yes", "bet_no", "open_long", "open_short", "close"}
)
_KINDS = frozenset({"spot", "prediction", "perp"})
_RECORD_TIMEOUT_S = 10.0


class Cases:
    def __init__(self, client: Prior) -> None:
        self._client = client

    def list(
        self,
        *,
        outcome: str | None = None,
        subject: str | None = None,
        as_of: datetime | str | None = None,
        since: str | None = None,
        kind: str | None = None,
        action: str | None = None,
        mint: str | None = None,
        symbol: str | None = None,
        label: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> CasePage:
        query: dict[str, Any] = {
            "outcome": outcome,
            "subject": subject,
            "kind": kind,
            "action": action,
            "mint": mint,
            "symbol": symbol,
            "label": label,
            "cursor": cursor,
            "limit": limit,
        }
        if as_of is not None:
            query["as_of"] = format_utc(parse_cutoff(as_of))
        if since is not None:
            query["from"] = format_utc(parse_since(since, now=utc_now()))
        payload = as_dict(self._client._port.list_cases(_drop_none(query)), what="list_cases")
        cases = []
        for item in _case_items(payload):
            cases.append(CaseSummary.model_validate(_case_fields(item)))
        trace_id = payload.get("trace_id")
        if not isinstance(trace_id, str) or not trace_id:
            raise PriorValidationError("list_cases response has no trace_id")
        cursor_out = payload.get("next_cursor")
        return CasePage(
            trace_id=trace_id,
            cases=cases,
            next_cursor=cursor_out if isinstance(cursor_out, str) else None,
        )

    def show(self, case_id: str, *, as_of: datetime | str | None = None) -> CaseView:
        if not case_id:
            raise PriorValidationError("case_id is required")
        query: dict[str, Any] = {}
        if as_of is not None:
            query["as_of"] = format_utc(parse_cutoff(as_of))
        payload = as_dict(self._client._port.get_case(case_id, query), what="get_case")
        return CaseView.model_validate(_case_fields(payload))

    def record_execution(self, case_id: str, **fields: Any) -> dict[str, Any]:
        """Append one execution version: status is required, the rest are optional fill fields."""
        if not case_id:
            raise PriorValidationError("case_id is required")
        if not fields.get("status"):
            raise PriorValidationError("status is required")
        body = {key: value for key, value in fields.items() if value is not None}
        if self._client.agent_id:
            body["agent_id"] = self._client.agent_id
        return as_dict(
            self._client._port.record_execution(case_id, body), what="record_execution"
        )


class Prior:
    """Remote client, or a local client over the store port.

    record returns within record_budget_ms. When strict is false it does not raise,
    including when the write is still queued. recall returns an empty degraded result
    on timeout instead of raising.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        port: MemoryPort | None = None,
        base_url: str = "https://api.prior.dev/v1",
        timeout_ms: int = 300,
        record_budget_ms: int = 50,
        strict: bool = False,
        spill_path: str | Path | None = None,
        retry_interval_s: float | None = 5.0,
        opener: Any = None,
        agent_id: str | None = None,
        require_agent: bool = False,
    ) -> None:
        if port is not None and api_key:
            raise PriorValidationError("pass api_key or port, not both")
        if port is None:
            if not api_key:
                raise PriorValidationError("api_key is required for the hosted client")
            port = HttpPort(
                api_key,
                base_url,
                recall_timeout_s=timeout_ms / 1000,
                record_timeout_s=_RECORD_TIMEOUT_S,
                opener=opener,
            )
        self._port = port
        self.agent_id = agent_id
        self._require_agent = require_agent
        self.strict = strict
        self.timeout_ms = timeout_ms
        self.record_budget_ms = record_budget_ms
        self._spill = Path(spill_path) if spill_path is not None else Path(".prior") / "spill.jsonl"
        self._queue = WriteQueue(self._port, self._spill)
        self._cases = Cases(self)
        self._retry_stop = threading.Event()
        self._retry_thread: threading.Thread | None = None
        if retry_interval_s is not None and retry_interval_s > 0:
            self._retry_thread = threading.Thread(
                target=self._retry_loop,
                args=(retry_interval_s,),
                name="prior-flush",
                daemon=True,
            )
            self._retry_thread.start()

    @classmethod
    def local(
        cls,
        path: str,
        *,
        port: MemoryPort | None = None,
        strict: bool = False,
        timeout_ms: int = 300,
        record_budget_ms: int = 50,
        spill_path: str | Path | None = None,
        retry_interval_s: float | None = 5.0,
        agent_id: str | None = None,
    ) -> Prior:
        """Open the store's Prior.local. Without port, this does not create a second database."""
        bound = port if port is not None else open_local(path)
        spill = spill_path if spill_path is not None else Path(str(path) + ".spill.jsonl")
        return cls(
            port=bound,
            strict=strict,
            timeout_ms=timeout_ms,
            record_budget_ms=record_budget_ms,
            spill_path=spill,
            retry_interval_s=retry_interval_s,
            agent_id=agent_id,
            require_agent=True,
        )

    @property
    def cases(self) -> Cases:
        return self._cases

    def close(self) -> None:
        self._retry_stop.set()
        if self._retry_thread is not None:
            self._retry_thread.join(timeout=1)
        self._queue.close()
        closer = getattr(self._port, "close", None)
        if closer is not None:
            closer()

    def __enter__(self) -> Prior:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def flush(self) -> int:
        return self._queue.flush()

    def record(
        self,
        action: str,
        *,
        subject: str | None = None,
        instrument: Instrument | dict[str, Any] | None = None,
        facts: dict[str, Any] | None = None,
        recall: RecallResult | None = None,
        reasoning: str | None = None,
        size_usd: float | None = None,
        kind: str | None = None,
        arm: str | None = None,
        seen_at: datetime | str | None = None,
        decided_at: datetime | str | None = None,
        recorded_at: datetime | str | None = None,
        agent_id: str | None = None,
        synthetic: bool | None = None,
        known_at: datetime | str | None = None,
    ) -> RecordedCase:
        case_id = new_id("case")
        trace_id = new_id("tr")
        try:
            return self._record(
                case_id,
                trace_id,
                action,
                subject=subject,
                instrument=instrument,
                facts=facts,
                recall=recall,
                reasoning=reasoning,
                size_usd=size_usd,
                kind=kind,
                arm=arm,
                seen_at=seen_at,
                decided_at=decided_at,
                recorded_at=recorded_at,
                agent_id=agent_id,
                synthetic=synthetic,
                known_at=known_at,
            )
        except Exception as exc:
            if self.strict:
                if isinstance(exc, RecordError):
                    raise
                raise RecordError(_public_error(exc)) from exc
            return RecordedCase(
                id=case_id,
                trace_id=trace_id,
                action=action if isinstance(action, str) else "unknown",
                accepted=False,
                queued=False,
                spilled=False,
                error=_public_error(exc),
            )

    def recall(
        self,
        *,
        subject: str | None = None,
        instrument: Instrument | dict[str, Any] | None = None,
        mint: str | None = None,
        facts: dict[str, Any] | None = None,
        seen_at: datetime | str | None = None,
        as_of: datetime | str | None = None,
        k: int = 5,
        timeout_ms: int | None = None,
        agent_id: str | None = None,
    ) -> RecallResult:
        cutoff = parse_cutoff(as_of) if as_of is not None else utc_now()
        seen = parse_cutoff(seen_at) if seen_at is not None else cutoff
        if not isinstance(k, int) or isinstance(k, bool) or k < 0:
            raise PriorValidationError("k must be a non-negative integer")
        body: dict[str, Any] = {
            "subject": subject,
            "snapshot": Snapshot(seen_at=seen, facts=facts or {}).model_dump(mode="json"),
            "as_of": format_utc(cutoff),
            "k": k,
            "agent_id": agent_id or self.agent_id,
            "subject_id": subject if isinstance(subject, str) and subject.startswith("sub_") else None,
        }
        if instrument is not None:
            body["instrument"] = _instrument(instrument).model_dump(mode="json", exclude_none=True)
        if mint is not None:
            body["mint"] = mint
        timeout = self.timeout_ms if timeout_ms is None else timeout_ms
        setter = getattr(self._port, "recall_timeout_s", None)
        if setter is not None and not callable(setter):
            self._port.recall_timeout_s = max(timeout, 1) / 1000  # type: ignore[attr-defined]
        try:
            payload = self._call_within(lambda: self._port.recall(_drop_none(body)), timeout)
        except TimeoutError:
            return empty_recall(cutoff=cutoff, reason="timeout")
        except Exception as exc:
            if isinstance(exc, PriorValidationError) or _is_time_order(exc):
                raise
            if self.strict:
                raise
            return empty_recall(cutoff=cutoff, reason=type(exc).__name__)
        try:
            result = RecallResult.model_validate(payload)
        except ValidationError:
            if self.strict:
                raise PriorValidationError("invalid recall response") from None
            return empty_recall(cutoff=cutoff, reason="invalid_response")
        if result.cutoff is None:
            result = result.model_copy(update={"cutoff": cutoff})
        return result

    def replay(self, case_id: str) -> ReplayAudit:
        if not case_id:
            raise PriorValidationError("case_id is required")
        payload = as_dict(self._port.replay(case_id), what="replay")
        try:
            audit = ReplayAudit.model_validate(payload)
        except ValidationError as exc:
            raise PriorValidationError("replay response is missing audit fields") from exc
        return audit

    def leak_test(self) -> LeakTestReport:
        payload = as_dict(self._port.leak_test(), what="leak_test")
        try:
            return LeakTestReport.model_validate(payload)
        except ValidationError as exc:
            raise PriorValidationError("leak_test response is missing a pass/fail field") from exc

    def _record(
        self,
        case_id: str,
        trace_id: str,
        action: str,
        *,
        subject: str | None,
        instrument: Instrument | dict[str, Any] | None,
        facts: dict[str, Any] | None,
        recall: RecallResult | None,
        reasoning: str | None,
        size_usd: float | None,
        kind: str | None,
        arm: str | None,
        seen_at: datetime | str | None,
        decided_at: datetime | str | None,
        recorded_at: datetime | str | None,
        agent_id: str | None,
        synthetic: bool | None,
        known_at: datetime | str | None,
    ) -> RecordedCase:
        _reject_secrets(facts or {})
        if not isinstance(action, str) or action not in _ACTIONS:
            raise PriorValidationError(f"action is not a case action: {action}")
        agent = agent_id or self.agent_id
        if self._require_agent and not agent:
            raise PriorValidationError("agent_id is required")
        if self._require_agent and synthetic is None:
            raise PriorValidationError("synthetic is required")
        now = utc_now()
        cutoff = parse_cutoff(recall.cutoff) if recall is not None and recall.cutoff is not None else None
        seen = parse_cutoff(seen_at) if seen_at is not None else (cutoff if cutoff is not None else now)
        if decided_at is not None:
            decided = parse_cutoff(decided_at)
            if cutoff is not None and decided != cutoff:
                raise PriorValidationError(
                    "decided_at must equal the recall cutoff when recall is attached"
                )
        else:
            decided = cutoff if cutoff is not None else seen
        recorded = parse_cutoff(recorded_at) if recorded_at is not None else now
        if seen > decided or decided > recorded:
            raise PriorValidationError(
                "time_order_violation: snapshot.seen_at <= decided_at <= recorded_at"
            )
        from prior.sdk.facts import price_warnings

        filled_facts, warnings = price_warnings(facts or {}, _instrument(instrument).model_dump() if instrument is not None else None, decided)
        snapshot = Snapshot(seen_at=seen, facts=filled_facts)
        body: dict[str, Any] = {
            "id": case_id,
            "action": action,
            "snapshot": snapshot.model_dump(mode="json"),
            "decided_at": format_utc(decided),
            "recorded_at": format_utc(recorded),
            "known_at": format_utc(parse_cutoff(known_at) if known_at is not None else decided),
        }
        if agent is not None:
            body["agent_id"] = agent
        if synthetic is not None:
            body["synthetic"] = synthetic
        if arm is not None:
            if not isinstance(arm, str) or not arm:
                raise PriorValidationError("arm must be a non-empty string")
            body["arm"] = arm
        if kind is not None:
            if kind not in _KINDS:
                raise PriorValidationError(f"kind is not a market kind: {kind}")
            body["kind"] = kind
        if subject is not None:
            if subject.startswith("sub_"):
                body["subject_id"] = subject
            else:
                body["subject"] = subject
        if instrument is not None:
            body["instrument"] = _instrument(instrument).model_dump(mode="json", exclude_none=True)
        if size_usd is not None:
            body["size"] = Size(quote_amount=size_usd).model_dump(mode="json")
        if reasoning is not None:
            body["reasoning"] = reasoning
        if warnings:
            body["warnings"] = warnings
        if recall is not None:
            body["recalled"] = _recalled_block(recall)
        slot = self._queue.submit(body)
        finished = slot.done.wait(self.record_budget_ms / 1000)
        if not finished and not mark_abandoned(slot):
            if self.strict:
                raise RecordError("record exceeded the trade-path budget; write still in flight")
            return RecordedCase(
                id=case_id,
                trace_id=trace_id,
                action=action,
                queued=True,
                accepted=False,
            )
        if slot.error is not None:
            spilled = retryable(slot.error)
            if spilled:
                append_spill(self._spill, body, type(slot.error).__name__)
            if self.strict:
                raise RecordError(_public_error(slot.error)) from slot.error
            return RecordedCase(
                id=case_id,
                trace_id=trace_id,
                action=action,
                queued=spilled,
                spilled=spilled,
                accepted=False,
                error=_public_error(slot.error),
            )
        payload = dict(slot.result or {})
        payload.setdefault("id", case_id)
        payload.setdefault("trace_id", trace_id)
        payload.setdefault("action", action)
        recorded_case = RecordedCase.model_validate(payload)
        if warnings and not recorded_case.warnings:
            recorded_case = recorded_case.model_copy(update={"warnings": warnings})
        return recorded_case.model_copy(
            update={"queued": False, "spilled": False, "accepted": True, "error": None}
        )

    def _call_within(self, fn: Any, timeout_ms: int) -> dict[str, Any]:
        box: dict[str, Any] = {}

        def run() -> None:
            try:
                box["ok"] = fn()
            except Exception as exc:
                box["err"] = exc

        thread = threading.Thread(target=run, name="prior-recall", daemon=True)
        thread.start()
        thread.join(timeout_ms / 1000)
        if thread.is_alive():
            raise TimeoutError
        if "err" in box:
            raise box["err"]
        return as_dict(box.get("ok"), what="recall")

    def _retry_loop(self, interval_s: float) -> None:
        while not self._retry_stop.wait(interval_s):
            try:
                self._queue.flush()
            except Exception:
                continue


def _instrument(value: Instrument | dict[str, Any]) -> Instrument:
    if isinstance(value, Instrument):
        return value
    try:
        return Instrument.model_validate(value)
    except ValidationError as exc:
        raise PriorValidationError("instrument has an unknown field") from exc


def _reject_secrets(value: Any, path: str = "facts") -> None:
    """The same names and shapes the server refuses, raised before any request."""
    found = find_secret(value, path)
    if found is not None:
        raise PriorValidationError(secret_message(found))


def _recalled_block(recall: RecallResult) -> dict[str, Any]:
    """The stored audit set, built the way the core rebuilds it at replay."""
    items = retrieval_items(
        rules=[_hit_view(hit) for hit in recall.rules],
        playbooks=[_hit_view(hit) for hit in recall.playbooks],
        similar_cases=[_neighbour_view(case) for case in recall.similar_cases],
    )
    block: dict[str, Any] = {
        "trace_id": recall.trace_id,
        "retrieved": [item.model_dump(mode="json", exclude_none=True) for item in items],
        "ignored": recall.ignored,
    }
    if recall.cutoff is not None:
        block["cutoff"] = format_utc(recall.cutoff)
    if items:
        block["max_known_at"] = format_utc(max(item.known_at for item in items))
    return block


def _hit_view(hit: RuleHit) -> dict[str, Any]:
    return {
        "id": hit.id or hit.handle,
        "handle": hit.handle,
        "known_at": _known_at(hit.handle, hit.known_at),
        "matched": hit.matched,
    }


def _neighbour_view(case: SimilarCase) -> dict[str, Any]:
    return {
        "id": case.id,
        "known_at": _known_at(case.id, case.known_at),
        "similarity": case.similarity,
    }


def _known_at(object_id: str, value: datetime | None) -> datetime:
    if value is None:
        raise PriorValidationError(f"recall item {object_id} is missing known_at")
    return value


def _case_items(payload: dict[str, Any]) -> list[Any]:
    items = payload.get("cases", payload.get("items", []))
    if not isinstance(items, list):
        raise PriorValidationError("list_cases response has no cases list")
    return items


def _case_fields(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise PriorValidationError("case row is not an object")
    fields = dict(item)
    fields.setdefault("warnings", [])
    instrument = fields.get("instrument")
    if isinstance(instrument, dict):
        fields.setdefault("symbol", instrument.get("symbol"))
        fields.setdefault("mint", instrument.get("mint"))
    outcome = fields.get("outcome")
    if isinstance(outcome, dict):
        fields.setdefault("outcome_label", outcome.get("label"))
    recalled = fields.get("recalled")
    if not fields.get("trace_id") and isinstance(recalled, dict) and recalled.get("trace_id"):
        fields["trace_id"] = recalled["trace_id"]
    if not fields.get("trace_id"):
        raise PriorValidationError("case response has no trace_id")
    return fields


def _drop_none(body: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in body.items() if value is not None}


def _is_time_order(exc: BaseException) -> bool:
    return getattr(exc, "type", None) == "time_order_violation" or getattr(exc, "error_type", None) == "time_order_violation"


def _public_error(exc: BaseException) -> str:
    if isinstance(exc, PriorError):
        return str(exc)
    return type(exc).__name__
