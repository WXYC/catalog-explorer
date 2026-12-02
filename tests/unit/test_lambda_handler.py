"""The Lambda entry point: API Gateway HTTP API (payload v2) events through Mangum to the gated app."""

import base64
import importlib
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from support_cf_access import AUD, SALT, TEAM, StubJWKClient, make_token
from tests_fixtures import make_library_db

from catalog_explorer import app as app_module
from catalog_explorer import lambda_handler
from catalog_explorer.access import AccessVerifier


@pytest.fixture
def bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    make_library_db(tmp_path / "library.db", rows=3)
    (tmp_path / "library.version").write_text("2026-12-02T01:35:50Z\n")
    (tmp_path / "metadata.yaml").write_text("title: test\n")
    monkeypatch.delenv("CATALOG_EXPLORER_ROOT", raising=False)
    monkeypatch.setenv("LAMBDA_TASK_ROOT", str(tmp_path))
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", TEAM)
    monkeypatch.setenv("CF_ACCESS_AUD", AUD)
    monkeypatch.setenv("QUERY_LOG_SALT", SALT.decode())
    monkeypatch.setattr(app_module, "_init_logging", lambda: None)
    monkeypatch.setattr(app_module, "make_verifier", lambda config: AccessVerifier(config, jwks_client=StubJWKClient()))
    app_module.gate_settings.cache_clear()
    lambda_handler.reset()
    yield tmp_path
    lambda_handler.reset()
    app_module.gate_settings.cache_clear()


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


def test_healthz_reports_the_version_in_the_bundle(bundle: Path) -> None:
    response = lambda_handler.handler(http_event("/healthz"), Context())
    assert response["statusCode"] == 200
    assert json.loads(body(response)) == {"ok": True, "library_version": "2026-12-02T01:35:50Z"}


@pytest.mark.parametrize("path", ["/", "/library", "/-/static/app.css"])
def test_every_other_route_needs_an_access_assertion(bundle: Path, path: str) -> None:
    assert lambda_handler.handler(http_event(path), Context())["statusCode"] == 403


def test_an_authorized_query_runs(bundle: Path) -> None:
    response = lambda_handler.handler(
        http_event(
            "/library.json",
            query="sql=select+artist+from+library+where+title%3D%27DOGA%27&_shape=array",
            headers={"cf-access-jwt-assertion": make_token()},
        ),
        Context(),
    )
    assert response["statusCode"] == 200
    assert json.loads(body(response)) == [{"artist": "Juana Molina"}]


def test_queued_errors_are_flushed_after_every_invocation(bundle: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    flushes: list[str] = []
    monkeypatch.setattr(app_module, "flush_logs", lambda: flushes.append("flush"))
    lambda_handler.handler(http_event("/healthz"), Context())
    lambda_handler.handler(http_event("/"), Context())
    assert flushes == ["flush", "flush"]


def test_errors_are_flushed_even_when_the_invocation_fails(bundle: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    flushes: list[str] = []
    monkeypatch.setattr(app_module, "flush_logs", lambda: flushes.append("flush"))

    def broken(event: Any, context: Any) -> Any:
        raise RuntimeError("adapter failed")

    monkeypatch.setattr(lambda_handler, "_adapter", lambda: broken)
    with pytest.raises(RuntimeError):
        lambda_handler.handler(http_event("/healthz"), Context())
    assert flushes == ["flush"]


def test_the_app_is_built_once_per_execution_environment(bundle: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    builds: list[str] = []
    real = app_module.create_app

    def counting() -> Any:
        builds.append("build")
        return real()

    monkeypatch.setattr(app_module, "create_app", counting)
    lambda_handler.handler(http_event("/healthz"), Context())
    lambda_handler.handler(http_event("/healthz"), Context())
    assert builds == ["build"]


def test_an_exception_in_the_app_is_reported_once(
    bundle: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # ServerErrorLogger logs it; Mangum must not log it again, or one failure spends both of the environment's
    # PostHog events.
    class Exploding:
        def app(self) -> Any:
            async def raising(scope: Any, receive: Any, send: Any) -> None:
                raise RuntimeError("boom")

            return raising

    monkeypatch.setattr(app_module, "build_datasette", lambda root: Exploding())
    with caplog.at_level(logging.ERROR):
        response = lambda_handler.handler(
            http_event("/library", headers={"cf-access-jwt-assertion": make_token()}), Context()
        )
    assert response["statusCode"] == 500
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1


def test_on_lambda_the_app_is_built_during_init(bundle: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Building it in the init phase keeps Datasette's startup out of the first DJ request's 10 s budget.
    builds: list[str] = []
    real = app_module.create_app

    def counting_create_app() -> Any:
        builds.append("build")
        return real()

    monkeypatch.setattr(app_module, "create_app", counting_create_app)
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "catalog-explorer")
    importlib.reload(lambda_handler)
    assert builds == ["build"]
    lambda_handler.handler(http_event("/healthz"), Context())
    assert builds == ["build"]


def test_off_lambda_importing_the_handler_builds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    monkeypatch.setattr(app_module, "create_app", lambda: pytest.fail("built at import"))
    importlib.reload(lambda_handler)
