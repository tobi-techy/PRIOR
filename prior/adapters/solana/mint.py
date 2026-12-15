"""A Solana mint's own account state, read from an RPC node.

One `getAccountInfo` call with `encoding: base64` and the 82 byte SPL mint layout parsed here:

    0..4    mint authority COption tag (u32, little endian: 0 none, 1 some)
    4..36   mint authority pubkey
    36..44  supply (u64, little endian)
    44      decimals (u8)
    45      is_initialized (bool)
    46..50  freeze authority COption tag
    50..82  freeze authority pubkey

Token-2022 mints carry extensions after byte 82; the base layout is the same.

Why the base layout instead of the node's `jsonParsed` view: the two authorities are the facts
that decide whether a token can still be minted or frozen, and parsing the bytes here means the
values come from the account itself rather than from a node's rendering of it.

Nothing is invented on failure. A refused read returns `readable: false` with a `reason`, every
value `null`, and no slot, so a caller prints a dash instead of a plausible number.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from typing import Callable
from urllib import error, request

from pydantic import BaseModel, ConfigDict

SOURCE = "solana_rpc"
DEFAULT_RPC_URL = "https://api.mainnet-beta.solana.com"
TIMEOUT_SECONDS = 10.0

MINT_LEN = 82
OPTION_SIZE = 4
PUBKEY_SIZE = 32
MINT_AUTHORITY_AT = 0
SUPPLY_AT = 36
DECIMALS_AT = 44
INITIALIZED_AT = 45
FREEZE_AUTHORITY_AT = 46

TOKEN_PROGRAMS = {
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA": "spl_token",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb": "token_2022",
}

B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
B58_INDEX = {char: index for index, char in enumerate(B58_ALPHABET)}


class MintReadError(Exception):
    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class MintState(BaseModel):
    """One mint as the chain has it, or the reason it could not be read.

    `mint_authority_active` and `freeze_authority_active` are the two facts most calls care
    about, spelled out so a reader does not have to know that a `None` authority means live.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    mint: str
    readable: bool
    program: str | None
    decimals: int | None
    supply: int | None
    mint_authority: str | None
    freeze_authority: str | None
    mint_authority_active: bool | None
    freeze_authority_active: bool | None
    initialized: bool | None
    slot: int | None
    read_at: str
    source: str
    reason_code: str | None
    reason: str | None


class RpcRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str
    body: str


class RpcResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: int
    body: str


Transport = Callable[[RpcRequest], RpcResponse]


def base58_encode(raw: bytes) -> str:
    """The base58 (Bitcoin alphabet) form of a pubkey, as an explorer would print it."""

    leading = len(raw) - len(raw.lstrip(b"\x00"))
    number = int.from_bytes(raw, "big")
    out: list[str] = []
    while number:
        number, digit = divmod(number, 58)
        out.append(B58_ALPHABET[digit])
    return "1" * leading + "".join(reversed(out))


def decode_pubkey(text: str) -> bytes:
    """The 32 bytes behind a base58 pubkey, refusing anything that is not exactly one."""

    raw = text.strip()
    if not raw or len(raw) > 44:
        raise MintReadError("bad_address", "not a base58 mint address")
    number = 0
    for char in raw:
        digit = B58_INDEX.get(char)
        if digit is None:
            raise MintReadError("bad_address", "not a base58 mint address")
        number = number * 58 + digit
    leading = len(raw) - len(raw.lstrip("1"))
    body = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    decoded = b"\x00" * leading + body
    if len(decoded) != PUBKEY_SIZE:
        raise MintReadError("bad_address", "not a 32 byte mint address")
    return decoded


def decode_mint(raw: bytes) -> dict[str, object]:
    """The mint fields inside the account's data, refusing data that is not a mint."""

    if len(raw) < MINT_LEN:
        raise MintReadError("bad_account_data", f"account data is {len(raw)} bytes, a mint is {MINT_LEN}")
    mint_authority = _option_pubkey(raw, MINT_AUTHORITY_AT)
    freeze_authority = _option_pubkey(raw, FREEZE_AUTHORITY_AT)
    return {
        "mint_authority": mint_authority,
        "freeze_authority": freeze_authority,
        "mint_authority_active": mint_authority is not None,
        "freeze_authority_active": freeze_authority is not None,
        "supply": int.from_bytes(raw[SUPPLY_AT : SUPPLY_AT + 8], "little"),
        "decimals": raw[DECIMALS_AT],
        "initialized": bool(raw[INITIALIZED_AT]),
    }


