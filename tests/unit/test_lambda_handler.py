"""The Lambda entry point and adapter: API Gateway HTTP API (payload v2) events through Mangum to the gated app."""

import base64
import importlib
import json
import logging
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from support_app import install_app_root
from support_cf_access import make_token

from catalog_explorer import app as app_module
from catalog_explorer import lambda_adapter
from catalog_explorer.lambda_adapter import LambdaHandler, make_handler


@pytest.fixture
def bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    install_app_root(tmp_path, monkeypatch, via="LAMBDA_TASK_ROOT", version="2026-12-02T01:35:50Z")
    app_module.gate_settings.cache_clear()
    yield tmp_path
    app_module.gate_settings.cache_clear()


@pytest.fixture
def handler(bundle: Path) -> LambdaHandler:
    return make_handler()


class Context:
    function_name = "catalog-explorer"
    aws_request_id = "req-1"


def http_event(path: str, *, query: str = "", headers: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "version": "2.0",
        "routeKey": "$default",
        "rawPath": path,
        "rawQueryString": query,
        "headers": {"host": "catalog.wxyc.org", **(headers or {})},
        "requestContext": {
            "accountId": "203767826763",
            "apiId": "api",
            "domainName": "catalog.wxyc.org",
            "http": {
                "method": "GET",
                "path": path,
                "protocol": "HTTP/1.1",
                "sourceIp": "192.0.2.1",
                "userAgent": "test",
            },
            "requestId": "req-1",
            "routeKey": "$default",
            "stage": "$default",
            "time": "02/Dec/2026:01:00:00 +0000",
            "timeEpoch": 0,
        },
        "isBase64Encoded": False,
    }


def body(response: dict[str, Any]) -> str:
    raw = response["body"]
    return base64.b64decode(raw).decode() if response.get("isBase64Encoded") else str(raw)


def test_healthz_reports_the_version_and_commit_in_the_bundle(handler: LambdaHandler) -> None:
    response = handler(http_event("/healthz"), Context())
    assert response["statusCode"] == 200
    assert json.loads(body(response)) == {
        "ok": True,
        "library_version": "2026-12-02T01:35:50Z",
        "flowsheet_version": "unknown",
        "commit": "unknown",
    }


@pytest.mark.parametrize("path", ["/", "/library", "/-/static/app.css"])
def test_every_other_route_needs_an_access_assertion(handler: LambdaHandler, path: str) -> None:
    assert handler(http_event(path), Context())["statusCode"] == 403


def test_an_authorized_query_runs(handler: LambdaHandler) -> None:
    response = handler(
        http_event(
            "/library.json",
            query="sql=select+artist+from+library+where+title%3D%27DOGA%27&_shape=array",
            headers={"cf-access-jwt-assertion": make_token()},
        ),
        Context(),
    )
    assert response["statusCode"] == 200
    assert json.loads(body(response)) == [{"artist": "Juana Molina"}]


def test_queued_errors_are_flushed_after_every_invocation(
    handler: LambdaHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    flushes: list[str] = []
    monkeypatch.setattr(app_module, "flush_logs", lambda: flushes.append("flush"))
    handler(http_event("/healthz"), Context())
    handler(http_event("/"), Context())
    assert flushes == ["flush", "flush"]


def test_errors_are_flushed_even_when_the_invocation_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    flushes: list[str] = []
    monkeypatch.setattr(app_module, "flush_logs", lambda: flushes.append("flush"))

    def broken(event: Any, context: Any) -> Any:
        raise RuntimeError("adapter failed")

    monkeypatch.setattr(lambda_adapter, "Mangum", lambda app, lifespan: broken)
    failing_handler = make_handler(asgi_app=object())
    with pytest.raises(RuntimeError):
        failing_handler(http_event("/healthz"), Context())
    assert flushes == ["flush"]


def test_an_exception_in_the_app_is_reported_once(
    bundle: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # ServerErrorLogger logs it and answers 500 without re-raising, so Mangum does not log a second ERROR.
    class Exploding:
        def app(self) -> Any:
            async def raising(scope: Any, receive: Any, send: Any) -> None:
                raise RuntimeError("boom")

            return raising

    monkeypatch.setattr(app_module, "build_datasette", lambda root: Exploding())
    handler = make_handler()
    with caplog.at_level(logging.ERROR):
        response = handler(http_event("/library", headers={"cf-access-jwt-assertion": make_token()}), Context())
    assert response["statusCode"] == 500
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1


def test_a_mid_response_exception_completes_mangum_cleanly(
    bundle: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Even when headers were already sent, ServerErrorLogger closes the ASGI body so Mangum does not crash.
    class HalfwayExploding:
        def app(self) -> Any:
            async def raising(scope: Any, receive: Any, send: Any) -> None:
                await send({"type": "http.response.start", "status": 200, "headers": []})
                raise RuntimeError("mid-stream boom")

            return raising

    monkeypatch.setattr(app_module, "build_datasette", lambda root: HalfwayExploding())
    handler = make_handler()
    with caplog.at_level(logging.ERROR):
        response = handler(http_event("/library", headers={"cf-access-jwt-assertion": make_token()}), Context())
    assert response["statusCode"] == 200
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1


def test_an_exception_outside_the_app_is_still_logged_by_mangum(caplog: pytest.LogCaptureFixture) -> None:
    # Mangum's error logger is not silenced, so a failure in the Access gate still reaches the logs.
    async def broken_gate(scope: Any, receive: Any, send: Any) -> None:
        raise RuntimeError("gate boom")

    handler = make_handler(asgi_app=broken_gate)
    with caplog.at_level(logging.ERROR):
        response = handler(http_event("/library"), Context())
    assert response["statusCode"] == 500
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1


def test_importing_the_entry_point_builds_the_app_once(bundle: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Building at import keeps Datasette's startup in Lambda's init phase, out of the first DJ request's 10 s budget.
    builds: list[str] = []
    real = app_module.create_app

    def counting_create_app() -> Any:
        builds.append("build")
        return real()

    monkeypatch.setattr(app_module, "create_app", counting_create_app)
    monkeypatch.delitem(sys.modules, "catalog_explorer.lambda_handler", raising=False)
    entry_point = importlib.import_module("catalog_explorer.lambda_handler")
    assert builds == ["build"]
    entry_point.handler(http_event("/healthz"), Context())
    entry_point.handler(http_event("/healthz"), Context())
    assert builds == ["build"]
