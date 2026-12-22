"""API keys carry who created them and when they last called; the list never carries a token."""

from __future__ import annotations

import io
import json
import socket
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib import error, request

import uvicorn
from pydantic import BaseModel, ConfigDict

from prior.api.app import create_app
from prior.cli.main import main
from prior.core.models import ApiKey, KeyCreator
from prior.core.time import format_utc
from prior.store.sqlite import Store
from tests.prior_factory import AGENT, utc

NOW = utc(2026, 12, 20, 9)
SCOPES = ("record", "read", "admin")


class _OldKey(BaseModel):
    """The key row as the previous binary knew it: no creator, no last use."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    prefix: str
    env: str
    scopes: tuple[str, ...]
    agent_id: str
    created_at: str
    known_at: str
    revoked_at: str | None = None
    synthetic: bool


def _serve(store: Store) -> str:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    config = uvicorn.Config(create_app(store), host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}"


def _call(
    base: str, path: str, *, token: str, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    data = None if body is None else json.dumps(body).encode()
    req = request.Request(base + path, data=data, method="GET" if body is None else "POST")
    req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with request.urlopen(req, timeout=15) as response:
            return response.status, json.loads(response.read() or b"null")
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


class KeysCreatedByTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)
        self.key, self.secret = self.store.issue_key(
            name="console e2e admin",
            env="test",
            scopes=SCOPES,
            agent_id=AGENT,
            synthetic=True,
            now=NOW - timedelta(days=30),
        )
        self.base = _serve(self.store)

    def rows(self, query: str = "", *, as_of: datetime | None = None) -> dict[str, Any]:
        cutoff = format_utc(as_of or NOW)
        status, body = _call(self.base, f"/keys?as_of={cutoff}{query}", token=self.secret)
        self.assertEqual(status, 200, body)
        return body

    def row(self, key_id: str, *, as_of: datetime | None = None) -> dict[str, Any]:
        for item in self.rows(as_of=as_of)["items"]:
            if item["id"] == key_id:
                return item
        raise AssertionError(f"no key {key_id} in the list")

    def test_created_by_records_issuing_key(self) -> None:
        status, created = _call(
            self.base,
            f"/keys?as_of={format_utc(NOW)}",
            token=self.secret,
            body={"name": "console second", "scopes": ["read"]},
        )
        self.assertEqual(status, 201, created)
        self.assertEqual(created["created_by"], {"key_id": self.key.id, "name": "console e2e admin"})

        # The API stamps known_at with wall-clock now, which is already past the
        # fixed NOW fixture cutoff, so list at the real current time instead.
        listed = self.row(created["id"], as_of=datetime.now(timezone.utc))
        self.assertEqual(listed["created_by"], {"key_id": self.key.id, "name": "console e2e admin"})

    def test_cli_created_key_has_cli_true(self) -> None:
        db = str(Path(self.dir.name) / "cli.db")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(
                [
                    "keys",
                    "create",
                    "--db",
                    db,
                    "--agent",
                    AGENT,
                    "--name",
                    "laptop",
                    "--scopes",
                    "read",
                ]
            )
        self.assertEqual(code, 0, err.getvalue())

        cli_store = Store(db)
        self.addCleanup(cli_store.close)
        rows = cli_store.list_keys(datetime.now(timezone.utc))
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0].created_by)
        self.assertEqual(rows[0].created_by.model_dump(mode="json", exclude_none=True), {"cli": True})

    def test_last_used_at_is_latest_call(self) -> None:
        watched, _ = self.store.issue_key(
            name="watched",
            env="test",
            scopes=("read",),
            agent_id=AGENT,
            synthetic=True,
            now=NOW - timedelta(days=2),
        )
        idle, _ = self.store.issue_key(
            name="idle",
            env="test",
            scopes=("read",),
            agent_id=AGENT,
            synthetic=True,
            now=NOW - timedelta(days=2),
        )
        first = NOW - timedelta(hours=6)
        last = NOW - timedelta(minutes=5)
        for stamp in (first, last, last - timedelta(hours=1)):
            self.store.record_api_call(
                key_id=watched.id,
                agent_id=AGENT,
                method="GET",
                path="/v1/cases",
                status=200,
                now=stamp,
            )
        # A call after the cutoff must not move the timestamp.
        self.store.record_api_call(
            key_id=watched.id,
            agent_id=AGENT,
            method="GET",
            path="/v1/cases",
            status=200,
            now=NOW + timedelta(hours=1),
        )

        rows = {item["id"]: item for item in self.rows()["items"]}
        self.assertEqual(rows[watched.id]["last_used_at"], "2026-12-20T08:55:00Z")
        self.assertIsNone(rows[idle.id]["last_used_at"])

    def test_keys_never_include_token(self) -> None:
        body = self.rows()
        self.assertTrue(body["items"])
        for item in body["items"]:
            self.assertNotIn("token", item)
            self.assertNotIn("token_hash", item)
            self.assertNotIn("secret", item)
        self.assertNotIn(self.secret, json.dumps(body))

    def test_stored_key_without_creator_keeps_the_old_payload(self) -> None:
        payload = self.store._conn.execute(
            "SELECT payload FROM api_keys WHERE id = ?", (self.key.id,)
        ).fetchone()["payload"]
        stored = json.loads(payload)
        self.assertNotIn("created_by", stored)
        self.assertNotIn("last_used_at", stored)
        _OldKey.model_validate(stored)

    def test_stored_key_with_creator_round_trips(self) -> None:
        key, _ = self.store.issue_key(
            name="child",
            env="test",
            scopes=("read",),
            agent_id=AGENT,
            synthetic=True,
            now=NOW - timedelta(hours=1),
            created_by=KeyCreator(key_id=self.key.id, name=self.key.name),
        )
        payload = self.store._conn.execute(
            "SELECT payload FROM api_keys WHERE id = ?", (key.id,)
        ).fetchone()["payload"]
        stored = json.loads(payload)
        self.assertEqual(stored["created_by"], {"key_id": self.key.id, "name": "console e2e admin"})
        self.assertNotIn("cli", stored["created_by"])
        self.assertNotIn("last_used_at", stored)
        restored = ApiKey.model_validate(stored)
        self.assertEqual(restored.created_by, key.created_by)
