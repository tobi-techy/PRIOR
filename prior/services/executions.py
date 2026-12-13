"""One place that appends an execution version, shared by the REST route and the MCP tool.

The signature is checked and de-duplicated here so a retried swap cannot double-count over either
surface, and the store's clock decides `known_at`: the caller never back-dates an execution.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Mapping

from prior.core.errors import PriorError
from prior.core.models import Execution
from prior.services.quote_gate import quote_warning
from prior.store import Store

# Solana signatures are base58 and always 87 or 88 characters. A shorter string is not a signature.
SIGNATURE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{87,88}$")
FIELDS = (
    "status",
    "fills",
    "filled_pct",
    "quote_price",
    "fill_price",
    "slippage_pct",
    "fees_usd",
    "recorded_by",
)


def append_execution(
    store: Store,
    *,
    case_id: str,
    agent_id: str,
    body: Mapping[str, Any],
    synthetic: bool,
) -> tuple[Execution, bool]:
    """Append one execution version. A repeated signature is the row already stored, not a new one.

    Returns the stored row and whether this call appended it.
    """
    record = store.decision_record(case_id)
    if record.agent_id != agent_id:
        raise PriorError("not_found", f"no case {case_id}", field="case_id")
    tx_sig = body.get("tx_sig")
    if tx_sig is not None:
        if not isinstance(tx_sig, str) or SIGNATURE.fullmatch(tx_sig) is None:
            raise PriorError(
                "invalid_signature",
                "tx_sig must be a base58 Solana signature of 87 or 88 characters",
                field="tx_sig",
            )
        stored = store.execution_by_sig(case_id, tx_sig)
        if stored is not None:
            return stored, False
    latest = store.latest_execution(case_id)
    try:
        execution = Execution(
            case_id=case_id,
            version=1 if latest is None else latest.version + 1,
            known_at=datetime.now(timezone.utc),
            synthetic=synthetic,
            tx_sig=tx_sig,
            **{name: body[name] for name in FIELDS if body.get(name) is not None},
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise PriorError("invalid_request", str(exc)) from exc
    store.record_execution(execution)
    filled = execution.fill_price is not None
    warning = quote_warning(
        case_id=case_id,
        price_usd=execution.fill_price if filled else execution.quote_price,
        filled=filled,
        facts=record.snapshot.facts,
        known_at=execution.known_at,
        synthetic=synthetic,
    )
    if warning is not None:
        store.append_warning(warning)
    return execution, True
