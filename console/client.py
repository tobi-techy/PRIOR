"""Reads the public API. Every read sends as_of. This client does not filter time."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from urllib import error, parse, request

from pydantic import ConfigDict, TypeAdapter, ValidationError

from prior.core.models import ApiKey, Case, EvalSummary, MemoryItem, Page
from prior.core.time import format_utc

AsOf = datetime | str


class CaseRead(Case):
    """A case as this client reads it back.

    The API adds read-only blocks to the case body that the domain model does not carry (the
    market at decision time), so a reader ignores the keys it does not model instead of failing
    the whole read.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)


class ApiError(Exception):
    def __init__(self, *, type: str, message: str, field: str | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.type = type
        self.message = message
        self.field = field
        self.status = status


class ConsoleClient:
    def __init__(self, api_key: str, base_url: str, *, timeout: float = 10.0) -> None:
        if not api_key or any(char.isspace() for char in api_key):
            raise ValueError("api_key is required")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._timeout = timeout

    def list_cases(self, *, as_of: AsOf, filters: Mapping[str, str] | None = None) -> Page[CaseRead]:
        return self._read(Page[CaseRead], "/cases", as_of, filters)

    def get_case(self, case_id: str, *, as_of: AsOf) -> CaseRead:
        return self._read(CaseRead, f"/cases/{parse.quote(case_id, safe='')}", as_of, None)

    def list_memory(self, *, as_of: AsOf, filters: Mapping[str, str] | None = None) -> Page[MemoryItem]:
        return self._read(Page[MemoryItem], "/memory", as_of, filters)

    def eval_summary(self, *, as_of: AsOf) -> EvalSummary:
        return self._read(EvalSummary, "/evals/latest", as_of, None)

    def list_keys(self, *, as_of: AsOf) -> Page[ApiKey]:
        return self._read(Page[ApiKey], "/keys", as_of, None)

    def _read(self, model: Any, path: str, as_of: AsOf, params: Mapping[str, str] | None):
        query = [("as_of", format_utc(as_of) if isinstance(as_of, datetime) else as_of)]
        for key, value in (params or {}).items():
            if key != "agent_id" and value is not None:
                query.append((key, value))
        url = f"{self.base_url}{path}?{parse.urlencode(query)}"
        outgoing = request.Request(
            url,
            method="GET",
            headers={"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"},
        )
        try:
            with request.urlopen(outgoing, timeout=self._timeout) as response:
                status, body = response.status, response.read()
        except error.HTTPError as exc:
            status, body = exc.code, exc.read()
        except error.URLError as exc:
            raise ApiError(type="upstream_unavailable", message="the API could not be reached") from exc
        payload = json.loads(body.decode()) if body else None
        if status < 200 or status >= 300:
            err = payload.get("error", {}) if isinstance(payload, dict) else {}
            raise ApiError(
                type=str(err.get("type") or "invalid_request"),
                message=str(err.get("message") or "request failed"),
                field=err.get("field"),
                status=status,
            )
        try:
            return TypeAdapter(model).validate_python(payload)
        except ValidationError as exc:
            raise ApiError(type="invalid_request", message="response did not match the public shape") from exc
