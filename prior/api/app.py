"""FastAPI surface. Every read takes as_of and uses the store's visible_at slice."""

from __future__ import annotations

import asyncio
import os
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from prior.api.ratelimit import Clock, KeyRateLimiter
from prior.api.routes.common import error, handler_executor, include_routes
from prior.core.errors import PriorError
from prior.sdk.errors import PriorValidationError
from prior.mcp.http import mount
from prior.services.bootstrap import bootstrap_admin_key, bootstrap_service_key
from prior.store.sqlite import Store


DEFAULT_CONSOLE_ORIGIN = "http://localhost:3000"


def create_app(store: Store, *, clock: Clock | None = None, prices: Any = None) -> FastAPI:
    """The HTTP surface. `prices` is the candle source a recorded fill is measured against.

    Only a deployment that holds a CoinGecko key passes one; without it a fill is stored and
    reported as pending, and no test or local run reaches the network on its own.
    """
    app = FastAPI(title="Prior", version="0.2.0")
    app.state.store = store
    app.state.prices = prices
    app.state.limiter = KeyRateLimiter(clock)
    bootstrap_admin_key(store)
    bootstrap_service_key(store)

    @app.middleware("http")
    async def errors(request: Request, call_next):
        try:
            return await call_next(request)
        except PriorValidationError as exc:
            # The SDK's timestamp parser raises this, not a core PriorError; without this
            # branch a malformed as_of or decided_at surfaced as a bare 500.
            return error(400, "invalid_request", str(exc))
        except PriorError as exc:
            status = {
                "not_found": 404,
                "conflict": 409,
                "forbidden_scope": 403,
                "unauthorized": 401,
                "rate_limited": 429,
                "unavailable": 503,
                "invalid_signature": 422,
                "invalid_horizon": 422,
            }.get(exc.type, 400)
            if exc.code == "secret_field":
                status = 422
            return error(status, exc.type, str(exc), exc.field, exc.code)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=_console_origins(),
        allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
        expose_headers=["X-Prior-Trace-Id"],
    )

    # Liveness for the load balancer: no store, no handler thread, so a slow write cannot
    # make the machine look dead. `/health` stays the read the console and the smoke use.
    @app.get("/livez")
    async def livez() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    include_routes(app)
    mount(app, store)

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    async def unknown(request: Request, path: str) -> JSONResponse:
        executor = handler_executor(app)

        def work() -> JSONResponse:
            header = request.headers.get("authorization", "")
            key = None
            if header.lower().startswith("bearer "):
                key = store.authenticate(header.split(" ", 1)[1].strip())
            if key is None or key.revoked_at is not None:
                raise PriorError("unauthorized", "missing or revoked key")
            raise PriorError("not_found", "unknown route")

        return await asyncio.get_running_loop().run_in_executor(executor, work)

    return app


def _console_origins() -> list[str]:
    configured = os.environ.get("PRIOR_CONSOLE_ORIGIN") or DEFAULT_CONSOLE_ORIGIN
    origins = [origin.strip().rstrip("/") for origin in configured.split(",") if origin.strip()]
    return origins or [DEFAULT_CONSOLE_ORIGIN]
