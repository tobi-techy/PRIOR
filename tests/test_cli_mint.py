"""`prior mint`: one Solana mint account, printed as it was read.

The read itself is covered in tests/test_solana_mint.py; here the command's exit code and the
shape of what it prints.
"""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from prior.cli.main import main
from prior.adapters.solana.mint import MintState

MINT = "So11111111111111111111111111111111111111112"

READ = MintState(
    mint=MINT,
    readable=True,
    program="spl_token",
    decimals=9,
    supply=0,
    mint_authority=None,
    freeze_authority=None,
    mint_authority_active=False,
    freeze_authority_active=False,
    initialized=True,
    slot=481_657_127,
    read_at="2026-12-15T03:24:22.973230Z",
    source="solana_rpc",
    reason_code=None,
    reason=None,
)

UNREADABLE = READ.model_copy(
    update={
        "readable": False,
        "program": None,
        "decimals": None,
        "supply": None,
        "mint_authority_active": None,
        "freeze_authority_active": None,
        "initialized": None,
        "slot": None,
        "reason_code": "missing_account",
        "reason": "no account at this address",
    }
)


def _run(*args: str, state: MintState) -> tuple[int, list[str], str]:
    out, err = io.StringIO(), io.StringIO()
    with mock.patch("prior.cli.main.read_mint", return_value=state) as patched:
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["mint", *args])
    return code, out.getvalue().splitlines(), err.getvalue(), patched


class MintCommandTest(unittest.TestCase):
    def test_a_revoked_authority_prints_as_revoked(self) -> None:
        code, lines, _, patched = _run(MINT, state=READ)

        self.assertEqual(code, 0)
        self.assertEqual(patched.call_args.args, (MINT,))
        printed = {line.split("\t")[0]: line.split("\t")[1] for line in lines}
        self.assertEqual(printed["readable"], "true")
        self.assertEqual(printed["decimals"], "9")
        self.assertEqual(printed["mint_authority"], "revoked")
        self.assertEqual(printed["program"], "spl_token")
        self.assertEqual(printed["slot"], "481657127")

    def test_an_unreadable_mint_exits_non_zero_and_prints_its_reason(self) -> None:
        code, lines, _, _ = _run(MINT, state=UNREADABLE)

        self.assertEqual(code, 1)
        self.assertTrue(any(line.startswith("reason\tmissing_account\t") for line in lines), lines)
        printed = {line.split("\t")[0]: line.split("\t")[1] for line in lines if "\t" in line}
        self.assertEqual(printed["mint_authority"], "-")

    def test_json_prints_the_read_model(self) -> None:
        code, lines, _, _ = _run(MINT, "--json", state=READ)

        self.assertEqual(code, 0)
        printed = json.loads("\n".join(lines))
        self.assertEqual(printed["mint"], MINT)
        self.assertEqual(printed["source"], "solana_rpc")
        self.assertIs(printed["freeze_authority_active"], False)

    def test_the_rpc_url_comes_from_the_environment(self) -> None:
        out = io.StringIO()
        with mock.patch("prior.cli.main.read_mint", return_value=READ) as patched:
            with mock.patch.dict("os.environ", {"SOLANA_RPC_URL": "https://rpc.example/abc"}):
                with redirect_stdout(out):
                    main(["mint", MINT])
        self.assertEqual(patched.call_args.kwargs["rpc_url"], "https://rpc.example/abc")
