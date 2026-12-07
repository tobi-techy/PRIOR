"""One audit set for one recall, built the same way on both sides of the wire.

The client stored its retrieval with rule handles for ids and without the similar
cases the recall returned, while the core rebuilt it from version ids and the
neighbouring cases; a decision recorded through the client could never replay
against itself. Both sides build the set here, from the same fields, so what is
stored and what is rebuilt agree item for item.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from prior.core.models import RetrievedItem

SCORE_DIGITS = 6


def retrieval_items(
    *,
    rules: Sequence[Mapping[str, Any]] = (),
    playbooks: Sequence[Mapping[str, Any]] = (),
    similar_cases: Sequence[Mapping[str, Any]] = (),
) -> tuple[RetrievedItem, ...]:
    """Rules, playbooks and similar cases sorted by (type, id)."""
    items: list[RetrievedItem] = []
    for kind, views in (("rule", rules), ("playbook", playbooks)):
        items.extend(_rule_item(kind, view) for view in views)
    items.extend(_case_item(view) for view in similar_cases)
    return tuple(sorted(items, key=lambda item: (item.type, item.id)))


def _rule_item(kind: str, view: Mapping[str, Any]) -> RetrievedItem:
    handle = _text(view.get("handle"))
    return RetrievedItem(
        type=kind,
        id=_text(view.get("id")) or handle,
        handle=handle,
        known_at=view["known_at"],
        matched=view.get("matched"),
        score=None,
    )


def _case_item(view: Mapping[str, Any]) -> RetrievedItem:
    score = view.get("similarity")
    return RetrievedItem(
        type="case",
        id=_text(view["id"]),
        known_at=view["known_at"],
        matched=True,
        score=None if score is None else round(float(score), SCORE_DIGITS),
    )


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text or None
