"""The bootstrap keys, from the environment.

`PRIOR_BOOTSTRAP_ADMIN_KEY` seeds the first admin key of an empty store.
`PRIOR_BOOTSTRAP_SERVICE_KEY` seeds the console's service key, which may only provision
accounts, agents and session keys. Both values are hashed by the store and never read back;
seeding is idempotent, so a restart is a no-op.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import datetime, timezone

from prior.core.errors import PriorError
from prior.core.models import ApiKey
from prior.store.sqlite import Store

BOOTSTRAP_ENV = "PRIOR_BOOTSTRAP_ADMIN_KEY"
BOOTSTRAP_NAME = "bootstrap"
BOOTSTRAP_AGENT = "ag_bootstrap"
SERVICE_ENV = "PRIOR_BOOTSTRAP_SERVICE_KEY"
SERVICE_NAME = "service"
SERVICE_SCOPES = ("provision",)
_ENV_FOR_TOKEN = (("pr_live_", "live"), ("pr_test_", "test"))


def bootstrap_admin_key(
    store: Store,
    *,
    environ: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> ApiKey | None:
    """Store the bootstrap token once. Returns the key written, or None when there is nothing to do."""
    source = os.environ if environ is None else environ
    token = (source.get(BOOTSTRAP_ENV) or "").strip()
    if not token or store.key_count() > 0:
        return None
    env = next((name for prefix, name in _ENV_FOR_TOKEN if token.startswith(prefix)), None)
    if env is None:
        raise PriorError(
            "invalid_request",
            f"{BOOTSTRAP_ENV} must hold a pr_live_ or pr_test_ token",
            field=BOOTSTRAP_ENV,
        )
    key, _secret = store.issue_key(
        name=BOOTSTRAP_NAME,
        env=env,
        scopes=("admin",),
        agent_id=BOOTSTRAP_AGENT,
        synthetic=False,
        now=now or datetime.now(timezone.utc),
        secret=token,
        kind="bootstrap",
    )
    return key


def bootstrap_service_key(
    store: Store,
    *,
    environ: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> ApiKey | None:
    """Store the service token once, keyed by its hash. Returns the key written, or None when it is already there."""
    source = os.environ if environ is None else environ
    token = (source.get(SERVICE_ENV) or "").strip()
    if not token:
        return None
    if not token.startswith("pr_svc_"):
        raise PriorError(
            "invalid_request",
            f"{SERVICE_ENV} must hold a pr_svc_ token",
            field=SERVICE_ENV,
        )
    if store.authenticate(token) is not None:
        return None
    key, _secret = store.issue_key(
        name=SERVICE_NAME,
        env="live",
        scopes=SERVICE_SCOPES,
        agent_id=None,
        synthetic=False,
        now=now or datetime.now(timezone.utc),
        secret=token,
        kind="service",
    )
    return key


def open_store(path: str, *, environ: Mapping[str, str] | None = None) -> Store:
    """Open a local store and let the bootstrap key land if the store is empty."""
    store = Store(path)
    try:
        bootstrap_admin_key(store, environ=environ)
        bootstrap_service_key(store, environ=environ)
    except BaseException:
        store.close()
        raise
    return store
