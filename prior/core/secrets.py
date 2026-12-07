"""The field names and shapes Prior refuses to store.

The SDKs, REST and MCP all check with this module, so a direct caller cannot
persist what an SDK refuses. It looks at names and shapes only: a free string
that happens to be a key cannot be recognised, and this makes no such claim.
"""

from __future__ import annotations

from typing import Any

from prior.core.errors import PriorError

SECRET_KEYS = frozenset(
    {
        "private_key",
        "secret_key",
        "seed",
        "seed_phrase",
        "mnemonic",
        "keypair",
        "secret",
    }
)

KEYPAIR_BYTES = 64
CODE = "secret_field"


def find_secret(value: Any, path: str = "facts") -> tuple[str, str] | None:
    """The path and kind of the first refused value: ("field", a key) or ("keypair", a byte list)."""
    dump = getattr(value, "model_dump", None)
    if dump is not None:
        return find_secret(dump(mode="python"), path)
    if isinstance(value, dict):
        for key, item in value.items():
            here = f"{path}.{key}"
            if str(key).lower() in SECRET_KEYS:
                return here, "field"
            found = find_secret(item, here)
            if found is not None:
                return found
        return None
    if isinstance(value, (list, tuple)):
        if len(value) == KEYPAIR_BYTES and all(is_byte(item) for item in value):
            return path, "keypair"
        for index, item in enumerate(value):
            found = find_secret(item, f"{path}[{index}]")
            if found is not None:
                return found
    return None


def secret_message(found: tuple[str, str]) -> str:
    """The error text: the path that was refused, never the value."""
    path, kind = found
    if kind == "keypair":
        return f"refusing to record keypair-shaped list at {path}"
    return f"refusing to record secret field {path}"


def reject_secrets(value: Any, path: str = "facts") -> None:
    """Refuse a secret-named field or a keypair-shaped list, naming only its path."""
    found = find_secret(value, path)
    if found is None:
        return
    raise PriorError("invalid_request", secret_message(found), field=found[0], code=CODE)


def is_byte(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 255
