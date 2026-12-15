"""Build `docs/openapi.json`, the specification the docs site renders as the REST reference.

The paths, methods and scopes come from `prior/api/routes/*.ROUTES`, so the reference cannot
list a route the server does not serve. The words come from `scripts/docs/openapi_meta.py`, and
the examples come from `scripts/docs/examples.json`, which is captured from a real run against
the demo store. `--check` exits non zero when the committed file is behind the code, and the
test in `tests/api/test_openapi_docs.py` runs that on every CI pass.

    python -m scripts.docs.export_openapi          # write docs/openapi.json
    python -m scripts.docs.export_openapi --check   # fail when it is out of date

To refresh the examples, point the API at a seeded demo store and capture the routes again:

    python -m scripts.demo.e2e --db /tmp/docs.db --promote
    python -m prior.cli keys create --db /tmp/docs.db --agent ag_demo \\
        --name docs --scopes record,recall,read,admin
    python -m prior.api --db /tmp/docs.db --port 8123
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from scripts.docs.openapi_meta import BODIES, OPERATIONS, PARAMS, SCOPE_NOTE, TAGS

ROOT = Path(__file__).resolve().parents[2]
TARGET = ROOT / "docs" / "openapi.json"
EXAMPLES = Path(__file__).resolve().parent / "examples.json"

SERVERS = [
    {"url": "https://prior-api.fly.dev", "description": "Hosted API. Every route above takes a `/v1` prefix."},
    {"url": "http://127.0.0.1:8000", "description": "A server you run yourself: `python -m prior.api`."},
]

ERRORS: dict[str, dict[str, Any]] = {
    "400": ("invalid_request", "A field the route needs is missing or malformed, or a cursor is not in the list."),
    "401": ("unauthorized", "No key, or a key that is revoked or expired."),
    "403": ("forbidden_scope", "The key does not hold the scope this route needs."),
    "404": ("not_found", "No such case, rule, eval or route for this agent."),
    "409": ("conflict", "The row is in a state this call cannot move it from, or an `Idempotency-Key` was reused with a different body."),
    "422": ("invalid_signature", "A signature or horizon that is not shaped the way the store records it, or a secret field inside a snapshot."),
    "429": ("rate_limited", "Too many calls: past the per minute budget, or past 20 keys issued in an hour."),
    "503": ("unavailable", "The store or a source the read depends on is unavailable."),
}

STATUS_LABEL = {"200": "OK", "201": "Created", "202": "Accepted"}

ERROR_SCHEMA = {
    "type": "object",
    "properties": {
        "error": {
            "type": "object",
            "properties": {
                "type": {"type": "string"},
                "message": {"type": "string"},
                "field": {"type": "string"},
                "code": {"type": "string"},
            },
            "required": ["type", "message"],
        }
    },
    "required": ["error"],
}

REDACTED = "pr_test_REDACTED"
KEY_TOKEN = re.compile(r"pr_(test|live|svc)_[A-Za-z0-9_-]{16,}")


def key_shaped(value: Any, field: str = "") -> list[str]:
    """The paths of any string in `value` that looks like a live key rather than its prefix."""
    if isinstance(value, dict):
        found: list[str] = []
        for key, item in value.items():
            found.extend(key_shaped(item, key))
        return found
    if isinstance(value, list):
        found = []
        for item in value:
            found.extend(key_shaped(item, field))
        return found
    if isinstance(value, str) and value != REDACTED and field != "prefix" and KEY_TOKEN.search(value):
        return [f"{field or 'value'}: {value[:16]}..."]
    return []


def route_table() -> dict[tuple[str, str], dict[str, str]]:
    """Every route the server serves, under its `/v1` path, with its scope and handler name."""
    from prior.api.routes import (
        adapters,
        cases,
        checkbacks,
        distill,
        evals,
        health,
        keys,
        memory,
        overview,
        provision,
        recall,
        rules,
        solana,
        subjects,
        usage,
        whoami,
    )

    table: dict[tuple[str, str], dict[str, str]] = {}
    for module in (
        adapters,
        cases,
        checkbacks,
        distill,
        evals,
        health,
        keys,
        memory,
        overview,
        provision,
        recall,
        rules,
        solana,
        subjects,
        usage,
        whoami,
    ):
        for path, method, scope, handler in module.ROUTES:
            table[(method.upper(), f"/v1{path}")] = {"scope": scope, "handler": handler}
    return table


def app_paths() -> dict[str, dict[str, Any]]:
    """The paths FastAPI itself declares, which is what the server actually answers."""
    import os
    import tempfile

    from prior.api.app import create_app
    from prior.store.sqlite import Store

    with tempfile.TemporaryDirectory(prefix="prior-openapi-") as directory:
        store = Store(os.path.join(directory, "openapi.db"))
        try:
            spec = create_app(store).openapi()
        finally:
            store.close()
    return {
        path: entry
        for path, entry in spec["paths"].items()
        if path.startswith("/v1/") and not path.endswith("/")
    }


def schema_for(value: Any, depth: int = 0) -> dict[str, Any]:
    """A shape inferred from a captured value: enough for the docs to tree and label it."""
    if depth >= 4:
        return {}
    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, (int, float)):
        return {"type": "number"}
    if isinstance(value, str):
        return {"type": "string"}
    if value is None:
        return {}
    if isinstance(value, list):
        item = schema_for(value[0], depth + 1) if value else {}
        return {"type": "array", "items": item}
    if isinstance(value, dict):
        return {
            "type": "object",
            "properties": {key: schema_for(item, depth + 1) for key, item in value.items()},
        }
    return {}


def sample(value: Any, keep: int = 3) -> Any:
    """The captured value with long lists cut to a readable few, for the example a reader sees."""
    if isinstance(value, list):
        return [sample(item, keep) for item in value[:keep]]
    if isinstance(value, dict):
        return {key: sample(item, keep) for key, item in value.items()}
    return value


def parameters(names: list[str], path: str) -> list[dict[str, Any]]:
    params: list[dict[str, Any]] = []
    for token in re.findall(r"{(\w+)}", path):
        named = f"{token}_path" if f"{token}_path" in PARAMS else token
        spec = PARAMS.get(named, {"type": "string", "description": "The path segment."})
        params.append(
            {
                "name": token,
                "in": "path",
                "required": True,
                "schema": {key: value for key, value in spec.items() if key in {"type", "enum"}},
                "description": spec.get("description", ""),
            }
        )
    for name in names:
        if name.endswith("_path") or name in {token for token in re.findall(r"{(\w+)}", path)}:
            continue
        spec = PARAMS[name]
        params.append(
            {
                "name": name,
                "in": "query",
                "required": False,
                "schema": {key: value for key, value in spec.items() if key in {"type", "enum"}},
                "description": spec.get("description", ""),
            }
        )
    return params


def request_body(meta: dict[str, Any], examples: dict[str, Any]) -> dict[str, Any]:
    body = BODIES[meta["body"]]
    captured = sample(examples.get(meta.get("request_example", ""), {}).get("request"))
    content: dict[str, Any] = {"schema": schema_for(captured) if captured is not None else {"type": "object"}}
    if captured is not None:
        content["example"] = captured
    return {
        "required": meta["body"] != "empty",
        "description": f"{body['summary']}. {body['description']}",
        "content": {"application/json": content},
    }


def response_for(
    status: str,
    description: str,
    body: Any = None,
) -> dict[str, Any]:
    content: dict[str, Any] = {"schema": schema_for(body) if body is not None else {"type": "object"}}
    if body is not None:
        content["example"] = body
    return {"description": description, "content": {"application/json": content}}


def build() -> dict[str, Any]:
    examples: dict[str, Any] = json.loads(EXAMPLES.read_text())
    for label, entry in examples.items():
        leaked = key_shaped(entry)
        if leaked:
            raise SystemExit(f"{label} in {EXAMPLES.name} still carries what looks like a key ({', '.join(leaked)})")

    served = app_paths()
    table = route_table()

    missing = sorted(set(table) - set(OPERATIONS))
    if missing:
        raise SystemExit("no docs metadata for: " + ", ".join(f"{m} {p}" for m, p in missing))
    extra = sorted(set(OPERATIONS) - set(table))
    if extra:
        raise SystemExit("docs metadata for routes that no longer exist: " + ", ".join(f"{m} {p}" for m, p in extra))

    paths: dict[str, Any] = {}
    for (method, path), meta in sorted(OPERATIONS.items(), key=lambda item: (TAGS_ORDER(item[1]["tag"]), item[0][1], item[0][0])):
        route = table[(method, path)]
        if path not in served or method.lower() not in served[path]:
            raise SystemExit(f"FastAPI does not serve {method} {path}")

        scope = route["scope"]
        description = meta["description"]
        if scope != "public":
            description = f"{description}\n\n{SCOPE_NOTE[scope]}"

        status = str(meta.get("status", 200))
        example = sample(examples.get(meta.get("example", "")))
        responses: dict[str, Any] = {
            status: response_for(
                status,
                meta.get("response_description", STATUS_LABEL.get(status, "OK")),
                example["body"] if example else None,
            )
        }
        if meta.get("alt_status"):
            responses[str(meta["alt_status"])] = {
                "description": "Still working on it. Poll until the ready status comes back.",
                "content": {"application/json": {"schema": {"type": "object"}}},
            }
        if scope != "public":
            wanted = ["400", "401", "403", "409", "422", "429", "503"]
            if "{" in path and not path.endswith("/mints/{mint}/onchain"):
                wanted.insert(3, "404")
            for code in sorted(wanted):
                kind, why = ERRORS[code]
                responses[code] = {
                    "description": f"{kind}: {why}",
                    "content": {"application/json": {"schema": ERROR_SCHEMA}},
                }

        operation: dict[str, Any] = {
            "tags": [meta["tag"]],
            "summary": meta["summary"],
            "description": description,
            "operationId": route["handler"].__name__,
            "parameters": parameters(meta.get("params", []), path),
            "responses": responses,
            "x-prior-scope": scope,
        }
        if meta.get("body"):
            operation["requestBody"] = request_body(meta, examples)
        if method == "POST":
            operation["parameters"].append(
                {
                    "name": "Idempotency-Key",
                    "in": "header",
                    "required": False,
                    "schema": {"type": "string"},
                    "description": "Send a value to make a retry safe: the same key with the same body returns the stored response, a different body returns 409. `POST /keys` is never replayed.",
                }
            )
        if scope != "public":
            operation["security"] = [{"bearerAuth": []}]
        paths.setdefault(path, {})[method.lower()] = operation

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Prior API",
            "version": "0.2.0",
            "description": "Memory for trading agents. Record every call, check back on how it went, learn rules, and recall them as of the moment you decide. Every read takes `as_of` and returns only what was knowable then.",
        },
        "servers": SERVERS,
        "tags": [
            {"name": tag["name"], "description": f"{tag['summary']}. {tag['description']}"} for tag in TAGS
        ],
        "security": [{"bearerAuth": []}],
        "components": {
            "securitySchemes": {
                "bearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "Your API key from the console: pick an agent, open **API keys**, then **Create key**. Paste the `pr_test_...` or `pr_live_...` token here and the playground sends it as `Authorization: Bearer <token>`. A test key reads test data and a live key reads live data.",
                }
            },
            "schemas": {
                "Error": ERROR_SCHEMA,
                "Page": {
                    "type": "object",
                    "properties": {
                        "items": {"type": "array", "items": {"type": "object"}},
                        "next_cursor": {"type": ["string", "null"]},
                        "trace_id": {"type": "string"},
                    },
                },
            },
        },
        "paths": paths,
    }


def TAGS_ORDER(tag: str) -> int:
    for index, entry in enumerate(TAGS):
        if entry["name"] == tag:
            return index
    return len(TAGS)


def render(spec: dict[str, Any]) -> str:
    return json.dumps(spec, indent=2, sort_keys=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail when docs/openapi.json is out of date")
    args = parser.parse_args(argv)

    rendered = render(build())
    if args.check:
        current = TARGET.read_text() if TARGET.exists() else ""
        if current != rendered:
            print(f"{TARGET.relative_to(ROOT)} is out of date: run python -m scripts.docs.export_openapi", file=sys.stderr)
            return 1
        print(f"{TARGET.relative_to(ROOT)} matches the code")
        return 0

    TARGET.write_text(rendered)
    print(f"wrote {TARGET.relative_to(ROOT)}: {len(rendered):,} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