def _option_pubkey(raw: bytes, at: int) -> str | None:
    tag = int.from_bytes(raw[at : at + OPTION_SIZE], "little")
    if tag == 0:
        return None
    if tag != 1:
        raise MintReadError("bad_account_data", f"COption tag {tag} at byte {at}")
    return base58_encode(raw[at + OPTION_SIZE : at + OPTION_SIZE + PUBKEY_SIZE])


def read_mint(
    mint: str,
    *,
    rpc_url: str | None = None,
    transport: Transport | None = None,
) -> MintState:
    """Read one mint now. Never raises for a failed read; says why instead.

    The RPC URL is not echoed in the result: a private endpoint carries its key in the path.
    """

    read_at = format_now()
    try:
        decode_pubkey(mint)
    except MintReadError as exc:
        return _unreadable(mint, exc.code, exc.detail, read_at=read_at)
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getAccountInfo",
        "params": [mint.strip(), {"encoding": "base64", "commitment": "confirmed"}],
    }
    send = transport or _urllib_transport
    try:
        response = send(RpcRequest(url=rpc_url or DEFAULT_RPC_URL, body=json.dumps(payload)))
    except (OSError, error.URLError) as exc:
        return _unreadable(mint, "rpc_unreachable", f"rpc request failed: {exc}", read_at=read_at)
    if response.status != 200:
        return _unreadable(mint, "rpc_error", f"rpc answered {response.status}", read_at=read_at)
    try:
        envelope = json.loads(response.body)
    except json.JSONDecodeError:
        return _unreadable(mint, "rpc_error", "rpc body was not json", read_at=read_at)
    if not isinstance(envelope, dict):
        return _unreadable(mint, "rpc_error", "rpc body was not an object", read_at=read_at)
    failure = envelope.get("error")
    if isinstance(failure, dict):
        message = str(failure.get("message") or "rpc refused the read")
        return _unreadable(mint, "rpc_error", message, read_at=read_at)
    result = envelope.get("result")
    if not isinstance(result, dict):
        return _unreadable(mint, "rpc_error", "rpc result was not an object", read_at=read_at)
    slot = _slot(result)
    value = result.get("value")
    if value is None:
        return _unreadable(mint, "missing_account", "no account at this address", read_at=read_at, slot=slot)
    if not isinstance(value, dict):
        return _unreadable(mint, "rpc_error", "rpc value was not an object", read_at=read_at, slot=slot)
    owner = value.get("owner")
    if isinstance(owner, str) and owner not in TOKEN_PROGRAMS:
        return _unreadable(
            mint, "bad_account_data", f"account owner is {owner}, not a token program", read_at=read_at, slot=slot
        )
    data = value.get("data")
    encoded = data[0] if isinstance(data, list) and data else None
    if not isinstance(encoded, str):
        return _unreadable(mint, "bad_account_data", "account data was not base64", read_at=read_at, slot=slot)
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        return _unreadable(mint, "bad_account_data", "account data was not base64", read_at=read_at, slot=slot)
    try:
        fields = decode_mint(raw)
    except MintReadError as exc:
        return _unreadable(mint, exc.code, exc.detail, read_at=read_at, slot=slot)
    return MintState(
        mint=mint.strip(),
        readable=True,
        program=TOKEN_PROGRAMS.get(owner) if isinstance(owner, str) else None,
        slot=slot,
        read_at=read_at,
        source=SOURCE,
        reason_code=None,
        reason=None,
        **fields,
    )


def _slot(result: dict) -> int | None:
    context = result.get("context")
    if not isinstance(context, dict):
        return None
    slot = context.get("slot")
    return slot if isinstance(slot, int) and not isinstance(slot, bool) else None


def _unreadable(
    mint: str, code: str, detail: str, *, read_at: str, slot: int | None = None
) -> MintState:
    return MintState(
        mint=mint.strip(),
        readable=False,
        program=None,
        decimals=None,
        supply=None,
        mint_authority=None,
        freeze_authority=None,
        mint_authority_active=None,
        freeze_authority_active=None,
        initialized=None,
        slot=slot,
        read_at=read_at,
        source=SOURCE,
        reason_code=code,
        reason=detail,
    )


def format_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _urllib_transport(rpc: RpcRequest) -> RpcResponse:
    payload = request.Request(
        rpc.url,
        data=rpc.body.encode(),
        headers={"content-type": "application/json"},
        method="POST",
    )
    try:
        with request.urlopen(payload, timeout=TIMEOUT_SECONDS) as answer:
            return RpcResponse(status=answer.status, body=answer.read().decode())
    except error.HTTPError as exc:
        return RpcResponse(status=exc.code, body=exc.read().decode(errors="replace"))
