"""The chain behind a case: a fresh mint read beside the authority facts the case recorded.

The read is now, so a disagreement is a reason to look rather than proof of a bad record. A
side that is missing stays `null` and the comparison says `None`, never `False`.
"""

from __future__ import annotations

import time
import tempfile
import unittest
from datetime import timedelta

from prior.adapters.solana.mint import RpcResponse
from prior.api.routes.common import Context
from prior.api.routes.solana import case_onchain, mint_onchain, use_transport
from prior.core.errors import PriorError
from prior.core.models import Instrument
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, case, utc

NOW = utc(2026, 12, 1, 12)
MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SLOT = 297_412_388
COINGECKO = "coingecko_onchain"

# read_mint is exercised on its own in tests/test_solana_mint.py; these answer the two shapes
# the handler cares about, a mint that reads and one that does not.
READ = {
    "mint": MINT,
    "readable": True,
    "program": "spl_token",
    "decimals": 6,
    "supply": 12_345_678_901,
    "mint_authority": "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM",
    "freeze_authority": None,
    "mint_authority_active": True,
    "freeze_authority_active": False,
    "initialized": True,
    "slot": SLOT,
    "read_at": "2026-12-01T12:00:05.000000Z",
    "source": "solana_rpc",
    "reason_code": None,
    "reason": None,
}

UNREADABLE = dict(
    READ,
    readable=False,
    program=None,
    decimals=None,
    supply=None,
    mint_authority=None,
    freeze_authority=None,
    mint_authority_active=None,
    freeze_authority_active=None,
    initialized=None,
    slot=None,
    reason_code="missing_account",
    reason="no account at this address",
)


def _context(store: Store, *, agent_id: str = AGENT) -> Context:
    key, _ = store.issue_key(
        name="solana",
        env="test",
        scopes=("read", "record"),
        agent_id=agent_id,
        synthetic=True,
        now=NOW,
    )
    return Context(store=store, key=key, body={}, query={}, started=time.perf_counter())


def _mint_case(store: Store, case_id: str = "case_chain", facts: dict | None = None) -> Context:
    recorded = case(case_id, NOW, facts=facts or {}).model_copy(
        update={"instrument": Instrument(mint=MINT, symbol="USDC", venue="jupiter", chain="solana")}
    )
    store.record_case(recorded)
    return _context(store)


class MintOnchainTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))
        self.addCleanup(self.store.close)
        self.addCleanup(use_transport, None)

    def _stub(self, payload: dict) -> list[str]:
        seen: list[str] = []

        def transport(rpc):
            seen.append(rpc.url)
            return RpcResponse(status=200, body=_envelope(payload))

        use_transport(transport)
        return seen

    def test_a_mint_reads_straight_from_the_chain(self) -> None:
        self._stub(READ)

        body = mint_onchain(_context(self.store), MINT).body

        report = _load(body)
        self.assertTrue(report["readable"])
        self.assertEqual(report["mint"], MINT)
        self.assertEqual(report["source"], "solana_rpc")
        self.assertEqual(report["slot"], SLOT)

    def test_a_mint_that_cannot_be_read_says_why_and_holds_no_value(self) -> None:
        self._stub(UNREADABLE)

        report = _load(mint_onchain(_context(self.store), MINT).body)

        self.assertFalse(report["readable"])
        self.assertEqual(report["reason_code"], "missing_account")
        self.assertIsNone(report["decimals"])
        self.assertIsNone(report["mint_authority_active"])


class CaseOnchainTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))
        self.addCleanup(self.store.close)
        self.addCleanup(use_transport, None)

    def _stub(self, payload: dict) -> None:
        def transport(rpc):
            return RpcResponse(status=200, body=_envelope(payload))

        use_transport(transport)

    def _facts(self, *, mint_authority_active: bool, freeze_authority_active: bool | None) -> dict:
        facts = {
            "mint_authority_active": mint_authority_active,
            "mint_authority_active_at": "2026-12-01T11:59:59Z",
            "price_usd": 1.0,
            "price_usd_source": COINGECKO,
        }
        if freeze_authority_active is not None:
            facts["freeze_authority_active"] = freeze_authority_active
            facts["freeze_authority_active_at"] = "2026-12-01T11:59:59Z"
        return facts

    def test_the_fresh_read_sits_beside_what_the_case_recorded(self) -> None:
        self._stub(READ)
        ctx = _mint_case(self.store, facts=self._facts(mint_authority_active=True, freeze_authority_active=False))

        report = _load(case_onchain(ctx, "case_chain").body)

        self.assertEqual(report["case_id"], "case_chain")
        self.assertEqual(report["mint"], MINT)
        self.assertEqual(report["symbol"], "USDC")
        self.assertEqual(report["timing"], "read now, not at decision time")
        self.assertIs(report["recorded_agrees"], True)
        rows = {row["key"]: row for row in report["recorded"]}
        self.assertIs(rows["mint_authority_active"]["recorded"], True)
        self.assertIs(rows["mint_authority_active"]["onchain"], True)
        self.assertIs(rows["mint_authority_active"]["agrees"], True)
        self.assertEqual(rows["mint_authority_active"]["known_at"], "2026-12-01T11:59:59Z")
        self.assertEqual(rows["mint_authority_active"]["label"], "Mint authority active")
        self.assertIs(rows["freeze_authority_active"]["agrees"], True)
        self.assertEqual(report["onchain"]["source"], "solana_rpc")

    def test_a_chain_that_changed_since_the_decision_is_shown_as_a_disagreement(self) -> None:
        self._stub(READ)
        ctx = _mint_case(self.store, facts=self._facts(mint_authority_active=False, freeze_authority_active=False))

        report = _load(case_onchain(ctx, "case_chain").body)

        rows = {row["key"]: row for row in report["recorded"]}
        self.assertIs(rows["mint_authority_active"]["recorded"], False)
        self.assertIs(rows["mint_authority_active"]["onchain"], True)
        self.assertIs(rows["mint_authority_active"]["agrees"], False)
        self.assertIs(report["recorded_agrees"], False)

    def test_a_fact_the_case_never_recorded_is_not_compared(self) -> None:
        self._stub(READ)
        ctx = _mint_case(self.store, facts=self._facts(mint_authority_active=True, freeze_authority_active=None))

        report = _load(case_onchain(ctx, "case_chain").body)

        rows = {row["key"]: row for row in report["recorded"]}
        self.assertIsNone(rows["freeze_authority_active"]["recorded"])
        self.assertIs(rows["freeze_authority_active"]["onchain"], False)
        self.assertIsNone(rows["freeze_authority_active"]["agrees"])
        self.assertIsNone(report["recorded_agrees"])

    def test_a_chain_that_cannot_be_read_compares_nothing(self) -> None:
        self._stub(UNREADABLE)
        ctx = _mint_case(self.store, facts=self._facts(mint_authority_active=True, freeze_authority_active=False))

        report = _load(case_onchain(ctx, "case_chain").body)

        self.assertEqual(report["onchain"]["reason_code"], "missing_account")
        self.assertIsNone(report["onchain"]["mint_authority_active"])
        self.assertIsNone(report["recorded_agrees"])
        self.assertIs(report["recorded"][0]["recorded"], True)

    def test_another_agents_case_is_not_found(self) -> None:
        self._stub(READ)
        _mint_case(self.store, facts=self._facts(mint_authority_active=True, freeze_authority_active=False))

        other = _context(self.store, agent_id="ag_someone_else")
        with self.assertRaises(PriorError) as caught:
            case_onchain(other, "case_chain")
        self.assertEqual(caught.exception.type, "not_found")

    def test_a_case_that_does_not_exist_is_not_found(self) -> None:
        self._stub(READ)

        with self.assertRaises(PriorError):
            case_onchain(_context(self.store), "case_missing")


def _envelope(result: dict) -> str:
    import json

    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"context": {"slot": SLOT}, "value": _value(result)}})


def _value(result: dict) -> dict:
    import base64

    from prior.adapters.solana.mint import decode_pubkey

    def option(pubkey: str | None) -> bytes:
        if pubkey is None:
            return (0).to_bytes(4, "little") + bytes(32)
        return (1).to_bytes(4, "little") + decode_pubkey(pubkey)

    if not result["readable"]:
        return None
    data = b"".join(
        (
            option(result["mint_authority"]),
            result["supply"].to_bytes(8, "little"),
            bytes([result["decimals"]]),
            bytes([1]),
            option(result["freeze_authority"]),
        )
    )
    return {
        "data": [base64.b64encode(data).decode(), "base64"],
        "executable": False,
        "lamports": 1_461_600,
        "owner": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
        "rentEpoch": 0,
        "space": len(data),
    }


def _load(body: bytes) -> dict:
    import json

    return json.loads(body)


class NoFactsTest(unittest.TestCase):
    """A case recorded before authorities were read still answers, with nothing to compare."""

    def setUp(self) -> None:
        self.store = Store(tempfile.mktemp(suffix=".db"))
        self.addCleanup(self.store.close)
        self.addCleanup(use_transport, None)

    def test_a_case_with_no_authority_facts_reads_the_chain_only(self) -> None:
        use_transport(lambda rpc: RpcResponse(status=200, body=_envelope(READ)))
        ctx = _mint_case(self.store)

        report = _load(case_onchain(ctx, "case_chain").body)

        self.assertIsNone(report["recorded_agrees"])
        self.assertEqual([row["agrees"] for row in report["recorded"]], [None, None])
        self.assertTrue(report["onchain"]["readable"])
