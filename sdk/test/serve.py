"""Test harness for the TypeScript client. Not part of the Prior Python package.

Starts the FastAPI app from this repo on a free port and prints one JSON line:
{"baseUrl", "apiKey", "agentId", "keyId"}. Stays up until stdin closes.
"""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from prior.api.app import create_app
from prior.store.sqlite import Store
from tests.prior_factory import case, rule

import uvicorn


def main() -> None:
    directory = tempfile.mkdtemp(prefix="prior-ts-")
    path = Path(directory) / "prior.db"
    store = Store(path)
    now = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
    key, secret = store.issue_key(
        name="ts-sdk",
        env="test",
        scopes=("record", "recall", "read", "admin"),
        agent_id="ag_ts_fixture",
        synthetic=True,
        now=now,
    )
    store.record_case(case("case_ts_evidence", now).model_copy(update={"agent_id": "ag_ts_fixture"}))
    store.record_rule(
        rule("rv_ts_proposed", now, ("case_ts_evidence",)).model_copy(
            update={
                "rule_id": "rv_ts_proposed",
                "agent_id": "ag_ts_fixture",
                "status": "proposed",
                "text": "Synthetic proposed rule for the client test.",
            }
        )
    )
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    config = uvicorn.Config(create_app(store), host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started:
        if time.time() > deadline:
            print("server did not start", file=sys.stderr)
            sys.exit(1)
        time.sleep(0.05)
    sys.stdout.write(
        json.dumps(
            {
                "baseUrl": f"http://127.0.0.1:{port}",
                "apiKey": secret,
                "agentId": "ag_ts_fixture",
                "keyId": key.id,
            }
        )
        + "\n"
    )
    sys.stdout.flush()
    try:
        sys.stdin.read()
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
