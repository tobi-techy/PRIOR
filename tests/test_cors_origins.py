"""CORS: PRIOR_CONSOLE_ORIGIN is a comma-separated list of console origins."""

from __future__ import annotations

import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from starlette.middleware.cors import CORSMiddleware
from starlette.testclient import TestClient

from prior.api.app import DEFAULT_CONSOLE_ORIGIN, create_app
from prior.store.sqlite import Store

LOCAL = "http://localhost:3000"
CONSOLE = "https://app.prior.dev"
WORKER_CONSOLE = "https://prior-console.omotadetobiloba.workers.dev"


def _cors_layer(app: FastAPI) -> CORSMiddleware:
    layer = app.build_middleware_stack()
    while not isinstance(layer, CORSMiddleware):
        layer = getattr(layer, "app", None)
        if layer is None:
            raise AssertionError("the app has no CORSMiddleware")
    return layer


class ConsoleOriginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "prior.db")
        self.addCleanup(self.store.close)

    def _app(self, value: str | None) -> FastAPI:
        environ = {name: item for name, item in os.environ.items() if name != "PRIOR_CONSOLE_ORIGIN"}
        if value is not None:
            environ["PRIOR_CONSOLE_ORIGIN"] = value
        with patch.dict(os.environ, environ, clear=True):
            return create_app(self.store)

    def test_comma_separated_origins_are_trimmed_and_blanks_dropped(self) -> None:
        app = self._app(f"  {LOCAL} ,{CONSOLE}  ,, ")
        origins = _cors_layer(app).allow_origins
        self.assertEqual(list(origins), [LOCAL, CONSOLE])

        client = TestClient(app)
        allowed = client.options(
            "/health",
            headers={"Origin": CONSOLE, "Access-Control-Request-Method": "GET"},
        )
        self.assertEqual(allowed.headers["access-control-allow-origin"], CONSOLE)
        rejected = client.options(
            "/health",
            headers={"Origin": "https://elsewhere.example", "Access-Control-Request-Method": "GET"},
        )
        self.assertNotIn("access-control-allow-origin", rejected.headers)

    def test_unset_variable_falls_back_to_the_documented_local_origin(self) -> None:
        app = self._app(None)
        origins = list(_cors_layer(app).allow_origins)
        self.assertEqual(origins, [DEFAULT_CONSOLE_ORIGIN])
        self.assertEqual(origins, [LOCAL])

    def test_trailing_slash_on_a_configured_origin_is_dropped(self) -> None:
        app = self._app(f"{LOCAL}/, {CONSOLE}/")
        origins = list(_cors_layer(app).allow_origins)
        self.assertEqual(origins, [LOCAL, CONSOLE])

        allowed = TestClient(app).get("/health", headers={"Origin": CONSOLE})
        self.assertEqual(allowed.headers["access-control-allow-origin"], CONSOLE)

    def test_the_deployed_console_origin_passes_preflight(self) -> None:
        app = self._app(f"{LOCAL},{WORKER_CONSOLE}")
        client = TestClient(app)
        allowed = client.options(
            "/v1/overview",
            headers={
                "Origin": WORKER_CONSOLE,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        self.assertEqual(allowed.headers["access-control-allow-origin"], WORKER_CONSOLE)
        self.assertIn("authorization", allowed.headers["access-control-allow-headers"].lower())
        self.assertIn("GET", allowed.headers["access-control-allow-methods"])


class FlyConfigTests(unittest.TestCase):
    """ship the console origin in fly.toml: a secret left behind is a console that cannot call the API."""

    def test_fly_toml_lists_the_deployed_console_origin_and_localhost(self) -> None:
        config = tomllib.loads((Path(__file__).resolve().parent.parent / "fly.toml").read_text())
        origins = [item.strip() for item in config["env"]["PRIOR_CONSOLE_ORIGIN"].split(",")]
        self.assertEqual(origins, [LOCAL, WORKER_CONSOLE])
