"""Datasette plugin (entry point ``cf_access``) that wraps the whole app in the Cloudflare Access gate.

It also sets up logging: ``wxyc-etl``'s ``init_logger`` emits JSON logs and, when ``POSTHOG_ERRORS_API_KEY`` is set,
reports ERROR records to the PostHog Services project under the org error-tracking contract
(WXYC/wiki ``patterns/error-tracking.md``) as service ``catalog-explorer``.
"""

from __future__ import annotations

import functools
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from datasette import hookimpl

from catalog_explorer.access import AccessConfig, AccessGate, AccessVerifier, ASGIApp

log = logging.getLogger(__name__)

SERVICE = "catalog-explorer"
POSTHOG_DAILY_CEILING = 50
"""This service's row in the error-tracking contract's budget table."""


def make_verifier(config: AccessConfig) -> AccessVerifier:
    """Build the verifier for ``config``; a seam so tests can substitute a stub key set."""
    return AccessVerifier(config)


def read_library_version(path: Path) -> str:
    """The served ``library.db`` asset's ``updated_at``, written at build time; ``unknown`` if absent."""
    try:
        return path.read_text().strip() or "unknown"
    except OSError:
        return "unknown"


def _init_logging() -> None:
    try:
        from wxyc_etl.logger import init_logger
    except ImportError:  # pragma: no cover - wxyc-etl is a declared dependency
        logging.basicConfig(level=logging.INFO)
        return
    init_logger(repo=SERVICE, tool=f"{SERVICE} serve", service=SERVICE, posthog_daily_ceiling=POSTHOG_DAILY_CEILING)


@functools.cache
def gate_settings() -> tuple[AccessConfig | None, AccessVerifier | None, str]:
    """Set up logging and read the gate's config once per process.

    Datasette calls ``asgi_wrapper`` more than once per boot; without this, each call re-initialized logging under a
    new run id and reported the same startup error to PostHog again.
    """
    _init_logging()
    config = AccessConfig.from_env(os.environ)
    verifier = make_verifier(config) if config else None
    if verifier is None:
        log.error("Cloudflare Access config is incomplete; refusing every request except GET /healthz")
    version = read_library_version(Path(os.environ.get("LIBRARY_VERSION_FILE", "/app/library.version")))
    return config, verifier, version


@hookimpl
def asgi_wrapper(datasette: Any) -> Callable[[ASGIApp], ASGIApp]:
    """Wrap every Datasette route, including static assets and ``/-/`` pages, in :class:`AccessGate`."""
    config, verifier, version = gate_settings()

    def wrap(app: ASGIApp) -> ASGIApp:
        return AccessGate(app, verifier=verifier, config=config, library_version=version)

    return wrap
