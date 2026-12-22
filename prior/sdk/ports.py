"""Store boundary. The client calls these methods. It does not open a database.

Local mode imports prior.Prior.local. A test passes an object with these methods.
Each method takes and returns spec JSON. replay and leak_test must not omit a pass/fail field.
"""

from __future__ import annotations

from typing import Any, Protocol

from prior.sdk.errors import PriorError


class MemoryPort(Protocol):
    def record(self, body: dict[str, Any]) -> dict[str, Any]:
        """Persist one case. Return the stored case, including id and trace_id."""

    def recall(self, body: dict[str, Any]) -> dict[str, Any]:
        """As-of recall. Return the recall response, including trace_id."""

    def list_cases(self, query: dict[str, Any]) -> dict[str, Any]:
        """Return {trace_id, cases, next_cursor?}."""

    def get_case(self, case_id: str, query: dict[str, Any]) -> dict[str, Any]:
        """Return one case. Include trace_id."""

    def record_execution(self, case_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Append one execution version. body is the REST execution payload plus agent_id."""

    def replay(self, case_id: str) -> dict[str, Any]:
        """Return the lookahead audit. replay_match and violations are required."""

    def leak_test(self) -> dict[str, Any]:
        """Return the time-honesty report. passed is required and must not be invented here."""


def as_dict(value: Any, *, what: str) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    dump = getattr(value, "model_dump", None)
    if dump is None:
        raise PriorError(f"{what} returned {type(value).__name__}, expected a dict")
    dumped = dump(mode="json")
    if not isinstance(dumped, dict):
        raise PriorError(f"{what} model_dump returned {type(dumped).__name__}")
    return dumped
