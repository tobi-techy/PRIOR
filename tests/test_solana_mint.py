"""The mint account behind a token: decoded here, from the account's own bytes.

Nothing is invented. A read that cannot be made comes back `readable: false` with a reason and
every field `null`, so a caller shows a dash instead of a plausible number.
"""

from __future__ import annotations

import base64
import json
import unittest
from datetime import datetime
from urllib import error

from prior.adapters.solana.mint import (
    DEFAULT_RPC_URL,
    MINT_LEN,
    MintReadError,
    RpcRequest,
    RpcResponse,
    base58_encode,
    decode_mint,
    decode_pubkey,
    read_mint,
)

MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
TOKEN = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
SYSTEM = "11111111111111111111111111111111"
AUTHORITY = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"
FREEZE = "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1"
SLOT = 297_412_388


def _option(pubkey: str | None) -> bytes:
    if pubkey is None:
        return (0).to_bytes(4, "little") + bytes(32)
    return (1).to_bytes(4, "little") + decode_pubkey(pubkey)


def _mint_data(
    *,
    mint_authority: str | None = AUTHORITY,
    freeze_authority: str | None = FREEZE,
    supply: int = 12_345_678_901,
    decimals: int = 6,
    initialized: bool = True,
) -> bytes:
    return b"".join(
        (
            _option(mint_authority),
            supply.to_bytes(8, "little"),
            bytes([decimals]),
            bytes([1 if initialized else 0]),
            _option(freeze_authority),
        )
    )


def _account(data: bytes, *, owner: str = TOKEN) -> dict:
    return {
        "context": {"slot": SLOT},
        "value": {
            "data": [base64.b64encode(data).decode(), "base64"],
            "executable": False,
            "lamports": 1_461_600,
            "owner": owner,
            "rentEpoch": 18446744073709551615,
            "space": len(data),
        },
    }


class FakeRpc:
    """A transport that answers one canned body and keeps the request it was given."""

    def __init__(self, result: dict | None = None, *, status: int = 200, body: str | None = None) -> None:
        self.result = result
        self.status = status
        self.body = body
        self.requests: list[RpcRequest] = []
        self.failure: Exception | None = None

    def __call__(self, rpc: RpcRequest) -> RpcResponse:
        self.requests.append(rpc)
        if self.failure is not None:
            raise self.failure
        if self.body is not None:
            return RpcResponse(status=self.status, body=self.body)
        envelope = {"jsonrpc": "2.0", "id": 1, "result": self.result}
        return RpcResponse(status=self.status, body=json.dumps(envelope))


class Base58Test(unittest.TestCase):
    def test_a_known_mint_round_trips(self) -> None:
        self.assertEqual(base58_encode(decode_pubkey(MINT)), MINT)
        self.assertEqual(base58_encode(decode_pubkey(SYSTEM)), SYSTEM)
        self.assertEqual(len(decode_pubkey(MINT)), 32)

    def test_a_leading_zero_pubkey_keeps_its_ones(self) -> None:
        self.assertEqual(base58_encode(bytes(32)), "1" * 32)
        self.assertEqual(base58_encode(b"\x00\x00" + bytes(range(30))), "11" + base58_encode(bytes(range(30))))

    def test_something_that_is_not_an_address_is_refused(self) -> None:
        for bad in ("", "not-a-key", "0OIl", "1" * 45, "z" * 44):
            with self.subTest(bad=bad), self.assertRaises(MintReadError):
                decode_pubkey(bad)


class DecodeMintTest(unittest.TestCase):
    def test_the_base_layout_is_read_from_the_bytes(self) -> None:
        fields = decode_mint(_mint_data())

        self.assertEqual(fields["mint_authority"], AUTHORITY)
        self.assertEqual(fields["freeze_authority"], FREEZE)
        self.assertIs(fields["mint_authority_active"], True)
        self.assertIs(fields["freeze_authority_active"], True)
        self.assertEqual(fields["supply"], 12_345_678_901)
        self.assertEqual(fields["decimals"], 6)
        self.assertIs(fields["initialized"], True)

    def test_a_revoked_authority_is_none_and_not_active(self) -> None:
        fields = decode_mint(_mint_data(mint_authority=None, freeze_authority=None))

        self.assertIsNone(fields["mint_authority"])
        self.assertIsNone(fields["freeze_authority"])
        self.assertIs(fields["mint_authority_active"], False)
        self.assertIs(fields["freeze_authority_active"], False)

    def test_an_unknown_option_tag_is_not_guessed(self) -> None:
        data = bytearray(_mint_data())
        data[0:4] = (2).to_bytes(4, "little")

        with self.assertRaises(MintReadError) as caught:
            decode_mint(bytes(data))
        self.assertEqual(caught.exception.code, "bad_account_data")
        self.assertIn("COption tag 2", caught.exception.detail)

    def test_short_data_is_refused_with_its_length(self) -> None:
        with self.assertRaises(MintReadError) as caught:
            decode_mint(_mint_data()[:MINT_LEN - 1])
        self.assertEqual(caught.exception.code, "bad_account_data")
        self.assertIn("81 bytes", caught.exception.detail)


