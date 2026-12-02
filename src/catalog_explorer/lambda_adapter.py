"""Adapt API Gateway HTTP API events to the ASGI app through Mangum, flushing error reports after each invocation."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

from mangum import Mangum
from mangum.types import ASGI

from catalog_explorer import app as app_module

LambdaHandler = Callable[[dict[str, Any], Any], Any]


def make_handler(asgi_app: Any | None = None) -> LambdaHandler:
    """Build a Lambda handler over ``asgi_app`` (or ``app.create_app()``).

    Lifespan is off because Datasette 0.65 runs its startup on the first request. Queued PostHog error events are
    flushed after every invocation, because Lambda freezes the environment between calls and a frozen environment would
    hold them indefinitely.
    """
    adapter = Mangum(cast(ASGI, app_module.create_app() if asgi_app is None else asgi_app), lifespan="off")

    def handle(event: dict[str, Any], context: Any) -> Any:
        try:
            return adapter(event, context)
        finally:
            app_module.flush_logs()

    return handle
