"""AWS Lambda entry point: builds the app during Lambda init and serves API Gateway HTTP API events.

Lambda imports this module during the init phase and reuses ``handler`` for the life of the execution environment, so
Datasette's startup stays out of the first request's 10 s budget. Tests that want a fresh handler under their own
settings call :func:`catalog_explorer.lambda_adapter.make_handler` directly.
"""

from __future__ import annotations

from catalog_explorer.lambda_adapter import make_handler

handler = make_handler()
