"""Thin REST transport. Stdlib only. The API key stays in the Authorization header."""

from __future__ import annotations

import json
from typing import Any, Callable
from uuid import uuid4
from urllib import error, request
from urllib.parse import quote, urlencode

from prior.sdk.errors import ApiError, TransportError
from prior.sdk.ports import as_dict

Opener = Callable[..., Any]

_DEFAULT_BASE = "https://api.prior.dev/v1"


class HttpPort:
    def __init__(
        self,
        api_key: str,
        base_url: str = _DEFAULT_BASE,
        *,
        recall_timeout_s: float = 0.3,
        record_timeout_s: float = 10.0,
        opener: Opener | None = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise TransportError("api_key is empty")
        self._api_key = api_key
        self._base = base_url.rstrip("/")
        self.recall_timeout_s = recall_timeout_s
        self._record_timeout_s = record_timeout_s
        self._opener = opener or request.urlopen

    def record(self, body: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST",
            "/cases",
            body=body,
            timeout=self._record_timeout_s,
            idempotency_key=str(body.get("id", "")),
        )

    def recall(self, body: dict[str, Any]) -> dict[str, Any]:
        payload = {
            key: value
            for key, value in body.items()
            if key not in {"agent_id", "subject_id", "synthetic"}
        }
        return self._request(
            "POST",
            "/recall",
            body=payload,
            timeout=self.recall_timeout_s,
            idempotency_key=uuid4().hex,
        )

    def list_cases(self, query: dict[str, Any]) -> dict[str, Any]:
        return self._request("GET", "/cases", query=query, timeout=self.recall_timeout_s)

    def get_case(self, case_id: str, query: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/cases/{quote(case_id, safe='')}",
            query=query,
            timeout=self.recall_timeout_s,
        )

    def record_execution(self, case_id: str, body: dict[str, Any]) -> dict[str, Any]:
        payload = {
            key: value for key, value in body.items() if key not in {"agent_id", "synthetic"}
        }
        return self._request(
            "POST",
            f"/cases/{quote(case_id, safe='')}/execution",
            body=payload,
            timeout=self._record_timeout_s,
        )

    def replay(self, case_id: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/cases/{quote(case_id, safe='')}/replay",
            body={},
            timeout=self._record_timeout_s,
            idempotency_key=f"replay:{case_id}",
        )

    def leak_test(self) -> dict[str, Any]:
        raise TransportError("leak-test runs against a local store, not the hosted API")

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        timeout: float,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        url = self._base + path
        if query:
            encoded = urlencode({key: value for key, value in query.items() if value is not None})
            if encoded:
                url = f"{url}?{encoded}"
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self._api_key}")
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if idempotency_key:
            req.add_header("Idempotency-Key", idempotency_key)
        try:
            with self._opener(req, timeout=timeout) as response:
                raw = response.read()
        except error.HTTPError as exc:
            raise _api_error(exc) from None
        except error.URLError:
            raise TransportError("upstream_unavailable") from None
        except TimeoutError:
            raise TransportError("upstream_unavailable") from None
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise TransportError("upstream_unavailable") from None
        return as_dict(parsed, what=f"{method} {path}")


def _api_error(exc: error.HTTPError) -> ApiError:
    raw = exc.read() if exc.fp is not None else b""
    error_type = "upstream_unavailable"
    message = "request failed"
    field = None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        parsed = None
    if isinstance(parsed, dict):
        payload = parsed.get("error", parsed)
        if isinstance(payload, dict):
            error_type = str(payload.get("type") or error_type)
            message = str(payload.get("message") or message)
            raw_field = payload.get("field")
            field = str(raw_field) if raw_field else None
    return ApiError(error_type, message, field=field, status=exc.code or 0)
