"""The catalog-explorer ASGI app: Datasette over the read-only catalog, wrapped once in the Cloudflare Access gate.

This one object is what every host serves: ``uvicorn catalog_explorer.app:app`` locally, and the Lambda handler on AWS.
There is deliberately no Datasette plugin entry point. Datasette loads every installed entry point, and with an editable
install that would wrap the app in a second gate; wrapping ``ds.app()`` here keeps exactly one.

Logging uses ``wxyc-etl``'s ``init_logger``: JSON logs and, when ``POSTHOG_ERRORS_API_KEY`` is set, ERROR records
reported to the PostHog Services project under the org error-tracking contract (WXYC/wiki
``patterns/error-tracking.md``) as service ``catalog-explorer``, with the scheduled-run shape (a fixed number of events
per execution environment).
"""

from __future__ import annotations

import functools
import json
import logging
import os
from pathlib import Path
from typing import Any

import yaml
from datasette.app import Datasette

from catalog_explorer.access import AccessConfig, AccessGate, AccessVerifier, ASGIApp, Receive, Scope, Send

log = logging.getLogger(__name__)

SERVICE = "catalog-explorer"
POSTHOG_RUN_CEILING = 2
"""ERROR events reported per execution environment: this service's row in the error-tracking budget table."""

SETTINGS: dict[str, Any] = {
    "sql_time_limit_ms": 15000,
    "max_returned_rows": 2000,
    "default_page_size": 100,
    "allow_facet": True,
    "allow_download": False,
    "allow_csv_stream": False,
}
"""Datasette settings that cap what one request can cost. Downloading the whole database and streaming every row as CSV
are off because a Lambda response is capped at 6 MB; the published ``library.db`` asset is the way to get all of it.
The row cap does not bound bytes: a query that aggregates the catalog into one huge value can still exceed 6 MB, and
Lambda then answers 502. That costs the DJ who asked, nobody else, so it is accepted rather than guarded."""


def resolve_root() -> Path:
    """The directory holding ``library.db``, ``library.version`` and ``metadata.yaml``.

    ``CATALOG_EXPLORER_ROOT`` wins, then the Lambda bundle root ``LAMBDA_TASK_ROOT``, then the working directory.
    """
    for name in ("CATALOG_EXPLORER_ROOT", "LAMBDA_TASK_ROOT"):
        if value := os.environ.get(name):
            return Path(value)
    return Path.cwd()


def make_verifier(config: AccessConfig) -> AccessVerifier:
    """Build the verifier for ``config``; a seam so tests can substitute a stub key set."""
    return AccessVerifier(config)


def read_library_version(path: Path) -> str:
    """The served ``library.db`` asset's ``updated_at``, written at build time; ``unknown`` if absent."""
    try:
        return path.read_text().strip() or "unknown"
    except OSError:
        return "unknown"


def drop_runtime_log_handlers() -> None:
    """On Lambda, remove the handler the runtime puts on the root logger, so ``init_logger``'s JSON handler is the only
    one and each line reaches CloudWatch once."""
    if os.environ.get("LAMBDA_TASK_ROOT"):
        root = logging.getLogger()
        for handler in root.handlers[:]:
            root.removeHandler(handler)


_guard: Any = None
"""The ``LoggerGuard`` from ``init_logger``, kept so the Lambda handler can flush queued PostHog events."""


def _init_logging() -> None:
    global _guard
    drop_runtime_log_handlers()
    try:
        from wxyc_etl.logger import init_logger
    except ImportError:  # pragma: no cover - wxyc-etl is a declared dependency
        logging.basicConfig(level=logging.INFO)
        return
    _guard = init_logger(
        repo=SERVICE, tool=f"{SERVICE} serve", service=SERVICE, posthog_run_ceiling=POSTHOG_RUN_CEILING
    )


def flush_logs() -> None:
    """Send any queued PostHog events now; a no-op when nothing is queued or logging was never set up."""
    if _guard is not None:
        _guard.flush()


@functools.cache
def gate_settings() -> tuple[AccessVerifier | None, str, str]:
    """Set up logging and build the gate's verifier once per process, however many times the app is built."""
    _init_logging()
    config = AccessConfig.from_env(os.environ)
    verifier = make_verifier(config) if config else None
    if verifier is None:
        log.error("Cloudflare Access config is incomplete; refusing every request except GET /healthz")
    root = resolve_root()
    return (
        verifier,
        read_library_version(root / "library.version"),
        read_library_version(root / "flowsheet.version"),
    )


