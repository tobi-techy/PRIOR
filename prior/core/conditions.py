"""JSON conditions: all, any, not, and > >= < <= == != in. No LLM."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from prior.core.time import as_utc, parse_utc

OPS = (">", ">=", "<", "<=", "==", "!=", "in")

MAX_DEPTH = 6
MAX_PARTS = 32


def validate_condition(condition: Any) -> None:
    """Reject a condition that is not a well-formed JSON-logic tree. Raises PriorError."""
    from prior.core.errors import PriorError

    def fail(message: str) -> None:
        raise PriorError("invalid_condition", message, field="condition")

    def walk(node: Any, depth: int) -> None:
        if depth > MAX_DEPTH:
            fail("condition is nested too deeply")
        if not isinstance(node, dict) or not node:
            fail("condition nodes must be non-empty objects")
        keys = set(node)
        if keys == {"all"} or keys == {"any"}:
            parts = node[next(iter(keys))]
            if not isinstance(parts, list) or not parts:
                fail("all/any must hold a non-empty list")
            if len(parts) > MAX_PARTS:
                fail(f"all/any hold at most {MAX_PARTS} parts")
            for part in parts:
                walk(part, depth + 1)
            return
        if keys == {"not"}:
            walk(node["not"], depth + 1)
            return
        if keys == {"fact", "op", "value"}:
            if not isinstance(node["fact"], str) or not node["fact"]:
                fail("a leaf fact must be a non-empty string")
            if node["op"] not in OPS:
                fail(f"op must be one of {OPS}")
            value = node["value"]
            if node["op"] == "in" and (not isinstance(value, list) or not value):
                fail("an 'in' leaf needs a non-empty value list")
            if isinstance(value, (dict,)):
                fail("a leaf value must be a scalar or a list, not an object")
            return
        fail("a condition node is all, any, not, or a fact/op/value leaf")

    walk(condition, 0)


def matches(condition: Any, facts: dict[str, Any], as_of: datetime) -> bool:
    return _eval(condition, facts, as_utc(as_of)) == "yes"


def _eval(condition: Any, facts: dict[str, Any], as_of: datetime) -> str:
    if not isinstance(condition, dict):
        return "no"
    if "all" in condition:
        return _combine(condition.get("all"), facts, as_of, how="all")
    if "any" in condition:
        return _combine(condition.get("any"), facts, as_of, how="any")
    if "not" in condition:
        inner = _eval(condition["not"], facts, as_of)
        if inner == "missing":
            return "missing"
        return "no" if inner == "yes" else "yes"
    return _leaf(condition, facts, as_of)


def _combine(parts: Any, facts: dict[str, Any], as_of: datetime, *, how: str) -> str:
    if not isinstance(parts, list) or not parts:
        return "no"
    states = [_eval(part, facts, as_of) for part in parts]
    if how == "any" and any(state == "yes" for state in states):
        return "yes"
    if any(state == "missing" for state in states):
        return "missing"
    if how == "all" and all(state == "yes" for state in states):
        return "yes"
    return "no"


def _leaf(condition: dict[str, Any], facts: dict[str, Any], as_of: datetime) -> str:
    fact = condition.get("fact")
    op = condition.get("op")
    if not isinstance(fact, str) or fact not in facts:
        return "missing"
    if op not in OPS:
        return "no"
    value, knowable = _unwrap(facts[fact], as_of)
    if not knowable:
        return "missing"
    try:
        return "yes" if _compare(value, op, condition.get("value")) else "no"
    except (TypeError, ValueError):
        return "no"


def _unwrap(raw: Any, as_of: datetime) -> tuple[Any, bool]:
    if isinstance(raw, dict) and "value" in raw and "known_at" in raw:
        try:
            known = raw["known_at"]
            known_at = known if isinstance(known, datetime) else parse_utc(str(known))
        except (TypeError, ValueError):
            return None, False
        if as_utc(known_at) > as_of:
            return None, False
        return raw.get("value"), True
    return raw, True


def _compare(left: Any, op: str, right: Any) -> bool:
    if op == "in":
        return isinstance(right, (list, tuple)) and any(left == item for item in right)
    if op == "==":
        return left == right
    if op == "!=":
        return left != right
    left_n = _number(left)
    right_n = _number(right)
    if left_n is None or right_n is None:
        return False
    return {"<": left_n < right_n, "<=": left_n <= right_n, ">": left_n > right_n, ">=": left_n >= right_n}[op]


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)
