"""The demo agent and its guest sandboxes."""

from __future__ import annotations

from prior.demo.sandbox import GUEST_PREFIX, SANDBOX_TTL_SECONDS, CloneReport, Sandbox, clone_agent, open_sandbox, reap
from prior.demo.seed import DEMO_AGENT, DEMO_RULES, SeedReport, seed

__all__ = [
    "DEMO_AGENT",
    "DEMO_RULES",
    "GUEST_PREFIX",
    "SANDBOX_TTL_SECONDS",
    "CloneReport",
    "Sandbox",
    "SeedReport",
    "clone_agent",
    "open_sandbox",
    "reap",
    "seed",
]
