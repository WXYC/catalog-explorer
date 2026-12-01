"""AWS Lambda entry point: API Gateway HTTP API events, through Mangum, to the same app ``uvicorn`` serves locally.

The app is built on the first invocation and reused for the life of the execution environment. Lifespan is off:
Datasette 0.65 runs its startup on the first request, so there is nothing for an ASGI lifespan to do. After every
invocation, queued PostHog error events are flushed, because Lambda freezes the environment between invocations and a
frozen environment would hold them indefinitely.
"""

from __future__ import annotations

from typing import Any, cast

from mangum import Mangum
from mangum.types import ASGI

from catalog_explorer import app as app_module

_mangum: Any = None


def _adapter() -> Any:
    """The Mangum adapter for this execution environment, built on first use."""
    global _mangum
    if _mangum is None:
        # The same ASGI callable; Mangum's protocol types the messages more narrowly than ``access.ASGIApp`` does.
        _mangum = Mangum(cast(ASGI, app_module.create_app()), lifespan="off")
    return _mangum


def reset() -> None:
    """Forget the built adapter; for tests, which build the app under different settings."""
    global _mangum
    _mangum = None


def handler(event: dict[str, Any], context: Any) -> Any:
    """Serve one API Gateway HTTP API (payload v2) event, then flush queued error reports."""
    try:
        return _adapter()(event, context)
    finally:
        app_module.flush_logs()
