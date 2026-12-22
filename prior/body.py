"""Bounded request-body reads shared by the REST app and the hosted MCP endpoint."""

from __future__ import annotations

from fastapi import Request

from prior.core.errors import PriorError

MAX_BODY_BYTES = 1_000_000


async def read_limited_body(request: Request) -> bytes:
    """Buffer at most MAX_BODY_BYTES, rejecting on Content-Length or mid-stream."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > MAX_BODY_BYTES:
                raise PriorError("invalid_request", "body is too large", field="body")
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise PriorError("invalid_request", "body is too large", field="body")
        chunks.append(chunk)
    return b"".join(chunks)