class ServerErrorLogger:
    """Log every 5xx response and unhandled exception from Datasette as ERROR, with the path but not the query string.

    Datasette turns most exceptions into a 500 page and prints the traceback without a log record, so without this
    layer no server error would reach PostHog. An exception that does escape Datasette is logged and answered with a
    500 here, not re-raised, so the host (uvicorn, Mangum) never logs the same failure a second time.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return
        where = f"{scope.get('method', '?')} {scope.get('path', '?')}"

        started = False
        finished = False

        async def watching_send(message: dict[str, Any]) -> None:
            nonlocal started, finished
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                started = True
                if (status := int(message.get("status", 200))) >= 500:
                    log.error("server error %s on %s", status, where)
            elif msg_type == "http.response.body" and not message.get("more_body", False):
                finished = True
            await send(message)

        try:
            await self._app(scope, receive, watching_send)
        except Exception:
            log.exception("unhandled exception on %s", where)
            if not started:
                await send(
                    {"type": "http.response.start", "status": 500, "headers": [(b"content-type", b"text/plain")]}
                )
                await send({"type": "http.response.body", "body": b"Internal Server Error"})
            elif not finished:
                # Headers are already out; end the ASGI HTTP cycle cleanly so Mangum does not crash without a body.
                await send({"type": "http.response.body", "body": b"", "more_body": False})


STATIC_PREFIX = "/-/static"
STATIC_CACHE_CONTROL = (b"cache-control", b"private, max-age=86400")


def cache_static_files(app: ASGIApp) -> ASGIApp:
    """Let browsers keep Datasette's static files for a day; Datasette 0.65 sends them with no caching headers.

    On Lambda each file is its own invocation, so without this every page view costs about eight. The files change only
    with a deploy, and ``private`` keeps shared caches out of it, since Cloudflare Access gates every response.
    """

    async def caching(scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or not scope.get("path", "").startswith(STATIC_PREFIX):
            await app(scope, receive, send)
            return

        async def with_cache_header(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start" and message.get("status") == 200:
                headers = [h for h in message.get("headers", []) if h[0].lower() != b"cache-control"]
                message = {**message, "headers": [*headers, STATIC_CACHE_CONTROL]}
            await send(message)

        await app(scope, receive, with_cache_header)

    return caching


def build_datasette(root: Path) -> Datasette:
    """Datasette over ``root/library.db`` (and ``root/flowsheet.db`` when present), immutable, with
    ``root/metadata.yaml``, :data:`SETTINGS`, and ``root/inspect-data.json`` when present."""
    metadata_path = root / "metadata.yaml"
    metadata = yaml.safe_load(metadata_path.read_text()) if metadata_path.exists() else {}
    # `datasette inspect` output, written into the Lambda image at build time: with it, Datasette reads each file's
    # hash, size and table counts instead of hashing and counting every table on each cold start.
    inspect_path = root / "inspect-data.json"
    inspect_data = json.loads(inspect_path.read_text()) if inspect_path.exists() else None
    immutables = [str(root / "library.db")]
    flowsheet_db = root / "flowsheet.db"
    if flowsheet_db.exists():
        immutables.append(str(flowsheet_db))
    return Datasette(immutables=immutables, metadata=metadata or {}, settings=SETTINGS, inspect_data=inspect_data)


def create_app() -> ASGIApp:
    """The served app: the Access gate outermost, then the server-error logger, then Datasette.

    The logger wraps Datasette only. The gate logs its own refusals and 503s, so none of them is logged twice.
    ``/healthz`` also reports ``DEPLOYED_COMMIT`` and ``flowsheet_version``, which the deploy workflow checks.
    """
    verifier, library_version, flowsheet_version = gate_settings()
    ds = build_datasette(resolve_root())
    return AccessGate(
        ServerErrorLogger(cache_static_files(ds.app())),
        verifier=verifier,
        library_version=library_version,
        flowsheet_version=flowsheet_version,
        commit=os.environ.get("DEPLOYED_COMMIT", "unknown"),
    )


def __getattr__(name: str) -> Any:
    """``catalog_explorer.app:app`` builds the app on first access, so importing this module has no side effects."""
    if name == "app":
        value = create_app()
        globals()["app"] = value
        return value
    raise AttributeError(name)
