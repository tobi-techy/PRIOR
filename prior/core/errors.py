"""Error types named in the spec."""

from __future__ import annotations


class PriorError(Exception):
    def __init__(
        self,
        error_type: str,
        message: str,
        field: str | None = None,
        code: str | None = None,
    ) -> None:
        self.type = error_type
        self.field = field
        self.code = code
        super().__init__(message)