class ReadMintTest(unittest.TestCase):
    def test_a_live_mint_is_read_with_one_get_account_info(self) -> None:
        rpc = FakeRpc(_account(_mint_data()))

        state = read_mint(MINT, transport=rpc)

        self.assertTrue(state.readable)
        self.assertEqual(state.mint, MINT)
        self.assertEqual(state.program, "spl_token")
        self.assertEqual(state.mint_authority, AUTHORITY)
        self.assertEqual(state.freeze_authority, FREEZE)
        self.assertEqual(state.supply, 12_345_678_901)
        self.assertEqual(state.decimals, 6)
        self.assertEqual(state.slot, SLOT)
        self.assertEqual(state.source, "solana_rpc")
        self.assertIsNone(state.reason)
        self.assertIsNone(state.reason_code)
        self.assertIsInstance(datetime.fromisoformat(state.read_at.replace("Z", "+00:00")), datetime)

        sent = json.loads(rpc.requests[0].body)
        self.assertEqual(sent["method"], "getAccountInfo")
        self.assertEqual(sent["params"], [MINT, {"encoding": "base64", "commitment": "confirmed"}])
        self.assertEqual(rpc.requests[0].url, DEFAULT_RPC_URL)

    def test_a_token_2022_mint_names_its_program(self) -> None:
        state = read_mint(MINT, transport=FakeRpc(_account(_mint_data(), owner=TOKEN_2022)))

        self.assertEqual(state.program, "token_2022")

    def test_extensions_after_the_base_layout_do_not_disturb_it(self) -> None:
        data = _mint_data() + bytes(120)

        state = read_mint(MINT, transport=FakeRpc(_account(data)))

        self.assertTrue(state.readable)
        self.assertEqual(state.decimals, 6)

    def test_a_private_endpoint_is_used_but_never_echoed(self) -> None:
        rpc = FakeRpc(_account(_mint_data()))

        state = read_mint(MINT, rpc_url="https://rpc.example/?api-key=secret", transport=rpc)

        self.assertEqual(rpc.requests[0].url, "https://rpc.example/?api-key=secret")
        self.assertNotIn("secret", state.model_dump_json())

    def test_a_missing_account_is_null_with_a_reason(self) -> None:
        rpc = FakeRpc({"context": {"slot": SLOT}, "value": None})

        state = read_mint(MINT, transport=rpc)

        self.assertFalse(state.readable)
        self.assertEqual(state.reason_code, "missing_account")
        self.assertEqual(state.slot, SLOT)
        for field in ("program", "decimals", "supply", "mint_authority", "freeze_authority"):
            self.assertIsNone(getattr(state, field), field)
        for field in ("mint_authority_active", "freeze_authority_active", "initialized"):
            self.assertIsNone(getattr(state, field), field)

    def test_an_account_owned_by_something_else_is_not_read_as_a_mint(self) -> None:
        state = read_mint(MINT, transport=FakeRpc(_account(_mint_data(), owner=SYSTEM)))

        self.assertFalse(state.readable)
        self.assertEqual(state.reason_code, "bad_account_data")
        self.assertIn(SYSTEM, state.reason or "")
        self.assertIsNone(state.decimals)

    def test_data_that_is_not_a_mint_is_refused(self) -> None:
        state = read_mint(MINT, transport=FakeRpc(_account(b"\x00" * 40)))

        self.assertFalse(state.readable)
        self.assertEqual(state.reason_code, "bad_account_data")
        self.assertIn("40 bytes", state.reason or "")

    def test_data_that_is_not_base64_is_refused(self) -> None:
        rpc = FakeRpc({"context": {"slot": SLOT}, "value": {"data": ["not base64!!", "base64"], "owner": TOKEN}})

        state = read_mint(MINT, transport=rpc)

        self.assertFalse(state.readable)
        self.assertEqual(state.reason_code, "bad_account_data")

    def test_an_rpc_error_envelope_keeps_its_message(self) -> None:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "Invalid param"}})

        state = read_mint(MINT, transport=FakeRpc(body=body))

        self.assertFalse(state.readable)
        self.assertEqual(state.reason_code, "rpc_error")
        self.assertIn("Invalid param", state.reason or "")

    def test_a_refused_http_status_is_reported_not_parsed(self) -> None:
        state = read_mint(MINT, transport=FakeRpc(body="nope", status=429))

        self.assertFalse(state.readable)
        self.assertEqual(state.reason_code, "rpc_error")
        self.assertIn("429", state.reason or "")

    def test_a_body_that_is_not_json_is_reported(self) -> None:
        state = read_mint(MINT, transport=FakeRpc(body="<html>maintenance</html>"))

        self.assertFalse(state.readable)
        self.assertEqual(state.reason_code, "rpc_error")
        self.assertIn("json", state.reason or "")

    def test_an_unreachable_node_is_reported_not_raised(self) -> None:
        rpc = FakeRpc()
        rpc.failure = error.URLError("name or service not known")

        state = read_mint(MINT, transport=rpc)

        self.assertFalse(state.readable)
        self.assertEqual(state.reason_code, "rpc_unreachable")
        self.assertIn("name or service not known", state.reason or "")

    def test_a_bad_address_never_reaches_the_node(self) -> None:
        rpc = FakeRpc(_account(_mint_data()))

        state = read_mint("not-a-mint", transport=rpc)

        self.assertFalse(state.readable)
        self.assertEqual(state.reason_code, "bad_address")
        self.assertEqual(rpc.requests, [])
